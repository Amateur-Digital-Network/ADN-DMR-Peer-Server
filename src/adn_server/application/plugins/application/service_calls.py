# ADN DMR Peer Server - plugin send rules
#
# Copyright (C) 2026  Rodrigo Pérez, CE5RPY <ce5rpy@qmd.cl>
#
###############################################################################
#   This program is free software; you can redistribute it and/or modify
#   it under the terms of the GNU General Public License as published by
#   the Free Software Foundation; either version 3 of the License, or
#   (at your option) any later version.
#
#   This program is distributed in the hope that it will be useful,
#   but WITHOUT ANY WARRANTY; without even the implied warranty of
#   MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#   GNU General Public License for more details.
#
#   You should have received a copy of the GNU General Public License
#   along with this program; if not, write to the Free Software Foundation,
#   Inc., 51 Franklin Street, Fifth Floor, Boston, MA 02110-1301  USA
###############################################################################

"""Private voice calls answered by a plugin (``PLUGINS.send.<plugin>.private_ids``)."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable
from typing import Any

from ....domain import HBPF_DATA_SYNC, HBPF_SLT_VHEAD, HBPF_SLT_VTERM, HBPF_VOICE, HBPF_VOICE_SYNC, int_id
from ....domain.dmrd import parse_dmrd_header
from ..domain.events import ServiceCallEnd, ServiceCallEndReason, ServiceCallFrame, ServiceCallStart
from ..domain.send import VOICE_FRAMES_PER_S_PER_TG, private_ids

logger = logging.getLogger(__name__)

# Fades and jitter are shorter; a radio that left coverage never sends the terminator.
UPLINK_LOST_S = 1.0
# Frees the slot when a plugin never closes the call.
MAX_REPLY_S = 180.0
# Frames a reply may run ahead of real time.
REPLY_BURST_FRAMES = 10


def _is_voice(frame_type: int) -> bool:
    return frame_type in (HBPF_VOICE, HBPF_VOICE_SYNC)


class _Call:
    """``ServiceCall`` handed to the plugin, plus the state only ``ServiceCalls`` uses."""

    def __init__(
        self, owner: ServiceCalls, plugin: str, system: str, peer: bytes, slot: int,
        rf_src: bytes, dst: bytes, stream: bytes, held_slots: tuple[int, ...], now: float,
    ) -> None:
        self.system = system
        self.peer_id = int_id(peer)
        self.slot = slot
        self.src_id = int_id(rf_src)
        self.dst_id = int_id(dst)
        self.stream_id = int_id(stream)
        self._owner = owner
        self._plugin = plugin
        self._peer = peer
        self._rf_src = rf_src
        self._dst = dst
        self._stream = stream
        self._held_slots = held_slots
        self._started = self._last_frame = now
        self._uplink_end: ServiceCallEndReason | None = None
        self._refused = False  # the rest of the over is swallowed, not handed to the plugin
        self._release_at = 0.0
        self._reply_stream: bytes | None = None
        self._reply_started = 0.0
        self._reply_frames = 0

    def send(self, pkt: bytes) -> bool:
        return self._owner.send(self, pkt)

    def close(self) -> None:
        self._owner.close(self)


class ServiceCalls:
    """One call per hotspot and slot, so any number of hotspots can call the same ID at once.

    The slot is held for the call (both slots of a simplex hotspot) from the first frame
    until the reply ends: the protocol asks ``holds`` before any other downlink. The caller
    comes first: transmitting again cancels the call.
    """

    def __init__(
        self,
        config: dict[str, Any],
        deliver: Callable[[str, object], bool],
        send_frame: Callable[[str, bytes, bytes], bool],
        call_later: Callable[..., Any],
        send_routing_event: Callable[[str], None],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._config = config
        self._deliver = deliver
        self._send_frame = send_frame
        self._call_later = call_later
        self._send_routing_event = send_routing_event
        self._clock = clock
        self._plugin_for: dict[bytes, str] = {}
        self._calls: dict[tuple[str, bytes], list[_Call]] = {}

    def refresh(self, plugin_names: Iterable[str]) -> None:
        """Re-read who answers which ID (plugins loaded, or the permissions changed)."""
        plugin_for: dict[bytes, str] = {}
        for name in sorted(plugin_names):
            for dst_id in sorted(private_ids(self._config, name)):
                dst = dst_id.to_bytes(3, "big")
                if dst in plugin_for:
                    logger.warning("(PLUGIN) private ID %s already answered by %s, not by %s", dst_id, plugin_for[dst], name)
                    continue
                plugin_for[dst] = name
                logger.info("(PLUGIN) %s answers private calls to %s", name, dst_id)
        self._plugin_for = plugin_for
        for call in self._all_calls():
            if plugin_for.get(call._dst) != call._plugin:
                self._cancel(call, "permission removed")

    def release_plugin(self, plugin: str) -> None:
        self._plugin_for = {dst: name for dst, name in self._plugin_for.items() if name != plugin}
        for call in self._all_calls():
            if call._plugin == plugin:
                self._drop(call)

    def holds(self, system: str, peer: bytes, slot: int) -> bool:
        """True while a call has that slot of the hotspot: nothing else may be sent to it."""
        if not self._calls:
            return False
        return any(slot in call._held_slots for call in self._calls.get((system, peer), ()))

    def on_private_voice(
        self, system: str, peer: bytes, slot: int, rf_src: bytes, dst: bytes, stream: bytes,
        frame_type: int, dtype_vseq: int, dmrpkt: bytes, *, simplex: bool,
    ) -> bool:
        """One uplink frame of a private voice call; True when it was for a plugin."""
        call = self._call_on(system, peer, slot)
        if call is not None and (call._stream != stream or call._dst != dst):
            call = None
        plugin = self._plugin_for.get(dst)
        if call is None and plugin is None:
            return False
        is_term = frame_type == HBPF_DATA_SYNC and dtype_vseq == HBPF_SLT_VTERM
        is_head = frame_type == HBPF_DATA_SYNC and dtype_vseq == HBPF_SLT_VHEAD
        if not (is_term or is_head or _is_voice(frame_type)):
            return True
        if call is not None and call._uplink_end is ServiceCallEndReason.LOST and not is_term:
            self._cancel(call, "caller is back")
            call = None
        if call is None:
            # Late entry (the header was lost) starts a call too; a stray terminator does not.
            if is_term or plugin is None:
                return True
            self.on_caller_keyed_up(system, peer, slot)
            call = self._start(plugin, system, peer, slot, rf_src, dst, stream, simplex)
        if call._uplink_end is not None:
            return True
        call._last_frame = self._clock()
        if is_term:
            self._end_uplink(call, ServiceCallEndReason.RELEASED)
        elif _is_voice(frame_type):
            self._notify(call, ServiceCallFrame(call, dmrpkt, frame_type, dtype_vseq))
        return True

    def on_caller_keyed_up(self, system: str, peer: bytes, slot: int) -> None:
        """The hotspot sends other voice on ``slot``: a call holding it is over."""
        if not self._calls:
            return
        for call in list(self._calls.get((system, peer), ())):
            if slot in call._held_slots:
                self._cancel(call, "caller keyed up")

    def on_peer_disconnected(self, system: str, peer: bytes) -> None:
        for call in list(self._calls.get((system, peer), ())):
            self._cancel(call, "hotspot disconnected")

    def send(self, call: _Call, pkt: bytes) -> bool:
        if not self._is_open(call) or call._uplink_end is None:
            return False
        header = parse_dmrd_header(pkt)
        if (
            header is None
            or header.call_type != "unit"
            or header.rf_src != call._dst
            or header.dst_id != call._rf_src
            or header.slot != call.slot
            or call._reply_stream not in (None, header.stream_id)
        ):
            logger.warning("(PLUGIN) %s: reply frame refused, not a private call from %s to the caller", call._plugin, call.dst_id)
            return False
        is_term = header.frame_type == HBPF_DATA_SYNC and header.dtype_vseq == HBPF_SLT_VTERM
        is_head = header.frame_type == HBPF_DATA_SYNC and header.dtype_vseq == HBPF_SLT_VHEAD
        if not (is_term or is_head or _is_voice(header.frame_type)):
            return False
        now = self._clock()
        if call._reply_stream is None:
            call._reply_started = now
        elif not is_term and call._reply_frames > REPLY_BURST_FRAMES + (now - call._reply_started) * VOICE_FRAMES_PER_S_PER_TG:
            return False
        if not self._send_frame(call.system, call._peer, pkt):
            return False
        call._reply_frames += 1
        if call._reply_stream is None:
            call._reply_stream = header.stream_id
            self._send_routing_event(self._reply_event(call, "START"))
        if is_term:
            self._remove(call)
        return True

    def close(self, call: _Call) -> None:
        if self._is_open(call):
            self._drop(call)

    def _start(
        self, plugin: str, system: str, peer: bytes, slot: int, rf_src: bytes, dst: bytes, stream: bytes, simplex: bool,
    ) -> _Call:
        held = (1, 2) if simplex else (slot,)
        call = _Call(self, plugin, system, peer, slot, rf_src, dst, stream, held, self._clock())
        self._calls.setdefault((system, peer), []).append(call)
        logger.info(
            "(%s) *PRIVATE CALL TO PLUGIN %s* STREAM ID: %s SUB: %s PEER: %s DST: %s, TS: %s",
            system, plugin, call.stream_id, call.src_id, call.peer_id, call.dst_id, slot,
        )
        self._send_routing_event(
            f"PRIVATE VOICE,START,RX,{system},{call.stream_id},{call.peer_id},{call.src_id},{slot},{call.dst_id}"
        )
        self._call_later(UPLINK_LOST_S, self._watch, call)
        self._notify(call, ServiceCallStart(call))
        return call

    def _end_uplink(self, call: _Call, reason: ServiceCallEndReason) -> None:
        now = self._clock()
        call._uplink_end = reason
        call._release_at = now + MAX_REPLY_S
        self._report_uplink_end(call)
        if call._refused:
            self._remove(call)
        else:
            self._notify(call, ServiceCallEnd(call, reason))

    def _watch(self, call: _Call) -> None:
        if not self._is_open(call):
            return
        now = self._clock()
        if call._uplink_end is None:
            remaining = call._last_frame + UPLINK_LOST_S - now
            if remaining <= 0:
                self._end_uplink(call, ServiceCallEndReason.LOST)
                remaining = MAX_REPLY_S
        else:
            remaining = call._release_at - now
            if remaining <= 0:
                self._cancel(call, "reply took too long")
        if self._is_open(call):
            self._call_later(remaining, self._watch, call)

    def _notify(self, call: _Call, event: object) -> None:
        if not call._refused and not self._deliver(call._plugin, event):
            self._drop(call)

    def _drop(self, call: _Call) -> None:
        """End the call for the plugin; the over still in progress stays ours until it ends."""
        if call._uplink_end is None:
            call._refused = True
        else:
            self._remove(call)

    def _cancel(self, call: _Call, why: str) -> None:
        if not self._remove(call):
            return
        logger.info("(%s) Private call of peer %s to %s cancelled: %s", call.system, call.peer_id, call.dst_id, why)
        if not call._refused:
            self._deliver(call._plugin, ServiceCallEnd(call, ServiceCallEndReason.CANCELLED))

    def _remove(self, call: _Call) -> bool:
        if not self._is_open(call):
            return False
        key = (call.system, call._peer)
        self._calls[key].remove(call)
        if not self._calls[key]:
            del self._calls[key]
        if call._uplink_end is None:
            self._report_uplink_end(call)
        if call._reply_stream is not None:
            self._send_routing_event(self._reply_event(call, "END"))
        return True

    def _is_open(self, call: _Call) -> bool:
        return call in self._calls.get((call.system, call._peer), ())

    def _call_on(self, system: str, peer: bytes, slot: int) -> _Call | None:
        return next((c for c in self._calls.get((system, peer), ()) if c.slot == slot), None)

    def _all_calls(self) -> list[_Call]:
        return [call for calls in self._calls.values() for call in calls]

    def _report_uplink_end(self, call: _Call) -> None:
        self._send_routing_event(
            f"PRIVATE VOICE,END,RX,{call.system},{call.stream_id},{call.peer_id},{call.src_id},"
            f"{call.slot},{call.dst_id},{call._last_frame - call._started:.2f}"
        )

    def _reply_event(self, call: _Call, action: str) -> str:
        """The monitor shows the reply on the trailing peer ID, and as RX if that were also the source peer."""
        duration = f"{self._clock() - call._reply_started:.2f}," if action == "END" else ""
        return (
            f"PRIVATE VOICE,{action},TX,{call.system},{int_id(call._reply_stream or b'')},{call.dst_id},"
            f"{call.dst_id},{call.slot},{call.src_id},{duration}{call.peer_id}"
        )

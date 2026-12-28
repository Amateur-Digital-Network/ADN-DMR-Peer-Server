# ADN DMR Peer Server - plugin frame ingress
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

"""Where a plugin's frames enter the server: the announcement MASTER, as a synthetic ingress."""

from __future__ import annotations

import logging
import math
import time
from typing import Any, Callable

from ....domain import HBPF_DATA_SYNC, HBPF_SLT_VHEAD, HBPF_SLT_VTERM, int_id, slot_frame_type
from ....domain.dmr import decode
from ....domain.dmr.const import LC_OPT
from ....domain.hbp_protocol import STREAM_TO
from ....domain.mesh_engine import server_id_bytes
from ...routing.announcement_ptt_inject import announcement_ptt_system, inject_plugin_dmrd
from ...routing.helpers import master_dynamic_tg_slots
from ..domain.send import GROUP_VOICE, UNIT_DATA, parse_dmrd_header, plugin_frame_kind

logger = logging.getLogger(__name__)

_SILENT_STREAM_S = 1.0
# What routing keeps per stream on a slot row besides RX_*: packet control and uplink suppression.
_STREAM_KEYS = frozenset({
    "packets", "loss", "crcs", "LOOPLOG", "LAST", "lastSeq", "lastSeqTime", "lastData",
    "_bcsq", "_suppress_uplink", "_silent_activation_tg", "_uplink_resumed",
})


class PluginIngress:
    """Routes plugin frames on the reactor thread and reports whether each was accepted.

    Unit data goes through the unit data path only (see ``dmrd_received(plugin_origin=)``).

    Group voice is routed like a scheduled announcement: through the bridges (OpenBridge
    legs included, as for any local ingress), and out to the hotspots of the MASTER it
    enters on. Each accepted frame records the slot's RX state exactly as ``udp_hbp`` does
    for a hotspot's frame (RX_STREAM_ID, RX_LC, RX_RFS, RX_TGID, RX_TYPE, RX_TIME…): routing
    then knows the stream it is continuing and the LC it carries. The terminator frees the slot.

    Only a radio on the same talkgroup or another plugin stream on the slot makes a frame
    fail, which tells the plugin to stop. Routed voice on the TX leg does not (each hotspot
    keeps the stream it hears first), and a frame routing refuses is still played to the
    MASTER's hotspots.
    """

    def __init__(
        self,
        routing: Any,
        config: dict[str, Any],
        get_protocols: Callable[[], dict[str, Any]],
        send_local: Callable[[str, bytes], None],
        clock: Callable[[], float] = time.time,
        send_routing_event: Callable[[str], None] | None = None,
    ) -> None:
        self._routing = routing
        self._config = config
        self._get_protocols = get_protocols
        self._send_local = send_local
        self._clock = clock
        self._send_routing_event = send_routing_event
        # Plugin voice streams on air: stream_id -> [master, slot, tg, rf_src, start, last frame, refusal logged].
        self._on_air: dict[bytes, list[Any]] = {}
        # Slot row of each of those streams, for when a hotspot's call holds the shared one.
        self._rows: dict[bytes, dict[str, Any]] = {}

    def set_routing(self, routing: Any) -> None:
        """Bootstrap builds the plugin manager before routing; routing is set before any load."""
        self._routing = routing

    def tg_quiet_for(self, tg: int) -> float:
        """Seconds ``tg`` has been quiet anywhere (0.0 while live); see ``RoutingUseCases.tg_quiet_for``."""
        if self._routing is None or not hasattr(self._routing, "tg_quiet_for"):
            return math.inf
        return float(self._routing.tg_quiet_for(int(tg), self._clock()))

    def voice_slot_for_tg(self, tg: int) -> int | None:
        """The MASTER slot a plugin should speak ``tg`` on now, or None while every slot is busy.

        Same choice as scheduled announcements: the slot where ``tg`` is a dynamic UA
        session or has an active bridge leg on that MASTER first, then TS2, then TS1.
        """
        master = announcement_ptt_system(self._config)
        proto = self._get_protocols().get(master) if master else None
        status = getattr(proto, "STATUS", None)
        sys_cfg = self._config.get("SYSTEMS", {}).get(master or "", {})
        if not status or sys_cfg.get("MODE") != "MASTER":
            return None
        now = self._clock()
        self._end_silent_streams(now)
        dynamic = master_dynamic_tg_slots(sys_cfg, int(tg))
        bridged = self._active_bridge_slots(int(tg), master)
        for ts in dict.fromkeys([*sorted(dynamic, reverse=True), *sorted(bridged, reverse=True), 2, 1]):
            slot = status.get(ts)
            if slot and not self._slot_busy(slot, ts in dynamic or ts in bridged, now):
                return ts
        return None

    @staticmethod
    def _slot_busy(slot: dict[str, Any], tg_lives_here: bool, now: float) -> bool:
        if _rx_taken(slot, b"", now):
            return True  # a QSO or another plugin stream on the slot
        if slot.get("RX_TYPE") != HBPF_SLT_VTERM and slot.get("TX_TYPE") == HBPF_SLT_VTERM:
            return True  # an outside QSO still in its hang time
        if tg_lives_here:
            return False
        return not (slot.get("RX_TYPE") == HBPF_SLT_VTERM and slot.get("TX_TYPE") == HBPF_SLT_VTERM)

    def _active_bridge_slots(self, tg: int, master: str) -> set[int]:
        table = self._routing.routing_table_for_report() if self._routing is not None else {}
        return {
            int(be["TS"])
            for be in table.get(str(tg), [])
            if isinstance(be, dict) and be.get("SYSTEM") == master and be.get("ACTIVE") and be.get("TS") is not None
        }

    def deliver(self, pkt: bytes, plugin: str) -> bool:
        header = parse_dmrd_header(pkt)
        kind = plugin_frame_kind(header.call_type, header.frame_type, header.dtype_vseq) if header else None
        master = announcement_ptt_system(self._config)
        if kind is None or not master:
            if not master:
                logger.warning("(PLUGIN) %s: no MASTER to send from, frame dropped", plugin)
            return False
        server_id = self._server_id()
        now = self._clock()
        self._end_silent_streams(now)
        if kind == UNIT_DATA:
            return self._route(master, pkt, now, server_id, plugin) is not False
        return self._group_voice(master, header, pkt[:11] + server_id + pkt[15:], now, server_id, plugin)

    def _group_voice(self, master: str, header: Any, pkt: bytes, now: float, server_id: bytes, plugin: str) -> bool:
        proto = self._get_protocols().get(master)
        slot = getattr(proto, "STATUS", {}).get(header.slot) if proto is not None else None
        if slot is None:
            return False
        if self._other_plugin_on(master, header, now) or _tg_taken(slot, header, server_id, now):
            self._release(slot, header.stream_id)
            self._off_air(header.stream_id, now)
            return False
        # Each hotspot of the MASTER has its own RF channel, so a call on another TG does not stop
        # this stream; but both use one row, and sequence control would drop the caller's frames.
        hotspot_row = _row(slot) if _rx_taken(slot, header.stream_id, now) else None
        if slot.get("RX_STREAM_ID") != header.stream_id and header.stream_id in self._rows:
            _set_row(slot, self._rows[header.stream_id])
        try:
            routed = self._route(master, pkt, now, server_id, plugin) is True
            if routed:
                _record_rx(slot, header, pkt, server_id, now)
            self._rows[header.stream_id] = _row(slot)
        finally:
            if hotspot_row is not None:
                _set_row(slot, hotspot_row)
        self._send_local(master, pkt)
        if header.stream_id not in self._on_air:
            self._on_air_start(master, header, now)
        entry = self._on_air[header.stream_id]
        entry[5] = now
        if not routed and not entry[6]:
            entry[6] = True
            logger.warning("(PLUGIN) %s: routing rejected stream %s, played to %s only", plugin, int_id(header.stream_id), master)
        is_term = header.frame_type == HBPF_DATA_SYNC and header.dtype_vseq == HBPF_SLT_VTERM
        if is_term:
            self._off_air(header.stream_id, now)
        return True

    def _other_plugin_on(self, master: str, header: Any, now: float) -> bool:
        return any(
            stream_id != header.stream_id and entry[0] == master and entry[1] == header.slot and now - entry[5] < STREAM_TO
            for stream_id, entry in self._on_air.items()
        )

    def _on_air_start(self, master: str, header: Any, now: float) -> None:
        """Monitor TX on the MASTER itself: its hotspots hear the stream, which no bridge leg reports."""
        tg, rf_src = int_id(header.dst_id), int_id(header.rf_src)
        self._on_air[header.stream_id] = [master, header.slot, tg, rf_src, now, now, False]
        self._report("START", master, header.stream_id, header.slot, tg, rf_src)

    def _end_silent_streams(self, now: float) -> None:
        """A plugin stream that stopped without a terminator (the plugin gave up, a frame
        was refused before routing) is over once it has been silent for a second."""
        for stream_id, entry in list(self._on_air.items()):
            if now - entry[5] > _SILENT_STREAM_S:
                proto = self._get_protocols().get(entry[0])
                slot = getattr(proto, "STATUS", {}).get(entry[1]) if proto is not None else None
                if slot is not None:
                    self._release(slot, stream_id)
                self._off_air(stream_id, entry[5])

    def _off_air(self, stream_id: bytes, now: float) -> None:
        self._rows.pop(stream_id, None)
        entry = self._on_air.pop(stream_id, None)
        if entry is not None:
            master, slot, tg, rf_src, start = entry[:5]
            self._report("END", master, stream_id, slot, tg, rf_src, now - start)

    def _report(
        self, action: str, master: str, stream_id: bytes, slot: int, tg: int, rf_src: int, duration: float | None = None
    ) -> None:
        # Same line announcements send (VoiceUseCases._emit_announcement_voice_event).
        if self._send_routing_event is None:
            return
        parts = ["GROUP VOICE", action, "TX", master, str(int_id(stream_id)), str(rf_src), str(rf_src), str(slot), str(tg)]
        if duration is not None:
            parts.append(f"{duration:.2f}")
        parts.append("1")
        self._send_routing_event(",".join(parts))

    def _route(self, master: str, pkt: bytes, now: float, server_id: bytes, plugin: str) -> bool | None:
        return inject_plugin_dmrd(self._routing, master, pkt, pkt_time=now, server_id=server_id, plugin=plugin)

    @staticmethod
    def _release(slot: dict[str, Any], stream_id: bytes) -> None:
        if slot.get("RX_STREAM_ID") == stream_id:
            slot["RX_TYPE"] = HBPF_SLT_VTERM

    def _server_id(self) -> bytes:
        return server_id_bytes(self._config.get("GLOBAL", {}).get("SERVER_ID"))[:4]


def _rx_taken(slot: dict[str, Any], stream_id: bytes, now: float) -> bool:
    """Live voice coming in on the slot that is not this stream: a radio, or another stream."""
    rx_type = slot.get("RX_TYPE")
    if rx_type is None or rx_type == HBPF_SLT_VTERM or slot.get("RX_STREAM_ID") == stream_id:
        return False
    return now - float(slot.get("RX_TIME", 0) or 0) < STREAM_TO


def _tg_taken(slot: dict[str, Any], header: Any, server_id: bytes, now: float) -> bool:
    """A radio is talking on the stream's own talkgroup on this slot."""
    if _rx_taken(slot, header.stream_id, now):
        # A suppressed uplink only writes its stream ID, so the rest of the row can still be this
        # stream's own (RX_PEER tells); its talkgroup is the one it activated.
        if slot.get("_suppress_uplink"):
            if slot.get("_silent_activation_tg") == int_id(header.dst_id):
                return True
        elif slot.get("RX_TGID") == header.dst_id and slot.get("RX_PEER") != server_id:
            return True
    return any(e[2] == header.dst_id and now - e[4] < STREAM_TO for e in (slot.get("RX_STREAMS") or {}).values())


def _row(slot: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in slot.items() if k in _STREAM_KEYS or (k.startswith("RX_") and k != "RX_STREAMS")}


def _set_row(slot: dict[str, Any], row: dict[str, Any]) -> None:
    for key in _row(slot):
        del slot[key]
    slot.update(row)


def _record_rx(slot: dict[str, Any], header: Any, pkt: bytes, peer_id: bytes, now: float) -> None:
    """The slot RX state ``udp_hbp`` records after routing accepts a hotspot's frame."""
    if header.stream_id != slot.get("RX_STREAM_ID"):
        slot["RX_START"] = now
        lc = LC_OPT + header.dst_id + header.rf_src
        if header.frame_type == HBPF_DATA_SYNC and header.dtype_vseq == HBPF_SLT_VHEAD:
            try:
                lc = decode.voice_head_term(pkt[20:53])["LC"]
            except Exception:
                pass
        slot["RX_LC"] = lc
    slot["RX_PEER"] = peer_id
    slot["RX_SEQ"] = header.seq
    slot["RX_RFS"] = header.rf_src
    slot["RX_TYPE"] = slot_frame_type(header.frame_type, header.dtype_vseq)
    slot["RX_TGID"] = header.dst_id
    slot["RX_TIME"] = now
    slot["RX_STREAM_ID"] = header.stream_id

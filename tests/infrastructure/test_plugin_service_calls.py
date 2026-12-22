# ADN DMR Peer Server - private voice calls answered by a plugin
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

"""Datagrams in, datagrams out: a real MASTER, the plugin bus and a plugin that answers 9990."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest
from tests.harness.deterministic import DeterministicScenario, PacketSpec
from tests.support.hbp_repeat_stack import build_hbp_repeat_stack

from adn_server.application.plugins.application.bus import PluginBus
from adn_server.application.plugins.application.service_calls import MAX_REPLY_S, UPLINK_LOST_S, ServiceCalls
from adn_server.application.plugins.domain.events import (
    ServiceCallEnd,
    ServiceCallEndReason,
    ServiceCallFrame,
    ServiceCallStart,
)
from adn_server.application.plugins.domain.send import private_ids
from adn_server.application.report.monitor_topology import remap_inject_proxy_voice_events
from adn_server.domain import bytes_4

SERVICE = 9990
SIMPLEX = b"4"
DUPLEX = b"2"
RELEASED, LOST, CANCELLED = ServiceCallEndReason


class _Timers:
    def __init__(self) -> None:
        self.now = 1000.0
        self._queue: list[tuple[float, int, Any, tuple]] = []

    def call_later(self, delay: float, fn: Any, *args: Any) -> None:
        self._queue.append((self.now + delay, len(self._queue), fn, args))

    def advance(self, seconds: float) -> None:
        end = self.now + seconds
        while due := sorted((t for t in self._queue if t[0] <= end), key=lambda t: t[:2]):
            self._queue.remove(due[0])
            self.now = max(self.now, due[0][0])
            due[0][2](*due[0][3])
        self.now = end


class _Answering:
    """Keeps what it hears per call; the test decides when to reply."""

    name = "echo"
    events = ()

    def __init__(self) -> None:
        self.starts: list[Any] = []
        self.heard: dict[Any, list[bytes]] = {}
        self.ends: list[tuple[Any, ServiceCallEndReason]] = []
        self.fail = False
        self.close_on_start = False

    def on_event(self, event: object) -> None:
        if self.fail:
            raise RuntimeError("broken plugin")
        if isinstance(event, ServiceCallStart):
            self.starts.append(event.call)
            if self.close_on_start:
                event.call.close()
        elif isinstance(event, ServiceCallFrame):
            self.heard.setdefault(event.call, []).append(event.dmrpkt)
        elif isinstance(event, ServiceCallEnd):
            self.ends.append((event.call, event.reason))

    def on_shutdown(self) -> None:
        pass


class _Rig:
    def __init__(self) -> None:
        self.stack = build_hbp_repeat_stack(talker_alias=False)
        self.stack.config["SYSTEMS"]["MASTER-A"]["MAX_PEERS"] = 1000
        self.hbp = self.stack.hbp
        self.routed: list[tuple] = []
        self.hbp._dmrd_received = lambda *a, **_k: self.routed.append(a) or True
        self.timers = _Timers()
        self.monitor: list[str] = []
        self.bus = PluginBus()
        self.plugin = _Answering()
        self.bus.register_plugin(self.plugin)
        self.calls = ServiceCalls(
            self.stack.config, self.bus.deliver,
            lambda _system, peer, pkt: self.hbp.send_service_frame(peer, pkt),
            self.timers.call_later, self.monitor.append, clock=lambda: self.timers.now,
        )
        self.bus.set_on_unregister(self.calls.release_plugin)
        self.calls.refresh(self.bus.plugin_names())
        self.hbp._service_calls = self.calls

    def hotspot(self, n: int, slots: bytes = DUPLEX, options: str = "") -> tuple[str, int]:
        addr = ("10.0.0.1", 10000 + n)
        self.stack.register_peer(bytes_4(730000000 + n), addr, options=options)
        self.hbp._peers[bytes_4(730000000 + n)]["SLOTS"] = slots
        return addr

    def say(self, addr: tuple[str, int], *specs: PacketSpec) -> None:
        for spec in specs:
            self.stack.inject_spec(spec, addr)

    def heard_by(self, addr: tuple[str, int]) -> list[bytes]:
        return [p for p in self.stack.transport.for_addr(addr) if p[:4] == b"DMRD"]


def _call(n: int, dst: int = SERVICE, slot: int = 2, stream: int | None = None) -> PacketSpec:
    return PacketSpec(
        peer_id=730000000 + n, rf_src=7300000 + n, dst_id=dst, slot=slot,
        stream_id=stream or 0x10000 + n, payload=n.to_bytes(3, "big") * 11, call_type="unit",
    )


def _over(base: PacketSpec) -> list[PacketSpec]:
    return [_head(base), _burst(base), _term(base)]


def _head(base: PacketSpec) -> PacketSpec:
    return DeterministicScenario.voice_head_spec(base)


def _burst(base: PacketSpec, seq: int = 1) -> PacketSpec:
    return DeterministicScenario.voice_burst_spec(base, seq)


def _term(base: PacketSpec) -> PacketSpec:
    return DeterministicScenario.voice_term_spec(base)


def _reply(call: Any, payload: bytes = b"\x55" * 33, stream: int = 0x7000) -> PacketSpec:
    return PacketSpec(
        peer_id=1, rf_src=call.dst_id, dst_id=call.src_id, slot=call.slot, stream_id=stream,
        payload=payload, call_type="unit",
    )


@pytest.fixture
def rig() -> _Rig:
    return _Rig()


def test_300_hotspots_at_once_each_hear_only_their_own_audio(rig: _Rig) -> None:
    addrs = {n: rig.hotspot(n) for n in range(1, 301)}
    for step in range(3):
        for n, addr in addrs.items():
            rig.say(addr, _over(_call(n))[step])
    assert len(rig.plugin.starts) == 300
    assert rig.stack.transport.sent == []
    assert rig.routed == []
    for call in rig.plugin.starts:
        for frame in _over(_reply(call, rig.plugin.heard[call][0])):
            assert call.send(frame.data())
    for n, addr in addrs.items():
        frames = rig.heard_by(addr)
        assert [f[20:53] for f in frames] == [n.to_bytes(3, "big") * 11] * 3
        assert {f[11:15] for f in frames} == {bytes_4(730000000 + n)}


def test_both_slots_of_a_duplex_hotspot_are_two_calls(rig: _Rig) -> None:
    addr = rig.hotspot(1)
    rig.say(addr, _head(_call(1, slot=1, stream=11)), _head(_call(1, slot=2, stream=12)))
    rig.say(addr, _term(_call(1, slot=1, stream=11)), _term(_call(1, slot=2, stream=12)))
    assert [(c.slot, r) for c, r in rig.plugin.ends] == [(1, RELEASED), (2, RELEASED)]


def test_other_private_calls_and_unit_data_go_on_as_before(rig: _Rig) -> None:
    caller, other = rig.hotspot(1), rig.hotspot(2)
    rig.say(caller, *_over(_call(1, dst=7309999)))
    assert len(rig.heard_by(other)) == 3
    rig.say(caller, DeterministicScenario.unit_data_header_spec(_call(1, stream=77)))
    assert rig.routed[-1][3] == SERVICE.to_bytes(3, "big")
    assert rig.plugin.starts == []


def test_without_a_plugin_the_call_goes_on_as_before(rig: _Rig) -> None:
    rig.bus.unregister_plugin(rig.plugin)
    caller, other = rig.hotspot(1), rig.hotspot(2)
    rig.say(caller, *_over(_call(1)))
    assert len(rig.heard_by(other)) == 3
    assert len(rig.routed) == 3


@pytest.mark.parametrize("slots,other_slot_free", [(DUPLEX, True), (SIMPLEX, False)])
def test_nothing_else_reaches_the_slot_until_the_reply_ends(rig: _Rig, slots: bytes, other_slot_free: bool) -> None:
    caller = rig.hotspot(1, slots, options="TS1=214;TS2=213;")
    rig.hotspot(2, options="TS1=214;TS2=213;")
    rig.say(caller, *_over(_call(1)))
    call = rig.plugin.starts[0]

    def heard(send: Any) -> bool:
        """Each probe alone: without what the previous one left on the slot."""
        rig.stack.transport.clear()
        rig.hbp._peer_voice_slots.clear()
        rig.hbp._peer_voice_hangtime.clear()
        send()
        return bool(rig.stack.transport.for_addr(caller))

    peer = bytes_4(730000001)
    group = replace(_call(2, dst=213, stream=0x9001), call_type="group")
    probes = {
        "group voice": lambda: rig.hbp.send_peer(peer, _head(group).data()),
        "unit data": lambda: rig.hbp.send_peer(
            peer, DeterministicScenario.unit_data_header_spec(_call(2, dst=7300001)).data()),
        "server prompt": lambda: rig.hbp.send_prompt_to_peer(peer, _head(replace(group, dst_id=4000)).data()),
        "talker alias": lambda: rig.hbp.send_dmra_to_peers([b"DMRA" + bytes(11)], slot=2, tgid=213),
    }
    assert [name for name, send in probes.items() if heard(send)] == []
    on_ts1 = replace(group, dst_id=214, slot=1)
    assert heard(lambda: rig.hbp.send_peer(peer, _head(on_ts1).data())) is other_slot_free

    for frame in _over(_reply(call)):
        assert call.send(frame.data())
    assert [name for name, send in probes.items() if heard(send)] == list(probes)


def test_an_over_ending_during_the_call_still_frees_its_slot_state(rig: _Rig) -> None:
    caller = rig.hotspot(1, options="TS2=213;")
    group = replace(_call(2, dst=213, stream=0x9001), call_type="group")
    peer = bytes_4(730000001)
    rig.hbp.send_peer(peer, _head(group).data())
    assert rig.hbp._peer_voice_slots[peer][2]["stream_id"]
    rig.say(caller, _head(_call(1)))
    rig.hbp.send_peer(peer, _term(group).data())
    assert not rig.hbp._peer_voice_slots.get(peer, {}).get(2, {}).get("stream_id")


def test_keying_up_again_cancels_the_reply(rig: _Rig) -> None:
    addr = rig.hotspot(1)
    rig.say(addr, *_over(_call(1)))
    first = rig.plugin.starts[0]
    assert first.send(_head(_reply(first)).data())
    rig.say(addr, _head(_call(1, stream=0x20001)))
    assert rig.plugin.ends == [(first, RELEASED), (first, CANCELLED)]
    assert not first.send(_burst(_reply(first)).data())
    assert len(rig.plugin.starts) == 2


@pytest.mark.parametrize("slots,cancelled", [(DUPLEX, False), (SIMPLEX, True)])
def test_talking_on_the_other_slot_cancels_only_on_simplex(rig: _Rig, slots: bytes, cancelled: bool) -> None:
    addr = rig.hotspot(1, slots)
    rig.say(addr, *_over(_call(1)))
    rig.say(addr, _head(replace(_call(1, dst=213, slot=1, stream=0x30001), call_type="group")))
    assert ((rig.plugin.starts[0], CANCELLED) in rig.plugin.ends) is cancelled


def test_position_sent_on_ptt_release_does_not_cancel(rig: _Rig) -> None:
    addr = rig.hotspot(1)
    rig.say(addr, *_over(_call(1)))
    rig.say(addr, DeterministicScenario.unit_data_header_spec(_call(1, dst=900999, stream=0x40001)))
    call = rig.plugin.starts[0]
    assert call.send(_head(_reply(call)).data())


def test_lost_terminator_ends_the_over_and_later_frees_the_slot(rig: _Rig) -> None:
    addr = rig.hotspot(1)
    rig.say(addr, _head(_call(1)))
    for seq in range(20):
        rig.timers.advance(0.06)
        rig.say(addr, _burst(_call(1), seq))
    assert rig.plugin.ends == []
    rig.timers.advance(UPLINK_LOST_S)
    call = rig.plugin.starts[0]
    assert rig.plugin.ends == [(call, LOST)]
    rig.timers.advance(MAX_REPLY_S - 1)
    assert rig.calls.holds("MASTER-A", bytes_4(730000001), 2)
    rig.timers.advance(1)
    assert rig.plugin.ends[-1] == (call, CANCELLED)
    assert not rig.calls.holds("MASTER-A", bytes_4(730000001), 2)


def test_same_over_coming_back_after_a_fade_is_a_new_call(rig: _Rig) -> None:
    addr = rig.hotspot(1)
    rig.say(addr, _head(_call(1)))
    rig.timers.advance(UPLINK_LOST_S)
    rig.say(addr, _burst(_call(1)))
    assert [r for _c, r in rig.plugin.ends] == [LOST, CANCELLED]
    assert len(rig.plugin.starts) == 2
    assert rig.plugin.heard[rig.plugin.starts[1]]


def test_late_frames_after_the_terminator_change_nothing(rig: _Rig) -> None:
    addr = rig.hotspot(1)
    rig.say(addr, *_over(_call(1)), _burst(_call(1), 2), _term(_call(1)))
    call = rig.plugin.starts[0]
    assert rig.plugin.ends == [(call, RELEASED)]
    assert len(rig.plugin.heard[call]) == 1
    call.close()
    rig.say(addr, _term(_call(1)))
    assert len(rig.plugin.starts) == 1
    assert rig.routed == []


def test_hotspot_leaving_cancels(rig: _Rig) -> None:
    addr = rig.hotspot(1)
    rig.say(addr, *_over(_call(1)))
    rig.hbp._remove_peer(bytes_4(730000001))
    call = rig.plugin.starts[0]
    assert rig.plugin.ends[-1] == (call, CANCELLED)
    assert not call.send(_head(_reply(call)).data())


@pytest.mark.parametrize("how", ["unload", "exception", "close"])
def test_plugin_giving_up_mid_over_never_spills_the_rest_to_others(rig: _Rig, how: str) -> None:
    caller, other = rig.hotspot(1), rig.hotspot(2)
    rig.plugin.close_on_start = how == "close"
    rig.say(caller, _head(_call(1)))
    if how == "unload":
        rig.bus.unregister_plugin(rig.plugin)
    rig.plugin.fail = how == "exception"
    rig.say(caller, _burst(_call(1)), _burst(_call(1), 2), _term(_call(1)))
    assert rig.heard_by(other) == []
    assert rig.routed == []
    assert len(rig.plugin.starts) == 1
    assert not rig.calls.holds("MASTER-A", bytes_4(730000001), 2)


def test_unload_during_the_reply_frees_the_slot(rig: _Rig) -> None:
    rig.say(rig.hotspot(1), *_over(_call(1)))
    rig.bus.unregister_plugin(rig.plugin)
    assert not rig.calls.holds("MASTER-A", bytes_4(730000001), 2)


def test_removing_the_permission_cancels(rig: _Rig) -> None:
    rig.say(rig.hotspot(1), *_over(_call(1)))
    rig.stack.config["PLUGINS"] = {"send": {"echo": {"private_ids": []}}}
    rig.calls.refresh(rig.bus.plugin_names())
    assert rig.plugin.ends[-1] == (rig.plugin.starts[0], CANCELLED)


def test_reply_only_as_a_private_call_back_to_the_caller(rig: _Rig) -> None:
    addr = rig.hotspot(1)
    rig.say(addr, _head(_call(1)))
    call = rig.plugin.starts[0]
    good = _head(_reply(call))
    assert not call.send(good.data())  # still talking
    rig.say(addr, _term(_call(1)))
    for bad in (
        replace(good, rf_src=7300055), replace(good, dst_id=7300055), replace(good, slot=1),
        replace(good, call_type="group"), replace(good, dtype_vseq=6),
    ):
        assert not call.send(bad.data())
    assert not call.send(b"DMRD")
    assert rig.heard_by(addr) == []
    assert call.send(good.data())
    assert not call.send(replace(good, stream_id=0x7001).data())


def test_a_runaway_reply_is_held_to_voice_rate(rig: _Rig) -> None:
    addr = rig.hotspot(1)
    rig.say(addr, *_over(_call(1)))
    call = rig.plugin.starts[0]
    assert sum(call.send(_burst(_reply(call)).data()) for _ in range(500)) < 20
    for _ in range(100):
        rig.timers.advance(0.06)
        assert call.send(_burst(_reply(call)).data())
    assert call.send(_term(_reply(call)).data())


def test_monitor_shows_both_directions_on_the_callers_hotspot(rig: _Rig) -> None:
    rig.hotspot(2)
    addr = rig.hotspot(1)
    rig.say(addr, *_over(_call(1)))
    call = rig.plugin.starts[0]
    for frame in _over(_reply(call)):
        call.send(frame.data())
    kinds = [tuple(e.split(",")[1:3]) for e in rig.monitor]
    assert kinds == [("START", "RX"), ("END", "RX"), ("START", "TX"), ("END", "TX")]
    systems = {"MASTER-A": rig.stack.config["SYSTEMS"]["MASTER-A"]}
    proxied = {"SYSTEMS": systems, "PROXY": {"TARGET_SYSTEM": "MASTER-A"}}
    rows = {bytes_4(730000001): 7, bytes_4(730000002): 8}
    for event in rig.monitor:
        (shown,) = remap_inject_proxy_voice_events(event, proxied, systems, rows)
        fields = shown.split(",")
        assert fields[3] == "MASTER-A-7"
        # The monitor takes a leg whose source peer is the hotspot itself for its uplink.
        assert (fields[5] == "730000001") is (fields[2] == "RX")


@pytest.mark.parametrize(
    "entry,expected",
    [
        (None, {9990}),
        ({}, set()),
        ({"private_ids": [9990, 123]}, {9990, 123}),
        ({"private_ids": [0, -1, 4000, 9991, 9999, 900999, 7300391, 5000]}, {5000}),
        ({"private_ids": ["x"]}, set()),
        ({"private_ids": 9990}, set()),
    ],
)
def test_private_ids(entry: Any, expected: set[int]) -> None:
    config = {"PLUGINS": {"send": {} if entry is None else {"echo": entry}}}
    assert private_ids(config, "echo") == expected


def test_private_ids_need_a_grant_and_obey_master_kill() -> None:
    assert private_ids({}, "other") == frozenset()
    assert private_ids({"PLUGINS": {"master_kill": True}}, "echo") == frozenset()


def test_first_plugin_by_name_keeps_a_disputed_id(rig: _Rig) -> None:
    late = _Answering()
    late.name = "zulu"
    rig.bus.register_plugin(late)
    rig.stack.config["PLUGINS"] = {"send": {"zulu": {"private_ids": [9990]}}}
    rig.calls.refresh(rig.bus.plugin_names())
    rig.say(rig.hotspot(1), _head(_call(1)))
    assert len(rig.plugin.starts) == 1 and late.starts == []

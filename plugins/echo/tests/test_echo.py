# ADN DMR Peer Server plugin - echo tests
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

"""Whole path on a simulated reactor: ServiceCalls, the plugin bus and the echo plugin."""

from __future__ import annotations

import heapq
import itertools
from types import SimpleNamespace

import pytest
from plugin.application import playback
from plugin.application.plugin_impl import EchoPlugin
from plugin.domain.recording import MIN_BURSTS, EchoSettings, Recording

from adn_server.application.plugins.application.bus import PluginBus
from adn_server.application.plugins.application.service_calls import UPLINK_LOST_S, ServiceCalls
from adn_server.domain import bytes_3, bytes_4
from adn_server.domain.dmr.decode import voice_head_term
from adn_server.domain.dmr.frames import DmrdStream, voice_bits
from adn_server.domain.dmrd import parse_dmrd_header

HEAD, TERM, VOICE = (2, 1), (2, 2), (0, 1)


class Reactor:
    def __init__(self) -> None:
        self.now = 1000.0
        self._heap: list = []
        self._seq = itertools.count()

    def call_later(self, delay, fn, *args):
        handle = SimpleNamespace(done=False)
        handle.active = lambda: not handle.done
        handle.cancel = lambda: setattr(handle, "done", True)
        heapq.heappush(self._heap, (self.now + delay, next(self._seq), handle, fn, args))
        return handle

    def advance(self, seconds: float) -> None:
        end = self.now + seconds
        while self._heap and self._heap[0][0] <= end:
            when, _, handle, fn, args = heapq.heappop(self._heap)
            self.now = max(self.now, when)
            if not handle.done:
                handle.done = True
                fn(*args)
        self.now = end

    @property
    def playbacks_scheduled(self) -> int:
        return sum(1 for item in self._heap if not item[2].done and item[3].__name__ == "_step")


class Rig:
    def __init__(self, monkeypatch, **config) -> None:
        self.reactor = Reactor()
        monkeypatch.setattr(playback.Playback.__init__, "__defaults__", (lambda: self.reactor.now,))
        self.sent: dict[int, list[tuple[float, bytes]]] = {}
        self.bus = PluginBus()
        self.plugin = EchoPlugin()
        self.plugin.on_load(self.bus, config, SimpleNamespace(call_later=self.reactor.call_later))
        self.bus.register_plugin(self.plugin)
        self.calls = ServiceCalls(
            {}, self.bus.deliver, self._send, self.reactor.call_later, lambda _e: None, clock=lambda: self.reactor.now,
        )
        self.bus.set_on_unregister(self.calls.release_plugin)
        self.calls.refresh(self.bus.plugin_names())

    def _send(self, _system: str, peer: bytes, pkt: bytes) -> bool:
        self.sent.setdefault(int.from_bytes(peer, "big"), []).append((self.reactor.now, pkt))
        return True

    def frame(self, n: int, kind: tuple[int, int], voice: bytes = bytes(33), slot: int = 2, stream: int = 1) -> None:
        assert self.calls.on_private_voice(
            "M", bytes_4(n), slot, bytes_3(n), bytes_3(9990), bytes_4(stream), *kind, voice, simplex=False,
        )

    def over(self, n: int, bursts: list[bytes], **kw) -> None:
        self.frame(n, HEAD, **kw)
        for voice in bursts:
            self.reactor.advance(0.06)
            self.frame(n, VOICE, voice, **kw)
        self.frame(n, TERM, **kw)

    def held(self, n: int, slot: int = 2) -> bool:
        return self.calls.holds("M", bytes_4(n), slot)


@pytest.fixture
def rig(monkeypatch) -> Rig:
    return Rig(monkeypatch)


def voice(n: int, count: int) -> list[bytes]:
    return [bytes([(n * 7 + i) % 256]) * 33 for i in range(count)]


def heard(rig: Rig, n: int) -> list[bytes]:
    return [voice_bits(pkt[20:53]).tobytes() for _t, pkt in rig.sent[n] if parse_dmrd_header(pkt).frame_type != 2]


def test_the_caller_hears_the_same_voice_as_a_private_call_from_9990(rig: Rig) -> None:
    said = voice(5, 20)
    rig.over(5, said)
    released = rig.reactor.now
    rig.reactor.advance(1.9)
    assert rig.sent == {}
    assert rig.held(5)
    rig.reactor.advance(10)
    assert heard(rig, 5) == [voice_bits(v).tobytes() for v in said]
    headers = [parse_dmrd_header(pkt) for _t, pkt in rig.sent[5]]
    assert {(h.call_type, h.rf_src, h.dst_id, h.slot) for h in headers} == {("unit", bytes_3(9990), bytes_3(5), 2)}
    assert len({h.stream_id for h in headers}) == 1
    assert [h.seq for h in headers] == list(range(24))
    assert [(h.frame_type, h.dtype_vseq) for h in headers][:4] == [(2, 1)] * 3 + [(1, 0)]
    assert (headers[-1].frame_type, headers[-1].dtype_vseq) == (2, 2)
    assert voice_head_term(rig.sent[5][0][1][20:53])["LC"][3:] == bytes_3(5) + bytes_3(9990)
    times = [t for t, _p in rig.sent[5]]
    assert times[0] == pytest.approx(released + 2)
    assert times[-1] - times[0] == pytest.approx(23 * 0.058)
    assert not rig.held(5)
    assert not rig.plugin._recordings and not rig.plugin._playbacks


def test_300_at_once_each_hear_only_themselves(rig: Rig) -> None:
    for n in range(1, 301):
        rig.frame(n, HEAD)
    for i in range(10):
        rig.reactor.advance(0.06)
        for n in range(1, 301):
            rig.frame(n, VOICE, voice(n, 10)[i])
    for n in range(1, 301):
        rig.frame(n, TERM)
    rig.reactor.advance(5)
    for n in range(1, 301):
        assert heard(rig, n) == [voice_bits(v).tobytes() for v in voice(n, 10)]


def test_a_late_reactor_catches_up_instead_of_drifting(rig: Rig) -> None:
    rig.over(5, voice(5, 40))
    call_later = rig.plugin._playbacks[next(iter(rig.plugin._playbacks))]
    late = rig.reactor.call_later
    call_later._call_later = lambda delay, fn, *a: late(delay + 0.005, fn, *a)
    rig.reactor.advance(10)
    times = [t for t, _p in rig.sent[5]]
    assert times[-1] - times[0] == pytest.approx(43 * 0.058, abs=0.01)


def test_a_long_over_is_kept_up_to_the_limit_and_waits_for_the_release(monkeypatch) -> None:
    rig = Rig(monkeypatch, max_record_s=3, delay_s=0)
    rig.frame(5, HEAD)
    for v in voice(5, 100):
        rig.reactor.advance(0.06)
        rig.frame(5, VOICE, v)
    assert rig.sent == {}
    rig.frame(5, TERM)
    rig.reactor.advance(10)
    assert heard(rig, 5) == [voice_bits(v).tobytes() for v in voice(5, 50)]


def test_a_short_key_up_is_ignored_and_frees_the_slot(rig: Rig) -> None:
    rig.over(5, voice(5, MIN_BURSTS - 1))
    assert not rig.held(5)
    rig.reactor.advance(5)
    assert rig.sent == {}


def test_a_lost_signal_plays_what_there_was(rig: Rig) -> None:
    rig.frame(5, HEAD)
    for v in voice(5, 12):
        rig.reactor.advance(0.06)
        rig.frame(5, VOICE, v)
    rig.reactor.advance(UPLINK_LOST_S + 5)
    assert len(heard(rig, 5)) == 12


@pytest.mark.parametrize("wait", [1.0, 2.5])
def test_talking_again_stops_the_playback_and_records_the_new_over(rig: Rig, wait: float) -> None:
    rig.over(5, voice(5, 30))
    rig.reactor.advance(wait)
    before = len(rig.sent.get(5, []))
    rig.over(5, voice(9, 10), stream=2)
    assert len(rig.sent.get(5, [])) == before
    rig.reactor.advance(6)
    assert heard(rig, 5)[-10:] == [voice_bits(v).tobytes() for v in voice(9, 10)]
    assert len(rig.sent[5]) == before + 14


def test_both_slots_of_a_repeater(rig: Rig) -> None:
    rig.frame(5, HEAD, slot=1, stream=1)
    rig.frame(5, HEAD, slot=2, stream=2)
    for a, b in zip(voice(1, 10), voice(2, 10), strict=True):
        rig.frame(5, VOICE, a, slot=1, stream=1)
        rig.frame(5, VOICE, b, slot=2, stream=2)
    rig.frame(5, TERM, slot=1, stream=1)
    rig.frame(5, TERM, slot=2, stream=2)
    rig.reactor.advance(5)
    for slot, said in ((1, voice(1, 10)), (2, voice(2, 10))):
        mine = [p for _t, p in rig.sent[5] if parse_dmrd_header(p).slot == slot]
        assert [voice_bits(p[20:53]).tobytes() for p in mine[3:-1]] == [voice_bits(v).tobytes() for v in said]


def test_unload_during_playback_leaves_nothing_running(rig: Rig) -> None:
    rig.over(5, voice(5, 30))
    rig.over(6, voice(6, 30))
    rig.reactor.advance(1.0)
    rig.bus.unregister_plugin(rig.plugin)
    assert rig.reactor.playbacks_scheduled == 2
    rig.plugin.on_shutdown()
    assert rig.reactor.playbacks_scheduled == 0
    rig.sent.clear()
    rig.reactor.advance(200)
    assert rig.sent == {}
    assert not rig.held(5)


@pytest.mark.parametrize("released", [False, True])
def test_a_hotspot_leaving_leaves_nothing_behind(rig: Rig, released: bool) -> None:
    rig.frame(5, HEAD)
    for v in voice(5, 10):
        rig.frame(5, VOICE, v)
    if released:
        rig.frame(5, TERM)
    rig.calls.on_peer_disconnected("M", bytes_4(5))
    assert not rig.plugin._recordings and not rig.plugin._playbacks
    assert rig.reactor.playbacks_scheduled == 0


def test_encoding_matches_the_core_frame_builder() -> None:
    call = SimpleNamespace(dst_id=9990, src_id=5, peer_id=7, slot=1)
    recording = Recording(60)
    recording.add(b"\xa5" * 33)
    frames = list(playback.reply_frames(call, recording))
    stream = DmrdStream(bytes_3(9990), bytes_3(5), bytes_4(7), 0, frames[0][16:20], private=True)
    expected = [stream.header() for _ in range(3)]
    bits = voice_bits(b"\xa5" * 33)
    assert frames == [*expected, stream.burst(0, bits[:108], bits[108:]), stream.terminator()]


@pytest.mark.parametrize(
    "config,expected",
    [
        ({}, EchoSettings(60, 2)),
        ({"max_record_s": 500, "delay_s": 99}, EchoSettings(120, 10)),
        ({"max_record_s": 0, "delay_s": -1}, EchoSettings(1, 0)),
    ],
)
def test_settings_stay_within_the_time_the_server_holds_the_slot(config, expected) -> None:
    assert EchoSettings.from_config(config) == expected


def test_reload_applies_to_the_next_call(rig: Rig) -> None:
    rig.plugin.on_reload({"delay_s": 0, "max_record_s": 60})
    rig.over(5, voice(5, 10))
    rig.reactor.advance(0.01)
    assert rig.sent[5]

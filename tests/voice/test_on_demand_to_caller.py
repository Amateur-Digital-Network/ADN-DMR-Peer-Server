"""A 9991-9999 file goes to the hotspot that asked, not to whoever last keyed up on TS2."""

from __future__ import annotations

import heapq
import itertools
from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import patch

import pytest

from tests.harness.deterministic import DeterministicScenario, PacketSpec
from tests.harness.voice_helpers import FakeVoiceProvider
from tests.support.hbp_repeat_stack import build_hbp_repeat_stack

from adn_server.application.voice_use_cases import VoiceUseCases
from adn_server.domain import bytes_3, bytes_4, int_id

_SYSTEM = "MASTER-A"
_A, _B = 730039201, 730039202
_ADDR = {_A: ("10.0.0.1", 62031), _B: ("10.0.0.2", 62031)}
_FRAMES = 20
_HANGTIME = 5


class _FileProvider(FakeVoiceProvider):
    def read_single_file(self, audio_path: str, lang: str, file_number: str) -> list:
        return ["burst"]

    def pkt_gen(self, rf_src: bytes, dst_id: bytes, peer: bytes, slot: int, phrase: list, **_: Any) -> Iterator[bytes]:
        for seq in range(_FRAMES):
            spec = PacketSpec(
                rf_src=int_id(rf_src), dst_id=int_id(dst_id), slot=2 if slot else 1, call_type="group",
                stream_id=0x0D0D0D0D,
            )
            yield DeterministicScenario.voice_burst_spec(spec, seq=seq, dtype_vseq=seq % 6).data()


class _Rig:
    """Real MASTER and VoiceUseCases on a virtual clock."""

    def __init__(self) -> None:
        self.now = 1_800_000_000.0
        self._start = self.now
        self._queue: list[tuple[float, int, Callable[..., Any], tuple]] = []
        self._order = itertools.count()
        self._stack = build_hbp_repeat_stack(talker_alias=False, system_name=_SYSTEM)
        self._stack.config["PROXY"] = {"TARGET_SYSTEM": _SYSTEM}
        self._stack.hbp._config["GROUP_HANGTIME"] = _HANGTIME
        self._stack.hbp._dmrd_received = lambda *a, **k: True
        for peer, addr in _ADDR.items():
            self._stack.register_peer(bytes_4(peer), addr, options="TS2=7304;")
        voice = VoiceUseCases(
            _FileProvider(), self._stack.config,
            get_protocols=lambda: {_SYSTEM: self._stack.hbp},
            call_from_reactor=lambda fn, *a: fn(*a),
            audio_path="/unused",
            call_later=self.at,
        )
        self._stack.hbp._on_play_file_request = voice.play_file_on_request

    def at(self, delay: float, fn: Callable[..., Any], *args: Any) -> None:
        heapq.heappush(self._queue, (self.now + delay, next(self._order), fn, args))

    def over(self, start: float, peer: int, dst: int, *, slot: int = 2, seconds: float = 0.6) -> float:
        """One PTT of ``peer``, private when ``dst`` is 999x; returns when it ends."""
        spec = PacketSpec(
            peer_id=peer, rf_src=peer // 100, dst_id=dst, slot=slot,
            call_type="unit" if dst > 9990 else "group", stream_id=0x100 + next(self._order),
        )
        bursts = int(seconds / 0.06)
        self.at(start, self._stack.inject_spec, DeterministicScenario.voice_head_spec(spec), _ADDR[peer])
        for n in range(1, bursts + 1):
            burst = DeterministicScenario.voice_burst_spec(spec, seq=n, dtype_vseq=(n - 1) % 6)
            self.at(start + n * 0.06, self._stack.inject_spec, burst, _ADDR[peer])
        end = start + (bursts + 1) * 0.06
        self.at(end, self._stack.inject_spec, DeterministicScenario.voice_term_spec(spec, seq=bursts + 1), _ADDR[peer])
        return end

    def routed(self, start: float, tg: int, seconds: float) -> None:
        spec = PacketSpec(peer_id=1, rf_src=7301111, dst_id=tg, slot=2, call_type="group", stream_id=0x7777)
        for n in range(int(seconds / 0.06)):
            burst = DeterministicScenario.voice_burst_spec(spec, seq=n % 256, dtype_vseq=n % 6)
            self.at(start + n * 0.06, self._stack.hbp.send_system, burst.data())

    def heard(self, tg: int = 9) -> dict[int, list[tuple[float, int]]]:
        """Run everything; per hotspot, the (time, slot) of each frame it got on ``tg``."""
        got: dict[int, list[tuple[float, int]]] = {_A: [], _B: []}
        while self._queue:
            self.now, _, fn, args = heapq.heappop(self._queue)
            sent = len(self._stack.transport.sent)
            fn(*args)
            for packet, addr in self._stack.transport.sent[sent:]:
                if packet[:4] == b"DMRD" and packet[8:11] == bytes_3(tg):
                    peer = next(p for p, a in _ADDR.items() if a == addr)
                    got[peer].append((self.now - self._start, 2 if packet[15] & 0x80 else 1))
        return got


@pytest.fixture
def rig() -> Iterator[_Rig]:
    rig = _Rig()
    with (
        patch("time.time", lambda: rig.now),
        patch(
            "adn_server.infrastructure.twisted_adapters.udp_hbp.reactor.callInThread",
            lambda fn, *a, **k: fn(*a, **k),
        ),
    ):
        yield rig


@pytest.mark.parametrize("slot", [1, 2])
def test_the_file_goes_to_the_caller_on_its_slot_when_another_hotspot_keyed_up_last_on_ts2(rig: _Rig, slot: int) -> None:
    rig.over(0, _B, 7304)
    rig.over(2, _A, 9991, slot=slot)
    heard = rig.heard()
    assert [s for _, s in heard[_A]] == [slot] * _FRAMES
    assert heard[_B] == []


def test_another_hotspot_keying_up_neither_takes_nor_cuts_the_file(rig: _Rig) -> None:
    end = rig.over(0, _A, 9991)
    rig.over(end + 0.5, _B, 7304, seconds=0.3)  # before it starts
    rig.over(end + 1.5, _B, 7304, seconds=0.3)  # while it plays
    heard = rig.heard()
    assert len(heard[_A]) == _FRAMES
    assert heard[_B] == []


def test_two_hotspots_asking_together_each_hear_their_own(rig: _Rig) -> None:
    rig.over(0, _A, 9991)
    rig.over(0.2, _B, 9992)
    heard = rig.heard()
    assert (len(heard[_A]), len(heard[_B])) == (_FRAMES, _FRAMES)


def test_the_hang_time_of_the_request_does_not_delay_its_answer(rig: _Rig) -> None:
    end = rig.over(0, _A, 9991)
    assert rig.heard()[_A][0][0] == pytest.approx(end + 1.0)


def test_the_hang_time_of_the_request_still_holds_other_talkgroups(rig: _Rig) -> None:
    end = rig.over(0, _A, 9991)
    rig.routed(end + 0.1, 7304, 0.8)
    assert rig.heard(7304)[_A] == []


def test_a_busy_caller_hears_the_whole_file_once_its_slot_is_free(rig: _Rig) -> None:
    rig.over(0, _A, 7304)  # its GROUP_HANGTIME is still running when A asks
    rig.over(1, _A, 9991)
    heard = rig.heard()[_A]
    assert len(heard) == _FRAMES
    assert heard[0][0] >= _HANGTIME


def test_a_caller_that_stays_busy_is_given_up_on(rig: _Rig) -> None:
    end = rig.over(0, _A, 9991)
    rig.over(end + 0.5, _A, 7304, seconds=30)
    assert rig.heard()[_A] == []


def test_the_caller_keying_up_stops_the_file(rig: _Rig) -> None:
    end = rig.over(0, _A, 9991)
    rig.over(end + 1.5, _A, 7304)
    assert 0 < len(rig.heard()[_A]) < _FRAMES

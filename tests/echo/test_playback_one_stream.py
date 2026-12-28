# ADN DMR Peer Server - tests echo playback is one stream
#
# Copyright (C) 2026  Matt Miller, KD2CFH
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

"""Echo playback is one stream whose sequence counts on by one per packet sent."""

from __future__ import annotations

from tests.harness.deterministic import DeterministicScenario, PacketSpec
from tests.harness.playback_helpers import noop_call_later

from adn_server.application.playback_use_cases import PlaybackUseCases
from adn_server.application.routing.helpers import seq_advance
from adn_server.domain import bytes_4

_SID = bytes_4(0x77777777)
_INTERVAL = 0.06


def _echo() -> PlaybackUseCases:
    pb = PlaybackUseCases("ECHO", call_later=noop_call_later)
    pb._playback_stream_id = _SID
    return pb


def _steps(packets: list[bytes]) -> list[int]:
    """The step MASTER packet control takes for every packet after the first."""
    return [seq_advance(a[4], b[4], _INTERVAL) for a, b in zip(packets, packets[1:])]


def _over(base: PacketSpec, *, heads: int, bursts: int, first_seq: int = 0) -> list[bytes]:
    """A repeater over: ``heads`` VHEADs (IPSC repeaters send the header repeatedly), bursts, VTERM."""
    out = []
    seq = first_seq
    for _ in range(heads):
        out.append(_head(base, seq))
        seq += 1
    for i in range(bursts):
        out.append(DeterministicScenario.voice_burst_spec(base, seq=seq & 0xFF, dtype_vseq=(i % 4) + 1).data())
        seq += 1
    out.append(DeterministicScenario.voice_term_spec(base, seq=seq & 0xFF).data())
    return out


def _head(base: PacketSpec, seq: int) -> bytes:
    pkt = DeterministicScenario.voice_head_spec(base).data()
    return pkt[:4] + bytes([seq & 0xFF]) + pkt[5:]


def test_repeated_key_up_headers_leave_no_sequence_gap() -> None:
    base = PacketSpec(dst_id=9990, stream_id=0x12345678, slot=2)
    recorded = _over(base, heads=3, bursts=30)

    out = _echo()._prepare_playback_packets(recorded)

    assert len(out) == len(recorded) - 2  # the two repeated VHEADs are still not replayed
    assert _steps(out) == [1] * (len(out) - 1)  # before: one step of 3 = 2 counted lost


def test_seq_wrap_stays_one_stream_with_its_terminator() -> None:
    base = PacketSpec(dst_id=9990, stream_id=0x12345678, slot=2)
    recorded = _over(base, heads=3, bursts=350, first_seq=195)  # 21 s over, wraps mid-call

    out = _echo()._prepare_playback_packets(recorded)

    assert {p[16:20] for p in out} == {_SID}
    assert _steps(out) == [1] * (len(out) - 1)
    assert [p[4] for p in out].count(0) >= 1  # it did wrap
    vheads = [p for p in out if (p[15] & 0x30) >> 4 == 2 and p[15] & 0xF == 1]
    vterms = [p for p in out if (p[15] & 0x30) >> 4 == 2 and p[15] & 0xF == 2]
    assert len(vheads) == 1 and out[0] is vheads[0]
    assert len(vterms) == 1 and out[-1] is vterms[0]


def test_hotspot_rekey_mid_call_is_dropped_and_sequence_continues() -> None:
    base = PacketSpec(dst_id=9990, stream_id=0x33333333, slot=2)
    rekey = PacketSpec(dst_id=9990, stream_id=0x44444444, slot=2)
    recorded = [
        DeterministicScenario.voice_head_spec(base).data(),
        DeterministicScenario.voice_burst_spec(base, seq=1, dtype_vseq=1).data(),
        DeterministicScenario.voice_head_spec(rekey).data(),
        DeterministicScenario.voice_burst_spec(rekey, seq=40, dtype_vseq=2).data(),
        DeterministicScenario.voice_term_spec(rekey, seq=41).data(),
    ]

    out = _echo()._prepare_playback_packets(recorded)

    assert [p[4] for p in out] == [0, 1, 2, 3]
    assert {p[16:20] for p in out} == {_SID}


def test_recording_gap_is_not_replayed_as_loss() -> None:
    """Frames lost on the way in are already gone; the playback is paced at 60 ms per packet sent."""
    base = PacketSpec(dst_id=9990, stream_id=0x12345678, slot=2)
    recorded = _over(base, heads=1, bursts=12)
    del recorded[5:8]

    out = _echo()._prepare_playback_packets(recorded)

    assert _steps(out) == [1] * (len(out) - 1)


def test_payload_and_header_fields_other_than_seq_and_stream_are_untouched() -> None:
    base = PacketSpec(dst_id=9990, stream_id=0x12345678, slot=2)
    recorded = _over(base, heads=1, bursts=8, first_seq=250)

    out = _echo()._prepare_playback_packets(recorded)

    for rec, pb in zip(recorded, out):
        assert pb[:4] == rec[:4] and pb[5:16] == rec[5:16] and pb[20:] == rec[20:]

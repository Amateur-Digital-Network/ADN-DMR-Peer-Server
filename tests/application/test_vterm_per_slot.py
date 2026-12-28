# ADN DMR Peer Server - tests terminator gate per timeslot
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

"""On a duplex repeater a call on one timeslot does not hold off the other slot's terminator."""

from __future__ import annotations

from tests.harness.deterministic import DeterministicScenario, PacketSpec

from adn_server.application.routing.downlink import DownlinkContext, peer_slot_block_reason
from adn_server.domain import bytes_4

PEER_ID = 310001
PK = bytes_4(PEER_ID)
T3100, T31363, NYS = 3100, 31363, 3136
S_A, S_B = 0x11111111, 0x22222222
NOW = 1_000_000.0
DUPLEX = {"CONNECTION": "YES", "RADIO_ID": str(PEER_ID), "RX_FREQ": b"444525000", "TX_FREQ": b"449525000",
          "SLOTS": b"3", "OPTIONS": b"TS1=3100,3136;TS2=31363;"}
SIMPLEX = {"CONNECTION": "YES", "RADIO_ID": str(PEER_ID), "RX_FREQ": b"438800000", "TX_FREQ": b"438800000",
           "SLOTS": b"4", "OPTIONS": b"TS1=3100,3136;TS2=31363;"}


def _row(tgid, stream):
    return {"tgid": tgid, "stream_id": stream.to_bytes(4, "big"), "time": NOW - 0.1}


def _vterm_reason(peer, rows, dst, slot, stream=S_A):
    sys_cfg = {"MODE": "MASTER", "GROUP_HANGTIME": 0}
    peer = dict(peer)
    ctx = DownlinkContext(
        config={"SYSTEMS": {"REPEATERS": sys_cfg}},
        system_name="REPEATERS",
        sys_cfg=sys_cfg,
        peers={PK: peer},
        status={1: {}, 2: {}},
        peer_voice_slots={PK: dict(rows)},
    )
    term = DeterministicScenario.voice_term_spec(
        PacketSpec(peer_id=PEER_ID, rf_src=3120001, dst_id=dst, slot=slot, stream_id=stream))
    return peer_slot_block_reason(ctx, PK, peer, term.data(), pkt_time=NOW)


# ---- duplex repeater: slots are independent ----

def test_duplex_ts2_other_tg_stream_does_not_drop_ts1_vterm():
    rows = {1: _row(T3100, S_A), 2: _row(T31363, S_B)}
    assert _vterm_reason(DUPLEX, rows, T3100, 1, stream=S_A) is None


def test_duplex_ts1_other_tg_stream_does_not_drop_ts2_vterm():
    rows = {1: _row(T3100, S_A), 2: _row(T31363, S_B)}
    assert _vterm_reason(DUPLEX, rows, T31363, 2, stream=S_B) is None


def test_duplex_ts2_stream_without_own_row_does_not_drop_ts1_vterm():
    # TS1 row already gone (or never tracked): the TS2 stream alone must not drop the TS1 terminator.
    assert _vterm_reason(DUPLEX, {2: _row(T31363, S_B)}, T3100, 1) is None


def test_duplex_same_slot_other_tg_stream_still_drops_vterm():
    reason = _vterm_reason(DUPLEX, {1: _row(NYS, S_B)}, T3100, 1, stream=S_A)
    assert reason == f"VTERM: other stream TG {NYS} still active on this peer"


def test_duplex_same_stream_passes():
    assert _vterm_reason(DUPLEX, {1: _row(T3100, S_A)}, T3100, 1, stream=S_A) is None


def test_duplex_same_tg_other_stream_passes():
    assert _vterm_reason(DUPLEX, {1: _row(T3100, S_B)}, T3100, 1, stream=S_A) is None


# ---- simplex hotspot: one RF path, another TG on any slot still drops (unchanged) ----

def test_simplex_cross_slot_other_tg_stream_still_drops_vterm():
    # SIMPLEX listen slot is TS2; a live row on TS1 with another TG still blocks the terminator.
    for wire_slot in (1, 2):
        reason = _vterm_reason(SIMPLEX, {1: _row(NYS, S_B)}, T3100, wire_slot, stream=S_A)
        assert reason == f"VTERM: other stream TG {NYS} still active on this peer"


def test_simplex_detected_from_equal_frequencies_without_slots_code():
    peer = {k: v for k, v in SIMPLEX.items() if k != "SLOTS"}
    reason = _vterm_reason(peer, {1: _row(NYS, S_B)}, T3100, 1, stream=S_A)
    assert reason == f"VTERM: other stream TG {NYS} still active on this peer"


def test_simplex_same_stream_passes():
    assert _vterm_reason(SIMPLEX, {2: _row(T3100, S_A)}, T3100, 1, stream=S_A) is None

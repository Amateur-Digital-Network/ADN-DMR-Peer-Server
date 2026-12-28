# ADN DMR Peer Server - tests MASTER REPEAT frame length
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

"""A MASTER sends its peers 55-byte DMRD frames, also when the source client sends 53."""

from __future__ import annotations

from tests.harness.deterministic import DeterministicScenario, PacketSpec, minimal_config
from tests.support.hbp_repeat_stack import RecordingTransport, build_hbp_repeat_stack

from adn_server.domain import bytes_3, bytes_4
from adn_server.domain.hbp_protocol import HBPF_DATA_SYNC, HBPF_SLT_VHEAD, HBPF_SLT_VTERM, HBPF_VOICE
from adn_server.infrastructure.twisted_adapters.udp_hbp import HBPProtocol

SYS = "MASTER-A"
REPEATER, HOTSPOT = 310001, 3100002
REPEATER_ADDR, HOTSPOT_ADDR = ("192.0.2.125", 58733), ("192.0.2.12", 44778)
TG = 31361


def _stack(*, inject_only: bool):
    stack = build_hbp_repeat_stack(talker_alias=False, system_name=SYS)
    if inject_only:
        stack.config["PROXY"] = {"TARGET_SYSTEM": SYS, "LISTEN_PORT": 62041, "LISTEN_IP": "192.0.2.125"}
    stack.config["SYSTEMS"][SYS]["GROUP_HANGTIME"] = 15
    # Duplex repeater: TG 31361 static on TS1; simplex hotspot with TG 31361 on TS2.
    stack.register_peer(bytes_4(REPEATER), REPEATER_ADDR, options="TS1=31361;TS2=3150,8200,9928,31363,312976")
    rep = stack.hbp._peers[bytes_4(REPEATER)]
    rep.update({"RX_FREQ": b"147705000", "TX_FREQ": b"147105000", "SLOTS": b"3", "RF_MODE": "duplex"})
    stack.register_peer(bytes_4(HOTSPOT), HOTSPOT_ADDR, options="TS2=31361;TS2_1=31361;")
    hs = stack.hbp._peers[bytes_4(HOTSPOT)]
    hs.update({"RX_FREQ": b"438800000", "TX_FREQ": b"438800000", "SLOTS": b"4", "RF_MODE": "simplex"})
    stack.hbp._mark_downlink_index_dirty()
    return stack


def _call(tg: int, slot: int, stream: int, *, length: int):
    """3 voice headers, 6 voice bursts, terminator -- cut to ``length`` bytes (53 = no BER/RSSI)."""
    base = dict(peer_id=HOTSPOT, rf_src=HOTSPOT, dst_id=tg, slot=slot, stream_id=stream)
    specs = [PacketSpec(frame_type=HBPF_DATA_SYNC, dtype_vseq=HBPF_SLT_VHEAD, **base)] * 3
    specs += [PacketSpec(frame_type=HBPF_VOICE, dtype_vseq=i, **base) for i in range(6)]
    specs.append(PacketSpec(frame_type=HBPF_DATA_SYNC, dtype_vseq=HBPF_SLT_VTERM, **base))
    return [s.data()[:length] for s in specs]


def test_53_byte_hotspot_frames_are_repeated_as_55_byte_frames():
    stack = _stack(inject_only=True)
    frames = _call(TG, 2, 0xA0001, length=53)
    assert all(len(f) == 53 for f in frames)
    for f in frames:
        stack.inject(f, HOTSPOT_ADDR)
    out = stack.transport.for_addr(REPEATER_ADDR)
    assert len(out) == len(frames), "every frame of the call is repeated to the repeater"
    for sent, orig in zip(out, frames):
        assert len(sent) == 55
        assert sent[53:55] == b"\x00\x00"                        # BER, RSSI: no reading
        assert sent[:11] == orig[:11] and sent[16:53] == orig[16:53]  # header + stream + payload untouched
        assert sent[11:15] == bytes_4(REPEATER)                   # addressed to the repeater
        assert not (sent[15] & 0x80), "TS2 ingress remapped to the repeater's static TS1"
        assert sent[15] & 0x7F == orig[15] & 0x7F                 # only the slot bit changed


def test_55_byte_frames_are_not_grown():
    stack = _stack(inject_only=True)
    frames = _call(TG, 2, 0xB0001, length=55)
    for f in frames:
        stack.inject(f, HOTSPOT_ADDR)
    out = stack.transport.for_addr(REPEATER_ADDR)
    assert len(out) == len(frames)
    assert all(len(sent) == 55 for sent in out)
    assert all(sent[53:55] == orig[53:55] for sent, orig in zip(out, frames))


def test_plain_master_repeat_pads_too():
    # Not inject-only: legacy fan-out to every other peer (hblink parity) is padded the same way.
    stack = _stack(inject_only=False)
    for f in _call(TG, 1, 0xC0001, length=53):
        stack.inject(f, HOTSPOT_ADDR)
    out = stack.transport.for_addr(REPEATER_ADDR)
    assert out and all(len(sent) == 55 for sent in out)


def test_truncated_frames_are_not_padded_into_valid_voice():
    # Anything shorter than the 53-byte DMR frame is not a voice burst; never fabricate one.
    stack = _stack(inject_only=True)
    for f in _call(TG, 2, 0xD0001, length=40):
        stack.inject(f, HOTSPOT_ADDR)
    assert all(len(sent) != 55 for sent in stack.transport.for_addr(REPEATER_ADDR))


def test_53_byte_private_call_to_another_master_is_sent_as_55_byte_frames():
    # The called ID was last heard on a hotspot of MASTER-B: routing hands the frame as it
    # arrived to that MASTER's send_peer, without passing through REPEAT.
    called, called_peer, called_addr = 7304011, bytes_4(730401101), ("192.0.2.30", 62002)
    scenario = DeterministicScenario(config=minimal_config(("MASTER-A", "MASTER-B")))
    scenario.config["_SUB_MAP"] = {bytes_3(called): ("MASTER-B", 2, scenario.clock.time(), called_peer)}
    target = HBPProtocol("MASTER-B", scenario.config, router=None)
    target.transport = RecordingTransport()
    target._peers[called_peer] = {"CONNECTION": "YES", "SOCKADDR": called_addr, "CALLSIGN": b"N0CALL  "}
    target._mark_downlink_index_dirty()
    scenario.protocols["MASTER-B"] = target

    base = dict(rf_src=7300392, dst_id=called, slot=2, call_type="unit", stream_id=0xE0001, payload=bytes(range(33)), ber=b"", rssi=b"")
    frames = [PacketSpec(frame_type=HBPF_DATA_SYNC, dtype_vseq=HBPF_SLT_VHEAD, **base)]
    frames += [PacketSpec(frame_type=HBPF_VOICE, dtype_vseq=i, seq=i + 1, **base) for i in range(6)]
    frames.append(PacketSpec(frame_type=HBPF_DATA_SYNC, dtype_vseq=HBPF_SLT_VTERM, seq=7, **base))
    assert all(len(f.data()) == 53 for f in frames)
    for f in frames:
        scenario.inject_hbp("MASTER-A", f)
        scenario.clock.advance(0.06)

    out = target.transport.for_addr(called_addr)
    assert len(out) == len(frames)
    for sent, f in zip(out, frames):
        assert len(sent) == 55
        assert sent[53:55] == b"\x00\x00"
        assert sent[:11] == f.data()[:11] and sent[15:53] == f.data()[15:53]

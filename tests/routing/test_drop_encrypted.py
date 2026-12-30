# ADN DMR Peer Server - tests routing encrypted voice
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

"""DROP_ENCRYPTED: encrypted voice stops at the system it enters through."""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import Any

import pytest
from bitarray import bitarray
from tests.harness.deterministic import PacketSpec
from tests.support.hbp_repeat_stack import RecordingTransport, build_hbp_repeat_stack

from adn_server.application.routing.encrypted_calls import (
    _MAX_STREAMS,
    _STREAM_TIMEOUT,
    EncryptedCalls,
    EncryptedCheck,
    drop_encrypted_mode,
    lc_is_encrypted,
)
from adn_server.domain import bytes_3, bytes_4
from adn_server.domain.dmr import bptc
from adn_server.domain.dmr.const import BS_DATA_SYNC, SLOT_TYPE
from adn_server.infrastructure.acl_router import InMemoryAclRouter
from adn_server.infrastructure.twisted_adapters.udp_hbp import HBPProtocol

_SRC, _OTHER = bytes_4(2130001), bytes_4(2130002)
_SRC_ADDR, _OTHER_ADDR = ("10.0.0.1", 50001), ("10.0.0.2", 50002)
_TG = 213
_RF_SRC = 2130001
_PERMIT_ALL = (True, [(1, 4294967295)])
_CLEAR = b"\x00\x00\x00"
_AES = b"\x00\x10\x40"


def _head_burst(options: bytes) -> bytes:
    info = bptc.encode_header_lc(options + bytes_3(_TG) + bytes_3(_RF_SRC))
    slot_type = SLOT_TYPE["VOICE_LC_HEAD"]
    burst = info[:98] + slot_type[:10] + BS_DATA_SYNC + slot_type[-10:] + info[98:]
    assert isinstance(burst, bitarray) and len(burst) == 264
    return burst.tobytes()


def _packet(stream_id: int, frame_type: int, dtype_vseq: int, burst: bytes | None = None,
            call_type: str = "group", peer: bytes = _SRC) -> bytes:
    data = replace(
        PacketSpec(dst_id=_TG, slot=2, stream_id=stream_id, call_type=call_type,
                   peer_id=int.from_bytes(peer, "big"), rf_src=_RF_SRC),
        frame_type=frame_type, dtype_vseq=dtype_vseq,
    ).data()
    return data if burst is None else data[:20] + burst + data[53:]


def _call(stream_id: int, options: bytes, *, pi: bool = False, call_type: str = "group") -> list[bytes]:
    out = [_packet(stream_id, 2, 1, _head_burst(options), call_type)]
    if pi:
        out.append(_packet(stream_id, 2, 0, None, call_type))
    out += [_packet(stream_id, 1 if n == 0 else 0, n, None, call_type) for n in range(6)]
    return out + [_packet(stream_id, 2, 2, _head_burst(options), call_type)]


def _stack(value: Any) -> Any:
    stack = build_hbp_repeat_stack()
    stack.config["SYSTEMS"][stack.system_name]["DROP_ENCRYPTED"] = value
    stack.hbp.apply_system_config(stack.config)
    stack.register_peer(_SRC, _SRC_ADDR, options=b"TS2=213;")
    stack.register_peer(_OTHER, _OTHER_ADDR, options=b"TS2=213;")
    return stack


def _heard(stack: Any, packets: list[bytes]) -> int:
    """DMRD frames the other hotspot gets (its talker alias packets aside)."""
    stack.transport.clear()
    for p in packets:
        stack.hbp.datagramReceived(p, _SRC_ADDR)
    return sum(d[:4] == b"DMRD" for d in stack.transport.for_addr(_OTHER_ADDR))


def test_mode() -> None:
    assert drop_encrypted_mode(None) == drop_encrypted_mode({}) == "off"
    assert drop_encrypted_mode({"DROP_ENCRYPTED": False}) == "off"
    assert drop_encrypted_mode({"DROP_ENCRYPTED": True}) == "drop"
    assert drop_encrypted_mode({"DROP_ENCRYPTED": "log"}) == "log"


@pytest.mark.parametrize(("lc", "encrypted"), [
    (b"\x00\x00\x00", False), (b"\x00\x00\x20", False), (b"\x03\x00\x00", False),
    (b"\x00\x10\x20", False), (b"\x00\x00\x84", False),  # emergency, priority
    (b"\x00\x00\x40", True), (b"\x03\x00\x40", True), (b"\x00\x10\x60", True), (b"\x00\x68\x40", True),
    (b"\x04\x00\x40", False), (b"\x00\x08\x40", False),  # a talker alias block, a maker we don't know
    (b"", False),
])
def test_lc_is_encrypted(lc: bytes, encrypted: bool) -> None:
    assert lc_is_encrypted(lc) is encrypted


def test_default_lets_encrypted_through() -> None:
    stack = _stack(False)
    packets = _call(0x61000001, _AES, pi=True)
    assert _heard(stack, packets) == len(packets)


@pytest.mark.parametrize("call_type", ["group", "unit"])
def test_drop_stops_the_whole_call_and_leaves_no_state(call_type: str, caplog: pytest.LogCaptureFixture) -> None:
    stack = _stack(True)
    with caplog.at_level(logging.INFO):
        assert _heard(stack, _call(0x61000002, _AES, pi=True, call_type=call_type)) == 0
    assert caplog.text.count("*Encrypted* CALL DROPPED") == 1
    assert stack.hbp.STATUS[2].get("RX_STREAM_ID") != bytes_4(0x61000002)
    if call_type == "group":
        clear = _call(0x61000003, _CLEAR)
        assert _heard(stack, clear) == len(clear)


def test_pi_header_alone_is_enough() -> None:
    stack = _stack(True)
    # the header lost its privacy bit on the way and went out: so does the terminator, nothing in between
    packets = _call(0x61000004, _CLEAR, pi=True)
    assert _heard(stack, packets) == 2
    assert [d[15] & 0x3F for d in stack.transport.for_addr(_OTHER_ADDR) if d[:4] == b"DMRD"] == [0x21, 0x22]


def test_a_call_cut_by_its_pi_header_leaves_the_reply_whole() -> None:
    stack = _stack(True)
    _heard(stack, _call(0x6100000C, _CLEAR, pi=True))
    stack.transport.clear()
    reply = [_packet(0x6100000D, 2, 1, _head_burst(_CLEAR), peer=_OTHER)]
    reply += [_packet(0x6100000D, 1 if n == 0 else 0, n, peer=_OTHER) for n in range(6)]
    reply.append(_packet(0x6100000D, 2, 2, _head_burst(_CLEAR), peer=_OTHER))
    for p in reply:
        stack.hbp.datagramReceived(p, _OTHER_ADDR)
    assert sum(d[:4] == b"DMRD" for d in stack.transport.for_addr(_SRC_ADDR)) == len(reply)


def test_clear_call_at_the_same_time_is_untouched() -> None:
    stack = _stack(True)
    secret, clear = _call(0x61000005, _AES), _call(0x61000006, _CLEAR)
    mixed = [p for pair in zip(secret, clear, strict=True) for p in pair]
    assert _heard(stack, mixed) == len(clear)


def test_log_only_writes(caplog: pytest.LogCaptureFixture) -> None:
    stack = _stack("log")
    packets = _call(0x61000007, _AES, pi=True)
    with caplog.at_level(logging.INFO):
        assert _heard(stack, packets) == len(packets)
    assert caplog.text.count("*Encrypted* CALL RX") == 1


def test_reload_turns_it_off_and_on() -> None:
    stack = _stack(True)
    cfg = stack.config["SYSTEMS"][stack.system_name]
    cfg["DROP_ENCRYPTED"] = False
    stack.hbp.apply_system_config(stack.config)
    packets = _call(0x61000008, _AES)
    assert _heard(stack, packets) == len(packets)
    cfg["DROP_ENCRYPTED"] = True
    stack.hbp.apply_system_config(stack.config)
    assert _heard(stack, _call(0x61000009, _AES)) == 0


def test_peer_ingress_drops() -> None:
    master = ("203.0.113.7", 62031)
    config: dict[str, Any] = {
        "GLOBAL": {"USE_ACL": False, "SUB_ACL": _PERMIT_ALL, "TG1_ACL": _PERMIT_ALL, "TG2_ACL": _PERMIT_ALL},
        "SYSTEMS": {"LINK": {"MODE": "PEER", "ENABLED": True, "LOOSE": True, "RADIO_ID": _SRC,
                             "MASTER_SOCKADDR": master, "USE_ACL": False, "DROP_ENCRYPTED": True}},
        "_SUB_MAP": {},
    }
    hbp = HBPProtocol("LINK", config, router=InMemoryAclRouter())
    hbp.transport = RecordingTransport()  # type: ignore[assignment]
    hbp._peer_datagram_received(_packet(0x6100000A, 2, 1, _head_burst(_AES)), master)
    assert config["_SUB_MAP"] == {}
    hbp._peer_datagram_received(_packet(0x6100000B, 2, 1, _head_burst(_CLEAR)), master)
    assert hbp.STATUS[2]["RX_STREAM_ID"] == bytes_4(0x6100000B)


def test_streams_are_bounded_and_damaged_headers_ignored() -> None:
    calls = EncryptedCalls({"DROP_ENCRYPTED": True})
    head = _head_burst(_AES)
    for n in range(_MAX_STREAMS + 10):
        assert calls.check(bytes_4(n + 1), 2, 1, head, 0.0) == EncryptedCheck(True, first=True)
    assert len(calls._streams) == _MAX_STREAMS
    assert calls.check(bytes_4(_MAX_STREAMS + 10), 0, 3, b"", 0.0) == EncryptedCheck(True)
    assert calls.check(b"abcd", 2, 1, head[:10], 0.0) == EncryptedCheck(False)
    for n in range(256):  # any 33 bytes are a header to the decoder
        assert calls.check(b"abce", 2, 1, bytes((n * k + k) & 0xFF for k in range(33)), 0.0) is not None


def test_a_stream_id_used_again_later_is_another_call() -> None:
    calls = EncryptedCalls({"DROP_ENCRYPTED": True})
    secret, clear = _head_burst(_AES), _head_burst(_CLEAR)
    assert calls.check(b"abcd", 2, 1, secret, 0.0).first
    # as long as the call has packets it is the same one, however long it takes
    for n in range(1, 11):
        assert calls.check(b"abcd", 0, 3, b"", n * (_STREAM_TIMEOUT - 1)) == EncryptedCheck(True)
    end = 10 * (_STREAM_TIMEOUT - 1)
    assert calls.check(b"abcd", 2, 1, clear, end + _STREAM_TIMEOUT + 1) == EncryptedCheck(False)
    assert calls.check(b"abcd", 0, 3, b"", end + _STREAM_TIMEOUT + 2) == EncryptedCheck(False)
    assert calls.check(b"abcd", 2, 1, secret, end + _STREAM_TIMEOUT + 3).first  # and logged again

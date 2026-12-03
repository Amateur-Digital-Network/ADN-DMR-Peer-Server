"""ODTP gateway end to end: terminal -> gateway -> real HBP MASTER, and back."""

import hashlib
import logging
import os
import struct

from bitarray import bitarray

from adn_server.application.odtp.ports import OdtpSettings
from adn_server.domain import odtp
from adn_server.domain.dmr.frames import DmrdStream, voice_bits
from adn_server.domain.dmrd import parse_dmrd_header
from adn_server.infrastructure.odtp.callsigns import CallsignFile
from tests.support.odtp_stack import PASSWORD, PEER, TERMINAL_ID, Stack

RADIO = 2140001


def _call(tg: int, n: int, ambe: bytes, *, src: int = RADIO, private: bool = False) -> list[bytes]:
    """A call as the MASTER delivers it to the terminal's peer: header, ``n`` voice bursts, terminator."""
    bits = bitarray(endian="big")
    bits.frombytes(ambe)
    stream = DmrdStream(src.to_bytes(3, "big"), tg.to_bytes(3, "big"), PEER, 1, os.urandom(4), private=private)
    return [stream.header(), *(stream.burst(i, bits[:108], bits[108:]) for i in range(n)), stream.terminator()]


def _up(**kw):
    stack = Stack(**kw)
    term = stack.terminal()
    term.login()
    assert term.got(odtp.KEEP_ALIVE) == [b""], "authenticated and logged in to the MASTER"
    return stack, term


def test_the_challenge_is_the_masters_salt_and_the_peer_is_a_terminal():
    stack, term = _up()
    peer = stack.net.peer(PEER)
    assert peer["CONNECTION"] == "YES" and peer["OPTIONS"] == b"TERMINAL=1;"
    assert peer["CALLSIGN"].startswith(b"C31AG")
    assert len(term.got(odtp.CHALLENGE)[0]) == 4


def test_voice_both_ways_and_subscriptions():
    stack, term = _up()
    term.subscribe(666)
    assert term.got(odtp.SUBSCRIPTION) == [b""]
    stack.advance(0.2)
    assert stack.net.peer(PEER)["OPTIONS"] == b"TERMINAL=1;TS2=666;"

    ambe = os.urandom(27)
    stack.net.to_peer(PEER, _call(666, 2, ambe))
    assert odtp.parse_voice_header(term.got(odtp.VOICE_HEADER)[0]) == (666, RADIO, False)
    assert term.got(odtp.DMR_AUDIO_FRAME) == [ambe, ambe]
    assert len(term.got(odtp.VOICE_TERMINATOR)) == 1

    # The source is always the authenticated ID.
    for _ in range(2):
        term.send(odtp.VOICE_HEADER, odtp.voice_header(666, 9999999, False))
    term.send(odtp.DMR_AUDIO_FRAME, ambe)
    term.send(odtp.VOICE_TERMINATOR)
    stack.advance(0.1)
    frames = [parse_dmrd_header(f) for f in stack.net.dmrd]
    assert [(h.frame_type, h.dtype_vseq) for h in frames] == [(2, 1)] * 3 + [(1, 0), (2, 2)]
    assert {(int.from_bytes(h.rf_src, "big"), int.from_bytes(h.dst_id, "big"), h.slot, h.peer_id) for h in frames} == {
        (TERMINAL_ID, 666, 2, PEER)}
    assert voice_bits(stack.net.dmrd[3][20:53]).tobytes() == ambe

    term.send(odtp.CANCELLING)
    stack.advance(0.2)
    assert stack.net.peer(PEER)["OPTIONS"] == b"TERMINAL=1;"


def test_a_burst_of_subscriptions_is_one_rpto():
    stack, term = _up()
    for tg in (214, 666, 901, 902, 903):
        term.subscribe(tg)
    stack.advance(0.2)
    assert stack.net.options() == [b"TERMINAL=1;", b"TERMINAL=1;TS2=214,666,901,902,903;"]


def test_rx_ends_one_second_after_the_last_frame_without_a_terminator():
    stack, term = _up()
    frames = _call(666, 6, os.urandom(27))[:-1]  # the MASTER never sends the terminator
    for frame in frames:
        stack.net.to_peer(PEER, [frame])
        stack.advance(0.5)  # frames keep the call open
    assert len(term.got(odtp.DMR_AUDIO_FRAME)) == 6 and not term.got(odtp.VOICE_TERMINATOR)
    stack.advance(0.6)
    assert len(term.got(odtp.VOICE_TERMINATOR)) == 1
    stack.advance(5.0)
    assert len(term.got(odtp.VOICE_TERMINATOR)) == 1, "once"

    # The next call opens as usual, and its own terminator ends it once.
    stack.net.to_peer(PEER, _call(666, 2, os.urandom(27)))
    stack.advance(2.0)
    assert len(term.got(odtp.VOICE_HEADER)) == 2 and len(term.got(odtp.VOICE_TERMINATOR)) == 2


def test_tx_ends_three_seconds_after_the_apps_last_frame():
    stack, term = _up()
    term.send(odtp.VOICE_HEADER, odtp.voice_header(666, TERMINAL_ID, False))
    term.send(odtp.DMR_AUDIO_FRAME, os.urandom(27))
    stack.advance(2.9)
    term.send(odtp.DMR_AUDIO_FRAME, os.urandom(27))
    stack.advance(2.9)
    assert [parse_dmrd_header(f).dtype_vseq for f in stack.net.dmrd][-1] != 2, "still talking"
    stack.advance(0.2)  # no gateway tick: the call's own timer
    assert parse_dmrd_header(stack.net.dmrd[-1]).dtype_vseq == 2 and stack.gw.sessions_by_key[TERMINAL_ID].uplink is None


def _voice_frames(stack):
    return [f for f in stack.net.dmrd if parse_dmrd_header(f).frame_type != 2]


class _Timed(list):
    """``net.dmrd`` that also keeps when each packet left, to check the MASTER's PacketControl rate."""

    def __init__(self, clock):
        super().__init__()
        self.clock, self.times = clock, []

    def append(self, packet):
        super().append(packet)
        self.times.append(self.clock.now())


def _timed(stack):
    stack.net.dmrd = _Timed(stack.clock)
    return stack.net.dmrd


def _session(stack):
    return stack.gw.sessions_by_key[TERMINAL_ID]


def test_a_stalled_app_keeps_its_call_and_the_backlog_goes_through_in_order():
    """Mobile data: 1.3 s without frames, then the backlog at once. One call, nothing lost or reordered.

    Inside one stream the backlog cannot beat the rate the app produced it at, so it is not paced."""
    stack, term = _up()
    term.send(odtp.VOICE_HEADER, odtp.voice_header(666, TERMINAL_ID, False))
    for _ in range(10):
        term.send(odtp.DMR_AUDIO_FRAME, os.urandom(27))
        stack.advance(0.06)
    stack.advance(1.3)
    for _ in range(22):  # the backlog arrives together
        term.send(odtp.DMR_AUDIO_FRAME, os.urandom(27))
    assert len(_voice_frames(stack)) == 32, "straight through"
    term.send(odtp.VOICE_TERMINATOR)
    frames = [parse_dmrd_header(f) for f in stack.net.dmrd]
    assert [h.dtype_vseq for h in frames if h.frame_type == 2] == [1, 1, 1, 2], "one call"
    assert [h.seq for h in frames] == sorted(h.seq for h in frames)


def test_audio_after_an_idle_end_resumes_the_call():
    stack, term = _up()
    term.send(odtp.VOICE_HEADER, odtp.voice_header(666, TERMINAL_ID, False))
    term.send(odtp.DMR_AUDIO_FRAME, os.urandom(27))
    stack.advance(3.5)  # longer than the idle wait: the call ends
    assert _session(stack).uplink is None
    term.send(odtp.DMR_AUDIO_FRAME, os.urandom(27))
    term.send(odtp.VOICE_TERMINATOR)
    stack.advance(0.5)
    frames = [parse_dmrd_header(f) for f in stack.net.dmrd]
    assert [h.dtype_vseq for h in frames if h.frame_type == 2] == [1, 1, 1, 2, 1, 1, 1, 2]
    assert {int.from_bytes(h.dst_id, "big") for h in frames} == {666}
    assert len({h.stream_id for h in frames}) == 2, "a new stream for the resumed part"


def _rate_ok(sent):
    """hbp_forward.PacketControl on every stream: past 18 packets, packets / (now - RX_START) <= 25.

    A packet at the same instant as the stream's first fails too: on the real MASTER a burst arrives
    microseconds apart and is dropped; only the fake clock makes the times identical."""
    streams = {}
    for f, t in zip(sent, sent.times):
        streams.setdefault(parse_dmrd_header(f).stream_id, []).append(t)
    return all(n <= 18 or (t > ts[0] and n / (t - ts[0]) <= 25) for ts in streams.values() for n, t in enumerate(ts[1:], 2))


def test_a_resumed_call_is_paced_under_the_masters_rate_limit():
    """A resumed call is a new stream with the backlog at once: unpaced, PacketControl would drop it."""
    stack, term = _up()
    term.send(odtp.VOICE_HEADER, odtp.voice_header(666, TERMINAL_ID, False))
    term.send(odtp.DMR_AUDIO_FRAME, os.urandom(27))
    stack.advance(3.5)
    sent = _timed(stack)
    for _ in range(60):  # 3.6 s of audio held by the network
        term.send(odtp.DMR_AUDIO_FRAME, os.urandom(27))
    assert len(sent) == 1, "the first header now, the rest in turn"
    for _ in range(50):
        stack.advance(0.06)
        term.send(odtp.DMR_AUDIO_FRAME, os.urandom(27))  # and the app keeps talking in real time
    term.send(odtp.VOICE_TERMINATOR)
    stack.advance(5.0)
    kinds = [(h.frame_type, h.dtype_vseq) for h in map(parse_dmrd_header, sent)]
    assert len(sent) == 3 + 110 + 1 and kinds[:3] == [(2, 1)] * 3 and kinds[-1] == (2, 2), "nothing lost"
    assert len({parse_dmrd_header(f).stream_id for f in sent}) == 1
    assert _rate_ok(sent)


def test_closing_mid_call_still_sends_the_queued_frames_and_the_terminator():
    stack, term = _up()
    term.send(odtp.VOICE_HEADER, odtp.voice_header(666, TERMINAL_ID, False))
    term.send(odtp.DMR_AUDIO_FRAME, os.urandom(27))
    stack.advance(0.02)
    term.send(odtp.DMR_AUDIO_FRAME, os.urandom(27))
    term.send(odtp.CLOSE)
    kinds = [(h.frame_type, h.dtype_vseq) for h in map(parse_dmrd_header, stack.net.dmrd)]
    assert kinds == [(2, 1)] * 3 + [(1, 0), (0, 1), (2, 2)]


def test_closing_during_a_resumed_backlog_drops_the_voice_and_still_ends_the_call():
    """Sending the paced backlog at once on close would be a fresh stream over 25/s: PacketControl drops it."""
    stack, term = _up()
    term.send(odtp.VOICE_HEADER, odtp.voice_header(666, TERMINAL_ID, False))
    term.send(odtp.DMR_AUDIO_FRAME, os.urandom(27))
    stack.advance(3.5)
    sent = _timed(stack)
    for _ in range(44):
        term.send(odtp.DMR_AUDIO_FRAME, os.urandom(27))
    stack.advance(0.2)
    before = len(sent)
    stack.gw.drop(_session(stack), "keep-alive timeout")
    stack.advance(1.0)
    kinds = [(h.frame_type, h.dtype_vseq) for h in map(parse_dmrd_header, sent)]
    assert kinds[:3] == [(2, 1)] * 3 and kinds[-1] == (2, 2), "the resumed call still ends"
    assert len(sent) == before + 1, "only the terminator after the close"
    assert len({parse_dmrd_header(f).stream_id for f in sent}) == 1
    assert _rate_ok(sent)


def test_closing_before_a_resumed_calls_headers_went_out_still_sends_them_and_the_terminator():
    stack, term = _up()
    term.send(odtp.VOICE_HEADER, odtp.voice_header(666, TERMINAL_ID, False))
    term.send(odtp.DMR_AUDIO_FRAME, os.urandom(27))
    stack.advance(3.5)
    n = len(stack.net.dmrd)
    for _ in range(5):
        term.send(odtp.DMR_AUDIO_FRAME, os.urandom(27))
    term.send(odtp.CLOSE)  # same instant: only the first header has gone
    kinds = [(h.frame_type, h.dtype_vseq) for h in map(parse_dmrd_header, stack.net.dmrd[n:])]
    assert kinds == [(2, 1)] * 3 + [(2, 2)]


def test_a_new_call_never_overtakes_the_previous_ones_terminator():
    stack, term = _up()
    term.send(odtp.VOICE_HEADER, odtp.voice_header(666, TERMINAL_ID, False))
    term.send(odtp.DMR_AUDIO_FRAME, os.urandom(27))
    stack.advance(3.5)
    for _ in range(6):  # a resumed (paced) call to 666 with a backlog
        term.send(odtp.DMR_AUDIO_FRAME, os.urandom(27))
    term.send(odtp.VOICE_HEADER, odtp.voice_header(777, TERMINAL_ID, False))
    term.send(odtp.DMR_AUDIO_FRAME, os.urandom(27))
    term.send(odtp.VOICE_TERMINATOR)
    stack.advance(2.0)
    calls = [(int.from_bytes(h.dst_id, "big"), h.frame_type, h.dtype_vseq) for h in map(parse_dmrd_header, stack.net.dmrd)]
    term_666 = max(i for i, c in enumerate(calls) if c == (666, 2, 2))
    assert all(c[0] == 666 for c in calls[: term_666 + 1]), "666 ends before 777 starts"
    assert calls[term_666 + 1 :] == [(777, 2, 1)] * 3 + [(777, 1, 0), (777, 2, 2)]


def test_a_new_call_while_a_resumed_backlog_drains_is_paced_too():
    """PTT again before the backlog is out: the new call waits behind it and must not leave in one burst."""
    stack, term = _up()
    term.send(odtp.VOICE_HEADER, odtp.voice_header(666, TERMINAL_ID, False))
    term.send(odtp.DMR_AUDIO_FRAME, os.urandom(27))
    stack.advance(3.5)
    sent = _timed(stack)
    for _ in range(44):
        term.send(odtp.DMR_AUDIO_FRAME, os.urandom(27))
    term.send(odtp.VOICE_TERMINATOR)
    stack.advance(0.5)
    term.send(odtp.VOICE_HEADER, odtp.voice_header(777, TERMINAL_ID, False))
    for _ in range(50):  # talking in real time
        term.send(odtp.DMR_AUDIO_FRAME, os.urandom(27))
        stack.advance(0.06)
    term.send(odtp.VOICE_TERMINATOR)
    stack.advance(5.0)
    calls = [(int.from_bytes(h.dst_id, "big"), h.frame_type, h.dtype_vseq) for h in map(parse_dmrd_header, sent)]
    assert len(calls) == (3 + 44 + 1) + (3 + 50 + 1), "nothing lost"
    assert calls.index((777, 2, 1)) == 48 and calls[-1] == (777, 2, 2), "in order"
    assert _rate_ok(sent)


def test_a_new_call_after_the_backlog_is_out_goes_straight_through():
    stack, term = _up()
    term.send(odtp.VOICE_HEADER, odtp.voice_header(666, TERMINAL_ID, False))
    term.send(odtp.DMR_AUDIO_FRAME, os.urandom(27))
    stack.advance(3.5)
    for _ in range(10):
        term.send(odtp.DMR_AUDIO_FRAME, os.urandom(27))
    term.send(odtp.VOICE_TERMINATOR)
    stack.advance(2.0)  # 14 packets at 45 ms: all out
    n = len(stack.net.dmrd)
    term.send(odtp.VOICE_HEADER, odtp.voice_header(777, TERMINAL_ID, False))
    term.send(odtp.DMR_AUDIO_FRAME, os.urandom(27))
    assert len(stack.net.dmrd) == n + 4, "not paced: the queue was empty"


def test_the_apps_terminator_closes_the_resume_window():
    stack, term = _up()
    term.send(odtp.VOICE_HEADER, odtp.voice_header(666, TERMINAL_ID, False))
    term.send(odtp.DMR_AUDIO_FRAME, os.urandom(27))
    stack.advance(3.5)  # idle end: resumable
    term.send(odtp.VOICE_TERMINATOR)  # ...but the app says the over is done
    n = len(stack.net.dmrd)
    term.send(odtp.DMR_AUDIO_FRAME, os.urandom(27))
    stack.advance(0.5)
    assert len(stack.net.dmrd) == n


def test_no_resume_after_the_apps_terminator_or_too_late():
    stack, term = _up()
    term.send(odtp.VOICE_HEADER, odtp.voice_header(666, TERMINAL_ID, False))
    term.send(odtp.DMR_AUDIO_FRAME, os.urandom(27))
    term.send(odtp.VOICE_TERMINATOR)
    n = len(stack.net.dmrd)
    term.send(odtp.DMR_AUDIO_FRAME, os.urandom(27))
    assert len(stack.net.dmrd) == n, "a stray frame after the terminator opens nothing"

    term.send(odtp.VOICE_HEADER, odtp.voice_header(666, TERMINAL_ID, False))
    term.send(odtp.DMR_AUDIO_FRAME, os.urandom(27))
    stack.advance(3.5 + 5.5)  # idle end, then longer than the resume window
    n = len(stack.net.dmrd)
    term.send(odtp.DMR_AUDIO_FRAME, os.urandom(27))
    assert len(stack.net.dmrd) == n


def test_busy_notice_drops_the_rest_of_the_call():
    stack, term = _up()
    frames = _call(666, 3, os.urandom(27))
    stack.net.to_peer(PEER, frames[:2])
    term.send(odtp.BUSY_NOTICE)
    stack.net.to_peer(PEER, frames[2:])
    stack.advance(2.0)
    assert len(term.got(odtp.DMR_AUDIO_FRAME)) == 1 and not term.got(odtp.VOICE_TERMINATOR)


def test_wrong_password_gets_silence_and_no_master_login():
    stack = Stack()
    term = stack.terminal()
    term.login(password=b"wrong")
    assert [t for t, _ in term.inbox] == [odtp.CHALLENGE]
    assert stack.net.peer(PEER) is None and not stack.gw.sessions


def _registered_only(stack):
    """The MASTER refuses a peer whose callsign is not the subscriber database's (ALLOW_UNREG_ID: false)."""
    stack.net.master._config["ALLOW_UNREG_ID"] = False
    stack.net.master._CONFIG["_SUB_IDS"] = {TERMINAL_ID: "C31AG"}


def test_registered_only_master_accepts_the_callsign_from_the_subscribers_file():
    stack = Stack()
    _registered_only(stack)
    term = stack.terminal()
    term.login()
    assert term.got(odtp.KEEP_ALIVE) == [b""] and stack.net.peer(PEER)["CONNECTION"] == "YES"


def test_registered_only_master_refuses_no_callsign_and_the_log_says_why(caplog):
    stack = Stack(callsigns=lambda _i: "")
    _registered_only(stack)
    term = stack.terminal()
    with caplog.at_level(logging.INFO):
        term.login()
    assert [t for t, _ in term.inbox] == [odtp.CHALLENGE] and not stack.gw.sessions
    drops = [r.getMessage() for r in caplog.records if "login failed" in r.getMessage()]
    assert drops and "refused (CONFIG-SENT): no callsign for DMR ID 2130035 in SUBSCRIBERS_FILE" in drops[0]


def test_a_failed_login_does_not_kick_the_connected_session():
    stack, term = _up()
    intruder = stack.terminal(50001)
    intruder.login(password=b"guess")
    assert [t for t, _ in intruder.inbox] == [odtp.CHALLENGE]
    assert stack.gw.sessions_by_key[TERMINAL_ID].addr == term.addr and len(stack.gw.sessions) == 1
    assert stack.net.peer(PEER)["CONNECTION"] == "YES"
    assert stack.net.sent[-2][4:8] == (TERMINAL_ID * 100 + 97).to_bytes(4, "big"), "the other suffix"

    # The app reconnecting from a new port with the right password replaces the session.
    again = stack.terminal(50002)
    again.login()
    assert again.got(odtp.KEEP_ALIVE) == [b""]
    assert list(stack.gw.sessions) == [again.addr] and stack.gw.sessions_by_key[TERMINAL_ID].suffix == 97
    assert term.got(odtp.CLOSE) == [b""]


def _uplink_sources(stack) -> set:
    return {(int.from_bytes(h.rf_src, "big"), int.from_bytes(h.dst_id, "big"), h.peer_id)
            for h in map(parse_dmrd_header, stack.net.dmrd)}


def test_a_9_digit_login_talks_only_as_its_own_dmr_id():
    login = TERMINAL_ID * 100 + 76
    stack = Stack()
    term = stack.terminal()
    term.login(login)
    assert stack.net.peer(login.to_bytes(4, "big"))["CONNECTION"] == "YES"
    assert stack.gw.sessions_by_key[login].dmr_id == TERMINAL_ID, "login // 100, from the start"
    term.subscribe(9999999, kind=5)  # a private subscription for somebody else changes nothing
    term.send(odtp.VOICE_HEADER, odtp.voice_header(666, 9999999, False))
    term.send(odtp.DMR_AUDIO_FRAME, os.urandom(27))
    term.send(odtp.VOICE_TERMINATOR)
    assert stack.net.dmrd and _uplink_sources(stack) == {(TERMINAL_ID, 666, login.to_bytes(4, "big"))}


def test_private_calls_reach_only_their_addressee():
    stack, term = _up()
    stack.net.to_peer(PEER, _call(2130001, 1, os.urandom(27), private=True))
    assert not term.got(odtp.VOICE_HEADER)
    stack.net.to_peer(PEER, _call(TERMINAL_ID, 1, os.urandom(27), private=True))
    assert odtp.parse_voice_header(term.got(odtp.VOICE_HEADER)[0]) == (TERMINAL_ID, RADIO, True)


def test_timeouts_drop_the_session_and_log_out_of_the_master():
    stack, term = _up()
    for _ in range(5):
        stack.advance(5.0)
        stack.gw.tick()
        term.send(odtp.KEEP_ALIVE)  # pings to the MASTER are answered
    assert stack.net.peer(PEER)["CONNECTION"] == "YES"
    stack.advance(31.0)
    stack.gw.tick()
    assert not stack.gw.sessions and stack.net.sent[-1] == b"RPTCL" + PEER

    half = stack.terminal(50001)
    half.send(odtp.KEEP_ALIVE, struct.pack("<IB", TERMINAL_ID, odtp.SERVICE_OPEN_TERMINAL))
    stack.advance(16.0)
    stack.gw.tick()
    assert not stack.gw.sessions, "a login the terminal never answers"


def test_a_master_that_stops_answering_drops_the_session():
    stack, term = _up()
    stack.net.links.clear()  # the MASTER's answers are lost
    for _ in range(3):  # MAX_MISSED pings go unanswered
        term.send(odtp.KEEP_ALIVE)
        stack.gw.tick()
    assert stack.gw.sessions
    stack.gw.tick()
    assert not stack.gw.sessions and term.got(odtp.CLOSE) == [b""]


def test_not_an_open_terminal_is_ignored():
    stack = Stack()
    term = stack.terminal()
    term.send(odtp.KEEP_ALIVE, struct.pack("<IB", TERMINAL_ID, 0x10))
    assert not term.inbox and stack.net.sent == []


# ── caps: each one refuses what is over it, and only that ──

def _login_many(stack, n, ip="198.51.100.7"):
    terms = []
    for i in range(n):
        term = stack.terminal(51000 + i)
        term.addr = (ip, 51000 + i)
        stack.socket.terminals[term.addr] = term
        term.login(2130100 + i + len(stack.gw.sessions) * 1000)
        terms.append(term)
    return terms


def test_cap_on_sessions_per_ip():
    stack = Stack(settings=OdtpSettings(max_sessions_per_ip=2))
    terms = _login_many(stack, 3)
    assert [bool(t.got(odtp.KEEP_ALIVE)) for t in terms] == [True, True, False]
    other = _login_many(stack, 1, ip="203.0.113.9")
    assert other[0].got(odtp.KEEP_ALIVE)


def test_cap_on_total_sessions():
    stack = Stack(settings=OdtpSettings(max_sessions=2))
    a = _login_many(stack, 1, ip="203.0.113.1") + _login_many(stack, 1, ip="203.0.113.2")
    c = _login_many(stack, 1, ip="203.0.113.3")
    assert all(t.got(odtp.KEEP_ALIVE) for t in a) and not c[0].inbox and len(stack.gw.sessions) == 2


def test_cap_on_logins_per_minute(caplog):
    stack = Stack(settings=OdtpSettings(max_logins_per_minute=2, max_sessions_per_ip=100))
    with caplog.at_level(logging.WARNING):
        terms = _login_many(stack, 5)
    assert [bool(t.got(odtp.KEEP_ALIVE)) for t in terms] == [True, True, False, False, False]
    refusals = [r for r in caplog.records if "refused" in r.getMessage()]
    assert len(refusals) == 1 and "logins per minute" in refusals[0].getMessage(), "one log line a minute"
    stack.advance(61.0)
    assert _login_many(stack, 1)[0].got(odtp.KEEP_ALIVE)


def test_junk_does_not_spend_the_login_cap():
    stack = Stack(settings=OdtpSettings(max_logins_per_minute=2, max_sessions_per_ip=100))
    for i in range(60):  # spoofed datagrams: no valid keep-alive, or not an Open DMR Terminal
        junk = stack.terminal(52000 + i)
        junk.send(odtp.KEEP_ALIVE, b"\x01" if i % 2 else struct.pack("<IB", TERMINAL_ID, 0x10))
    assert not stack.gw.sessions and stack.net.sent == []
    assert [bool(t.got(odtp.KEEP_ALIVE)) for t in _login_many(stack, 3)] == [True, True, False]



def test_an_id_too_big_for_a_dmr_id_opens_no_link():
    stack = Stack(settings=OdtpSettings(max_logins_per_minute=2, max_sessions_per_ip=100))
    for i, number in enumerate((0x1000000, 99_999_999)):  # 8 digits, over 24 bits
        stack.terminal(53000 + i).send(odtp.KEEP_ALIVE, struct.pack("<IB", number, odtp.SERVICE_OPEN_TERMINAL))
    stack.advance(120)
    stack.gw.tick()
    assert not stack.gw.sessions and not stack.net.links and stack.net.sent == []
    assert [bool(t.got(odtp.KEEP_ALIVE)) for t in _login_many(stack, 3)] == [True, True, False]

def test_callsign_file_looks_up_without_loading(tmp_path):
    compact = tmp_path / "compact.json"
    compact.write_text('{"count":3,"results":[{"id":2130035,"callsign":"C31AG","fname":"A"},'
                       '{"id":21300351,"callsign":"WRONG"},{"id":2140001,"callsign":"EA3XYZ"}]}')
    spaced = tmp_path / "spaced.json"
    spaced.write_text('{"results": [{"id": 2130035, "callsign": "C31AG"}]}')
    for path in (compact, spaced):
        assert CallsignFile(str(path))(2130035) == "C31AG"
    lookup = CallsignFile(str(compact))
    assert lookup(213003) == "" and lookup(2130035) == "C31AG"  # a prefix is not an ID
    compact.write_text('{"results":[{"id":213003,"callsign":"NEW"}]}')
    assert lookup(213003) == "", "an ID not in the file is not looked up again"
    compact.unlink()
    assert lookup(2130035) == "C31AG", "found callsigns stay cached"
    later = CallsignFile(str(tmp_path / "later.json"))
    assert later(2130035) == ""
    (tmp_path / "later.json").write_text('{"results":[{"id":2130035,"callsign":"C31AG"}]}')
    assert later(2130035) == "C31AG", "a missing file is looked at again"


# ── the HBP status-probe ID: a challenge proves the gateway and its MASTER are up ──

PROBE = odtp.STATUS_PROBE_ID.to_bytes(4, "big")


def _probe(stack, port=54000):
    probe = stack.terminal(port)
    probe.send(odtp.KEEP_ALIVE, struct.pack("<IB", odtp.STATUS_PROBE_ID, odtp.SERVICE_OPEN_TERMINAL) + b"status-probe")
    return probe


def test_the_status_probe_gets_the_challenge_and_never_logs_in(caplog):
    stack = Stack()
    with caplog.at_level(logging.INFO):
        probe = _probe(stack)
    assert [t for t, _ in probe.inbox] == [odtp.CHALLENGE]
    assert not stack.gw.sessions and not stack.net.links, "nothing left open in the gateway"
    assert stack.net.peer(PROBE)["CONNECTION"] == "CHALLENGE_SENT"
    assert [r.getMessage() for r in caplog.records if "dropped" in r.getMessage()] == [
        f"(ODTP) terminal {odtp.STATUS_PROBE_ID}/? 198.51.100.7:54000 dropped: status probe answered"
    ]

    salt = probe.got(odtp.CHALLENGE)[0]
    probe.send(odtp.AUTHENTICATION, hashlib.sha256(salt + PASSWORD).digest())
    assert [t for t, _ in probe.inbox] == [odtp.CHALLENGE]
    assert stack.net.peer(PROBE)["CONNECTION"] == "CHALLENGE_SENT", "the right password does not log it in"


def test_a_refused_status_probe_gets_a_close_and_a_refused_terminal_still_silence():
    stack = Stack()
    stack.net.master._config["MAX_PEERS"] = 0  # the MASTER refuses every login
    probe = _probe(stack)
    assert [t for t, _ in probe.inbox] == [odtp.CLOSE] and not stack.gw.sessions

    term = stack.terminal(50001)
    term.login()
    assert not term.inbox and not stack.gw.sessions

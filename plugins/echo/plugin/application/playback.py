# ADN DMR Peer Server plugin - echo playback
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

"""Plays one recording back to its caller, paced on the reactor."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from random import randint
from typing import Any

from adn_server.domain import bytes_3, bytes_4
from adn_server.domain.dmr.frames import DmrdStream, voice_bits

from ..domain.recording import Recording

# Slightly ahead of the 60 ms on air, like the server's prompts, so the hotspot never runs dry.
FRAME_INTERVAL_S = 0.058
HEADERS = 3


def reply_frames(call: Any, recording: Recording) -> Iterator[bytes]:
    """The over as a private call from the called ID: new header and embedded LC, same voice."""
    stream = DmrdStream(
        bytes_3(call.dst_id), bytes_3(call.src_id), bytes_4(call.peer_id), call.slot - 1,
        bytes_4(randint(1, 0xFFFFFFFF)), private=True,
    )
    for _ in range(HEADERS):
        yield stream.header()
    for n in range(len(recording)):
        voice = voice_bits(recording.burst(n))
        yield stream.burst(n, voice[:108], voice[108:])
    yield stream.terminator()


class Playback:
    def __init__(
        self,
        call: Any,
        recording: Recording,
        delay_s: float,
        call_later: Callable[..., Any],
        on_done: Callable[[Any], None],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._call = call
        self._frames = reply_frames(call, recording)
        self._call_later = call_later
        self._on_done = on_done
        self._clock = clock
        self._due = clock() + delay_s
        self._timer = call_later(delay_s, self._step)

    def _step(self) -> None:
        frame = next(self._frames, None)
        if frame is None or not self._call.send(frame):
            self._call.close()
            self._on_done(self._call)
            return
        self._due += FRAME_INTERVAL_S
        self._timer = self._call_later(max(0.0, self._due - self._clock()), self._step)

    def cancel(self) -> None:
        if self._timer.active():
            self._timer.cancel()

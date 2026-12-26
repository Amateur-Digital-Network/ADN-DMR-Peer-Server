# ADN DMR Peer Server plugin - echo recording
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

"""One recorded over: only its 33-byte voice bursts."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

BURST_BYTES = 33
BURST_S = 0.06
# A shorter key-up is a mistake, not a test.
MIN_BURSTS = 8


@dataclass(frozen=True)
class EchoSettings:
    max_record_s: float = 60.0
    delay_s: float = 2.0

    @classmethod
    def from_config(cls, config: dict[str, Any]) -> EchoSettings:
        """Limited so that pause plus playback fit in the time the server holds the slot (180 s)."""
        return cls(
            max_record_s=min(120.0, max(1.0, float(config.get("max_record_s", cls.max_record_s)))),
            delay_s=min(10.0, max(0.0, float(config.get("delay_s", cls.delay_s)))),
        )


@dataclass
class Recording:
    max_s: float
    _voice: bytearray = field(default_factory=bytearray)

    def __len__(self) -> int:
        return len(self._voice) // BURST_BYTES

    def add(self, burst: bytes) -> None:
        if len(burst) == BURST_BYTES and (len(self) + 1) * BURST_S <= self.max_s:
            self._voice += burst

    def burst(self, n: int) -> bytes:
        return bytes(self._voice[n * BURST_BYTES:(n + 1) * BURST_BYTES])

    @property
    def worth_playing(self) -> bool:
        return len(self) >= MIN_BURSTS

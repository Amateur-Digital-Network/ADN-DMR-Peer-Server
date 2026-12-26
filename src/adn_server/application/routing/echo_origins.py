# ADN DMR Peer Server - application routing echo origins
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

"""Which hotspot of a MASTER each caller used for a service TG (9990-9999)."""

from __future__ import annotations

# Longer than the wait for a playback plus the playback itself (2 s + a 180 s recording).
_KEEP_S = 300.0


class EchoOrigins:
    """The playback keeps the caller's radio ID, so it is what ties it to the hotspot.

    ``STATUS[slot]`` cannot: the slot is shared by every hotspot of the MASTER, and any
    of them keying up replaces its RX_PEER before or during the playback.
    """

    def __init__(self) -> None:
        self._origins: dict[tuple[int, bytes], tuple[bytes, float]] = {}

    def note(self, tgid: int, rf_src: bytes, peer_id: bytes, now: float) -> None:
        key = (tgid, rf_src)
        if key not in self._origins:
            for old in [k for k, (_peer, at) in self._origins.items() if now - at > _KEEP_S]:
                del self._origins[old]
        self._origins[key] = (peer_id, now)

    def peer_for(self, tgid: int, rf_src: bytes) -> bytes | None:
        origin = self._origins.get((tgid, rf_src))
        return origin[0] if origin else None

# ADN DMR Peer Server - encrypted voice calls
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

"""``DROP_ENCRYPTED``: keep encrypted voice from entering through a MASTER or PEER.

Whoever has no key hears noise, on every hotspot of the talkgroup. The server never
decrypts anything: a call says it is encrypted in the clear, in two places:

- the voice LC header: the privacy bit of the service options (ETSI TS 102 361-2,
  7.2.1). Motorola and Hytera calls carry it at the same place under their own FID;
- a PI header (TS 102 361-1), sent after it with the algorithm and key IDs.

``true`` drops the call, ``log`` writes one line per call and lets it through,
``false`` (default) looks at nothing.
"""

from __future__ import annotations

from typing import Any

from ...domain import HBPF_DATA_SYNC, HBPF_SLT_VHEAD
from ...domain.dmr import decode

ENCRYPTED_OFF = "off"
ENCRYPTED_LOG = "log"
ENCRYPTED_DROP = "drop"

# Data type of a PI header burst (TS 102 361-1, 9.3.6)
SLT_PI_HEADER = 0x0

_FLCO_VOICE = (0x00, 0x03)  # group, unit to unit
_FID_VOICE = (0x00, 0x10, 0x68)  # standard, Motorola, Hytera: same LC layout
_OPTION_PRIVACY = 0x40

# Streams remembered per system: calls live at once, on a MASTER with many hotspots
_MAX_STREAMS = 256


def drop_encrypted_mode(sys_cfg: dict[str, Any] | None) -> str:
    """``DROP_ENCRYPTED`` of a system: off unless set to ``true`` or ``log``."""
    value = (sys_cfg or {}).get("DROP_ENCRYPTED", False)
    if value is True:
        return ENCRYPTED_DROP
    if value == ENCRYPTED_LOG:
        return ENCRYPTED_LOG
    return ENCRYPTED_OFF


def lc_is_encrypted(lc: bytes) -> bool:
    """Whether a voice LC (FLCO, FID, service options, ...) announces an encrypted call."""
    return (
        len(lc) >= 3
        and lc[0] & 0x3F in _FLCO_VOICE
        and lc[1] in _FID_VOICE
        and bool(lc[2] & _OPTION_PRIVACY)
    )


class EncryptedCalls:
    """The encrypted streams entering through one system."""

    def __init__(self, sys_cfg: dict[str, Any] | None = None) -> None:
        self._streams: dict[bytes, None] = {}
        self.configure(sys_cfg)

    def configure(self, sys_cfg: dict[str, Any] | None) -> None:
        """Read the mode again (start, SIGHUP). Off forgets the streams."""
        self.mode = drop_encrypted_mode(sys_cfg)
        if self.mode == ENCRYPTED_OFF:
            self._streams.clear()

    def check(self, stream_id: bytes, frame_type: int, dtype_vseq: int, dmrpkt: bytes) -> tuple[bool, bool]:
        """``(encrypted, first)`` for a voice frame; ``first`` once per stream, to log it."""
        if frame_type == HBPF_DATA_SYNC and dtype_vseq in (HBPF_SLT_VHEAD, SLT_PI_HEADER):
            if dtype_vseq == SLT_PI_HEADER or self._head_is_encrypted(dmrpkt):
                if stream_id in self._streams:
                    return True, False
                if len(self._streams) >= _MAX_STREAMS:
                    self._streams.pop(next(iter(self._streams)))
                self._streams[stream_id] = None
                return True, True
        return stream_id in self._streams, False

    @staticmethod
    def _head_is_encrypted(dmrpkt: bytes) -> bool:
        if len(dmrpkt) < 33:
            return False
        try:
            return lc_is_encrypted(decode.voice_head_term(dmrpkt)["LC"])
        except Exception:  # a damaged header says nothing; the PI header may
            return False

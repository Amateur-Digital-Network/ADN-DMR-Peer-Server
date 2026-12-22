# ADN DMR Peer Server plugin - echo adapter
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

"""ServerPlugin adapter: records private calls and plays them back to the same hotspot and slot."""

from __future__ import annotations

import logging
from typing import Any

from adn_server.application.plugins.domain.events import (
    ServiceCallEnd,
    ServiceCallEndReason,
    ServiceCallFrame,
    ServiceCallStart,
)

from ..domain.recording import EchoSettings, Recording
from .playback import Playback

logger = logging.getLogger(__name__)


class EchoPlugin:
    name = "echo"
    events = ()  # the server hands it its own calls; nothing else is of interest

    def __init__(self) -> None:
        self._settings = EchoSettings()
        self._call_later: Any = None
        self._recordings: dict[Any, Recording] = {}
        self._playbacks: dict[Any, Playback] = {}

    def on_load(self, bus: Any, config: dict[str, Any], server_ctx: Any) -> None:
        del bus
        self._settings = EchoSettings.from_config(config)
        self._call_later = server_ctx.call_later

    def on_reload(self, config: dict[str, Any]) -> None:
        self._settings = EchoSettings.from_config(config)

    def on_event(self, event: object) -> None:
        if isinstance(event, ServiceCallFrame):
            self._recordings[event.call].add(event.dmrpkt)
        elif isinstance(event, ServiceCallStart):
            self._recordings[event.call] = Recording(self._settings.max_record_s)
        elif isinstance(event, ServiceCallEnd):
            if event.reason is ServiceCallEndReason.CANCELLED:
                self._forget(event.call)
            else:
                self._play(event.call)

    def on_shutdown(self) -> None:
        for call in list(self._playbacks):
            self._forget(call)
        self._recordings.clear()

    def _play(self, call: Any) -> None:
        recording = self._recordings.pop(call)
        if not recording.worth_playing:
            call.close()
            return
        logger.info(
            "(ECHO) %s peer %s TS%s: playing back %d bursts to %s",
            call.system, call.peer_id, call.slot, len(recording), call.src_id,
        )
        self._playbacks[call] = Playback(
            call, recording, self._settings.delay_s, self._call_later, self._forget,
        )

    def _forget(self, call: Any) -> None:
        self._recordings.pop(call, None)
        playback = self._playbacks.pop(call, None)
        if playback is not None:
            playback.cancel()

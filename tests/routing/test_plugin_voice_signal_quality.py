# ADN DMR Peer Server - tests plugin voice BER and RSSI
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

"""Voice plugins get the BER and RSSI each frame came with, whatever its source."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest
from tests.harness.deterministic import (
    DeterministicScenario,
    PacketSpec,
    active_routing_table,
    add_openbridge_system,
    minimal_config,
)

from adn_server.application.plugins.application.bus import PluginBus
from adn_server.application.plugins.application.voice_bridge import VoicePluginBridge
from adn_server.application.plugins.domain.events import VoiceCallFrame
from adn_server.domain import bytes_4

TG = 730500
BER, RSSI = 2, 47


@pytest.mark.parametrize("source", ["hotspot", "openbridge"])
def test_group_frames_carry_their_ber_and_rssi(source: str) -> None:
    config = minimal_config(("MASTER-A", "MASTER-B"))
    add_openbridge_system(config, "OBP-1")
    sc = DeterministicScenario(
        config=config,
        routing_table=active_routing_table(TG, (("OBP-1", 1), ("MASTER-A", 2), ("MASTER-B", 2))),
    )
    events: list[Any] = []
    bus = PluginBus()
    bus.subscribe(events.append)
    sc.routing._voice_plugin_bridge = VoicePluginBridge(bus, sc.config)
    base = PacketSpec(dst_id=TG, slot=1 if source == "openbridge" else 2)

    for spec in (sc.voice_head_spec(base), sc.voice_burst_spec(base, seq=1, dtype_vseq=1)):
        if source == "hotspot":
            sc.inject_hbp("MASTER-A", replace(spec, ber=bytes([BER]), rssi=bytes([RSSI])))
        else:  # an OpenBridge packet has other fields where a hotspot's has its BER and RSSI
            args = replace(spec, ber=b"\xaa", rssi=b"\xbb").decoded_hbp_args()
            sc.routing.dmrd_received(
                "OBP-1", obp_use_parsed=True, obp_source_server=bytes_4(9990),
                obp_ber=bytes([BER]), obp_rssi=bytes([RSSI]), **args,
            )

    frames = [(e.context.ber, e.context.rssi) for e in events if isinstance(e, VoiceCallFrame)]
    assert frames == [(BER, RSSI)]

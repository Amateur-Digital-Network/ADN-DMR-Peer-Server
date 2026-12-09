# ADN DMR Peer Server - tests: a slot's stale RX leg does not make a TG busy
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

"""A slot that only transmits our stream must not make our TG busy through stale RX fields."""

from __future__ import annotations

from tests.harness.assertions import assert_inject_ok
from tests.harness.deterministic import DeterministicScenario, PacketSpec, active_routing_table

from adn_server.application.routing.helpers import (
    tg_has_active_conversation,
)
from adn_server.domain import bytes_3, bytes_4
from adn_server.domain.hbp_protocol import HBPF_SLT_VHEAD

OURS = 0x70707070
OUR_SRC = 2222222


def _stale_rx_live_tx(slot: dict, t0: float, tx_stream: int, tx_src: int) -> None:
    """RX: an old stream on TG 91 with no terminator. TX: a live leg on TG 91."""
    slot.update(
        {
            "RX_STREAM_ID": bytes_4(0x80808080),
            "RX_TYPE": HBPF_SLT_VHEAD,
            "RX_RFS": bytes_3(1111111),
            "RX_TGID": bytes_3(91),
            "RX_TIME": t0 - 600.0,
            "RX_START": t0 - 601.0,
            "TX_STREAM_ID": bytes_4(tx_stream),
            "TX_TYPE": HBPF_SLT_VHEAD,
            "TX_RFS": bytes_3(tx_src),
            "TX_TGID": bytes_3(91),
            "TX_TIME": t0,
        }
    )


def _busy(scenario: DeterministicScenario, t0: float, rf_src: int = OUR_SRC) -> bool:
    return tg_has_active_conversation(
        scenario.protocols, scenario.config["SYSTEMS"], bytes_3(91), bytes_4(OURS), bytes_3(rf_src), t0 + 0.1,
    )


def test_own_tx_leg_with_stale_rx_is_not_busy() -> None:
    bridges = active_routing_table(91, (("MASTER-A", 2), ("MASTER-B", 2)))
    scenario = DeterministicScenario(routing_table=bridges)
    t0 = scenario.clock.time()
    _stale_rx_live_tx(scenario.protocols["MASTER-B"].STATUS[2], t0, OURS, OUR_SRC)

    assert not _busy(scenario, t0)


def test_other_callers_live_tx_leg_is_still_busy() -> None:
    bridges = active_routing_table(91, (("MASTER-A", 2), ("MASTER-B", 2)))
    scenario = DeterministicScenario(routing_table=bridges)
    t0 = scenario.clock.time()
    _stale_rx_live_tx(scenario.protocols["MASTER-B"].STATUS[2], t0, 0x60606060, 3333333)

    assert _busy(scenario, t0)


def test_own_stream_with_unknown_source_is_not_busy() -> None:
    """Our stream with rf_src 0 (or another source) is only recognised by its stream ID."""
    bridges = active_routing_table(91, (("MASTER-A", 2), ("MASTER-B", 2)))
    scenario = DeterministicScenario(routing_table=bridges)
    t0 = scenario.clock.time()
    _stale_rx_live_tx(scenario.protocols["MASTER-B"].STATUS[2], t0, OURS, OUR_SRC)

    assert not _busy(scenario, t0, rf_src=0)
    assert not _busy(scenario, t0, rf_src=4444444)


def test_own_stream_re_entering_is_forwarded_not_suppressed() -> None:
    """The same stream comes through the new-stream path again (another peer's packets
    moved the source slot's RX_STREAM_ID) while a target slot carries it out."""
    bridges = active_routing_table(91, (("MASTER-A", 2), ("MASTER-B", 2)))
    scenario = DeterministicScenario(routing_table=bridges)
    t0 = scenario.clock.time()
    base = PacketSpec(dst_id=91, stream_id=OURS, rf_src=OUR_SRC)
    _stale_rx_live_tx(scenario.protocols["MASTER-B"].STATUS[2], t0, OURS, OUR_SRC)

    ok = scenario.inject_hbp(
        "MASTER-A",
        DeterministicScenario.voice_burst_spec(base, seq=5, dtype_vseq=1),
        ingress_pkt_time=t0 + 0.1,
    )

    assert_inject_ok(ok)
    assert not scenario.protocols["MASTER-A"].STATUS[2].get("_suppress_uplink")

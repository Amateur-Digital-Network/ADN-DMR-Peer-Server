# ADN DMR Peer Server - tests rate check after a silent stream resumes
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

"""A silently activated stream that resumes is not dropped by the rate check."""

from __future__ import annotations

import pytest
from tests.harness.deterministic import DeterministicScenario, PacketSpec, active_routing_table

from adn_server.domain import bytes_3, bytes_4
from adn_server.domain.hbp_protocol import HBPF_SLT_VHEAD

OTHER = bytes_4(0x80808080)


@pytest.mark.parametrize("muted_s", [0.5, 3.0, 10.0])
def test_a_resumed_stream_is_forwarded_whole(muted_s: float) -> None:
    scenario = DeterministicScenario(
        routing_table=active_routing_table(91, (("MASTER-A", 2), ("MASTER-B", 2)))
    )
    t = scenario.clock.time()
    slot = scenario.protocols["MASTER-A"].STATUS[2]
    slot.update({
        "RX_STREAM_ID": OTHER, "RX_TYPE": HBPF_SLT_VHEAD, "RX_RFS": bytes_3(1111111),
        "RX_TGID": bytes_3(91), "RX_TIME": t, "RX_START": t,
        "RX_STREAMS": {OTHER: [bytes_4(1), bytes_3(1111111), bytes_3(91), t, t]},
    })
    base = PacketSpec(dst_id=91, stream_id=0x70707070, rf_src=2222222)
    seq = 0

    def burst() -> None:
        nonlocal t, seq
        t += 0.06
        seq += 1
        spec = DeterministicScenario.voice_burst_spec(base, seq=seq, dtype_vseq=seq % 6)
        scenario.inject_hbp("MASTER-A", spec, ingress_pkt_time=t)

    t += 0.2
    scenario.inject_hbp("MASTER-A", DeterministicScenario.voice_head_spec(base), ingress_pkt_time=t)
    for _ in range(int(muted_s / 0.06)):
        slot["RX_STREAMS"][OTHER][4] = t  # the other caller is still talking
        burst()
    assert slot.get("_suppress_uplink") is True
    assert not scenario.capture.for_system("MASTER-B")

    del slot["RX_STREAMS"][OTHER]  # the other caller ended
    t += 1.0
    for _ in range(50):
        burst()

    assert len(scenario.capture.for_system("MASTER-B")) == 50

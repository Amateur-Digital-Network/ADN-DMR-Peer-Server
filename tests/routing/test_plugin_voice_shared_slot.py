# ADN DMR Peer Server - tests routing test_plugin_voice_shared_slot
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

"""Plugin voice while hotspots of the same MASTER talk on the same slot, through the real HBP ingress."""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest
from tests.harness.deterministic import (
    DeterministicScenario,
    PacketSpec,
    active_routing_table,
    add_openbridge_system,
    minimal_config,
    patch_routing_wall_time,
)
from tests.support.hbp_repeat_stack import RecordingTransport

from adn_server.application.plugins.application.ingress import PluginIngress
from adn_server.domain import bytes_4
from adn_server.infrastructure.acl_router import InMemoryAclRouter
from adn_server.infrastructure.config_normalizer import ensure_system_runtime_config
from adn_server.infrastructure.twisted_adapters.udp_hbp import HBPProtocol

PLUGIN_TG, OTHER_TG = 730500, 310905
PLUGIN, PLUGIN_2, HOTSPOT, MESH = 0x0A0A0A0A, 0x0E0E0E0E, 0x0B0B0B0B, 0x0C0C0C0C
CALLER, LISTENER = 730039101, 730039102
ADDR = {CALLER: ("10.0.0.1", 5000), LISTENER: ("10.0.0.2", 5000)}
FRAME_S = 0.06


@dataclass
class Rig:
    sc: DeterministicScenario
    hbp: HBPProtocol
    ingress: PluginIngress
    accepted: dict[int, list[bool]] = field(default_factory=dict)

    def play(self, *tracks: tuple[str, int, list[PacketSpec]]) -> None:
        """Interleave (source, first frame, specs); a plugin gives up on its first refused frame."""
        with patch_routing_wall_time(self.sc.clock):
            for tick in range(max(start + len(specs) for _, start, specs in tracks)):
                self.sc.clock.advance(FRAME_S)
                for source, start, specs in tracks:
                    if start <= tick < start + len(specs):
                        self._send(source, specs[tick - start])

    def _send(self, source: str, spec: PacketSpec) -> None:
        if source == "hotspot":
            self.hbp.datagramReceived(spec.data(), ADDR[spec.peer_id])
        elif source == "mesh":
            self.sc.inject_obp("OBP-1", spec)
        else:
            done = self.accepted.setdefault(spec.stream_id, [])
            if False not in done:
                done.append(self.ingress.deliver(spec.data(), source))

    def forwarded(self, stream: int) -> list[int]:
        return [p.packet[4] for p in self.sc.capture.for_system("OBP-1") if p.packet[16:20] == bytes_4(stream)]

    def heard_by_listener(self, stream: int) -> int:
        return sum(p[16:20] == bytes_4(stream) for p in self.hbp.transport.for_addr(ADDR[LISTENER]))

    def events(self, prefix: str, stream: int) -> list[list[str]]:
        rows = (e.split(",") for e in self.sc.report_factory.events if e.startswith(prefix))
        return [row for row in rows if row[4] == str(stream)]


@pytest.fixture
def rig() -> Rig:
    config = minimal_config(("MASTER-A", "MASTER-B"))
    add_openbridge_system(config, "OBP-1")
    config["PROXY"] = {"TARGET_SYSTEM": "MASTER-A"}
    config["SYSTEMS"]["MASTER-A"].update(MAX_PEERS=8, SINGLE_MODE=False)
    ensure_system_runtime_config(config)
    table = active_routing_table(PLUGIN_TG, (("OBP-1", 1), ("MASTER-A", 2), ("MASTER-B", 2)), timeout_minutes=10**7)
    table |= active_routing_table(OTHER_TG, (("OBP-1", 1), ("MASTER-A", 2), ("MASTER-B", 1)), timeout_minutes=10**7)
    sc = DeterministicScenario(config=config, routing_table=table, enable_reporting=True)
    hbp = HBPProtocol("MASTER-A", sc.config, router=InMemoryAclRouter(), dmrd_received=sc.routing.dmrd_received)
    hbp.transport = RecordingTransport()  # type: ignore[assignment]
    sc.protocols["MASTER-A"] = hbp
    for peer_id, tg in ((CALLER, OTHER_TG), (LISTENER, PLUGIN_TG)):
        hbp._peers[bytes_4(peer_id)] = {
            "CONNECTION": "YES", "CONNECTED": sc.clock.time(), "LAST_PING": sc.clock.time(),
            "SOCKADDR": ADDR[peer_id], "CALLSIGN": b"TEST", "RADIO_ID": str(peer_id), "OPTIONS": b"TS2=%d;" % tg,
        }
    sc.config["SYSTEMS"]["MASTER-A"]["PEERS"] = hbp._peers
    hbp._refresh_connected_peer_count()
    hbp._mark_downlink_index_dirty()
    ingress = PluginIngress(
        sc.routing, sc.config, lambda: sc.protocols, lambda _system, pkt: hbp.send_system(pkt), clock=sc.clock.time
    )
    return Rig(sc, hbp, ingress)


def _over(stream: int, tg: int, bursts: int, *, rf_src: int = 1000001, call_type: str = "group") -> list[PacketSpec]:
    base = PacketSpec(peer_id=CALLER, rf_src=rf_src, dst_id=tg, slot=2, stream_id=stream, call_type=call_type)
    voice = [DeterministicScenario.voice_burst_spec(base, seq=n + 1, dtype_vseq=n % 6) for n in range(bursts)]
    return [DeterministicScenario.voice_head_spec(base), *voice, DeterministicScenario.voice_term_spec(base, seq=bursts + 1)]


def test_a_call_on_another_tg_and_the_plugin_both_get_through_whole(rig: Rig) -> None:
    rig.play(("beacon", 0, _over(PLUGIN, PLUGIN_TG, 40)), ("hotspot", 10, _over(HOTSPOT, OTHER_TG, 15, rf_src=7300391)))
    assert rig.accepted[PLUGIN] == [True] * 42
    assert rig.forwarded(PLUGIN) == list(range(42))
    assert rig.heard_by_listener(PLUGIN) == 42
    assert rig.forwarded(HOTSPOT) == list(range(17))


def test_each_stream_is_reported_as_one_call(rig: Rig) -> None:
    """The plugin ends inside the hotspot's call: one START per target, and its own duration."""
    rig.play(("beacon", 0, _over(PLUGIN, PLUGIN_TG, 28)), ("hotspot", 10, _over(HOTSPOT, OTHER_TG, 40, rf_src=7300391)))
    for stream in (PLUGIN, HOTSPOT):
        assert len(rig.events("GROUP VOICE,START,TX,MASTER-B", stream)) == 1
    for leg in ("RX,MASTER-A", "TX,MASTER-B"):
        assert [row[9] for row in rig.events(f"GROUP VOICE,END,{leg}", PLUGIN)] == ["1.74"]
    assert [row[9] for row in rig.events("GROUP VOICE,END,RX,MASTER-A", HOTSPOT)] == ["2.46"]


def test_a_call_on_the_plugins_tg_stops_it(rig: Rig) -> None:
    rig.play(("beacon", 0, _over(PLUGIN, PLUGIN_TG, 40)), ("hotspot", 10, _over(HOTSPOT, PLUGIN_TG, 15, rf_src=7300391)))
    assert rig.accepted[PLUGIN] == [True] * 11 + [False]
    assert rig.forwarded(HOTSPOT)[-10:] == list(range(7, 17))  # its uplink opens once the plugin is quiet


def test_a_call_on_the_plugins_tg_stops_it_behind_another_call(rig: Rig) -> None:
    """The row holds the last frame received; the call on the plugin's TG is only in RX_STREAMS."""
    same_tg = _over(HOTSPOT, PLUGIN_TG, 3, rf_src=7300391)[:2]
    rig.play(("hotspot", 0, same_tg), ("hotspot", 1, _over(HOTSPOT + 1, OTHER_TG, 20, rf_src=7300392)), ("beacon", 2, _over(PLUGIN, PLUGIN_TG, 5)))
    assert rig.accepted[PLUGIN] == [False]


def test_a_private_call_does_not_stop_the_plugin(rig: Rig) -> None:
    rig.play(("beacon", 0, _over(PLUGIN, PLUGIN_TG, 40)), ("hotspot", 10, _over(HOTSPOT, 7300399, 15, rf_src=7300391, call_type="unit")))
    assert rig.accepted[PLUGIN] == [True] * 42


def test_a_hotspot_joining_a_live_qso_neither_stops_the_plugin_nor_leaks_into_the_qso(rig: Rig) -> None:
    rig.play(
        ("mesh", 0, _over(MESH, OTHER_TG, 60, rf_src=3340001)),
        ("beacon", 2, _over(PLUGIN, PLUGIN_TG, 40)),
        ("hotspot", 12, _over(HOTSPOT, OTHER_TG, 15, rf_src=7300391)),
    )
    assert rig.forwarded(PLUGIN) == list(range(42))
    assert rig.forwarded(HOTSPOT) == []
    assert len(rig.events("GROUP VOICE,START,RX,MASTER-A", PLUGIN)) == 1
    assert [row[9] for row in rig.events("GROUP VOICE,END,RX,MASTER-A", PLUGIN)] == ["2.46"]


@pytest.mark.parametrize("second_tg", [214, PLUGIN_TG])
def test_a_second_plugin_stream_is_refused_also_during_a_hotspot_call(rig: Rig, second_tg: int) -> None:
    rig.play(
        ("hotspot", 0, _over(HOTSPOT, OTHER_TG, 60, rf_src=7300391)),
        ("beacon", 3, _over(PLUGIN, PLUGIN_TG, 30)),
        ("other", 10, _over(PLUGIN_2, second_tg, 30, rf_src=1000002)),
    )
    assert rig.accepted[PLUGIN] == [True] * 32
    assert rig.accepted[PLUGIN_2] == [False]


def test_a_routing_error_leaves_the_hotspots_row_as_it_was(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    beacon = _over(PLUGIN, PLUGIN_TG, 5)
    rig.play(("beacon", 0, beacon[:2]), ("hotspot", 1, _over(HOTSPOT, OTHER_TG, 5, rf_src=7300391)[:4]))
    before = dict(rig.hbp.STATUS[2])
    monkeypatch.setattr(rig.ingress, "_route", lambda *_a: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        rig.play(("beacon", 0, beacon[2:3]))
    assert rig.hbp.STATUS[2] == before


def test_no_stream_state_is_kept_once_the_plugin_is_off_air(rig: Rig) -> None:
    rig.play(("beacon", 0, _over(PLUGIN, PLUGIN_TG, 5)))
    assert rig.ingress._rows == {}

# ADN DMR Peer Server - plugin config files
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

"""Which plugins load with and without a local config.yaml."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import yaml

from adn_server.application.plugins.application.bus import PluginBus
from adn_server.application.plugins.application.context import ServerContext
from adn_server.application.plugins.application.manager import PluginManager

PLUGINS = Path(__file__).parents[2] / "plugins"
ITEM = {"ENABLED": True, "FILE": "clip", "TG": 213, "MODE": "interval", "INTERVAL": 60, "LANGUAGE": "es_ES"}


def _as_cloned(root: Path, *names: str) -> None:
    for name in names:
        shutil.copytree(
            PLUGINS / name, root / "plugins" / name, ignore=shutil.ignore_patterns("config.yaml", "__pycache__", "tests"),
        )


def _manager(root: Path) -> tuple[PluginManager, dict[str, Any], list[float]]:
    config: dict[str, Any] = {"VOICE": {"ANNOUNCEMENTS": [ITEM]}, "GLOBAL": {"SERVER_ID": 1}}
    delays: list[float] = []
    ctx = ServerContext(
        config=config, project_root=str(root), defer_to_thread=lambda *_a: None,
        call_from_reactor=lambda *_a: None, call_later=lambda delay, *_a: delays.append(delay),
    )

    class _Sender:
        def __call__(self, _pkt: bytes) -> bool:
            return True

        def voice_slot_for_tg(self, _tg: int) -> int:
            return 2

    return PluginManager(PluginBus(), ctx, root, sender_factory=lambda _name: _Sender()), config, delays


def test_a_clone_without_local_configs_keeps_its_announcements_and_nothing_else(tmp_path: Path) -> None:
    _as_cloned(tmp_path, "voice-announcements", "echo", "example")
    manager, config, delays = _manager(tmp_path)
    manager.discover_and_load(config)
    assert manager.loaded_names() == ["voice-announcements"]
    assert 60 in delays  # the announcement is scheduled
    assert 15 in delays  # and adn-voice.yaml is followed at the usual pace


def test_losing_config_yaml_on_an_update_does_not_stop_them(tmp_path: Path) -> None:
    _as_cloned(tmp_path, "voice-announcements")
    local = tmp_path / "plugins" / "voice-announcements" / "config.yaml"
    local.write_text("enabled: true\ntg_quiet_s: 3\n")
    manager, config, _delays = _manager(tmp_path)
    manager.discover_and_load(config)
    local.unlink()
    manager.rescan(config)
    assert manager.loaded_names() == ["voice-announcements"]


def test_config_yaml_still_turns_them_off(tmp_path: Path) -> None:
    _as_cloned(tmp_path, "voice-announcements")
    (tmp_path / "plugins" / "voice-announcements" / "config.yaml").write_text("enabled: false\n")
    manager, config, _delays = _manager(tmp_path)
    manager.discover_and_load(config)
    assert manager.loaded_names() == []


def test_the_template_states_the_values_used_without_it(tmp_path: Path) -> None:
    template = yaml.safe_load((PLUGINS / "voice-announcements" / "config.example.yaml").read_text())
    _as_cloned(tmp_path, "voice-announcements")
    manager, config, _delays = _manager(tmp_path)
    (plugin,) = manager.discover_and_load(config)
    assert template == {"enabled": True, "reconcile_s": plugin._reconcile_s, "tg_quiet_s": plugin._tg_quiet_s}

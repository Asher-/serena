"""Route tests of the JetBrains backend's IDE launch, run against fakes only."""

from types import SimpleNamespace
from typing import Any

import pytest

from serena.jetbrains import launch_coordinator
from serena.jetbrains.jetbrains_backend import JetBrainsLanguageBackend


def _agent(project: object, launch_command: object) -> Any:
    config = SimpleNamespace(jetbrains_launch_command=launch_command)
    return SimpleNamespace(get_active_project_or_raise=lambda: project, serena_config=config)


def _record_launches(monkeypatch: pytest.MonkeyPatch) -> list[tuple[object, object]]:
    launched: list[tuple[object, object]] = []
    monkeypatch.setattr(launch_coordinator, "launch_plugin_server", lambda project, command: launched.append((project, command)))
    return launched


def test_a_configured_jetbrains_launch_command_launches_the_active_project(monkeypatch: pytest.MonkeyPatch) -> None:
    launched = _record_launches(monkeypatch)
    project = object()
    JetBrainsLanguageBackend._init_project_ide_launch(object.__new__(JetBrainsLanguageBackend), _agent(project, "idea"))
    assert launched == [(project, "idea")]


def test_no_configured_jetbrains_launch_command_launches_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    launched = _record_launches(monkeypatch)
    JetBrainsLanguageBackend._init_project_ide_launch(object.__new__(JetBrainsLanguageBackend), _agent(object(), None))
    assert launched == []


def test_a_configured_jetbrains_launch_command_reaches_the_launchers_for_an_unserved_project(monkeypatch: pytest.MonkeyPatch) -> None:
    launched: list[tuple[object, str]] = []
    monkeypatch.setattr(launch_coordinator, "find_plugin_server", lambda project: None)
    monkeypatch.setattr(launch_coordinator.PluginServerLaunchers, "launch", lambda command, root: launched.append((command, root)))
    project = SimpleNamespace(project_root="/p")
    JetBrainsLanguageBackend._init_project_ide_launch(object.__new__(JetBrainsLanguageBackend), _agent(project, "idea"))
    assert launched == [(launch_coordinator._IdeLaunchCommand("idea"), "/p")]

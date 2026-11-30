"""Route tests of the Oraios JVM backend's IDE launch, run against fakes only."""

from types import SimpleNamespace
from typing import Any

import pytest

from serena.jetbrains import launch_coordinator
from serena.olb.olb_jvm_backend import OraiosJVMLanguageBackend


def _agent(project: object, launch_command: object) -> Any:
    config = SimpleNamespace(jetbrains_launch_command=launch_command)
    return SimpleNamespace(get_active_project_or_raise=lambda: project, serena_config=config)


def _record_launches(monkeypatch: pytest.MonkeyPatch) -> list[tuple[object, object]]:
    launched: list[tuple[object, object]] = []
    monkeypatch.setattr(launch_coordinator, "launch_plugin_server", lambda project, command: launched.append((project, command)))
    return launched


def test_the_oraios_jvm_backend_checks_olb_and_launches_the_project_with_olb_start(monkeypatch: pytest.MonkeyPatch) -> None:
    launched = _record_launches(monkeypatch)
    checked: list[bool] = []
    backend = object.__new__(OraiosJVMLanguageBackend)
    monkeypatch.setattr(backend, "_check_olb_installed", lambda: checked.append(True), raising=False)
    project = object()
    backend._init_project_ide_launch(_agent(project, None))
    assert checked == [True]
    assert launched == [(project, ["olb", "start", OraiosJVMLanguageBackend._OLB_LANGUAGE_BACKEND])]


def test_the_oraios_jvm_backend_reaches_the_launchers_with_olb_start_for_an_unserved_project(monkeypatch: pytest.MonkeyPatch) -> None:
    launched: list[tuple[object, str]] = []
    monkeypatch.setattr(launch_coordinator, "find_plugin_server", lambda project: None)
    monkeypatch.setattr(launch_coordinator.PluginServerLaunchers, "launch", lambda command, root: launched.append((command, root)))
    backend = object.__new__(OraiosJVMLanguageBackend)
    monkeypatch.setattr(backend, "_check_olb_installed", lambda: None, raising=False)
    backend._init_project_ide_launch(_agent(SimpleNamespace(project_root="/p"), None))
    command = ["olb", "start", OraiosJVMLanguageBackend._OLB_LANGUAGE_BACKEND]
    assert launched == [(launch_coordinator._IdeLaunchCommand(command), "/p")]

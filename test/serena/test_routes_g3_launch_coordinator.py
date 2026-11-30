"""Route tests of serena.jetbrains.launch_coordinator: the launch decision and the IDE launch command, run against fakes only."""

import subprocess
from types import SimpleNamespace
from typing import Any

import pytest

from serena.jetbrains import launch_coordinator as lc


class _FakeProcess:
    def __init__(self, returncode: int) -> None:
        self.returncode = returncode

    def communicate(self) -> tuple[bytes, bytes]:
        return b"", b"boom"


def _record_popen(monkeypatch: pytest.MonkeyPatch, returncode: int) -> list[Any]:
    calls: list[Any] = []

    def popen(cmd: Any, **kwargs: Any) -> _FakeProcess:
        calls.append((cmd, kwargs))
        return _FakeProcess(returncode)

    monkeypatch.setattr(lc.supervise, "Popen", popen)
    return calls


def test_a_project_no_plugin_server_serves_is_launched_with_its_root(monkeypatch: pytest.MonkeyPatch) -> None:
    launched: list[tuple[Any, str]] = []
    monkeypatch.setattr(lc, "find_plugin_server", lambda project: None)
    monkeypatch.setattr(lc.PluginServerLaunchers, "launch", lambda command, root: launched.append((command, root)))
    lc.launch_plugin_server(SimpleNamespace(project_root="/p"), "idea")  # type: ignore[arg-type]
    assert launched == [(lc._IdeLaunchCommand("idea"), "/p")]


def test_a_project_a_plugin_server_serves_is_not_launched(monkeypatch: pytest.MonkeyPatch) -> None:
    launched: list[Any] = []
    monkeypatch.setattr(lc, "find_plugin_server", lambda project: object())
    monkeypatch.setattr(lc.PluginServerLaunchers, "launch", lambda command, root: launched.append(command))
    lc.launch_plugin_server(SimpleNamespace(project_root="/p"), "idea")  # type: ignore[arg-type]
    assert launched == []


def test_the_identity_of_a_launch_command_is_its_configured_command() -> None:
    assert lc._IdeLaunchCommand(["idea", "--wait"]).identity == "['idea', '--wait']"


def test_a_list_command_runs_with_the_root_appended(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _record_popen(monkeypatch, 0)
    lc._IdeLaunchCommand(["idea", "--wait"]).run("/p")
    assert calls[0][0] == lc.subprocess_util.convert_shell_cmd(["idea", "--wait", "/p"])
    assert calls[0][1] == {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "shell": True}


def test_a_string_command_that_fails_runs_with_the_root_and_logs_the_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    calls = _record_popen(monkeypatch, 1)
    lc._IdeLaunchCommand("idea").run("/p")
    assert calls[0][0] == lc.subprocess_util.convert_shell_cmd(["idea", "/p"])
    assert "Failed to launch JetBrains IDE: boom" in caplog.text

"""Route tests of serena.jetbrains.launcher run in this process alone, against fake connections and a temporary directory."""

import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

import pytest

from serena.jetbrains import launcher


class _FakeConnection:
    def __init__(self, parts: list[bytes], send_error: OSError | None = None) -> None:
        self._parts = parts
        self._send_error = send_error
        self.sent: list[bytes] = []

    def __enter__(self) -> "_FakeConnection":
        return self

    def __exit__(self, *_: object) -> None:
        pass

    def sendall(self, data: bytes) -> None:
        if self._send_error is not None:
            raise self._send_error
        self.sent.append(data)

    def recv(self, _size: int) -> bytes:
        return self._parts.pop(0) if self._parts else b""


class _FakeEndpoint:
    token = "secret"

    def __init__(self, connection: _FakeConnection) -> None:
        self._connection = connection

    def connect(self) -> _FakeConnection:
        return self._connection


class _Command(launcher.LaunchCommand):
    def __init__(self) -> None:
        self.roots: list[str] = []

    @property
    def identity(self) -> str:
        assert super().identity is None  # type: ignore[safe-super]
        return f"g3-routes-{id(self)}"

    def run(self, project_root: str) -> None:
        super().run(project_root)  # type: ignore[safe-super]
        self.roots.append(project_root)


def _remote(connection: _FakeConnection) -> Any:
    return launcher._RemoteLauncher(_FakeEndpoint(connection))  # type: ignore[arg-type]


def test_the_abstract_bodies_of_a_launch_command_return_nothing() -> None:
    assert launcher.LaunchCommand.identity.fget(object()) is None  # type: ignore[attr-defined]
    assert launcher.LaunchCommand.run(object(), "/p") is None  # type: ignore[arg-type]


def test_the_abstract_bodies_of_an_endpoint_return_nothing() -> None:
    assert launcher._Endpoint.listen(object()) is None  # type: ignore[arg-type]
    assert launcher._Endpoint.connect(object()) is None  # type: ignore[arg-type]
    assert launcher._Endpoint.admits(object(), object(), "t") is None  # type: ignore[arg-type]


def test_the_abstract_bodies_of_a_launcher_return_nothing() -> None:
    assert launcher._Launcher.ended.fget(object()) is None  # type: ignore[attr-defined]
    assert launcher._Launcher.launch(object(), "/p") is None  # type: ignore[arg-type]
    assert launcher._Launcher.close(object()) is None  # type: ignore[arg-type]


def test_an_endpoint_off_posix_is_a_loopback_endpoint_named_by_a_json_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(launcher.os, "name", "other")
    endpoint = launcher._Endpoint.of(tmp_path, "idea", "tag")
    assert isinstance(endpoint, launcher._LoopbackEndpoint)
    assert endpoint._path.parent == tmp_path and endpoint._path.suffix == ".json"


def test_a_remote_launch_whose_peer_closes_before_answering_fails_as_ended_before_answering() -> None:
    connection = _FakeConnection([b'{"err'])
    with pytest.raises(launcher.LaunchError, match="ended before answering"):
        _remote(connection).launch("/p")
    assert connection.sent == [b'{"token": "secret", "project_root": "/p"}\n']


def test_a_remote_launch_whose_connection_fails_fails_as_ended_before_answering() -> None:
    with pytest.raises(launcher.LaunchError, match="ended before answering"):
        _remote(_FakeConnection([], send_error=BrokenPipeError("gone"))).launch("/p")


def test_a_remote_launch_the_launcher_refuses_fails_with_its_refusal() -> None:
    with pytest.raises(launcher.LaunchError, match="^refused$"):
        _remote(_FakeConnection([b'{"error": "refused"}\n'])).launch("/p")


def test_closing_a_remote_launcher_does_nothing() -> None:
    assert _remote(_FakeConnection([])).close() is None


def test_the_launchers_directory_on_posix_is_the_users_own(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(launcher.tempfile, "gettempdir", lambda: str(tmp_path))
    directory = launcher._directory()
    assert directory == tmp_path / f"serena-launch-{os.getuid()}"
    assert directory.stat().st_mode & 0o777 == 0o700


def test_a_launchers_directory_others_can_enter_is_refused(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(launcher.tempfile, "gettempdir", lambda: str(tmp_path))
    (tmp_path / f"serena-launch-{os.getuid()}").mkdir(mode=0o755)
    with pytest.raises(launcher.LaunchError, match="only this user can enter"):
        launcher._directory()


def test_the_launchers_directory_off_posix_is_shared_in_the_temporary_directory(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(launcher.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(launcher.os, "name", "other")
    directory = launcher._directory()
    assert directory == tmp_path / "serena-launch" and directory.is_dir()


def test_a_launch_finds_its_launcher_in_the_users_own_directory_and_runs_the_command(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    short = tempfile.mkdtemp(dir="/tmp" if os.path.isdir("/tmp") else None)
    monkeypatch.setattr(launcher.tempfile, "gettempdir", lambda: short)
    monkeypatch.setattr(launcher.PluginServerLaunchers, "_elections", {})
    command = _Command()
    try:
        launcher.PluginServerLaunchers.launch(command, str(tmp_path))
        assert command.roots == [str(tmp_path)]
    finally:
        launcher.PluginServerLaunchers.end()
        shutil.rmtree(short)


def test_ending_an_election_that_found_a_remote_launcher_closes_it_and_it_is_not_ended() -> None:
    election = launcher._Election()
    remote = _remote(_FakeConnection([]))
    election._found.set_result(remote)
    election.end()
    assert not election.over

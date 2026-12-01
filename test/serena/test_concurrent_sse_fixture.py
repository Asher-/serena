"""
The concurrent SSE test's wait for its server to bind and its count of its project's sourcekit-lsp, on stand-in processes
and sockets.
"""

import json
import signal
import socket
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from serena.call_journal import daemon_owner
from solidlsp.util import supervise
from test.serena.test_concurrent_sse import (
    _find_free_port,
    _project_sourcekit_processes,
    _start_server,
    _stop_server,
    _wait_for_http_server,
)


@pytest.fixture
def log_file(tmp_path: Path) -> Path:
    """A server log whose last line names where startup stood."""
    path = tmp_path / "server.log"
    path.write_text("first line\nlast line\n", encoding="utf-8")
    return path


@pytest.fixture
def sleeper() -> Iterator[subprocess.Popen]:
    """A process that runs until the test ends, standing in for a server that has not bound."""
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    yield process
    process.kill()
    process.wait()


def test_a_bound_port_ends_the_wait(log_file: Path, sleeper: subprocess.Popen) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()

        _wait_for_http_server(listener.getsockname()[1], sleeper, log_file, timeout_seconds=10.0)


def test_a_server_that_exits_before_binding_fails_the_wait_at_once_with_its_log(log_file: Path) -> None:
    exited = subprocess.Popen([sys.executable, "-c", "raise SystemExit(3)"])
    exited.wait()

    with pytest.raises(RuntimeError, match=r"exited with 3 before binding(.|\n)*last line"):
        _wait_for_http_server(_find_free_port(), exited, log_file, timeout_seconds=60.0)


def test_a_server_that_does_not_bind_in_time_fails_the_wait_with_its_log(log_file: Path, sleeper: subprocess.Popen) -> None:
    with pytest.raises(TimeoutError, match=r"within 0.5 s(.|\n)*last line"):
        _wait_for_http_server(_find_free_port(), sleeper, log_file, timeout_seconds=0.5)


def test_the_started_server_serves_streamable_http_on_the_port_and_logs_to_the_handle(tmp_path: Path) -> None:
    port, log_file = _find_free_port(), tmp_path / "server.log"
    with log_file.open("wb") as log_handle:
        process = _start_server(tmp_path, port, log_handle)
        try:
            _wait_for_http_server(port, process, log_file, timeout_seconds=60.0)
        finally:
            _stop_server(process)

    log = log_file.read_text(encoding="utf-8")
    assert f"Uvicorn running on http://127.0.0.1:{port}" in log
    assert "SerenaAgent is shutting down" in log


def test_a_server_that_ends_on_sigint_is_stopped_by_it() -> None:
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])

    _stop_server(process)

    assert process.returncode == -signal.SIGINT


def test_a_server_that_ignores_sigint_is_killed() -> None:
    ignoring = "import signal, time; signal.signal(signal.SIGINT, signal.SIG_IGN); print('ready', flush=True); time.sleep(60)"
    process = subprocess.Popen([sys.executable, "-c", ignoring], stdout=subprocess.PIPE, text=True)
    assert process.stdout is not None
    assert process.stdout.readline() == "ready\n"

    _stop_server(process, grace_seconds=0.5)

    assert process.returncode == -signal.SIGKILL


def test_a_server_that_has_ended_keeps_its_exit_code() -> None:
    process = subprocess.Popen([sys.executable, "-c", "raise SystemExit(3)"])
    process.wait()

    _stop_server(process)

    assert process.returncode == 3


SOURCEKIT_THROUGH_SHELL = ["/bin/sh", "-c", "/usr/bin/sourcekit-lsp --scratch-path /tmp/sourcekit-lsp"]
"""How the server records the sourcekit-lsp it starts: through the shell."""

SWIFT_BUILD = ["/usr/bin/swift-build", "--scratch-path", "/tmp/sourcekit-lsp"]
"""A process of another executable that names sourcekit-lsp in its arguments."""


def _write_record(
    root: Path, owner: str, identifier: str, process: subprocess.Popen, arguments: list[str], working_directory: Path
) -> None:
    """Writes a supervise record of ``process`` under ``owner`` and names it in the owner's index of live records."""
    records = root / owner / "process"
    records.mkdir(parents=True, exist_ok=True)
    fields = {"owner": owner, "id": identifier, "path": arguments[0], "args": arguments, "dir": str(working_directory)}
    fields |= {"pid": process.pid, "start": supervise.start_time(process.pid)}
    (records / f"{identifier}.json").write_text(json.dumps(fields))
    index = root / owner / "live" / "process.json"
    index.parent.mkdir(parents=True, exist_ok=True)
    index.write_text(json.dumps([*(json.loads(index.read_text()) if index.exists() else []), identifier]))


def test_the_count_takes_the_live_sourcekit_lsp_records_in_the_repository_of_the_server_on_the_port_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sleeper: subprocess.Popen
) -> None:
    monkeypatch.setenv(supervise.ROOT_ENV, str(tmp_path))
    repository_path, elsewhere = tmp_path / "repository", tmp_path / "elsewhere"
    ended = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
    _write_record(tmp_path, daemon_owner(63030), "ended", ended, SOURCEKIT_THROUGH_SHELL, repository_path)
    ended.communicate()
    _write_record(tmp_path, daemon_owner(63030), "counted", sleeper, SOURCEKIT_THROUGH_SHELL, repository_path)
    _write_record(tmp_path, daemon_owner(63030), "build", sleeper, SWIFT_BUILD, repository_path)
    _write_record(tmp_path, daemon_owner(63030), "elsewhere", sleeper, SOURCEKIT_THROUGH_SHELL, elsewhere)
    _write_record(tmp_path, daemon_owner(63031), "other", sleeper, SOURCEKIT_THROUGH_SHELL, repository_path)

    assert [fields["id"] for fields in _project_sourcekit_processes(repository_path, 63030)] == ["counted"]


def test_the_count_skips_a_record_discarded_after_it_was_listed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sleeper: subprocess.Popen
) -> None:
    monkeypatch.setenv(supervise.ROOT_ENV, str(tmp_path))
    repository_path = tmp_path / "repository"
    _write_record(tmp_path, daemon_owner(63030), "discarded", sleeper, SOURCEKIT_THROUGH_SHELL, repository_path)
    _write_record(tmp_path, daemon_owner(63030), "kept", sleeper, SOURCEKIT_THROUGH_SHELL, repository_path)
    listed = supervise.records

    def listed_then_discarded() -> list[supervise.Record]:
        records = listed()
        records[0].path.unlink()  # the server discards the first record between the listing and the count's read
        return records

    monkeypatch.setattr(supervise, "records", listed_then_discarded)

    assert [fields["id"] for fields in _project_sourcekit_processes(repository_path, 63030)] == ["kept"]

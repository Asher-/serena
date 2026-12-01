"""
The concurrent SSE test's wait for its server to bind and its count of its project's sourcekit-lsp, on stand-in processes
and sockets.
"""

import json
import socket
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from serena.call_journal import daemon_owner
from solidlsp.util import supervise
from test.serena.test_concurrent_sse import _find_free_port, _project_sourcekit_processes, _wait_for_http_server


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

        _wait_for_http_server(listener.getsockname()[1], sleeper, log_file, timeout_s=10.0)


def test_a_server_that_exits_before_binding_fails_the_wait_at_once_with_its_log(log_file: Path) -> None:
    exited = subprocess.Popen([sys.executable, "-c", "raise SystemExit(3)"])
    exited.wait()

    with pytest.raises(RuntimeError, match=r"exited with 3 before binding(.|\n)*last line"):
        _wait_for_http_server(_find_free_port(), exited, log_file, timeout_s=60.0)


def test_a_server_that_does_not_bind_in_time_fails_the_wait_with_its_log(log_file: Path, sleeper: subprocess.Popen) -> None:
    with pytest.raises(TimeoutError, match=r"within 0.5 s(.|\n)*last line"):
        _wait_for_http_server(_find_free_port(), sleeper, log_file, timeout_s=0.5)


def _write_record(root: Path, owner: str, identifier: str, args: list[str], pid: int, start: str) -> None:
    """Writes a supervise record of a process under ``owner`` and names it in the owner's index of live records."""
    records = root / owner / "process"
    records.mkdir(parents=True, exist_ok=True)
    fields = {"owner": owner, "id": identifier, "path": args[0], "args": args, "pid": pid, "start": start}
    (records / f"{identifier}.json").write_text(json.dumps(fields))
    index = root / owner / "live" / "process.json"
    index.parent.mkdir(parents=True, exist_ok=True)
    index.write_text(json.dumps([*(json.loads(index.read_text()) if index.exists() else []), identifier]))


def test_the_count_takes_the_live_sourcekit_lsp_records_of_the_server_on_the_port_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sleeper: subprocess.Popen
) -> None:
    monkeypatch.setenv(supervise.ROOT_ENV, str(tmp_path))
    ended = subprocess.Popen([sys.executable, "-c", "pass"])
    ended_start = supervise.start_time(ended.pid)
    ended.wait()
    live_start = supervise.start_time(sleeper.pid)
    lsp = ["/bin/sh", "-c", "/usr/bin/sourcekit-lsp --scratch-path /tmp/sourcekit-lsp"]
    build = ["/usr/bin/swift-build", "--scratch-path", "/tmp/sourcekit-lsp"]
    _write_record(tmp_path, daemon_owner(63030), "lsp", lsp, sleeper.pid, live_start)
    _write_record(tmp_path, daemon_owner(63030), "build", build, sleeper.pid, live_start)
    _write_record(tmp_path, daemon_owner(63030), "ended", lsp, ended.pid, ended_start)
    _write_record(tmp_path, daemon_owner(63031), "other", lsp, sleeper.pid, live_start)

    assert [fields["id"] for fields in _project_sourcekit_processes(63030)] == ["lsp"]

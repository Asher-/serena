"""
The concurrent SSE test's wait for its server to bind, on stand-in processes and sockets.
"""

import socket
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from test.serena.test_concurrent_sse import _find_free_port, _wait_for_http_server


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

"""
A SIGTERM of a real ``serena start-mcp-server`` serving SSE through uvicorn, while a client's session is open
(decision://serena/lock_removal/ending_mark_in_uvicorn_handle_exit). The signal ends the session's SSE stream, and so
the session, before the process ends; the session's end releases the structural bridges and language servers it holds
rather than stopping them, so each runs on, its state still held by the ended instance, for the next instance to adopt.
"""

import json
import os
import queue
import shutil
import signal
import socket
import subprocess
import sys
import threading
from collections.abc import Iterator
from concurrent.futures import Future
from pathlib import Path
from secrets import token_hex
from typing import IO, Any

import httpx
import pytest

from serena.call_journal import daemon_owner
from solidlsp.ls_survival import LanguageServerStates
from solidlsp.structural.bridge_process import BRIDGE_KIND, BridgeStates
from solidlsp.util import supervise
from test.conftest import SCRATCH_ROOT
from test.serena.test_restart_survival import _language_servers, _python_project_copy, _running, _Started

pytestmark = pytest.mark.skipif(not os.environ.get(supervise.PROGRAM_ENV), reason="BRAIN_SUPERVISE names no program")

_WAIT_SECONDS = 300.0
"""The upper bound of every wait; a wait that reaches it fails the test."""

_RUBY = 'class Greeter\n  def greet(name)\n    "hello #{name}"\n  end\nend\n'

_STREAM_ENDED = object()
"""What the reader of the SSE stream queues once the server has ended the stream."""

_LISTENING = b"Uvicorn running on"
"""What serena's output announces once its server listens on its port."""


class _SseSession:
    """One MCP session over serena's SSE transport: a GET of ``/sse`` held open, its messages POSTed to the endpoint it names."""

    def __init__(self, port: int, listening: Future[bool]) -> None:
        """
        :param port: the port serena listens on
        :param listening: whether serena announced its listening before its output ended
        """
        assert listening.result(timeout=_WAIT_SECONDS), "serena ended while starting"
        self._base = f"http://127.0.0.1:{port}"
        self._client = httpx.Client(timeout=httpx.Timeout(_WAIT_SECONDS))
        self._events: queue.Queue[Any] = queue.Queue()
        self._next_id = 0
        self._stream_context = self._client.stream("GET", f"{self._base}/sse")
        response = self._stream_context.__enter__()
        response.raise_for_status()
        self._reader = threading.Thread(target=self._read, args=(response,), name="sse-reader", daemon=True)
        self._reader.start()
        self._endpoint = self._base + self._next_event("endpoint")
        params = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}
        self.request("initialize", params)
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _read(self, response: httpx.Response) -> None:
        event, data = "message", ""
        try:
            for line in response.iter_lines():
                if line.startswith("event:"):
                    event = line[len("event:") :].strip()
                elif line.startswith("data:"):
                    data = line[len("data:") :].strip()
                elif line == "" and data:
                    self._events.put((event, data))
                    event, data = "message", ""
        except httpx.TransportError:
            pass
        self._events.put(_STREAM_ENDED)

    def _next_event(self, kind: str) -> str:
        item = self._events.get(timeout=_WAIT_SECONDS)
        assert item is not _STREAM_ENDED, f"the SSE stream ended before its {kind} event"
        event, data = item
        assert event == kind, (event, data)
        return data

    def _post(self, message: dict[str, Any]) -> None:
        self._client.post(self._endpoint, json=message).raise_for_status()

    def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._next_id += 1
        self._post({"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params})
        while True:
            answer = json.loads(self._next_event("message"))
            if answer.get("id") == self._next_id:
                return answer

    def call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        result = self.request("tools/call", {"name": tool, "arguments": arguments})["result"]
        assert not result.get("isError"), result
        return result

    def await_stream_end(self) -> None:
        """Returns once the server has ended the session's SSE stream, passing over any message queued before its end."""
        while self._events.get(timeout=_WAIT_SECONDS) is not _STREAM_ENDED:
            pass

    def close(self) -> None:
        self._stream_context.__exit__(None, None, None)
        self._client.close()


@pytest.fixture
def scratch(request: pytest.FixtureRequest) -> Iterator[Path]:
    directory = SCRATCH_ROOT / f"{request.node.name[:48]}-{token_hex(4)}"
    directory.mkdir(parents=True)
    yield directory
    shutil.rmtree(directory, ignore_errors=True)


@pytest.fixture
def port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture
def root(scratch: Path, port: int, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """
    The root of serena's records, whose processes are stopped after the test whatever it left running. Its records are
    those of the owner of a serena listening on the test's port, which this process's records name too.
    """
    monkeypatch.setattr(supervise, "OWNER", daemon_owner(port))
    directory = scratch / "restart"
    directory.mkdir()
    monkeypatch.setenv(supervise.ROOT_ENV, str(directory))
    yield directory
    for path in (directory / supervise.OWNER / "process").glob("*.json"):
        if "ended_at" not in json.loads(path.read_text()):
            subprocess.run([supervise.program(), "stop", "-signal", "SIGKILL", str(path)], check=False, stderr=subprocess.DEVNULL)


@pytest.fixture
def project(scratch: Path) -> Path:
    copied = _python_project_copy(scratch / "project")
    (copied / "greeter.rb").write_text(_RUBY)
    return copied


def _relay(output: IO[bytes], log: Path, listening: Future[bool]) -> None:
    """Copies serena's output to its log, settling whether serena announced its listening before the output ended."""
    with log.open("ab") as copy:
        for line in output:
            copy.write(line)
            copy.flush()
            if _LISTENING in line and not listening.done():
                listening.set_result(True)
    if not listening.done():
        listening.set_result(False)


@pytest.fixture
def listening() -> Future[bool]:
    """Whether serena announced its listening before its output ended."""
    return Future()


@pytest.fixture
def serena(port: int, root: Path, scratch: Path, listening: Future[bool]) -> Iterator[subprocess.Popen]:
    """``serena start-mcp-server`` over SSE, in a process group of its own as launchd gives it one."""
    command = [sys.executable, "-c", "from serena.cli import top_level; top_level()", "start-mcp-server"]
    command += ["--transport", "sse", "--host", "127.0.0.1", "--port", str(port)]
    command += ["--enable-web-dashboard", "false", "--open-web-dashboard", "false"]
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)
    assert process.stdout is not None
    relay = threading.Thread(target=_relay, args=(process.stdout, scratch / "serena.log", listening), name="serena-output", daemon=True)
    relay.start()
    yield process
    if process.poll() is None:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait()


def _bridges(root: Path) -> list[_Started]:
    started = []
    for path in (root / supervise.OWNER / "process").glob("*.json"):
        fields = json.loads(path.read_text())
        if (fields.get("waiting") or {}).get("kind") == BRIDGE_KIND and "ended_at" not in fields:
            started.append(_Started(path, fields["pid"], fields["start"]))
    return started


def _holders(states: type[LanguageServerStates] | type[BridgeStates]) -> list[int]:
    return [json.loads(path.read_text())["instance_pid"] for path in sorted(states.kind_directory().rglob("*.json"))]


def test_a_sigterm_ending_an_open_sse_session_leaves_its_bridge_and_language_server_running_and_held_by_the_ended_instance(
    serena: subprocess.Popen, listening: Future[bool], port: int, project: Path, root: Path
) -> None:
    session = _SseSession(port, listening)
    try:
        session.call("activate_project", {"project": str(project)})
        session.call("cursor_overview", {"relative_path": "greeter.rb", "because": "to start the ruby bridge"})
        session.call("cursor_overview", {"relative_path": "test_repo/models.py", "because": "to start the python language server"})
        bridges = _bridges(root)
        servers = _language_servers(root)
        assert bridges, "serena started no bridge"
        assert servers, "serena started no language server"

        # the signal ends the open session's stream, and so the session, before the process ends
        serena.send_signal(signal.SIGTERM)
        session.await_stream_end()
        serena.wait(timeout=_WAIT_SECONDS)
    finally:
        session.close()

    assert _holders(BridgeStates) == [serena.pid] * len(bridges), "the session's end at the SIGTERM removed a bridge's state"
    assert all(_running(bridge) for bridge in bridges), "the session's end at the SIGTERM stopped a bridge"
    assert _holders(LanguageServerStates) == [serena.pid] * len(servers), "the session's end at the SIGTERM removed a server's state"
    assert all(_running(server) for server in servers), "the session's end at the SIGTERM stopped a language server"

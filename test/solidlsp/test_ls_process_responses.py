"""
A response from a language server reaches the request it answers: a result as the request's value, an error as an LSP
error, a response with neither or both as an invalid request, an id the server sent back as a string still finds its
request, and a response to no pending request is passed over. A stdio server's answer to initialize is kept in the state
a next instance adopts the server by.
"""

import json
import logging
import os
import socket
import subprocess
import sys
import textwrap
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from solidlsp.ls_config import LanguageServerId
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.ls_process import ProcessLaunchInfo, StdioLanguageServer, TCPConnectionInfo, TCPLanguageServer
from solidlsp.ls_survival import LanguageServerStates
from solidlsp.lsp_protocol_handler.lsp_types import ErrorCodes
from solidlsp.lsp_protocol_handler.server import LSPError
from solidlsp.util import supervise

Answer = Callable[[dict], list[dict]]
"""the messages a peer sends in answer to a request"""


class _AnsweringPeer:
    """A TCP language server that answers each request with the messages a given function makes of it."""

    def __init__(self, answer: Answer) -> None:
        self._answer = answer
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port: int = self._listener.getsockname()[1]
        self._connection: socket.socket | None = None
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        connection, _ = self._listener.accept()
        self._connection = connection
        reader = connection.makefile("rb")
        while (message := self._read(reader)) is not None:
            if "id" not in message:
                continue
            for answer in self._answer(message):
                body = json.dumps({"jsonrpc": "2.0", **answer}).encode()
                connection.sendall(b"Content-Length: %d\r\n\r\n" % len(body) + body)

    @staticmethod
    def _read(reader) -> dict | None:  # type: ignore[no-untyped-def]
        length = 0
        while True:
            line = reader.readline()
            if not line:
                return None
            if not line.strip():
                break
            if line.lower().startswith(b"content-length:"):
                length = int(line.split(b":")[1])
        return json.loads(reader.read(length))

    def close(self) -> None:
        if self._connection is not None:
            self._connection.close()
        self._listener.close()


@contextmanager
def _client(answer: Answer) -> Iterator[TCPLanguageServer]:
    peer = _AnsweringPeer(answer)
    client = TCPLanguageServer(
        TCPConnectionInfo(port=peer.port, connection_timeout=1.0), LanguageServerId.PYTHON, lambda _line: logging.INFO, request_timeout=1.0
    )
    client.start()
    try:
        yield client
    finally:
        client.stop()
        peer.close()


def _failure_of(client: TCPLanguageServer) -> BaseException | None:
    with pytest.raises(SolidLSPException) as raised:
        client.send_request("test/fail", {})
    return raised.value.cause


class TestResponseToTheRequest:
    def test_an_error_response_fails_the_request_with_the_servers_error(self) -> None:
        with _client(lambda request: [{"id": request["id"], "error": {"code": ErrorCodes.InternalError, "message": "broke"}}]) as client:
            failure = _failure_of(client)

            assert isinstance(failure, LSPError)
            assert (failure.code, failure.args[0]) == (ErrorCodes.InternalError, "broke")

    def test_a_response_with_both_a_result_and_an_error_fails_the_request_as_invalid(self) -> None:
        with _client(
            lambda request: [{"id": request["id"], "result": 1, "error": {"code": ErrorCodes.InternalError, "message": ""}}]
        ) as client:
            failure = _failure_of(client)

            assert isinstance(failure, LSPError)
            assert failure.code == ErrorCodes.InvalidRequest

    def test_a_response_with_neither_a_result_nor_an_error_fails_the_request_as_invalid(self) -> None:
        with _client(lambda request: [{"id": request["id"]}]) as client:
            failure = _failure_of(client)

            assert isinstance(failure, LSPError)
            assert failure.code == ErrorCodes.InvalidRequest

    def test_a_response_whose_id_the_server_sent_as_a_string_answers_its_request(self) -> None:
        with _client(lambda request: [{"id": str(request["id"]), "result": request["params"]}]) as client:
            assert client.send_request("test/echo", {"n": 7}) == {"n": 7}

    def test_a_response_to_no_pending_request_is_passed_over_and_the_next_response_answers_its_request(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        def answer(request: dict) -> list[dict]:
            return [{"id": "stale", "result": "stale"}, {"id": request["id"], "result": "current"}]

        with caplog.at_level(logging.DEBUG, logger="solidlsp.ls_process"):
            with _client(answer) as client:
                assert client.send_request("test/echo", {}) == "current"
        assert any("Request interrupted by user or not found for ID stale" in record.getMessage() for record in caplog.records)


_STDIO_SERVER = textwrap.dedent(
    """
    import json, sys
    def read():
        length = 0
        while True:
            line = sys.stdin.buffer.readline()
            if not line.strip():
                break
            if line.lower().startswith(b"content-length:"):
                length = int(line.split(b":")[1])
        return json.loads(sys.stdin.buffer.read(length))
    while True:
        message = read()
        if "id" in message:
            result = {"capabilities": {"hoverProvider": True}} if message["method"] == "initialize" else message["method"]
            body = json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}).encode()
            sys.stdout.buffer.write(b"Content-Length: %d\\r\\n\\r\\n" % len(body) + body)
            sys.stdout.buffer.flush()
    """
)
"""a stdio language server answering initialize with its capabilities and every other request with its method"""


@pytest.fixture
def supervised_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """The records' root, under the test's directory; every process still live under it is killed as the test ends."""
    if not os.environ.get(supervise.PROGRAM_ENV):
        pytest.skip("BRAIN_SUPERVISE names no program")
    root = tmp_path / "restart"
    monkeypatch.setenv(supervise.ROOT_ENV, str(root))
    yield root
    for path in (root / supervise.OWNER / "process").glob("*.json"):
        if "ended_at" not in json.loads(path.read_text()):
            subprocess.run([supervise.program(), "stop", "-signal", "SIGKILL", str(path)], check=False, stderr=subprocess.DEVNULL)


@pytest.fixture
def stdio_client(tmp_path: Path, supervised_root: Path) -> Iterator[tuple[StdioLanguageServer, list[str]]]:
    """A started stdio client of the stand-in server, its records under the supervised root."""
    server = tmp_path / "server.py"
    server.write_text(_STDIO_SERVER)
    command = [sys.executable, str(server)]
    client = StdioLanguageServer(
        ProcessLaunchInfo(cmd=command, cwd=str(tmp_path)), LanguageServerId.PYTHON, lambda _: logging.INFO, request_timeout=5.0
    )
    client.start()
    try:
        yield client, command
    finally:
        # the stand-in is killed first, so that stopping the client releases an ended process rather than walking the
        # process table to terminate a live one
        process = client.process
        if process is not None:
            subprocess.run([supervise.program(), "stop", "-signal", "SIGKILL", str(process.record)], check=False, stderr=subprocess.DEVNULL)
            process.wait(timeout=1.0)
        client.stop()


def _saved_initialize_results(tmp_path: Path) -> list[Any]:
    return [json.loads(path.read_text())["initialize_result"] for path in sorted(LanguageServerStates.kind_directory().rglob("*.json"))]


class TestStdioResponse:
    def test_the_answer_to_initialize_is_kept_in_the_servers_state_by_the_time_its_caller_has_it(
        self, stdio_client: tuple[StdioLanguageServer, list[str]], tmp_path: Path
    ) -> None:
        client, _ = stdio_client

        answer = client.send_request("initialize", {})

        assert answer == {"capabilities": {"hoverProvider": True}}
        assert _saved_initialize_results(tmp_path) == [answer]

    def test_the_answer_to_any_other_request_reaches_its_caller(self, stdio_client: tuple[StdioLanguageServer, list[str]]) -> None:
        client, _ = stdio_client

        assert client.send_request("test/echo", {}) == "test/echo"

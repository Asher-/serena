"""
Readiness waits fed by $/progress notifications that a real language-server client dispatches on its reader thread.
"""

import json
import logging
import socket
import threading
from collections.abc import Iterator

import pytest

from solidlsp.language_servers.scala_language_server import IndexingOutcome, MetalsProgressTracker
from solidlsp.language_servers.typescript_language_server import TypeScriptLanguageServer
from solidlsp.ls_config import LanguageServerId
from solidlsp.ls_process import TCPConnectionInfo, TCPLanguageServer
from solidlsp.settings import SolidLSPSettings

_BOUND = 1.0
"""the seconds within which every wait in these tests ends"""


class _ProgressPeer:
    """
    A TCP language server that, asked by the client's ``test/progress`` request, sends the $/progress notification the
    request's parameters give, and then answers the request.
    """

    def __init__(self) -> None:
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port: int = self._listener.getsockname()[1]
        self._connection: socket.socket | None = None
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        connection, _ = self._listener.accept()
        self._connection = connection
        reader = connection.makefile("rb")
        while (message := self._read(reader)) is not None:
            if message.get("method") != "test/progress":
                continue
            self._send(connection, {"jsonrpc": "2.0", "method": "$/progress", "params": message["params"]})
            self._send(connection, {"jsonrpc": "2.0", "id": message["id"], "result": None})

    @staticmethod
    def _send(connection: socket.socket, message: dict) -> None:
        body = json.dumps(message).encode()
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


@pytest.fixture
def client() -> Iterator[TCPLanguageServer]:
    peer = _ProgressPeer()
    client = TCPLanguageServer(
        TCPConnectionInfo(port=peer.port, connection_timeout=_BOUND), LanguageServerId.PYTHON, lambda _line: logging.INFO, request_timeout=_BOUND
    )
    try:
        yield client
    finally:
        client.stop()
        peer.close()


def _progress(client: TCPLanguageServer, token: str, kind: str) -> None:
    """
    Has the peer send a $/progress notification, which the client has dispatched once the request is answered.
    """
    client.send_request("test/progress", {"token": token, "value": {"kind": kind, "title": token}})


class _Waiter:
    """
    A readiness wait running on a request thread of its own.
    """

    def __init__(self, wait) -> None:  # type: ignore[no-untyped-def]
        self.result: object = None
        self.returned = threading.Event()

        def run() -> None:
            self.result = wait()
            self.returned.set()

        threading.Thread(target=run, name="test-request", daemon=True).start()


def test_metals_readiness_follows_the_progress_the_client_dispatches(client: TCPLanguageServer) -> None:
    tracker = MetalsProgressTracker()
    client.on_notification("$/progress", tracker.on_progress)
    client.start()
    tracker.expect_work()

    waiter = _Waiter(lambda: tracker.wait_until_idle(timeout=_BOUND, start_grace=_BOUND, quiet_period=0.0))
    _progress(client, "import", "begin")
    _progress(client, "import", "end")

    assert waiter.returned.wait(timeout=2 * _BOUND)
    assert waiter.result == IndexingOutcome.IDLE


def test_typescript_readiness_follows_the_progress_the_client_dispatches(client: TCPLanguageServer) -> None:
    server = object.__new__(TypeScriptLanguageServer)
    server._active_progress_tokens = set()
    server._indexing_complete = threading.Event()
    server._indexing_complete.set()
    server._indexing_began = threading.Event()
    server._indexing_began.set()
    server._crash_message = None
    server._custom_settings = SolidLSPSettings.CustomLSSettings(None)

    def progress_handler(params: dict) -> None:
        token = params["token"]
        if params["value"]["kind"] == "begin":
            server._on_progress_begin(token)
        else:
            server._on_progress_end(token)

    client.on_notification("$/progress", progress_handler)
    client.start()
    server.expect_indexing()

    waiter = _Waiter(lambda: server._wait_for_indexing_start_or_completion(timeout=_BOUND, start_grace=_BOUND))
    _progress(client, "load", "begin")
    _progress(client, "load", "end")

    assert waiter.returned.wait(timeout=2 * _BOUND)
    assert waiter.result is True

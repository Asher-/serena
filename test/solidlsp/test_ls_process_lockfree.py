"""
Concurrent requests to one language server each get the response the server gave to that request, whatever the order
in which the server answers them, while notifications sent at the same time reach the server intact.
"""

import io
import json
import logging
import socket
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from solidlsp.ls_config import LanguageServerId
from solidlsp.ls_process import LanguageServerTerminatedException, StdioLanguageServer, TCPConnectionInfo, TCPLanguageServer


class _ReversingPeer:
    """
    A TCP language server that, once it holds a given number of requests, answers them in the reverse order of their
    arrival, each with its own parameters; it counts the notifications it receives.
    """

    def __init__(self, request_count: int) -> None:
        """
        :param request_count: the number of requests to hold before answering any of them.
        """
        self._request_count = request_count
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port: int = self._listener.getsockname()[1]
        self.notifications: list[dict] = []
        self._connection: socket.socket | None = None
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        connection, _ = self._listener.accept()
        self._connection = connection
        reader = connection.makefile("rb")
        held: list[dict] = []
        while True:
            message = self._read(reader)
            if message is None:
                return
            if "id" not in message:
                self.notifications.append(message)
                continue
            held.append(message)
            if len(held) == self._request_count:
                for request in reversed(held):
                    body = json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": request["params"]}).encode()
                    connection.sendall(b"Content-Length: %d\r\n\r\n" % len(body) + body)
                held = []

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


_REQUEST_COUNT = 32


@pytest.fixture
def peer() -> Iterator[_ReversingPeer]:
    peer = _ReversingPeer(_REQUEST_COUNT)
    try:
        yield peer
    finally:
        peer.close()


@pytest.fixture
def client(peer: _ReversingPeer) -> Iterator[TCPLanguageServer]:
    client = TCPLanguageServer(
        TCPConnectionInfo(port=peer.port, connection_timeout=1.0), LanguageServerId.PYTHON, lambda _line: logging.INFO, request_timeout=1.0
    )
    client.start()
    try:
        yield client
    finally:
        client.stop()


def test_concurrent_requests_each_get_their_own_response(client: TCPLanguageServer) -> None:
    with ThreadPoolExecutor(max_workers=_REQUEST_COUNT) as executor:
        results = list(executor.map(lambda n: client.send_request("test/echo", {"n": n, "pad": "x" * 4096 * n}), range(_REQUEST_COUNT)))

    assert [result["n"] for result in results] == list(range(_REQUEST_COUNT))  # type: ignore[index]
    assert [len(result["pad"]) for result in results] == [4096 * n for n in range(_REQUEST_COUNT)]  # type: ignore[index]


def test_notifications_sent_alongside_concurrent_requests_reach_the_server_intact(client: TCPLanguageServer, peer: _ReversingPeer) -> None:
    def request_and_notify(n: int) -> object:
        client.send_notification("test/note", {"n": n})
        return client.send_request("test/echo", {"n": n})

    with ThreadPoolExecutor(max_workers=_REQUEST_COUNT) as executor:
        results = list(executor.map(request_and_notify, range(_REQUEST_COUNT)))

    assert results == [{"n": n} for n in range(_REQUEST_COUNT)]
    assert sorted(note["params"]["n"] for note in peer.notifications) == list(range(_REQUEST_COUNT))


def _send_recording_failure(client: TCPLanguageServer, failures: list[BaseException]) -> None:
    """Sends one echo request, recording what it raises."""
    try:
        client.send_request("test/echo", {"n": 0})
    except BaseException as e:
        failures.append(e)


def test_stop_ends_the_owner_and_a_request_after_it_fails_at_once(peer: _ReversingPeer) -> None:
    # owner_end_events_and_registry_rulings: the owner ends at the server's stop; a request the ended owner does not
    # send fails at once instead of awaiting a response, here with no request timeout to end the wait
    client = TCPLanguageServer(
        TCPConnectionInfo(port=peer.port, connection_timeout=1.0), LanguageServerId.PYTHON, lambda _line: logging.INFO
    )
    client.start()
    owner = client._owner.run(threading.current_thread)  # the owner, whose end is under test

    client.stop()

    owner.join(1.0)
    assert not owner.is_alive()
    failures: list[BaseException] = []
    requester = threading.Thread(target=_send_recording_failure, args=(client, failures), daemon=True)
    requester.start()
    requester.join(1.0)
    assert not requester.is_alive(), "a request after the stop awaited a response"
    assert len(failures) == 1 and isinstance(failures[0].__cause__, LanguageServerTerminatedException)


class _NumberingClient(TCPLanguageServer):
    """a client that reports each request the owner thread numbers, just before the owner sends it"""

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self.numbered = threading.Event()

    def _on_request_numbered(self, request_id: int) -> None:
        self.numbered.set()


def test_a_request_pending_at_the_stop_is_cancelled_before_the_owner_ends(peer: _ReversingPeer) -> None:
    # owner_end_events 6/7: the pending requests are cancelled on the owner before it retires, so no cancel is lost to
    # SerialExecutor.Ended; the peer answers only once it holds many requests, so this one is never answered
    client = _NumberingClient(
        TCPConnectionInfo(port=peer.port, connection_timeout=1.0), LanguageServerId.PYTHON, lambda _line: logging.INFO
    )
    client.start()
    failures: list[BaseException] = []

    def request() -> None:
        try:
            client.send_request("test/echo", {"n": 0})
        except BaseException as e:
            failures.append(e)

    requester = threading.Thread(target=request, daemon=True)
    requester.start()
    assert client.numbered.wait(1.0)

    client.stop()

    requester.join(1.0)
    assert not requester.is_alive(), "a request pending at the stop awaited a response"
    assert len(failures) == 1 and isinstance(failures[0].__cause__, LanguageServerTerminatedException)


class _WorkingPeer:
    """
    A TCP language server that answers a request's first send with ContentModified while its work-done progress is in
    flight, and its resend with the request's parameters; it ends that work when told to, and records the order.
    """

    def __init__(self) -> None:
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port: int = self._listener.getsockname()[1]
        self.events: list[str] = []
        self.answered_content_modified = threading.Event()
        self.resent = threading.Event()
        self._connection: socket.socket | None = None
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        self._connection, _ = self._listener.accept()
        reader = self._connection.makefile("rb")
        while (message := _ReversingPeer._read(reader)) is not None:
            if "id" not in message:
                continue
            self.events.append("send")
            if len(self.events) == 1:
                self._write({"method": "$/progress", "params": {"token": "w", "value": {"kind": "begin", "title": "work"}}})
                self._write({"id": message["id"], "error": {"code": -32801, "message": "content modified"}})
                self.answered_content_modified.set()
            else:
                self.resent.set()
                self._write({"id": message["id"], "result": message["params"]})

    def end_work(self) -> None:
        self.events.append("end")
        self._write({"method": "$/progress", "params": {"token": "w", "value": {"kind": "end"}}})

    def _write(self, message: dict) -> None:
        body = json.dumps({"jsonrpc": "2.0", **message}).encode()
        assert self._connection is not None
        self._connection.sendall(b"Content-Length: %d\r\n\r\n" % len(body) + body)

    def close(self) -> None:
        if self._connection is not None:
            self._connection.close()
        self._listener.close()


def test_a_request_answered_content_modified_during_the_servers_work_is_resent_only_once_that_work_ends() -> None:
    peer = _WorkingPeer()
    client = TCPLanguageServer(
        TCPConnectionInfo(port=peer.port, connection_timeout=1.0), LanguageServerId.PYTHON, lambda _line: logging.INFO, request_timeout=5.0
    )
    client.set_content_modified_retry_methods(["test/echo"])
    client.start()
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            result = executor.submit(client.send_request, "test/echo", {"n": 1})
            assert peer.answered_content_modified.wait(timeout=5.0)
            assert not peer.resent.wait(timeout=0.2), "the request was resent while the server's work was in flight"
            peer.end_work()
            assert result.result(timeout=5.0) == {"n": 1}
    finally:
        client.stop()
        peer.close()

    assert peer.events == ["send", "end", "send"]


class _ReleasedProcess:
    """A stand-in for a server's process: its three streams, and a release that raises the given failure, if any."""

    def __init__(self, failure: BaseException | None = None) -> None:
        self.stdin, self.stdout, self.stderr = io.BytesIO(), io.BytesIO(), io.BytesIO()
        self._failure = failure

    def release(self) -> None:
        if self._failure is not None:
            raise self._failure

    def all_closed(self) -> bool:
        return self.stdin.closed and self.stdout.closed and self.stderr.closed


def _releaser(readers: tuple[threading.Thread, ...]) -> SimpleNamespace:
    """:return: a stand-in for the server _release_process runs on, with the given reader threads"""
    return SimpleNamespace(_readers=readers, _safely_close_pipe=StdioLanguageServer._safely_close_pipe)


def test_a_release_run_on_one_of_the_servers_readers_waits_for_the_other_readers_only() -> None:
    other = threading.Thread(target=lambda: None)
    other.start()
    process = _ReleasedProcess()

    StdioLanguageServer._release_process(_releaser((threading.current_thread(), other)), process)  # type: ignore[arg-type]

    assert not other.is_alive()
    assert process.all_closed()


def test_a_release_that_fails_still_closes_the_processs_streams() -> None:
    process = _ReleasedProcess(KeyboardInterrupt())

    with pytest.raises(KeyboardInterrupt):
        StdioLanguageServer._release_process(_releaser(()), process)  # type: ignore[arg-type]

    assert process.all_closed()

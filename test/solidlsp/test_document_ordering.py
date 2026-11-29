"""
The order in which a language server is told about its open documents: per document, not across documents.
"""

import json
import logging
import socket
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from solidlsp.ls import SolidLanguageServer
from solidlsp.ls_config import LanguageServerId
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.ls_process import TCPConnectionInfo, TCPLanguageServer
from solidlsp.util.serial_executor import SerialExecutor

_BOUND = 1.0
"""the seconds within which every wait in these tests ends"""


class _DummyLanguageServer(SolidLanguageServer):
    def _start_server(self) -> None:
        raise AssertionError("Not used in this test")

    def _create_base_initialize_params(self) -> dict:
        return {}


def _language_server(root: Path, notify: MagicMock) -> SolidLanguageServer:
    server = MagicMock()
    server.notify = notify
    return _language_server_over(root, server)


_open_files_owners: list[SerialExecutor] = []
"""the open-files owners the running test's language servers were given, each retired as the test ends"""


@pytest.fixture(autouse=True)
def _retire_open_files_owners() -> Iterator[None]:
    yield
    while _open_files_owners:
        _open_files_owners.pop().retire()


def _language_server_over(root: Path, server: object) -> SolidLanguageServer:
    language_server = object.__new__(_DummyLanguageServer)
    language_server.repository_root_path = str(root)
    language_server.server_started = True
    language_server.open_file_buffers = {}
    language_server._open_files = SerialExecutor("test-open-files")
    _open_files_owners.append(language_server._open_files)
    language_server._encoding = "utf-8"
    language_server.language_id = "python"
    language_server.server = server
    language_server._raw_document_symbols_store = MagicMock()
    language_server._solidlsp_settings = MagicMock(document_symbols_cache_max_entries=1, document_symbols_cache_max_symbols=1)
    return language_server


def _open_and_close(language_server: SolidLanguageServer, *documents: str) -> None:
    """Opens each of the documents in turn and leaves it at once."""
    for document in documents:
        with language_server.open_file(document):
            pass


@pytest.fixture
def held_open_of_a(tmp_path: Path) -> Iterator[tuple[SolidLanguageServer, list[str], threading.Event, threading.Thread]]:
    """:return: a language server, the uris its didOpens recorded in order, the release of a.py's held-up didOpen, and a.py's holder"""
    for name in ("a", "b"):
        (tmp_path / f"{name}.py").write_text(f"{name} = 1\n", encoding="utf-8")
    a_entered, a_released = threading.Event(), threading.Event()
    opened: list[str] = []

    def did_open(params: dict) -> None:
        uri = params["textDocument"]["uri"]
        if uri == (tmp_path / "a.py").as_uri():
            a_entered.set()
            assert a_released.wait(timeout=_BOUND)
        opened.append(uri)

    notify = MagicMock()
    notify.did_open_text_document.side_effect = did_open
    language_server = _language_server(tmp_path, notify)
    holder_of_a = threading.Thread(target=_open_and_close, args=(language_server, "a.py"), name="test-holder-a")
    holder_of_a.start()
    assert a_entered.wait(timeout=_BOUND)
    yield language_server, opened, a_released, holder_of_a
    a_released.set()
    holder_of_a.join(timeout=_BOUND)


def test_a_document_whose_open_is_held_up_holds_up_no_other_document(
    tmp_path: Path, held_open_of_a: tuple[SolidLanguageServer, list[str], threading.Event, threading.Thread]
) -> None:
    language_server, opened, _a_released, _holder_of_a = held_open_of_a

    with language_server.open_file("b.py"):
        assert opened == [(tmp_path / "b.py").as_uri()]


def test_a_held_up_open_ends_once_released_after_the_document_opened_meanwhile(
    tmp_path: Path, held_open_of_a: tuple[SolidLanguageServer, list[str], threading.Event, threading.Thread]
) -> None:
    language_server, opened, a_released, holder_of_a = held_open_of_a
    _open_and_close(language_server, "b.py")

    a_released.set()
    holder_of_a.join(timeout=_BOUND)
    assert not holder_of_a.is_alive()
    assert opened == [(tmp_path / "b.py").as_uri(), (tmp_path / "a.py").as_uri()]


def test_a_buffer_still_held_at_its_servers_stop_ends_there_and_its_holders_release_does_nothing(tmp_path: Path) -> None:
    # owner_end_events_and_registry_rulings: a buffer still held at its server's stop is retired there
    (tmp_path / "a.py").write_text("a = 1\n", encoding="utf-8")
    notify = MagicMock()
    language_server = _language_server(tmp_path, notify)

    with language_server.open_file("a.py") as buffer:
        language_server.stop()

        with pytest.raises(SerialExecutor.Ended):
            buffer.ensure_open_in_ls()
        assert language_server.open_file_buffers == {}

    notify.did_close_text_document.assert_not_called()


def test_the_registry_of_open_files_ends_at_its_servers_stop_and_a_second_stop_does_not_raise(tmp_path: Path) -> None:
    # owner_end_events_and_registry_rulings: the registry of open files ends at its server's stop, never by collection
    language_server = _language_server(tmp_path, MagicMock())
    owner = language_server._open_files.run(threading.current_thread)  # the registry's owner, whose end is under test

    language_server.stop()

    owner.join(_BOUND)
    assert not owner.is_alive()
    # a failed start stops its server, and the manager's stop_all stops it again
    language_server.stop()


def test_a_document_closed_by_its_last_holder_is_opened_again_after_the_close(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("a = 1\n", encoding="utf-8")
    events: list[str] = []
    notify = MagicMock()
    notify.did_open_text_document.side_effect = lambda _params: events.append("didOpen")
    notify.did_close_text_document.side_effect = lambda _params: events.append("didClose")
    language_server = _language_server(tmp_path, notify)

    with language_server.open_file("a.py"):
        pass
    with language_server.open_file("a.py"):
        pass

    assert events == ["didOpen", "didClose", "didOpen", "didClose"]
    assert language_server.open_file_buffers == {}


def test_holders_of_one_document_share_one_open_and_the_last_to_leave_closes_it(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("a = 1\n", encoding="utf-8")
    events: list[str] = []
    notify = MagicMock()
    notify.did_open_text_document.side_effect = lambda _params: events.append("didOpen")
    notify.did_close_text_document.side_effect = lambda _params: events.append("didClose")
    language_server = _language_server(tmp_path, notify)

    with language_server.open_file("a.py") as outer:
        with language_server.open_file("a.py") as inner:
            assert inner is outer
        assert events == ["didOpen"]

    assert events == ["didOpen", "didClose"]


def test_a_file_cannot_be_opened_before_the_language_server_starts(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("a = 1\n", encoding="utf-8")
    language_server = _language_server(tmp_path, MagicMock())
    language_server.server_started = False

    with pytest.raises(SolidLSPException):
        with language_server.open_file("a.py"):
            pass

    assert language_server.open_file_buffers == {}


class _RecordingPeer:
    """
    A TCP language server that records, in the order of their arrival, the document notifications it receives, and
    answers each request with its parameters.
    """

    def __init__(self) -> None:
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port: int = self._listener.getsockname()[1]
        self.notifications: list[dict] = []
        self._connection: socket.socket | None = None
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        connection, _ = self._listener.accept()
        self._connection = connection
        reader = connection.makefile("rb")
        while (message := self._read(reader)) is not None:
            if "id" not in message:
                self.notifications.append(message)
                continue
            body = json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": message["params"]}).encode()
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
def concurrently_held(tmp_path: Path) -> Iterator[tuple[SolidLanguageServer, list[dict], list[str]]]:
    """:return: a language server eight threads held four documents of, the notifications its peer got, and their uris"""
    documents = [f"m{n}.py" for n in range(4)]
    for document in documents:
        (tmp_path / document).write_text("x = 1\n", encoding="utf-8")
    peer = _RecordingPeer()
    server = TCPLanguageServer(
        TCPConnectionInfo(port=peer.port, connection_timeout=_BOUND),
        LanguageServerId.PYTHON,
        lambda _line: logging.INFO,
        request_timeout=_BOUND,
    )
    server.start()
    try:
        language_server = _language_server_over(tmp_path, server)
        with ThreadPoolExecutor(max_workers=8) as executor:
            list(executor.map(lambda n: _open_and_close(language_server, *(documents[n % 2 :: 2] * 4)), range(8)))
        assert server.send_request("test/echo", {"done": True}) == {"done": True}  # answered after the peer read all prior notifications
        yield language_server, peer.notifications, [(tmp_path / document).as_uri() for document in documents]
    finally:
        server.stop()
        peer.close()


def test_concurrent_holders_of_documents_leave_each_document_opened_and_closed_in_turn(
    concurrently_held: tuple[SolidLanguageServer, list[dict], list[str]],
) -> None:
    _language_server, notifications, uris = concurrently_held

    sequences: dict[str, list[str]] = {}
    for note in notifications:
        sequences.setdefault(note["params"]["textDocument"]["uri"], []).append(note["method"])
    assert sorted(sequences) == sorted(uris)
    for sequence in sequences.values():
        assert sequence == ["textDocument/didOpen", "textDocument/didClose"] * (len(sequence) // 2)


def test_concurrent_holders_of_documents_leave_no_document_buffer_open(
    concurrently_held: tuple[SolidLanguageServer, list[dict], list[str]],
) -> None:
    language_server, _notifications, _uris = concurrently_held

    assert language_server.open_file_buffers == {}

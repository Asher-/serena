"""
The order in which a language server is told about its open documents: per document, not across documents.
"""

import threading
from pathlib import Path
from unittest.mock import MagicMock

from solidlsp.ls import SolidLanguageServer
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
    language_server = object.__new__(_DummyLanguageServer)
    language_server.repository_root_path = str(root)
    language_server.server_started = True
    language_server.open_file_buffers = {}
    language_server._open_files = SerialExecutor("test-open-files")
    language_server._encoding = "utf-8"
    language_server.language_id = "python"
    language_server.server = server
    return language_server


def test_a_document_whose_open_is_held_up_holds_up_no_other_document(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("a = 1\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("b = 1\n", encoding="utf-8")
    a_uri = (tmp_path / "a.py").as_uri()
    a_entered = threading.Event()
    a_released = threading.Event()
    opened: list[str] = []

    def did_open(params: dict) -> None:
        uri = params["textDocument"]["uri"]
        if uri == a_uri:
            a_entered.set()
            assert a_released.wait(timeout=_BOUND)
        opened.append(uri)

    notify = MagicMock()
    notify.did_open_text_document.side_effect = did_open
    language_server = _language_server(tmp_path, notify)

    def open_a() -> None:
        with language_server.open_file("a.py"):
            pass

    holder_of_a = threading.Thread(target=open_a, name="test-holder-a")
    holder_of_a.start()
    assert a_entered.wait(timeout=_BOUND)

    with language_server.open_file("b.py"):
        assert opened == [(tmp_path / "b.py").as_uri()]

    a_released.set()
    holder_of_a.join(timeout=_BOUND)
    assert not holder_of_a.is_alive()
    assert opened[-1] == a_uri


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

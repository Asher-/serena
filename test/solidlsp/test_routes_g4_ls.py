"""
The routes of a language server's open documents and of the diagnostics published for them, over a fake server.
"""

import itertools
import os
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from solidlsp.ls import LSPFileBuffer, SolidLanguageServer
from solidlsp.util.serial_executor import SerialExecutor

_BOUND = 1.0
"""the seconds within which every wait in these tests ends"""


class _Server(SolidLanguageServer):
    def _start_server(self) -> None:
        raise AssertionError("Not used in this test")

    def _create_base_initialize_params(self) -> dict:
        return {}


_owners: list[SerialExecutor] = []
"""the open-files owners the running test's servers were given, each retired as the test ends"""


@pytest.fixture(autouse=True)
def _retire_owners() -> Iterator[None]:
    yield
    while _owners:
        _owners.pop().retire()


def _server(root: Path) -> SolidLanguageServer:
    language_server = object.__new__(_Server)
    language_server.repository_root_path = str(root)
    language_server.server_started = True
    language_server.language_id = "python"
    language_server._encoding = "utf-8"
    language_server.server = MagicMock()
    language_server.open_file_buffers = {}
    language_server._open_files = SerialExecutor("g4-open-files")
    _owners.append(language_server._open_files)
    language_server._published_diagnostics = {}
    language_server._published_diagnostics_generations = itertools.count(1)
    language_server._published_diagnostics_arrivals = {}
    return language_server


def _file(root: Path, text: str = "a = 1\n") -> Path:
    path = root / "a.py"
    path.write_text(text, encoding="utf-8")
    return path


def _buffer(language_server: SolidLanguageServer, path: Path, open_in_ls: bool = False, ref_count: int = 1) -> LSPFileBuffer:
    return LSPFileBuffer(path, path.as_uri(), "utf-8", 0, "python", ref_count, language_server, open_in_ls=open_in_ls)


def _rewrite(path: Path, text: str) -> None:
    """Rewrites the file with a modification time later than any it had."""
    path.write_text(text, encoding="utf-8")
    later = path.stat().st_mtime + 10
    os.utime(path, (later, later))


def test_an_open_buffer_is_sent_its_change_only_once_its_file_changed(tmp_path: Path) -> None:
    language_server = _server(tmp_path)
    path = _file(tmp_path)
    fb = _buffer(language_server, path, open_in_ls=True)
    notify = language_server.server.notify
    assert notify.did_open_text_document.call_args.args[0]["textDocument"]["text"] == "a = 1\n"
    fb.ensure_open_in_ls()
    notify.did_change_text_document.assert_not_called()
    _rewrite(path, "a = 2\n")
    fb.ensure_open_in_ls()
    change = notify.did_change_text_document.call_args.args[0]
    assert change["textDocument"]["version"] == 1
    assert change["contentChanges"] == [{"text": "a = 2\n"}]


def test_a_buffer_never_read_or_unmodified_on_disk_is_not_reloaded(tmp_path: Path) -> None:
    fb = _buffer(_server(tmp_path), _file(tmp_path))
    assert fb.reload_from_disk() is False
    assert fb.contents == "a = 1\n"
    assert fb.reload_from_disk() is False


def test_a_forced_reload_of_a_buffer_not_open_in_the_server_sends_nothing(tmp_path: Path) -> None:
    language_server = _server(tmp_path)
    fb = _buffer(language_server, _file(tmp_path))
    assert fb.contents == "a = 1\n"
    assert fb.reload_from_disk(force=True) is True
    language_server.server.notify.did_change_text_document.assert_not_called()


def test_a_reload_of_an_open_buffer_whose_file_changed_sends_the_new_text(tmp_path: Path) -> None:
    language_server = _server(tmp_path)
    path = _file(tmp_path)
    fb = _buffer(language_server, path, open_in_ls=True)
    _rewrite(path, "a = 3\n")
    assert fb.reload_from_disk() is True
    assert fb.contents == "a = 3\n"
    change = language_server.server.notify.did_change_text_document.call_args.args[0]
    assert change["contentChanges"] == [{"text": "a = 3\n"}]


def test_a_closed_buffer_is_closed_in_the_server_and_an_ended_one_takes_no_work(tmp_path: Path) -> None:
    language_server = _server(tmp_path)
    fb = _buffer(language_server, _file(tmp_path), open_in_ls=True)
    fb.close()
    language_server.server.notify.did_close_text_document.assert_called_once()
    fb.end()
    with pytest.raises(SerialExecutor.Ended):
        fb.close()
    language_server.server.notify.did_close_text_document.assert_called_once()


def test_a_registered_buffer_is_released_by_its_holders_and_closed_by_the_last(tmp_path: Path) -> None:
    language_server = _server(tmp_path)
    fb = _buffer(language_server, _file(tmp_path), open_in_ls=True, ref_count=2)
    language_server._register_open_file(fb)
    assert language_server.open_file_buffers == {fb.uri: fb}
    language_server._release_file_buffer(fb)
    assert language_server.open_file_buffers == {fb.uri: fb}
    language_server.server.notify.did_close_text_document.assert_not_called()
    language_server._release_file_buffer(fb)
    assert language_server.open_file_buffers == {}
    language_server.server.notify.did_close_text_document.assert_called_once()


def test_the_release_of_a_buffer_no_longer_registered_changes_only_its_count(tmp_path: Path) -> None:
    language_server = _server(tmp_path)
    fb = _buffer(language_server, _file(tmp_path), ref_count=1)
    language_server._release_file_buffer(fb)
    assert fb.ref_count == 0
    assert language_server.open_file_buffers == {}
    language_server.server.notify.did_close_text_document.assert_not_called()


def test_a_retained_file_stays_open_until_released_and_a_second_release_does_nothing(tmp_path: Path) -> None:
    language_server = _server(tmp_path)
    _file(tmp_path)
    uri = language_server.retain_open_file("a.py")
    assert language_server.open_file_buffers[uri].ref_count == 1
    language_server.server.notify.did_close_text_document.assert_not_called()
    language_server.release_retained_file(uri)
    assert language_server.open_file_buffers == {}
    language_server.release_retained_file(uri)
    language_server.server.notify.did_close_text_document.assert_called_once()


def test_the_buffers_still_registered_at_a_stop_are_ended_and_unregistered(tmp_path: Path) -> None:
    language_server = _server(tmp_path)
    language_server._open_files.run(language_server._end_open_file_buffers)
    fb = _buffer(language_server, _file(tmp_path))
    language_server._register_open_file(fb)
    language_server._open_files.run(language_server._end_open_file_buffers)
    assert language_server.open_file_buffers == {}
    with pytest.raises(SerialExecutor.Ended):
        fb.close()


def test_the_generation_and_diagnostics_of_a_uri_are_absent_until_published(tmp_path: Path) -> None:
    language_server = _server(tmp_path)
    uri = "file:///a.py"
    assert language_server._get_published_diagnostics_generation(uri) == -1
    assert language_server._get_cached_published_diagnostics(uri) is None
    language_server._store_published_diagnostics({"uri": uri, "diagnostics": []})
    assert language_server._get_published_diagnostics_generation(uri) == 1
    assert language_server._get_cached_published_diagnostics(uri) == []


def test_a_malformed_publication_stores_nothing(tmp_path: Path) -> None:
    language_server = _server(tmp_path)
    language_server._store_published_diagnostics(["not", "a", "dict"])
    language_server._store_published_diagnostics({"uri": 1, "diagnostics": []})
    language_server._store_published_diagnostics({"uri": "file:///a.py", "diagnostics": None})
    assert language_server._published_diagnostics == {}


def test_a_publication_keeps_its_complete_diagnostics_and_wakes_its_awaiter(tmp_path: Path) -> None:
    language_server = _server(tmp_path)
    uri = "file:///a.py"
    arrival = language_server._published_diagnostics_arrivals.setdefault(uri, threading.Event())
    span = {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}}
    full = {"message": "m", "range": span, "severity": 1, "code": "E1", "source": "s"}
    bare = {"message": "n", "range": span, "severity": "high", "code": 1.5}
    language_server._store_published_diagnostics({"uri": uri, "diagnostics": ["x", {"message": "no range"}, full, bare]})
    stored = language_server._get_cached_published_diagnostics(uri)
    assert stored == [
        {"uri": uri, "message": "m", "range": span, "severity": 1, "code": "E1", "source": "s"},
        {"uri": uri, "message": "n", "range": span},
    ]
    assert arrival.is_set()
    assert language_server._published_diagnostics_arrivals == {}


def test_an_await_returns_a_newer_publication_at_once_and_none_at_its_deadline(tmp_path: Path) -> None:
    language_server = _server(tmp_path)
    uri = "file:///a.py"
    assert language_server._wait_for_published_diagnostics(uri, after_generation=-1, timeout=0) is None
    language_server._store_published_diagnostics({"uri": uri, "diagnostics": []})
    assert language_server._wait_for_published_diagnostics(uri, after_generation=-1, timeout=0) == []
    assert language_server._wait_for_published_diagnostics(uri, after_generation=1, timeout=0.01) is None


class _PublishedOnSecondRead(dict):
    """diagnostics store whose first read of a key finds nothing, as if the publication arrived just after it"""

    def __init__(self, *args: object) -> None:
        super().__init__(*args)
        self._reads = 0

    def get(self, key: object, default: object = None) -> object:
        self._reads += 1
        return default if self._reads == 1 else super().get(key, default)


def test_an_await_finds_a_publication_arriving_as_it_registers(tmp_path: Path) -> None:
    language_server = _server(tmp_path)
    uri = "file:///a.py"
    language_server._store_published_diagnostics({"uri": uri, "diagnostics": []})
    language_server._published_diagnostics = _PublishedOnSecondRead(language_server._published_diagnostics)
    assert language_server._wait_for_published_diagnostics(uri, after_generation=-1, timeout=0) == []


class _PublishedWhileAwaited(threading.Event):
    """arrival whose awaiter's wait is when the publication arrives"""

    def __init__(self, publish: Callable[[], None]) -> None:
        super().__init__()
        self._publish = publish

    def wait(self, timeout: float | None = None) -> bool:
        self._publish()
        return super().wait(timeout)


def test_an_await_is_woken_by_a_later_publication(tmp_path: Path) -> None:
    language_server = _server(tmp_path)
    uri = "file:///a.py"
    publication = {"uri": uri, "diagnostics": []}
    arrival = _PublishedWhileAwaited(lambda: language_server._store_published_diagnostics(publication))
    language_server._published_diagnostics_arrivals[uri] = arrival
    assert language_server._wait_for_published_diagnostics(uri, after_generation=-1, timeout=_BOUND) == []
    assert arrival.is_set()


def test_additional_workspaces_open_their_representative_files_and_wait_for_indexing(tmp_path: Path) -> None:
    language_server = _server(tmp_path)
    path = _file(tmp_path)
    language_server._abs_workspace_folders_additional = [str(tmp_path / "empty"), str(tmp_path)]
    files = {str(tmp_path / "empty"): None, str(tmp_path): str(path)}
    language_server._find_representative_source_file = files.get  # type: ignore[method-assign]
    language_server._signal_expect_indexing = MagicMock()  # type: ignore[method-assign]
    language_server._wait_for_additional_workspace_indexing = MagicMock()  # type: ignore[method-assign]
    language_server._activate_additional_workspaces()
    assert list(language_server.open_file_buffers) == [path.resolve().as_uri()]
    language_server.server.notify.did_open_text_document.assert_called_once()
    language_server._wait_for_additional_workspace_indexing.assert_called_once_with()


def test_no_additional_workspaces_open_nothing_and_wait_for_nothing(tmp_path: Path) -> None:
    language_server = _server(tmp_path)
    language_server._abs_workspace_folders_additional = []
    language_server._wait_for_additional_workspace_indexing = MagicMock()  # type: ignore[method-assign]
    language_server._activate_additional_workspaces()
    assert language_server.open_file_buffers == {}
    language_server._wait_for_additional_workspace_indexing.assert_not_called()

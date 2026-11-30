"""unit tests for the routes of the language server manager and file change notifier no other test exercises."""

from __future__ import annotations

from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from serena.ls_manager import LanguageServerFactory, LanguageServerFileChangeNotifier, LanguageServerManager, SerialExecutor
from solidlsp import SolidLanguageServer
from solidlsp.ls_config import LanguageServerId
from test.serena.ends import end_with_test, manager_closed_with_test


def _source_file(rel_path: str, mtime: float | None) -> SimpleNamespace:
    """:return: a tracked source file whose stat reports ``mtime``, or raises OSError if it is None"""

    def stat() -> SimpleNamespace:
        if mtime is None:
            raise OSError("gone")
        return SimpleNamespace(st_mtime=mtime)

    return SimpleNamespace(rel_path=rel_path, dir_entry=SimpleNamespace(stat=stat))


def _project(tmp_path: Path, files: list[SimpleNamespace]) -> SimpleNamespace:
    """:return: a project double over ``tmp_path`` that tracks ``files``"""
    return SimpleNamespace(project_root=str(tmp_path), gather_source_files=lambda: list(files))


def _server() -> MagicMock:
    """:return: a running server double"""
    server = MagicMock(spec=SolidLanguageServer)
    server.ls_id = LanguageServerId.PYTHON
    server.is_running.return_value = True
    return server


def _manager(factory: LanguageServerFactory | None = None) -> LanguageServerManager:
    """:return: a manager without servers or project, closed as the test ends"""
    return manager_closed_with_test(LanguageServerManager({}, factory))


class TestFileChangeNotifier:
    """verifies the notifier's stat and notification failure routes."""

    def test_a_file_that_cannot_be_stated_is_left_out(self, tmp_path: Path) -> None:
        project = _project(tmp_path, [_source_file("kept.py", 1.0), _source_file("gone.py", None)])
        notifier = LanguageServerFileChangeNotifier(project, MagicMock(), initial_poll=False)  # type: ignore[arg-type]
        end_with_test(notifier.close)

        assert notifier._current_mtimes() == {"kept.py": 1.0}

    def test_failed_notifications_are_logged_and_the_events_still_counted(self, tmp_path: Path) -> None:
        files: list[SimpleNamespace] = []
        server = _server()
        server.is_ignored_path.return_value = False
        server.server = MagicMock()
        server.server.notify.did_change_watched_files.side_effect = RuntimeError("notify")
        server.notify_files_created.side_effect = RuntimeError("created")
        server.open_file.side_effect = RuntimeError("open")
        manager = SimpleNamespace(iter_language_servers=lambda: iter([server]))
        notifier = LanguageServerFileChangeNotifier(_project(tmp_path, files), manager, initial_poll=True)  # type: ignore[arg-type]
        end_with_test(notifier.close)

        files.append(_source_file("new.py", 1.0))

        assert notifier.poll_and_notify() == 1
        server.notify_files_created.assert_called_once_with(["new.py"])
        server.open_file.assert_called_once_with("new.py")


class TestManagerConstruction:
    """verifies that a manager has a file change notifier exactly when it is given a project."""

    def test_a_manager_given_a_project_has_a_notifier(self, tmp_path: Path) -> None:
        manager = manager_closed_with_test(LanguageServerManager({}, None, _project(tmp_path, [])))  # type: ignore[arg-type]

        assert isinstance(manager._file_change_notifier, LanguageServerFileChangeNotifier)

    def test_a_manager_given_no_project_has_no_notifier(self) -> None:
        assert _manager()._file_change_notifier is None


class TestSlotChangeRoutes:
    """verifies the slot change routes no other test exercises."""

    def test_a_change_raising_after_it_set_its_outcome_returns_that_outcome(self) -> None:
        def begin(done: Future[str]) -> None:
            done.set_result("set")
            raise RuntimeError("after the outcome")

        assert _manager()._await_slot_change(LanguageServerId.PYTHON, begin) == "set"

    def test_an_addition_whose_start_fails_raises_what_the_start_raised(self) -> None:
        factory = MagicMock(spec=LanguageServerFactory)
        factory.create_language_server.side_effect = RuntimeError("no server")
        manager = _manager(factory)

        with pytest.raises(RuntimeError, match="no server"):
            manager.add_language_server(LanguageServerId.PYTHON)
        assert manager.get_active_language_server_ids() == []

    def test_an_addition_whose_installation_raises_raises_that_failure(self) -> None:
        factory = MagicMock(spec=LanguageServerFactory)
        factory.create_language_server.return_value = _server()
        manager = _manager(factory)

        def install(*args: object) -> None:
            raise RuntimeError("install")

        manager._install = install  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="install"):
            manager.add_language_server(LanguageServerId.PYTHON)


class TestStops:
    """verifies the stops of servers a slot change did not keep."""

    def test_a_stop_after_close_that_raises_stops_the_next_server_and_ends_the_change(self) -> None:
        failing, other = _server(), _server()
        failing.stop.side_effect = RuntimeError("stop")
        done: Future[SolidLanguageServer] = Future()

        LanguageServerManager._stop_after_close([failing, other], done)

        other.stop.assert_called_once_with()
        assert isinstance(done.exception(), SerialExecutor.Ended)

    def test_the_stop_of_the_started_server_is_its_stop(self) -> None:
        started = _server()

        assert _manager()._stop_of(started, started) == started.stop

    def test_the_stop_of_a_replaced_server_saves_its_cache_and_stops_it(self) -> None:
        replaced, started = _server(), _server()

        _manager()._stop_of(replaced, started)()

        replaced.save_cache.assert_called_once_with()
        replaced.stop.assert_called_once_with()
        started.stop.assert_not_called()

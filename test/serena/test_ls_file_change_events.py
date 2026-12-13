"""
Tests the delivery of file changes on disk to the language servers of a project, through
:meth:`LanguageServerManager.sync_file_system_changes`.
"""

import contextvars
import functools
import json
import logging
import os
import queue
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, call

import pytest
from pathspec import PathSpec
from watchdog.events import EVENT_TYPE_CREATED, EventsLostEvent, FileDeletedEvent, FileModifiedEvent, FileMovedEvent, FileSystemEvent
from watchdog.observers.api import BaseObserver

from serena.agent import _SESSION_KEY_VAR, SerenaAgent
from serena.config.serena_config import ProjectConfig, SerenaConfig
from serena.language_backend import BuiltinLanguageBackend
from serena.ls_manager import FileChangeRecordListener, LanguageServerFileChangeNotifier, LanguageServerManager
from serena.project import Project
from serena.tools.config_tools import GetLanguageServerStatusTool
from solidlsp import SolidLanguageServer
from solidlsp.ls_config import LanguageServerId
from solidlsp.lsp_protocol_handler.lsp_types import FileChangeType
from test.serena.ends import registered_with_test


class _RecordingLanguageServer:
    """
    A stand-in language server that records the file changes it is notified of.
    """

    def __init__(self) -> None:
        self.changes: list[tuple[str, FileChangeType]] = []
        self.mock = MagicMock(spec=SolidLanguageServer)
        self.mock.ls_id = LanguageServerId.PYTHON
        self.mock.language = LanguageServerId.PYTHON
        self.mock.is_running.return_value = True
        # the server's own sources, told by the real filename matcher of its language
        self.mock.get_source_fn_matcher.return_value = LanguageServerId.PYTHON.get_source_fn_matcher()
        # the server's own ignore rules: one ignored directory name and no ignore patterns
        self.mock.is_ignored_dirname.side_effect = lambda dirname: dirname == "generated"
        self.mock.config = MagicMock()
        self.mock.config.ignore_spec_of.return_value = PathSpec.from_lines("gitwildmatch", [])
        self.mock.repository_root_path = ""
        for rule in ("is_ignored_classified_path", "_has_ignored_dirname"):
            getattr(self.mock, rule).side_effect = functools.partial(getattr(SolidLanguageServer, rule), self.mock)
        self.mock.server = MagicMock()
        self.mock.server.notify.did_change_watched_files.side_effect = self._record

    def _record(self, params: dict[str, Any]) -> None:
        self.changes.extend((change["uri"], change["type"]) for change in params["changes"])


# bounds the wait for a report only when one is missing; a test that passes waits only as long as the watch takes
_RECORD_TIMEOUT_SECONDS = 5.0


class _QueueingListener(FileChangeRecordListener):
    def __init__(self, recorded: "queue.SimpleQueue[tuple[str, FileChangeType]]") -> None:
        self._recorded = recorded

    def on_change_recorded(self, rel_path: str, change: FileChangeType) -> None:
        self._recorded.put((rel_path, change))


class _ProjectUnderWatch:
    """
    A python project in a temporary directory whose language server manager serves a recording language server.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        (root / "existing.py").write_text("x = 1\n", encoding="utf-8")
        (root / "ignored").mkdir()
        config = SerenaConfig(
            gui_log_window=False,
            web_dashboard=False,
            log_level=logging.ERROR,
            language_backend=BuiltinLanguageBackend.LSP.get_instance(),
        )
        self.project = Project(
            project_root=str(root),
            project_config=ProjectConfig(
                project_name="file_change_events",
                language_servers=[LanguageServerId.PYTHON],
                ignored_paths=["ignored"],
                language_backend=BuiltinLanguageBackend.LSP.get_instance(),
            ),
            serena_config=config,
        )
        self.language_server = _RecordingLanguageServer()
        self.manager = LanguageServerManager({LanguageServerId.PYTHON: self.language_server.mock}, project=self.project)
        self._recorded: queue.SimpleQueue[tuple[str, FileChangeType]] = queue.SimpleQueue()
        self.manager.add_file_change_listener(_QueueingListener(self._recorded))

    def uri(self, relative_path: str) -> str:
        return (self.root / relative_path).as_uri()

    def await_recorded(self, *changes: tuple[str, FileChangeType]) -> None:
        """
        Waits until the notifier has recorded each of the given changes, in any order.
        """
        awaited = set(changes)
        while awaited:
            awaited.discard(self._recorded.get(timeout=_RECORD_TIMEOUT_SECONDS))

    def await_path(self, rel_path: str) -> None:
        """
        Waits until the notifier has recorded a change of the given path, whichever change it is.
        """
        while self._recorded.get(timeout=_RECORD_TIMEOUT_SECONDS)[0] != rel_path:
            pass

    def sync(self, *awaited: tuple[str, FileChangeType]) -> list[tuple[str, FileChangeType]]:
        """
        :param awaited: the changes to wait for the notifier to record before the sync
        :return: the changes the language server is notified of by one sync
        """
        self.await_recorded(*awaited)
        self.language_server.changes.clear()
        num_changes = self.manager.sync_file_system_changes()
        assert num_changes == len(self.language_server.changes)
        return sorted(self.language_server.changes)


@pytest.fixture
def watched(tmp_path: Path) -> Iterator[_ProjectUnderWatch]:
    project = _ProjectUnderWatch(tmp_path.resolve())
    # the files the fixture wrote within the file-system clock tick in which the watch started may be reported
    project.sync()
    yield project
    project.manager.stop_all()


def test_created_file_is_delivered_as_created(watched: _ProjectUnderWatch) -> None:
    (watched.root / "created.py").write_text("y = 2\n", encoding="utf-8")

    assert watched.sync(("created.py", FileChangeType.Created)) == [(watched.uri("created.py"), FileChangeType.Created)]


def _report_creations_only_as_modifications(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Makes the watch report every creation as a modification only, as watchdog does for a file that reuses an inode it
    saw earlier.
    """
    forward = LanguageServerFileChangeNotifier._EventForwarder.on_any_event

    def forward_all_but_creations(forwarder: Any, event: FileSystemEvent) -> None:
        if event.event_type != EVENT_TYPE_CREATED:
            forward(forwarder, event)

    monkeypatch.setattr(LanguageServerFileChangeNotifier._EventForwarder, "on_any_event", forward_all_but_creations)


def test_created_file_reported_only_as_modified_is_delivered_as_created(
    watched: _ProjectUnderWatch, monkeypatch: pytest.MonkeyPatch
) -> None:
    _report_creations_only_as_modifications(monkeypatch)
    (watched.root / "created.py").write_text("y = 2\n", encoding="utf-8")

    assert watched.sync(("created.py", FileChangeType.Created)) == [(watched.uri("created.py"), FileChangeType.Created)]


def test_file_created_and_deleted_between_syncs_reported_only_as_modified_and_deleted_is_not_delivered(
    watched: _ProjectUnderWatch, monkeypatch: pytest.MonkeyPatch
) -> None:
    _report_creations_only_as_modifications(monkeypatch)
    (watched.root / "transient.py").write_text("y = 2\n", encoding="utf-8")
    (watched.root / "transient.py").unlink()

    assert watched.sync(("transient.py", FileChangeType.Deleted)) == []


_NO_CREATION_TIMES_DECISION = "decision://serena/file_change_events/enumeration_window_creation_delivered_as_changed_without_creation_times"


def _act_while_enumerating(monkeypatch: pytest.MonkeyPatch, act: Callable[[Path], None], before_gathering: bool) -> threading.Event:
    """
    Makes the notifier's owner, as it enumerates the known files after the watch has started, apply the action to the
    project root, before or after it gathers the source files. It acts once the test has asked for a listener, whose
    registration then precedes the action's changes in the owner's inbox, so that the listener is told of them.

    :return: the event to set once the test's listener is asked for
    """
    gather_source_files = Project.gather_source_files
    listening = threading.Event()

    def gather_acting(project: Project) -> Any:
        if threading.current_thread().name != "ls-file-change-notifier":
            return gather_source_files(project)
        assert listening.wait(_RECORD_TIMEOUT_SECONDS)
        if before_gathering:
            act(Path(project.project_root))
        source_files = list(gather_source_files(project))
        if not before_gathering:
            act(Path(project.project_root))
        return source_files

    monkeypatch.setattr(Project, "gather_source_files", gather_acting)
    return listening


@pytest.mark.xfail(not hasattr(os.stat_result, "st_birthtime"), reason=_NO_CREATION_TIMES_DECISION, strict=True)
def test_file_created_while_the_known_files_are_enumerated_is_delivered_as_created(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    listening = _act_while_enumerating(monkeypatch, lambda root: (root / "racing.py").write_text("y = 2\n", encoding="utf-8"), True)
    project = _ProjectUnderWatch(tmp_path.resolve())
    listening.set()
    try:
        project.await_path("racing.py")

        assert (project.uri("racing.py"), FileChangeType.Created) in project.sync()
    finally:
        project.manager.stop_all()


def test_file_created_after_its_directory_was_enumerated_is_delivered_as_created(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    listening = _act_while_enumerating(monkeypatch, lambda root: (root / "late.py").write_text("y = 2\n", encoding="utf-8"), False)
    project = _ProjectUnderWatch(tmp_path.resolve())
    listening.set()
    try:
        assert (project.uri("late.py"), FileChangeType.Created) in project.sync(("late.py", FileChangeType.Created))
    finally:
        project.manager.stop_all()


def test_file_changed_while_the_known_files_are_enumerated_is_delivered_as_deleted_once_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def change(root: Path) -> None:
        with open(root / "existing.py", "a", encoding="utf-8") as f:
            f.write("y = 2\n")

    listening = _act_while_enumerating(monkeypatch, change, True)
    project = _ProjectUnderWatch(tmp_path.resolve())
    listening.set()
    try:
        project.await_recorded(("existing.py", FileChangeType.Changed))
        (project.root / "existing.py").unlink()

        assert project.sync(("existing.py", FileChangeType.Deleted)) == [(project.uri("existing.py"), FileChangeType.Deleted)]
    finally:
        project.manager.stop_all()


def test_file_deleted_while_the_known_files_are_enumerated_is_delivered_as_deleted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    listening = _act_while_enumerating(monkeypatch, lambda root: (root / "existing.py").unlink(), False)
    project = _ProjectUnderWatch(tmp_path.resolve())
    listening.set()
    try:
        assert (project.uri("existing.py"), FileChangeType.Deleted) in project.sync(("existing.py", FileChangeType.Deleted))
    finally:
        project.manager.stop_all()


def test_directory_moved_into_the_tree_is_delivered_as_its_created_files(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    # the files keep the ctime they had outside, from before the watch started
    outside = tmp_path_factory.mktemp("outside") / "pkg"
    outside.mkdir()
    (outside / "a.py").write_text("a = 1\n", encoding="utf-8")
    project = _ProjectUnderWatch(tmp_path_factory.mktemp("root").resolve())
    try:
        project.sync()
        outside.rename(project.root / "pkg")

        assert project.sync(("pkg/a.py", FileChangeType.Created)) == [(project.uri("pkg/a.py"), FileChangeType.Created)]
    finally:
        project.manager.stop_all()


def test_failed_enumeration_of_the_known_files_is_logged_and_changes_still_delivered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def gather_failing(project: Project) -> Any:
        raise PermissionError("enumeration")

    monkeypatch.setattr(Project, "gather_source_files", gather_failing)
    with caplog.at_level(logging.ERROR):
        project = _ProjectUnderWatch(tmp_path.resolve())
    try:
        with open(project.root / "existing.py", "a", encoding="utf-8") as f:
            f.write("y = 2\n")
        project.await_recorded(("existing.py", FileChangeType.Changed))
        (project.root / "existing.py").unlink()

        assert (project.uri("existing.py"), FileChangeType.Deleted) in project.sync(("existing.py", FileChangeType.Deleted))
        assert "enumeration" in {record.exc_info[1].args[0] for record in caplog.records if record.exc_info}
    finally:
        project.manager.stop_all()


def test_modified_file_is_delivered_as_changed(watched: _ProjectUnderWatch) -> None:
    with open(watched.root / "existing.py", "a", encoding="utf-8") as f:
        f.write("z = 3\n")

    assert watched.sync(("existing.py", FileChangeType.Changed)) == [(watched.uri("existing.py"), FileChangeType.Changed)]


def test_deleted_file_is_delivered_as_deleted(watched: _ProjectUnderWatch) -> None:
    (watched.root / "existing.py").unlink()

    assert watched.sync(("existing.py", FileChangeType.Deleted)) == [(watched.uri("existing.py"), FileChangeType.Deleted)]


def test_a_deleted_file_is_forgotten_by_each_language_server(watched: _ProjectUnderWatch) -> None:
    (watched.root / "existing.py").unlink()
    # the event the watch reports for the deletion, given as well where the watch's own report is slow or missing
    watched.manager._file_change_notifier._inbox.put(FileDeletedEvent(str(watched.root / "existing.py")))

    watched.sync(("existing.py", FileChangeType.Deleted))

    watched.language_server.mock.forget_files.assert_called_once_with(["existing.py"])
    # a sync with no change recorded since tells no language server anything
    assert watched.sync() == []
    watched.language_server.mock.forget_files.assert_called_once()


def test_renamed_file_is_delivered_as_deleted_and_created(watched: _ProjectUnderWatch) -> None:
    (watched.root / "existing.py").rename(watched.root / "renamed.py")

    assert watched.sync(("existing.py", FileChangeType.Deleted), ("renamed.py", FileChangeType.Created)) == sorted(
        [(watched.uri("existing.py"), FileChangeType.Deleted), (watched.uri("renamed.py"), FileChangeType.Created)]
    )


def test_file_saved_over_a_known_file_and_then_deleted_is_delivered_as_deleted(watched: _ProjectUnderWatch) -> None:
    # an editor's atomic save: a temporary file renamed over the known existing.py, in one directory
    (watched.root / "existing.py.tmp").write_text("x = 2\n", encoding="utf-8")
    (watched.root / "existing.py.tmp").rename(watched.root / "existing.py")
    watched.await_recorded(("existing.py", FileChangeType.Changed))
    (watched.root / "existing.py").unlink()

    assert watched.sync(("existing.py", FileChangeType.Deleted)) == [(watched.uri("existing.py"), FileChangeType.Deleted)]


def test_created_file_in_a_directory_the_language_server_ignores_is_not_opened(watched: _ProjectUnderWatch) -> None:
    (watched.root / "generated").mkdir()
    (watched.root / "generated" / "out.py").write_text("y = 2\n", encoding="utf-8")

    assert watched.sync(("generated/out.py", FileChangeType.Created)) == [(watched.uri("generated/out.py"), FileChangeType.Created)]
    assert call("generated/out.py") not in watched.language_server.mock.open_file.call_args_list
    assert all("generated/out.py" not in c.args[0] for c in watched.language_server.mock.notify_files_created.call_args_list)


def test_created_file_that_is_not_the_language_servers_source_is_not_opened(watched: _ProjectUnderWatch) -> None:
    # a server of another language, whose source filename matcher rejects a python file
    watched.language_server.mock.get_source_fn_matcher.return_value = LanguageServerId.TYPESCRIPT.get_source_fn_matcher()
    (watched.root / "created.py").write_text("y = 2\n", encoding="utf-8")

    assert watched.sync(("created.py", FileChangeType.Created)) == [(watched.uri("created.py"), FileChangeType.Created)]
    assert call("created.py") not in watched.language_server.mock.open_file.call_args_list


def test_change_is_delivered_by_a_sync_after_the_watch_reports_it(watched: _ProjectUnderWatch) -> None:
    for i in range(20):
        name = f"round{i}.py"
        (watched.root / name).write_text(f"v{i} = {i}\n", encoding="utf-8")

        # watchdog may report the write as the creation alone
        changes = watched.sync((name, FileChangeType.Created))
        # a report of an earlier round's write that the watch made after that round's sync goes to this one
        earlier = {(watched.uri(f"round{j}.py"), FileChangeType.Changed) for j in range(i)}
        assert (watched.uri(name), FileChangeType.Created) in changes, f"sync {i}"
        assert set(changes) - {(watched.uri(name), FileChangeType.Created)} <= earlier, f"sync {i}: {changes}"


def test_file_created_and_deleted_between_syncs_is_not_delivered(watched: _ProjectUnderWatch) -> None:
    (watched.root / "transient.py").write_text("y = 2\n", encoding="utf-8")
    (watched.root / "transient.py").unlink()

    assert watched.sync(("transient.py", FileChangeType.Deleted)) == []


def test_file_deleted_and_recreated_between_syncs_is_delivered_as_changed(watched: _ProjectUnderWatch) -> None:
    (watched.root / "existing.py").unlink()
    (watched.root / "existing.py").write_text("x = 2\n", encoding="utf-8")

    assert watched.sync(("existing.py", FileChangeType.Deleted), ("existing.py", FileChangeType.Created)) == [
        (watched.uri("existing.py"), FileChangeType.Changed)
    ]


def test_file_changed_twice_between_syncs_is_delivered_as_changed_once(watched: _ProjectUnderWatch) -> None:
    for i in range(2):
        with open(watched.root / "existing.py", "a", encoding="utf-8") as f:
            f.write(f"z{i} = {i}\n")

    assert watched.sync(("existing.py", FileChangeType.Changed)) == [(watched.uri("existing.py"), FileChangeType.Changed)]


def test_link_in_trusted_project_is_delivered(watched: _ProjectUnderWatch) -> None:
    os.symlink(watched.root / "existing.py", watched.root / "link.py")

    assert watched.sync(("link.py", FileChangeType.Created)) == [(watched.uri("link.py"), FileChangeType.Created)]


def test_file_changed_and_deleted_between_syncs_is_delivered_as_deleted(watched: _ProjectUnderWatch) -> None:
    with open(watched.root / "existing.py", "a", encoding="utf-8") as f:
        f.write("z = 3\n")
    (watched.root / "existing.py").unlink()

    assert watched.sync(("existing.py", FileChangeType.Deleted)) == [(watched.uri("existing.py"), FileChangeType.Deleted)]


def test_directory_renamed_in_the_tree_is_delivered_as_its_files_deleted_and_created(watched: _ProjectUnderWatch) -> None:
    (watched.root / "pkg" / "sub").mkdir(parents=True)
    (watched.root / "pkg" / "a.py").write_text("a = 1\n", encoding="utf-8")
    (watched.root / "pkg" / "sub" / "b.py").write_text("b = 1\n", encoding="utf-8")
    watched.sync(("pkg/a.py", FileChangeType.Created), ("pkg/sub/b.py", FileChangeType.Created))
    # both paths lie in the root directory, whose changes FSEvents keeps in order
    (watched.root / "pkg").rename(watched.root / "pkg2")

    renamed = [("pkg/a.py", FileChangeType.Deleted), ("pkg/sub/b.py", FileChangeType.Deleted)]
    renamed += [("pkg2/a.py", FileChangeType.Created), ("pkg2/sub/b.py", FileChangeType.Created)]
    assert watched.sync(*renamed) == sorted((watched.uri(rel_path), change) for rel_path, change in renamed)


def test_directory_moved_out_of_the_tree_is_delivered_as_its_deleted_files(
    watched: _ProjectUnderWatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    (watched.root / "pkg" / "sub").mkdir(parents=True)
    (watched.root / "pkg" / "a.py").write_text("a = 1\n", encoding="utf-8")
    (watched.root / "pkg" / "sub" / "b.py").write_text("b = 1\n", encoding="utf-8")
    (watched.root / "pkg" / "notes.txt").write_text("text\n", encoding="utf-8")
    watched.sync(("pkg/a.py", FileChangeType.Created), ("pkg/sub/b.py", FileChangeType.Created))
    (watched.root / "pkg").rename(tmp_path_factory.mktemp("outside") / "pkg")

    assert watched.sync(("pkg/a.py", FileChangeType.Deleted), ("pkg/sub/b.py", FileChangeType.Deleted)) == sorted(
        [(watched.uri("pkg/a.py"), FileChangeType.Deleted), (watched.uri("pkg/sub/b.py"), FileChangeType.Deleted)]
    )


def test_removed_empty_directory_is_not_delivered(watched: _ProjectUnderWatch) -> None:
    (watched.root / "pkg").mkdir()
    watched.sync()
    (watched.root / "pkg").rmdir()
    (watched.root / "after.py").write_text("y = 2\n", encoding="utf-8")

    assert watched.sync(("after.py", FileChangeType.Created)) == [(watched.uri("after.py"), FileChangeType.Created)]


def test_file_in_nested_directory_is_delivered(watched: _ProjectUnderWatch) -> None:
    (watched.root / "pkg" / "sub").mkdir(parents=True)
    (watched.root / "pkg" / "sub" / "mod.py").write_text("y = 2\n", encoding="utf-8")

    assert watched.sync(("pkg/sub/mod.py", FileChangeType.Created)) == [(watched.uri("pkg/sub/mod.py"), FileChangeType.Created)]


def test_link_in_untrusted_project_is_not_delivered(watched: _ProjectUnderWatch) -> None:
    watched.project.serena_config.trusted_project_path_patterns.clear()
    os.symlink(watched.root / "existing.py", watched.root / "link.py")
    (watched.root / "after.py").write_text("y = 2\n", encoding="utf-8")

    assert watched.sync(("after.py", FileChangeType.Created)) == [(watched.uri("after.py"), FileChangeType.Created)]


def test_failing_notifications_are_logged_and_the_events_still_counted(
    watched: _ProjectUnderWatch, caplog: pytest.LogCaptureFixture
) -> None:
    language_server = watched.language_server.mock
    language_server.server.notify.did_change_watched_files.side_effect = RuntimeError("notify")
    language_server.notify_files_created.side_effect = RuntimeError("created")
    language_server.open_file.side_effect = RuntimeError("open")
    (watched.root / "created.py").write_text("y = 2\n", encoding="utf-8")
    watched.await_recorded(("created.py", FileChangeType.Created))

    with caplog.at_level(logging.ERROR):
        assert watched.manager.sync_file_system_changes() == 1

    assert {record.exc_info[1].args[0] for record in caplog.records if record.exc_info} == {"notify", "created", "open"}


def test_sync_after_stop_sends_nothing(watched: _ProjectUnderWatch) -> None:
    watched.manager.stop_all()
    (watched.root / "created.py").write_text("y = 2\n", encoding="utf-8")

    assert watched.sync() == []


def test_change_is_delivered_once(watched: _ProjectUnderWatch) -> None:
    (watched.root / "created.py").write_text("y = 2\n", encoding="utf-8")
    watched.sync(("created.py", FileChangeType.Created), ("created.py", FileChangeType.Changed))

    assert watched.sync() == []


def test_non_source_file_is_not_delivered(watched: _ProjectUnderWatch) -> None:
    # FSEvents keeps the order of the changes in one directory
    (watched.root / "notes.txt").write_text("text\n", encoding="utf-8")
    (watched.root / "after.py").write_text("y = 2\n", encoding="utf-8")

    assert watched.sync(("after.py", FileChangeType.Created)) == [(watched.uri("after.py"), FileChangeType.Created)]


def test_file_moved_into_an_ignored_directory_is_delivered_as_deleted_only(watched: _ProjectUnderWatch) -> None:
    # one rename, reported as one move: its destination is filtered as its source's deletion is recorded
    (watched.root / "existing.py").rename(watched.root / "ignored" / "hidden.py")

    assert watched.sync(("existing.py", FileChangeType.Deleted)) == [(watched.uri("existing.py"), FileChangeType.Deleted)]


def test_file_moved_out_of_the_tree_is_delivered_as_deleted(watched: _ProjectUnderWatch, tmp_path_factory: pytest.TempPathFactory) -> None:
    # the event inotify reports for a file moved out of the watched tree
    outside = tmp_path_factory.mktemp("outside") / "existing.py"
    watched.manager._file_change_notifier._inbox.put(FileMovedEvent(str(watched.root / "existing.py"), str(outside)))

    assert watched.sync(("existing.py", FileChangeType.Deleted)) == [(watched.uri("existing.py"), FileChangeType.Deleted)]


@pytest.mark.skipif(not hasattr(os.stat_result, "st_birthtime"), reason="inotify reports no change made before the watch started")
def test_change_reported_for_a_known_file_unchanged_since_the_watch_started_is_not_delivered(watched: _ProjectUnderWatch) -> None:
    # the event FSEvents can report after the watch started for the fixture's write of existing.py before it
    watched.manager._file_change_notifier._inbox.put(FileModifiedEvent(str(watched.root / "existing.py")))
    (watched.root / "after.py").write_text("y = 2\n", encoding="utf-8")

    assert watched.sync(("after.py", FileChangeType.Created)) == [(watched.uri("after.py"), FileChangeType.Created)]


def test_failing_listener_is_logged_and_the_change_still_delivered(watched: _ProjectUnderWatch, caplog: pytest.LogCaptureFixture) -> None:
    class _FailingListener(FileChangeRecordListener):
        def on_change_recorded(self, rel_path: str, change: FileChangeType) -> None:
            raise RuntimeError("listener")

    watched.manager.add_file_change_listener(_FailingListener())
    (watched.root / "created.py").write_text("y = 2\n", encoding="utf-8")

    with caplog.at_level(logging.ERROR):
        changes = watched.sync(("created.py", FileChangeType.Created))

    assert changes == [(watched.uri("created.py"), FileChangeType.Created)]
    assert "listener" in {record.exc_info[1].args[0] for record in caplog.records if record.exc_info}


def test_failing_listener_keeps_the_rest_of_a_removed_directory_delivered(
    watched: _ProjectUnderWatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    class _FailingListener(FileChangeRecordListener):
        def on_change_recorded(self, rel_path: str, change: FileChangeType) -> None:
            raise RuntimeError("listener")

    (watched.root / "pkg").mkdir()
    (watched.root / "pkg" / "a.py").write_text("a = 1\n", encoding="utf-8")
    (watched.root / "pkg" / "b.py").write_text("b = 1\n", encoding="utf-8")
    watched.sync(("pkg/a.py", FileChangeType.Created), ("pkg/b.py", FileChangeType.Created))
    watched.manager.add_file_change_listener(_FailingListener())
    (watched.root / "pkg").rename(tmp_path_factory.mktemp("outside") / "pkg")

    assert watched.sync(("pkg/a.py", FileChangeType.Deleted), ("pkg/b.py", FileChangeType.Deleted)) == sorted(
        [(watched.uri("pkg/a.py"), FileChangeType.Deleted), (watched.uri("pkg/b.py"), FileChangeType.Deleted)]
    )


def test_event_failing_to_process_is_logged_and_later_changes_still_delivered(
    watched: _ProjectUnderWatch, caplog: pytest.LogCaptureFixture
) -> None:
    # an event naming no path, which the owner cannot process
    watched.manager._file_change_notifier._inbox.put(FileModifiedEvent(None))  # type: ignore[arg-type]
    (watched.root / "created.py").write_text("y = 2\n", encoding="utf-8")

    with caplog.at_level(logging.ERROR):
        changes = watched.sync(("created.py", FileChangeType.Created))

    assert changes == [(watched.uri("created.py"), FileChangeType.Created)]
    assert any("Failed to process" in record.getMessage() for record in caplog.records)


class _StoppingInbox:
    """
    An inbox that lets the notifier stop between a sync's check for a stopped notifier and its request reaching the
    inbox, and leaves a listener registration queued behind the stop.
    """

    def __init__(self, notifier: LanguageServerFileChangeNotifier) -> None:
        self._notifier = notifier
        self._inbox = notifier._inbox

    def put(self, item: object) -> None:
        if isinstance(item, self._notifier._SyncRequest):
            self._notifier.stop()
            self._inbox.put(self._notifier._AddListener(_QueueingListener(queue.SimpleQueue())))
        self._inbox.put(item)

    def get(self) -> object:
        return self._inbox.get()

    def get_nowait(self) -> object:
        return self._inbox.get_nowait()


def test_sync_queued_behind_a_concurrent_stop_sends_nothing(watched: _ProjectUnderWatch) -> None:
    notifier = watched.manager._file_change_notifier
    (watched.root / "created.py").write_text("y = 2\n", encoding="utf-8")
    watched.await_recorded(("created.py", FileChangeType.Created))
    notifier._inbox = _StoppingInbox(notifier)

    assert watched.manager.sync_file_system_changes() == 0
    assert watched.language_server.changes == []


def test_watch_marks_its_start_in_the_root_when_the_data_folder_lies_outside(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = str(tmp_path_factory.mktemp("data"))
    monkeypatch.setattr(Project, "path_to_serena_data_folder", lambda self: outside)
    project = _ProjectUnderWatch(tmp_path_factory.mktemp("root").resolve())
    try:
        project.sync()
        (project.root / "created.py").write_text("y = 2\n", encoding="utf-8")

        assert project.sync(("created.py", FileChangeType.Created)) == [(project.uri("created.py"), FileChangeType.Created)]
    finally:
        project.manager.stop_all()


@pytest.mark.skipif(os.geteuid() == 0, reason="the superuser writes into a read-only directory")
def test_watch_of_a_read_only_root_whose_data_folder_lies_outside_delivers_changes(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = str(tmp_path_factory.mktemp("data"))
    root = tmp_path_factory.mktemp("root").resolve()
    (root / "pkg").mkdir()

    def data_folder_of_a_read_only_root(project: Project) -> str:
        root.chmod(0o555)
        return outside

    monkeypatch.setattr(Project, "path_to_serena_data_folder", data_folder_of_a_read_only_root)
    try:
        project = _ProjectUnderWatch(root)
        try:
            project.sync()
            (root / "pkg" / "created.py").write_text("y = 2\n", encoding="utf-8")

            assert project.sync(("pkg/created.py", FileChangeType.Created)) == [(project.uri("pkg/created.py"), FileChangeType.Created)]
        finally:
            project.manager.stop_all()
    finally:
        root.chmod(0o755)


def test_manager_whose_watch_fails_to_start_is_made_and_syncs_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def start_failing(observer: BaseObserver) -> None:
        raise OSError("inotify watch limit reached")

    monkeypatch.setattr(BaseObserver, "start", start_failing)
    with caplog.at_level(logging.ERROR):
        project = _ProjectUnderWatch(tmp_path.resolve())
    try:
        assert project.manager.sync_file_system_changes() == 0
        assert "inotify watch limit reached" in {str(record.exc_info[1]) for record in caplog.records if record.exc_info}
        assert str(project.manager.get_file_change_watch_failure()) == "inotify watch limit reached"
    finally:
        project.manager.stop_all()


def test_watch_that_started_reports_no_failure(watched: _ProjectUnderWatch) -> None:
    assert watched.manager.get_file_change_watch_failure() is None


def test_manager_without_a_project_syncs_nothing_and_takes_no_listener() -> None:
    manager = LanguageServerManager({LanguageServerId.PYTHON: _RecordingLanguageServer().mock})

    manager.add_file_change_listener(_QueueingListener(queue.SimpleQueue()))

    assert manager.sync_file_system_changes() == 0
    assert manager.get_file_change_watch_failure() is None


def test_changes_whose_events_the_watch_lost_are_delivered_after_its_loss_report(
    watched: _ProjectUnderWatch, monkeypatch: pytest.MonkeyPatch
) -> None:
    (watched.root / "kept.py").write_text("k = 1\n", encoding="utf-8")
    (watched.root / "gone.py").write_text("g = 1\n", encoding="utf-8")
    watched.sync(("kept.py", FileChangeType.Created), ("gone.py", FileChangeType.Created))
    # the kernel drops the events of the following changes, and the watch reports the loss; existing.py is unchanged
    monkeypatch.setattr(LanguageServerFileChangeNotifier._EventForwarder, "on_any_event", lambda forwarder, event: None)
    (watched.root / "kept.py").write_text("k = 2\n", encoding="utf-8")
    (watched.root / "new.py").write_text("n = 1\n", encoding="utf-8")
    (watched.root / "gone.py").unlink()
    notifier = watched.manager._file_change_notifier
    assert notifier is not None
    notifier._inbox.put(EventsLostEvent(str(watched.root), is_directory=True))

    expected = [("gone.py", FileChangeType.Deleted), ("kept.py", FileChangeType.Changed), ("new.py", FileChangeType.Created)]

    assert watched.sync(*expected) == [(watched.uri(rel_path), change) for rel_path, change in expected]
    lost = watched.manager.get_file_change_events_lost()
    assert lost is not None and lost.to_json_dict()["count"] == 1


def test_change_after_servers_stopped_but_watch_kept_reaches_the_revived_servers(watched: _ProjectUnderWatch) -> None:
    # the idle stop stops the servers and keeps the watch; the servers revive through the same manager
    watched.manager.stop_all(save_cache=True, stop_file_change_watch=False)
    (watched.root / "after_idle.py").write_text("a = 1\n", encoding="utf-8")

    assert watched.sync(("after_idle.py", FileChangeType.Created)) == [(watched.uri("after_idle.py"), FileChangeType.Created)]


def test_change_after_an_idle_stop_of_the_servers_is_delivered(watched: _ProjectUnderWatch) -> None:
    agent = SerenaAgent(
        serena_config=SerenaConfig(gui_log_window=False, web_dashboard=False, log_level=logging.ERROR, language_server_idle_timeout=0.2)
    )
    try:
        # the project held by a session on which no tool call runs, so that its servers are stopped for idleness
        registered_with_test(watched.project)
        watched.project.language_server_manager = watched.manager

        def activate() -> None:
            _SESSION_KEY_VAR.set("session-1")
            agent._activate_project(watched.project, update_active_modes=False, update_active_tools=False)

        stopped = threading.Event()
        watched.language_server.mock.stop.side_effect = lambda *args, **kwargs: stopped.set()
        contextvars.copy_context().run(activate)
        assert stopped.wait(_RECORD_TIMEOUT_SECONDS)

        (watched.root / "after_idle.py").write_text("a = 1\n", encoding="utf-8")

        assert watched.sync(("after_idle.py", FileChangeType.Created)) == [(watched.uri("after_idle.py"), FileChangeType.Created)]
    finally:
        agent.on_shutdown(timeout=0.1)


def test_status_tool_reports_the_watchs_loss_reports(watched: _ProjectUnderWatch) -> None:
    agent = SerenaAgent(serena_config=SerenaConfig(gui_log_window=False, web_dashboard=False, log_level=logging.ERROR))
    try:
        registered_with_test(watched.project)
        watched.project.language_server_manager = watched.manager
        agent._activate_project(watched.project, update_active_modes=False, update_active_tools=False)
        notifier = watched.manager._file_change_notifier
        assert notifier is not None
        notifier._inbox.put(EventsLostEvent(str(watched.root), is_directory=True))
        # the notifier's owner answers the sync after it has handled the loss report queued before it
        watched.manager.sync_file_system_changes()

        payload = json.loads(GetLanguageServerStatusTool(agent=agent).apply())

        assert payload["file_change_events_lost"] is not None and payload["file_change_events_lost"]["count"] == 1
    finally:
        agent.on_shutdown(timeout=0.1)


def test_watch_that_lost_no_events_reports_no_loss(watched: _ProjectUnderWatch) -> None:
    assert watched.manager.get_file_change_events_lost() is None


def test_watch_whose_owner_thread_fails_to_start_is_stopped_and_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    start_thread = threading.Thread.start
    observers: list[BaseObserver] = []

    def start_failing_for_the_owner(thread: threading.Thread) -> None:
        if isinstance(thread, BaseObserver):
            observers.append(thread)
        if thread.name == "ls-file-change-notifier":
            raise RuntimeError("can't start new thread")
        start_thread(thread)

    monkeypatch.setattr(threading.Thread, "start", start_failing_for_the_owner)
    project = _ProjectUnderWatch(tmp_path.resolve())
    try:
        assert str(project.manager.get_file_change_watch_failure()) == "can't start new thread"
        assert observers and not any(observer.is_alive() for observer in observers)
    finally:
        project.manager.stop_all()


def test_second_deletion_of_a_path_is_delivered_as_one_deletion() -> None:
    pending = LanguageServerFileChangeNotifier._PendingChanges()

    pending.record("gone.py", FileChangeType.Deleted)
    pending.record("gone.py", FileChangeType.Deleted)

    assert pending.take() == [("gone.py", FileChangeType.Deleted)]


def test_file_deleted_and_recreated_after_a_failed_enumeration_is_delivered_as_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def gather_failing(project: Project) -> Any:
        raise PermissionError("enumeration")

    monkeypatch.setattr(Project, "gather_source_files", gather_failing)
    project = _ProjectUnderWatch(tmp_path.resolve())
    try:
        (project.root / "existing.py").unlink()
        project.await_recorded(("existing.py", FileChangeType.Deleted))
        (project.root / "existing.py").write_text("y = 2\n", encoding="utf-8")

        assert project.sync(("existing.py", FileChangeType.Changed)) == [(project.uri("existing.py"), FileChangeType.Changed)]
    finally:
        project.manager.stop_all()


def test_sync_lists_no_directory_and_stats_no_file(watched: _ProjectUnderWatch, monkeypatch: pytest.MonkeyPatch) -> None:
    # a changed file, whose delivery calls no method of the stand-in language server that reads it
    with open(watched.root / "existing.py", "a", encoding="utf-8") as f:
        f.write("y = 2\n")
    watched.await_recorded(("existing.py", FileChangeType.Changed))
    syncing_thread = threading.get_ident()
    file_system_reads: list[str] = []

    def recording(name: str, original: Callable[..., Any]) -> Callable[..., Any]:
        def call(*args: Any, **kwargs: Any) -> Any:
            if threading.get_ident() == syncing_thread:
                file_system_reads.append(name)
            return original(*args, **kwargs)

        return call

    for name in ("scandir", "stat", "lstat", "listdir", "walk"):
        monkeypatch.setattr(os, name, recording(name, getattr(os, name)))

    changes = watched.sync()

    assert file_system_reads == []
    assert changes == [(watched.uri("existing.py"), FileChangeType.Changed)]

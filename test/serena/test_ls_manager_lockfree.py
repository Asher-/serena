"""unit tests for concurrent restarts and freshness checks of one language server.

many callers that restart one language at the same time must each receive a running server, the starts of the servers
they cause must not overlap, and every server created for the language but not held by the manager must be stopped.
many callers that check the freshness of the files at the same time must together notify each change exactly once.
Orderings are proven on gates and barriers; the timeouts below only bound how long a broken implementation can hang a
test.
"""

from __future__ import annotations

import os
import queue
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from serena.config.serena_config import ProjectConfig, SerenaConfig
from serena.language_backend import BuiltinLanguageBackend
from serena.ls_manager import LanguageServerFactory, LanguageServerFileChangeNotifier, LanguageServerManager, SerialExecutor
from serena.project import Project
from solidlsp import SolidLanguageServer
from solidlsp.ls_config import LanguageServerId
from solidlsp.lsp_protocol_handler.lsp_types import FileChangeType
from test.serena.ends import end_with_test, manager_closed_with_test

_GATE_TIMEOUT = 5.0
"""the seconds a test waits on a gate before failing; a bound on a hang, never the ordering under test"""

_CALLERS = 8
"""the number of callers that act on one language server at the same time"""

_CHANGES = sorted([("kept.py", FileChangeType.Changed), ("gone.py", FileChangeType.Deleted), ("new.py", FileChangeType.Created)])
"""the changes notified, by file name, once kept.py is edited, gone.py deleted and new.py created"""


def _notified(server: MagicMock) -> list[tuple[str, FileChangeType]]:
    """:return: the names of the files, and their changes, the server was last notified of, in order of name"""
    (params,), _ = server.server.notify.did_change_watched_files.call_args
    return sorted((change["uri"].rsplit("/", 1)[-1], change["type"]) for change in params["changes"])


class _RecordingLanguageServerFactory(LanguageServerFactory):
    """
    A factory double whose servers are mocks that report running and whose starts record, in :attr:`start_trace`,
    when they are entered and left.
    """

    def __init__(self) -> None:
        # the base constructor is deliberately not invoked: it validates paths and builds file filters, neither of
        # which is needed here
        self.created: list[SolidLanguageServer] = []
        self.start_trace: list[str] = []
        self.start_gate = threading.Event()
        """lets every start go on"""
        self.start_gate.set()
        self.start_entered = threading.Event()
        """set as a start is entered"""

    def create_language_server(self, language: LanguageServerId) -> SolidLanguageServer:  # type: ignore[override]
        server = MagicMock(spec=SolidLanguageServer)
        server.language = language
        server.ls_id = language
        server.is_running.return_value = True
        server.start.side_effect = self._start
        self.created.append(server)
        return server

    def _start(self) -> None:
        self.start_trace.append("enter")
        self.start_entered.set()
        assert self.start_gate.wait(_GATE_TIMEOUT)
        self.start_trace.append("leave")


def _observed_submissions(monkeypatch: pytest.MonkeyPatch) -> "queue.SimpleQueue[str]":
    """
    :param monkeypatch: observes the executors for the calling test alone
    :return: the names of the executors work is submitted to from now on, each once its work is submitted
    """
    submissions: queue.SimpleQueue[str] = queue.SimpleQueue()
    submit = SerialExecutor._submit

    def observed(executor: SerialExecutor, work: SerialExecutor._Work) -> None:
        submit(executor, work)
        submissions.put(executor.name)

    monkeypatch.setattr(SerialExecutor, "_submit", observed)
    return submissions


@contextmanager
def _running_concurrently(target: Callable[[], object], count: int) -> Iterator[None]:
    """
    Runs ``target`` on ``count`` threads that are released together, and waits at its end for all of them to finish.

    :param target: the function each thread runs
    :param count: the number of threads
    """
    release = threading.Barrier(count, timeout=_GATE_TIMEOUT)

    def run() -> None:
        release.wait()
        target()

    threads = [threading.Thread(target=run, daemon=True) for _ in range(count)]
    for thread in threads:
        thread.start()
    yield
    for thread in threads:
        thread.join(timeout=_GATE_TIMEOUT)
    assert not any(thread.is_alive() for thread in threads), "a caller never returned"


def _run_concurrently(target: Callable[[], object], count: int) -> None:
    """
    Runs ``target`` on ``count`` threads that are released together and waits for all of them to finish.

    :param target: the function each thread runs
    :param count: the number of threads
    """
    with _running_concurrently(target, count):
        pass


class TestConcurrentRestartsOfOneLanguage:
    """verifies that concurrent restarts of one language serialise and leave exactly one server running."""

    @pytest.fixture
    def restarted(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> tuple[_RecordingLanguageServerFactory, LanguageServerManager, list[SolidLanguageServer]]:
        """:return: the factory of a manager holding a running Python server, the manager, and the servers its restarts returned"""
        factory = _RecordingLanguageServerFactory()
        manager = manager_closed_with_test(LanguageServerManager.from_languages([LanguageServerId.PYTHON], factory, project=None))
        factory.start_trace.clear()
        results: list[SolidLanguageServer] = []

        # many callers restart Python at the same time; the first start is held until every restart has been submitted, so a
        # start that did not wait for it would be entered meanwhile
        submissions = _observed_submissions(monkeypatch)
        factory.start_gate.clear()
        with _running_concurrently(lambda: results.append(manager.restart_language_server(LanguageServerId.PYTHON)), _CALLERS):
            try:
                for _ in range(_CALLERS):
                    submissions.get(timeout=_GATE_TIMEOUT)
                assert factory.start_trace in ([], ["enter"])
            finally:
                factory.start_gate.set()
        return factory, manager, results

    def test_concurrent_restarts_each_return_a_server_and_never_overlap(
        self, restarted: tuple[_RecordingLanguageServerFactory, LanguageServerManager, list[SolidLanguageServer]]
    ) -> None:
        factory, _, results = restarted

        assert len(results) == _CALLERS
        assert factory.start_trace == ["enter", "leave"] * _CALLERS

    def test_concurrent_restarts_stop_every_server_but_the_held_one(
        self, restarted: tuple[_RecordingLanguageServerFactory, LanguageServerManager, list[SolidLanguageServer]]
    ) -> None:
        factory, manager, results = restarted

        held = list(manager.iter_language_servers())
        assert len(held) == 1 and held[0] in results
        for server in factory.created:
            if server is not held[0]:
                server.stop.assert_called_once()
        held[0].stop.assert_not_called()

    def test_concurrent_callers_finding_the_server_not_running_share_one_replacement(self) -> None:
        # a manager whose Python server reports not running
        factory = _RecordingLanguageServerFactory()
        manager = manager_closed_with_test(LanguageServerManager.from_languages([LanguageServerId.PYTHON], factory, project=None))
        stale = factory.created[0]
        stale.is_running.return_value = False
        results: list[SolidLanguageServer] = []

        # many callers request the server at the same time
        _run_concurrently(lambda: results.append(manager.get_language_server("module.py")), _CALLERS)

        # one replacement was created, every caller received it, and the stale server was stopped
        assert len(factory.created) == 2
        replacement = factory.created[1]
        assert results == [replacement] * _CALLERS
        stale.stop.assert_called_once()


def _restarting(manager: LanguageServerManager) -> "Future[SolidLanguageServer]":
    """:return: the outcome of a restart of the manager's Python server, begun on a thread of its own"""
    outcome: Future[SolidLanguageServer] = Future()

    def restart() -> None:
        try:
            outcome.set_result(manager.restart_language_server(LanguageServerId.PYTHON))
        except BaseException as e:
            outcome.set_exception(e)

    threading.Thread(target=restart, daemon=True).start()
    return outcome


class TestRestartsTheCloseOvertakes:
    """verifies that a restart racing the manager's close ends, and leaves no server it started running."""

    def test_a_restart_submitted_as_the_manager_closes_fails_with_ended(self, monkeypatch: pytest.MonkeyPatch) -> None:
        factory = _RecordingLanguageServerFactory()
        manager = manager_closed_with_test(LanguageServerManager.from_languages([LanguageServerId.PYTHON], factory, project=None))

        # the manager closes between the election of the slot's owner and the submission of the restart to it
        elect = manager._slot_owner

        def elect_then_close(ls_id: LanguageServerId) -> SerialExecutor:
            owner = elect(ls_id)
            manager.close(timeout=0.1)
            return owner

        monkeypatch.setattr(manager, "_slot_owner", elect_then_close)

        with pytest.raises(SerialExecutor.Ended):
            _restarting(manager).result(timeout=_GATE_TIMEOUT)

    def test_a_server_started_for_a_restart_the_close_overtook_is_stopped(self) -> None:
        factory = _RecordingLanguageServerFactory()
        manager = manager_closed_with_test(LanguageServerManager.from_languages([LanguageServerId.PYTHON], factory, project=None))

        # the manager closes while the restart's server starts
        factory.start_entered.clear()
        factory.start_gate.clear()
        outcome = _restarting(manager)
        assert factory.start_entered.wait(_GATE_TIMEOUT)
        manager.close(timeout=0.1)
        factory.start_gate.set()

        with pytest.raises(SerialExecutor.Ended):
            outcome.result(timeout=_GATE_TIMEOUT)
        factory.created[1].stop.assert_called()

    def test_a_restart_requested_after_the_close_fails_with_ended_and_leaves_no_owner(self) -> None:
        factory = _RecordingLanguageServerFactory()
        manager = manager_closed_with_test(LanguageServerManager.from_languages([LanguageServerId.PYTHON], factory, project=None))
        manager.close(timeout=0.1)

        # the close took every owner, so the restart elects one anew, after the close
        with pytest.raises(SerialExecutor.Ended):
            manager.restart_language_server(LanguageServerId.PYTHON)

        assert manager._slot_owners == {}
        assert len(factory.created) == 1


class TestTheManagersSlotChanges:
    """verifies that a slot change fails with what its beginning raised, and that a second close stops nothing again."""

    def test_a_restart_of_a_language_the_manager_does_not_know_fails_with_what_its_beginning_raised(self) -> None:
        factory = _RecordingLanguageServerFactory()
        manager = manager_closed_with_test(LanguageServerManager.from_languages([LanguageServerId.PYTHON], factory, project=None))

        with pytest.raises(ValueError, match="No language server for language"):
            manager.restart_language_server(LanguageServerId.TYPESCRIPT)

        assert len(factory.created) == 1
        assert manager.restart_language_server(LanguageServerId.PYTHON) is factory.created[1]

    def test_a_second_close_stops_nothing_again(self) -> None:
        factory = _RecordingLanguageServerFactory()
        manager = manager_closed_with_test(LanguageServerManager.from_languages([LanguageServerId.PYTHON], factory, project=None))
        server = factory.created[0]

        manager.close(timeout=0.1)
        manager.close(timeout=0.1)

        server.stop.assert_called_once()


class _FakeSourceFile:
    """A source file double whose modification time the test sets."""

    def __init__(self, rel_path: str, mtime: float) -> None:
        self.rel_path = rel_path
        self.mtime = mtime
        self.dir_entry = SimpleNamespace(stat=lambda: SimpleNamespace(st_mtime=self.mtime))


class _FakeProject:
    """
    A project double whose tracked source files the test edits. Once :meth:`hold_walks` has been called, every walk of
    the files waits on a barrier until ``count`` walks have been made.
    """

    def __init__(self, root: Path) -> None:
        self.project_root = str(root)
        self.files: dict[str, _FakeSourceFile] = {}
        self._walk_barrier: threading.Barrier | None = None

    def hold_walks(self, count: int) -> None:
        self._walk_barrier = threading.Barrier(count, timeout=_GATE_TIMEOUT)

    def gather_source_files(self) -> list[_FakeSourceFile]:
        files = list(self.files.values())
        if self._walk_barrier is not None:
            self._walk_barrier.wait()
        return files


class TestConcurrentFreshnessChecks:
    """verifies that concurrent freshness checks of one language server notify each change exactly once."""

    def test_concurrent_checks_after_changes_notify_each_change_once(self, tmp_path: Path) -> None:
        # a notifier with a baseline of two files and one language server
        project = _FakeProject(tmp_path)
        project.files = {"kept.py": _FakeSourceFile("kept.py", 1.0), "gone.py": _FakeSourceFile("gone.py", 1.0)}
        server = MagicMock()
        server.is_ignored_path.return_value = False
        manager = SimpleNamespace(iter_language_servers=lambda: iter([server]))
        notifier = LanguageServerFileChangeNotifier(project, manager)  # type: ignore[arg-type]
        end_with_test(notifier.close)

        # one file changes, one is deleted and one is created; then many callers check freshness at the same time,
        # all walking the files before any of them compares
        project.files["kept.py"].mtime = 2.0
        del project.files["gone.py"]
        project.files["new.py"] = _FakeSourceFile("new.py", 1.0)
        project.hold_walks(_CALLERS)
        counts: list[int] = []
        _run_concurrently(lambda: counts.append(notifier.poll_and_notify()), _CALLERS)

        # the three changes were counted and notified exactly once in all
        assert sorted(counts) == [0] * (_CALLERS - 1) + [3]
        server.server.notify.did_change_watched_files.assert_called_once()
        assert _notified(server) == _CHANGES


class TestFreshnessBaseline:
    """verifies that the first freshness check sets the baseline the later checks compare against."""

    def test_first_check_without_a_baseline_notifies_nothing_and_the_next_notifies_only_the_changed_file(self, tmp_path: Path) -> None:
        # a notifier made without a baseline over two files and one language server
        project = _FakeProject(tmp_path)
        project.files = {"edited.py": _FakeSourceFile("edited.py", 1.0), "untouched.py": _FakeSourceFile("untouched.py", 1.0)}
        server = MagicMock()
        server.is_ignored_path.return_value = False
        manager = SimpleNamespace(iter_language_servers=lambda: iter([server]))
        notifier = LanguageServerFileChangeNotifier(project, manager, initial_poll=False)  # type: ignore[arg-type]
        end_with_test(notifier.close)

        # the first check finds no baseline to compare against
        assert notifier.poll_and_notify() == 0
        server.server.notify.did_change_watched_files.assert_not_called()

        # one file changes; the next check notifies that change alone
        project.files["edited.py"].mtime = 2.0
        assert notifier.poll_and_notify() == 1
        (params,), _ = server.server.notify.did_change_watched_files.call_args
        assert [(change["uri"].rsplit("/", 1)[-1], change["type"]) for change in params["changes"]] == [
            ("edited.py", FileChangeType.Changed)
        ]


class TestFreshnessCheckOverAProjectTree:
    """verifies that a manager's freshness check over a real project's tree notifies its server of each change on disk."""

    @pytest.fixture
    def changed(self, tmp_path: Path) -> tuple[LanguageServerManager, MagicMock]:
        """:return: a manager of a two-file Python tree and its server double, once kept.py is edited, gone.py deleted, new.py made"""
        (tmp_path / "kept.py").write_text("KEPT = 1\n", encoding="utf-8")
        (tmp_path / "gone.py").write_text("GONE = 1\n", encoding="utf-8")
        project_config = ProjectConfig(
            project_name="freshness_test",
            language_servers=[LanguageServerId.PYTHON],
            language_backend=BuiltinLanguageBackend.LSP.get_instance(),
        )
        serena_config = SerenaConfig(gui_log_window=False, web_dashboard=False, language_backend=BuiltinLanguageBackend.LSP.get_instance())
        project = Project(project_root=str(tmp_path), project_config=project_config, serena_config=serena_config)
        server = MagicMock(spec=SolidLanguageServer)
        server.ls_id = LanguageServerId.PYTHON
        server.server = MagicMock()
        server.is_ignored_path.return_value = False
        manager = manager_closed_with_test(LanguageServerManager({LanguageServerId.PYTHON: server}, project=project))
        kept = tmp_path / "kept.py"
        later = kept.stat().st_mtime + 10
        os.utime(kept, (later, later))
        (tmp_path / "gone.py").unlink()
        (tmp_path / "new.py").write_text("NEW = 1\n", encoding="utf-8")
        return manager, server

    def test_changes_on_disk_since_the_manager_was_made_are_notified_to_its_server(
        self, changed: tuple[LanguageServerManager, MagicMock]
    ) -> None:
        manager, server = changed

        # the manager's check notifies the three changes and opens the created file
        assert manager.sync_file_system_changes() == 3
        assert _notified(server) == _CHANGES
        server.notify_files_created.assert_called_once_with(["new.py"])

    def test_a_check_after_the_changes_were_notified_finds_nothing_new(self, changed: tuple[LanguageServerManager, MagicMock]) -> None:
        manager, _ = changed

        assert manager.sync_file_system_changes() == 3
        assert manager.sync_file_system_changes() == 0


class TestSerialExecutor:
    """verifies that a serial executor runs work one item at a time and hands back its outcome."""

    def test_concurrently_submitted_work_never_overlaps(self, monkeypatch: pytest.MonkeyPatch) -> None:
        executor = SerialExecutor("test")
        end_with_test(executor.retire)
        submissions = _observed_submissions(monkeypatch)
        release = threading.Event()
        trace: list[str] = []

        def work() -> None:
            trace.append("enter")
            assert release.wait(_GATE_TIMEOUT)
            trace.append("leave")

        # the first piece is held until every other one has been submitted, so one that did not wait for it would enter
        with _running_concurrently(lambda: executor.run(work), _CALLERS):
            try:
                for _ in range(_CALLERS):
                    submissions.get(timeout=_GATE_TIMEOUT)
                assert "leave" not in trace and len(trace) <= 1
            finally:
                release.set()

        assert trace == ["enter", "leave"] * _CALLERS

    def test_work_submitting_work_runs_it_at_once(self) -> None:
        executor = SerialExecutor("test")
        end_with_test(executor.retire)

        assert executor.run(lambda: executor.run(lambda: 42) + 1) == 43

    def test_failure_of_work_is_raised_to_its_submitter_and_later_work_still_runs(self) -> None:
        executor = SerialExecutor("test")
        end_with_test(executor.retire)
        failure = RuntimeError("work failed")

        def failing() -> None:
            raise failure

        with pytest.raises(RuntimeError) as raised:
            executor.run(failing)

        assert raised.value is failure
        assert executor.run(lambda: "after") == "after"

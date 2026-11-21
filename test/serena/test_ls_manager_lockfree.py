"""unit tests for concurrent restarts and freshness checks of one language server.

many callers that restart one language at the same time must each receive a running server, the starts of the servers
they cause must not overlap, and every server created for the language but not held by the manager must be stopped.
many callers that check the freshness of the files at the same time must together notify each change exactly once.
Orderings are proven on gates and barriers; the timeouts below only bound how long a broken implementation can hang a
test.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from serena.ls_manager import LanguageServerFactory, LanguageServerFileChangeNotifier, LanguageServerManager, SerialExecutor
from solidlsp import SolidLanguageServer
from solidlsp.ls_config import LanguageServerId
from solidlsp.lsp_protocol_handler.lsp_types import FileChangeType

_GATE_TIMEOUT = 5.0
"""the seconds a test waits on a gate before failing; a bound on a hang, never the ordering under test"""

_CALLERS = 8
"""the number of callers that act on one language server at the same time"""

_OVERLAP_WINDOW = 0.005
"""the seconds a serialised piece of work lasts, so that work overlapping it would begin before it ends"""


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

    def create_language_server(self, language: LanguageServerId) -> SolidLanguageServer:  # type: ignore[override]
        server = MagicMock(spec=SolidLanguageServer)
        server.language = language
        server.ls_id = language
        server.is_running.return_value = True
        server.start.side_effect = self._start
        self.created.append(server)
        return server

    def _start(self) -> None:
        # a start that lasts a while, so that a start overlapping it would be recorded within it
        self.start_trace.append("enter")
        time.sleep(_OVERLAP_WINDOW)
        self.start_trace.append("leave")


def _run_concurrently(target, count: int) -> None:
    """
    Runs ``target`` on ``count`` threads that are released together and waits for all of them to finish.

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
    for thread in threads:
        thread.join(timeout=_GATE_TIMEOUT)
    assert not any(thread.is_alive() for thread in threads), "a caller never returned"


class TestConcurrentRestartsOfOneLanguage:
    """verifies that concurrent restarts of one language serialise and leave exactly one server running."""

    def test_concurrent_restarts_never_overlap_and_stop_every_server_but_the_held_one(self) -> None:
        # a manager holding a running Python server
        factory = _RecordingLanguageServerFactory()
        manager = LanguageServerManager.from_languages([LanguageServerId.PYTHON], factory, project=None)
        factory.start_trace.clear()
        results: list[SolidLanguageServer] = []

        # many callers restart Python at the same time
        _run_concurrently(lambda: results.append(manager.restart_language_server(LanguageServerId.PYTHON)), _CALLERS)

        # every caller received a server, no two starts overlapped, and every created server but the held one was stopped
        assert len(results) == _CALLERS
        assert factory.start_trace == ["enter", "leave"] * _CALLERS
        held = list(manager.iter_language_servers())
        assert len(held) == 1 and held[0] in results
        for server in factory.created:
            if server is not held[0]:
                server.stop.assert_called_once()
        held[0].stop.assert_not_called()

    def test_concurrent_callers_finding_the_server_not_running_share_one_replacement(self) -> None:
        # a manager whose Python server reports not running
        factory = _RecordingLanguageServerFactory()
        manager = LanguageServerManager.from_languages([LanguageServerId.PYTHON], factory, project=None)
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
        (params,), _ = server.server.notify.did_change_watched_files.call_args
        notified = sorted((change["uri"].rsplit("/", 1)[-1], change["type"]) for change in params["changes"])
        assert notified == sorted(
            [("kept.py", FileChangeType.Changed), ("gone.py", FileChangeType.Deleted), ("new.py", FileChangeType.Created)]
        )


class TestSerialExecutor:
    """verifies that a serial executor runs work one item at a time and hands back its outcome."""

    def test_concurrently_submitted_work_never_overlaps(self) -> None:
        executor = SerialExecutor("test")
        trace: list[str] = []

        def work() -> None:
            trace.append("enter")
            time.sleep(_OVERLAP_WINDOW)
            trace.append("leave")

        _run_concurrently(lambda: executor.run(work), _CALLERS)

        assert trace == ["enter", "leave"] * _CALLERS

    def test_work_submitting_work_runs_it_at_once(self) -> None:
        executor = SerialExecutor("test")

        assert executor.run(lambda: executor.run(lambda: 42) + 1) == 43

    def test_failure_of_work_is_raised_to_its_submitter_and_later_work_still_runs(self) -> None:
        executor = SerialExecutor("test")
        failure = RuntimeError("work failed")

        def failing() -> None:
            raise failure

        with pytest.raises(RuntimeError) as raised:
            executor.run(failing)

        assert raised.value is failure
        assert executor.run(lambda: "after") == "after"

"""Tests for :mod:`serena.util.claude_session_processes` (plan://serena/explicit_activation_record_events)."""

import ctypes
import hashlib
import json
import logging
import os
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from unittest.mock import Mock

import psutil
import pytest

from serena.util.claude_session_processes import ClaudeProcess, ClaudeSessionProcesses, _ExitQueue

_GATE_TIMEOUT = 10.0
"""the seconds within which an announced end must arrive; reached only on failure"""

_NEVER_STARTED = "Thu Jan  1 00:00:00 1970"
"""a start time no process of the tests has"""

_EXITS_THREAD = "claude-session-exits"
"""the name of the thread awaiting the exits"""


@pytest.fixture
def children() -> Iterator[Callable[[], subprocess.Popen[bytes]]]:
    """
    :return: a factory starting a child process that runs until its standard input is closed; each is ended and reaped
        when the test ends
    """
    started: list[subprocess.Popen[bytes]] = []

    def start() -> subprocess.Popen[bytes]:
        child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
        started.append(child)
        return child

    yield start
    for child in started:
        _end(child)


def _end(child: subprocess.Popen[bytes]) -> None:
    """Ends a child the ``children`` factory started, and reaps it."""
    if child.stdin is not None and not child.stdin.closed:
        child.stdin.close()
    child.wait(timeout=_GATE_TIMEOUT)


def _exit_unreaped(child: subprocess.Popen[bytes]) -> None:
    """
    Ends a child the ``children`` factory started and waits until it can be reaped, without reaping it, which leaves it a
    zombie.
    """
    assert child.stdin is not None
    child.stdin.close()
    if hasattr(os, "waitid"):
        os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
        return

    # macOS's libc has waitid where Python's os does not; P_PID, WEXITED and WNOWAIT as its sys/wait.h defines them
    libc = ctypes.CDLL(None, use_errno=True)
    siginfo = ctypes.create_string_buffer(128)
    assert libc.waitid(1, child.pid, siginfo, 0x4 | 0x20) == 0, os.strerror(ctypes.get_errno())


def _process_start(pid: int) -> str:
    """:return: the start time of the live process of the pid, in UTC, as ``ps -o lstart`` prints it"""
    utc = {**os.environ, "TZ": "UTC"}
    return subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, check=True, env=utc).stdout.strip()


def _process(session_id: str, child: subprocess.Popen[bytes]) -> ClaudeProcess:
    """:return: ``child`` as the Claude Code process of the session, with its start time"""
    return ClaudeProcess(session_id, child.pid, _process_start(child.pid))


def _exited(session_id: str, children: Callable[[], subprocess.Popen[bytes]]) -> ClaudeProcess:
    """:return: a process of the session that has exited and been reaped"""
    child = children()
    _end(child)
    return ClaudeProcess(session_id, child.pid, _NEVER_STARTED)


def _registration_file(directory: Path, session_id: str) -> Path:
    """:return: the file of the registration of the session in the directory"""
    return directory / f"{hashlib.sha256(f'session/{session_id}'.encode()).hexdigest()}.json"


class _Ends:
    """The session ends registrations report, each announced by an event."""

    def __init__(self) -> None:
        self.ended: list[str] = []
        self._events: dict[str, threading.Event] = {}

    def expect(self, session_id: str) -> threading.Event:
        """:return: the event set once the end of the session is reported; taken before the end can be reported"""
        return self._events.setdefault(session_id, threading.Event())

    def __call__(self, session_id: str) -> None:
        self.ended.append(session_id)
        if (event := self._events.get(session_id)) is not None:
            event.set()


class _FailingEnd:
    """A session end that raises for one session and reports every other to an :class:`_Ends`."""

    def __init__(self, failing: str, ends: _Ends) -> None:
        self._failing, self._ends = failing, ends

    def __call__(self, session_id: str) -> None:
        if session_id == self._failing:
            raise RuntimeError("the end failed")
        self._ends(session_id)


@pytest.fixture
def ends() -> _Ends:
    """:return: the recorder of the ends of the test's registrations"""
    return _Ends()


@pytest.fixture
def processes(tmp_path: Path, ends: _Ends) -> Iterator[ClaudeSessionProcesses]:
    """:return: registrations in a directory of the test's own, reporting each session end to ``ends``; closed at the end"""
    registrations = ClaudeSessionProcesses(tmp_path / "processes", ends)
    yield registrations
    registrations.close()


@pytest.fixture
def handled(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], threading.Event]:
    """
    :return: given a session id, before its process's exit or registration is handled, the event set once the handling
        of the end of that session's registered process has returned, whether or not it ended the session
    """
    events: dict[str, threading.Event] = {}
    handle = ClaudeSessionProcesses._exited

    def handle_and_announce(registrations: ClaudeSessionProcesses, process: ClaudeProcess) -> None:
        try:
            handle(registrations, process)
        finally:
            if (event := events.get(process.claude_session_id)) is not None:
                event.set()

    monkeypatch.setattr(ClaudeSessionProcesses, "_exited", handle_and_announce)
    return lambda session_id: events.setdefault(session_id, threading.Event())


class TestClaudeProcessOfFields:
    def test_the_fields_of_a_registration_name_its_process(self) -> None:
        fields = {"claude_session_id": "S", "pid": 7, "process_start": "Mon Dec  7 12:04:17 2026"}

        assert ClaudeProcess.of_fields(fields) == ClaudeProcess("S", 7, "Mon Dec  7 12:04:17 2026")

    @pytest.mark.parametrize(
        "fields",
        [
            None,
            ["S", 7, "start"],
            {"pid": 7, "process_start": "start"},
            {"claude_session_id": "S", "pid": "7", "process_start": "start"},
            {"claude_session_id": "S", "pid": True, "process_start": "start"},
            {"claude_session_id": "S", "pid": 7, "process_start": 0},
            {"claude_session_id": "", "pid": 7, "process_start": "start"},
        ],
        ids=["null", "not_an_object", "no_session_id", "pid_a_string", "pid_a_bool", "start_not_a_string", "session_id_empty"],
    )
    def test_malformed_fields_name_no_process(self, fields: object) -> None:
        assert ClaudeProcess.of_fields(fields) is None


class TestClaudeProcessRuns:
    def test_a_live_process_of_its_start_time_runs(self, children: Callable[[], subprocess.Popen[bytes]]) -> None:
        assert _process("S", children()).runs()

    def test_a_live_process_of_another_start_time_does_not_run(self, children: Callable[[], subprocess.Popen[bytes]]) -> None:
        assert not ClaudeProcess("S", children().pid, _NEVER_STARTED).runs()

    def test_an_exited_process_does_not_run(self, children: Callable[[], subprocess.Popen[bytes]]) -> None:
        child = children()
        process = _process("S", child)
        _end(child)

        assert not process.runs()

    def test_a_process_that_exited_unreaped_does_not_run(self, children: Callable[[], subprocess.Popen[bytes]]) -> None:
        child = children()
        process = _process("S", child)
        _exit_unreaped(child)

        assert psutil.Process(child.pid).status() == psutil.STATUS_ZOMBIE
        assert not process.runs()


class TestRegister:
    def test_the_exit_of_a_registered_process_ends_its_session(
        self, processes: ClaudeSessionProcesses, ends: _Ends, children: Callable[[], subprocess.Popen[bytes]]
    ) -> None:
        child = children()
        ended = ends.expect("S")
        processes.register(_process("S", child))
        _end(child)

        assert ended.wait(_GATE_TIMEOUT), "the exit of the registered process never ended its session"
        assert ends.ended == ["S"]

    def test_registering_a_process_that_is_not_running_ends_its_session(
        self, processes: ClaudeSessionProcesses, ends: _Ends, children: Callable[[], subprocess.Popen[bytes]]
    ) -> None:
        ended = ends.expect("S")

        processes.register(_exited("S", children))

        assert ended.wait(_GATE_TIMEOUT), "a registration of an exited process never ended its session"

    def test_a_registration_naming_a_live_pid_of_another_start_time_ends_its_session_once(
        self, processes: ClaudeSessionProcesses, ends: _Ends, children: Callable[[], subprocess.Popen[bytes]]
    ) -> None:
        child = children()
        misnamed, named, after = ends.expect("S"), ends.expect("T"), ends.expect("U")
        processes.register(ClaudeProcess("S", child.pid, _NEVER_STARTED))
        assert misnamed.wait(_GATE_TIMEOUT), "a registration of a process of another start time kept its session"
        processes.register(_process("T", child))
        _end(child)
        assert named.wait(_GATE_TIMEOUT), "the exit of the registered process never ended its session"

        # the exits thread takes a later registration only once every end of the exit has begun
        processes.register(_exited("U", children))
        assert after.wait(_GATE_TIMEOUT), "a registration after the exit was never handled"
        for thread in threading.enumerate():
            if thread.name == "claude-session-end":
                thread.join(_GATE_TIMEOUT)
        assert ends.ended.count("S") == 1, "the exit of a process its registration did not name ended its session again"

    def test_the_exit_of_a_process_a_later_registration_replaced_ends_nothing(
        self,
        processes: ClaudeSessionProcesses,
        ends: _Ends,
        handled: Callable[[str], threading.Event],
        children: Callable[[], subprocess.Popen[bytes]],
    ) -> None:
        first, second = children(), children()
        exit_handled = handled("S")
        processes.register(_process("S", first))
        processes.register(_process("S", second))
        _end(first)

        assert exit_handled.wait(_GATE_TIMEOUT), "the exit of the first process was never handled"
        assert ends.ended == []
        ended = ends.expect("S")
        _end(second)
        assert ended.wait(_GATE_TIMEOUT), "the exit of the first process lost the later registration"

    def test_a_registration_that_cannot_be_recorded_is_dropped_with_a_notice(
        self, tmp_path: Path, ends: _Ends, children: Callable[[], subprocess.Popen[bytes]], caplog: pytest.LogCaptureFixture
    ) -> None:
        directory = tmp_path / "processes"
        directory.write_text("a file where the directory belongs")
        registrations = ClaudeSessionProcesses(directory, ends)
        try:
            with caplog.at_level(logging.WARNING):
                registrations.register(_exited("S", children))
        finally:
            registrations.close()

        assert "Could not record the Claude Code process of session 'S'" in caplog.text
        assert ends.ended == []

    def test_a_process_whose_exit_cannot_be_awaited_ends_its_session_with_a_notice_and_later_ones_are_awaited(
        self,
        processes: ClaudeSessionProcesses,
        ends: _Ends,
        children: Callable[[], subprocess.Popen[bytes]],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        refused, after = ends.expect("refused"), ends.expect("after")
        with caplog.at_level(logging.WARNING):
            processes.register(ClaudeProcess("refused", -5, _NEVER_STARTED))
            processes.register(_exited("after", children))
            assert refused.wait(_GATE_TIMEOUT), "the session of a process that cannot be awaited was kept"
            assert after.wait(_GATE_TIMEOUT), "a registration after a refused one was never handled"

        assert "Could not await the Claude Code process of session 'refused'" in caplog.text

    def test_an_end_whose_thread_cannot_start_is_logged_and_later_exits_are_awaited(
        self,
        processes: ClaudeSessionProcesses,
        ends: _Ends,
        children: Callable[[], subprocess.Popen[bytes]],
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        refused, after, start = threading.Event(), ends.expect("after"), threading.Thread.start

        def start_or_refuse(thread: threading.Thread) -> None:
            if thread.name == "claude-session-end" and not refused.is_set():
                refused.set()
                raise RuntimeError("can't start new thread")
            start(thread)

        monkeypatch.setattr(threading.Thread, "start", start_or_refuse)
        processes.register(_exited("refused", children))
        assert refused.wait(_GATE_TIMEOUT), "the end of the session was never started"
        processes.register(_exited("after", children))
        assert after.wait(_GATE_TIMEOUT), "a registration after an end that could not start was never handled"

        assert "Could not end session refused on the exit of its process" in caplog.text
        assert ends.ended == ["after"]

    def test_an_end_that_raises_is_logged_and_later_exits_are_awaited(
        self,
        tmp_path: Path,
        ends: _Ends,
        handled: Callable[[str], threading.Event],
        children: Callable[[], subprocess.Popen[bytes]],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        failed, after = handled("raises"), ends.expect("after")
        registrations = ClaudeSessionProcesses(tmp_path / "processes", _FailingEnd("raises", ends))
        try:
            with caplog.at_level(logging.ERROR):
                registrations.register(_exited("raises", children))
                registrations.register(_exited("after", children))
                assert failed.wait(_GATE_TIMEOUT), "the failing end was never handled"
                assert after.wait(_GATE_TIMEOUT), "a registration after a failed end was never handled"
        finally:
            registrations.close()

        assert "Could not end session raises on the exit of its process" in caplog.text

    def test_a_registration_after_the_close_ends_nothing_and_raises_nothing(
        self, processes: ClaudeSessionProcesses, ends: _Ends, children: Callable[[], subprocess.Popen[bytes]]
    ) -> None:
        processes.close()

        processes.register(_exited("S", children))

        assert ends.ended == []


class TestForget:
    def test_a_registration_that_cannot_be_removed_is_left_with_a_notice(
        self, tmp_path: Path, ends: _Ends, caplog: pytest.LogCaptureFixture
    ) -> None:
        directory = tmp_path / "processes"
        _registration_file(directory, "S").mkdir(parents=True)
        registrations = ClaudeSessionProcesses(directory, ends)
        try:
            with caplog.at_level(logging.WARNING):
                registrations.forget("S")
        finally:
            registrations.close()

        assert "Could not remove the Claude Code process of session 'S'" in caplog.text


class TestClose:
    def test_closing_registrations_that_awaited_nothing_releases_their_descriptors(self, tmp_path: Path, ends: _Ends) -> None:
        descriptors = psutil.Process().num_fds()
        registrations = ClaudeSessionProcesses(tmp_path / "processes", ends)

        registrations.close()
        registrations.close()

        assert psutil.Process().num_fds() == descriptors

    def test_closing_registrations_ends_the_thread_awaiting_their_exits(
        self, tmp_path: Path, ends: _Ends, children: Callable[[], subprocess.Popen[bytes]]
    ) -> None:
        registrations = ClaudeSessionProcesses(tmp_path / "processes", ends)
        ended = ends.expect("S")
        registrations.register(_exited("S", children))
        assert ended.wait(_GATE_TIMEOUT), "the registration was never handled"
        waiters = [thread for thread in threading.enumerate() if thread.name == _EXITS_THREAD]

        registrations.close()
        registrations.close()

        for waiter in waiters:
            waiter.join(_GATE_TIMEOUT)
        assert not any(waiter.is_alive() for waiter in waiters), "the thread awaiting the exits outlived the close"


class TestRearm:
    def test_a_daemon_starting_with_no_registration_ends_no_session(self, tmp_path: Path) -> None:
        ended: list[str] = []
        processes = ClaudeSessionProcesses(tmp_path / "processes", ended.append)
        try:
            processes.rearm()
        finally:
            processes.close()

        assert ended == []

    def test_a_daemon_starting_ends_each_recorded_session_whose_process_has_exited_and_no_other(
        self, tmp_path: Path, ends: _Ends, children: Callable[[], subprocess.Popen[bytes]]
    ) -> None:
        directory = tmp_path / "processes"
        earlier = ClaudeSessionProcesses(directory, _Ends())
        earlier.register(_process("live", children()))
        earlier.register(_exited("exited", children))
        earlier.close()
        candidate = {"claude_session_id": "candidate", "pid": _exited("candidate", children).pid, "process_start": _NEVER_STARTED}
        (directory / ".candidate").write_text(json.dumps(candidate))
        (directory / "malformed.json").write_text("{")
        ended = ends.expect("exited")

        restarted = ClaudeSessionProcesses(directory, ends)
        try:
            restarted.rearm()
            assert ended.wait(_GATE_TIMEOUT), "the restarted registrations kept the session of an exited process"
        finally:
            restarted.close()

        assert ends.ended == ["exited"]

    def test_a_daemon_starting_ends_a_session_whose_end_failed_before_it_stopped(
        self, tmp_path: Path, handled: Callable[[str], threading.Event], children: Callable[[], subprocess.Popen[bytes]]
    ) -> None:
        directory = tmp_path / "processes"
        failed = handled("S")
        earlier = ClaudeSessionProcesses(directory, _FailingEnd("S", _Ends()))
        try:
            earlier.register(_exited("S", children))
            assert failed.wait(_GATE_TIMEOUT), "the failing end was never handled"
        finally:
            earlier.close()
        ends = _Ends()
        ended = ends.expect("S")

        restarted = ClaudeSessionProcesses(directory, ends)
        try:
            restarted.rearm()
            assert ended.wait(_GATE_TIMEOUT), "the restarted registrations kept the session whose end had failed"
        finally:
            restarted.close()

    def test_a_daemon_starting_ends_a_recorded_session_whose_process_cannot_be_awaited_and_awaits_later_exits(
        self, tmp_path: Path, ends: _Ends, children: Callable[[], subprocess.Popen[bytes]]
    ) -> None:
        directory = tmp_path / "processes"
        directory.mkdir()
        refused = {"claude_session_id": "refused", "pid": -5, "process_start": _NEVER_STARTED}
        _registration_file(directory, "refused").write_text(json.dumps(refused))
        ended, after = ends.expect("refused"), ends.expect("after")

        restarted = ClaudeSessionProcesses(directory, ends)
        try:
            restarted.rearm()
            restarted.register(_exited("after", children))
            assert ended.wait(_GATE_TIMEOUT), "the restarted registrations kept the session of a process they cannot await"
            assert after.wait(_GATE_TIMEOUT), "the restarted registrations stopped awaiting exits"
            _registration_file(directory, "refused").write_text(json.dumps(refused))
            ended.clear()
            restarted.rearm()
            assert ended.wait(_GATE_TIMEOUT), "a rearm after the queue opened never read the recorded registrations"
        finally:
            restarted.close()

    def test_a_daemon_starting_whose_registrations_cannot_be_listed_says_so_and_awaits_later_exits(
        self,
        tmp_path: Path,
        ends: _Ends,
        children: Callable[[], subprocess.Popen[bytes]],
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        after = ends.expect("after")
        monkeypatch.setattr(os, "listdir", Mock(side_effect=PermissionError("denied")))

        restarted = ClaudeSessionProcesses(tmp_path / "processes", ends)
        try:
            with caplog.at_level(logging.ERROR):
                restarted.rearm()
                restarted.register(_exited("after", children))
                assert after.wait(_GATE_TIMEOUT), "the restarted registrations stopped awaiting exits"
        finally:
            restarted.close()

        assert "Could not read the registered Claude Code processes" in caplog.text


class TestSharedRegistrations:
    def test_the_exit_of_a_process_ends_its_session_in_every_registrations_awaiting_it(
        self, tmp_path: Path, ends: _Ends, children: Callable[[], subprocess.Popen[bytes]]
    ) -> None:
        directory = tmp_path / "processes"
        child = children()
        ended = _Ends()
        earlier = ClaudeSessionProcesses(directory, ends)
        restarted = ClaudeSessionProcesses(directory, ended)
        try:
            earlier.register(_process("S", child))
            restarted.rearm()
            # the rearm is taken before this later registration, whose process never ran
            ended.expect("T")
            restarted.register(_exited("T", children))
            assert ended.expect("T").wait(_GATE_TIMEOUT), "the restarted registrations never took the rearm"
            ends.expect("S")
            ended.expect("S")
            _end(child)

            assert ends.expect("S").wait(_GATE_TIMEOUT), "the registrations that took the file kept the session"
            assert ended.expect("S").wait(_GATE_TIMEOUT), "the registrations that lost the file to another kept the session"
        finally:
            earlier.close()
            restarted.close()


def _exits_thread_ended(registrations: ClaudeSessionProcesses) -> bool:
    """:return: whether every thread awaiting exits has ended, once ``registrations`` are closed"""
    registrations.close()
    waiters = [thread for thread in threading.enumerate() if thread.name == _EXITS_THREAD]
    for waiter in waiters:
        waiter.join(_GATE_TIMEOUT)
    return not any(waiter.is_alive() for waiter in waiters)


class TestKernelQueue:
    def test_the_kernel_queue_is_opened_on_the_thread_awaiting_the_exits(
        self, tmp_path: Path, ends: _Ends, monkeypatch: pytest.MonkeyPatch, children: Callable[[], subprocess.Popen[bytes]]
    ) -> None:
        opened_on: list[str] = []
        of_kernel = _ExitQueue.of_kernel

        def record_thread() -> _ExitQueue:
            opened_on.append(threading.current_thread().name)
            return of_kernel()

        monkeypatch.setattr(_ExitQueue, "of_kernel", staticmethod(record_thread))
        registrations = ClaudeSessionProcesses(tmp_path / "processes", ends)
        assert opened_on == []

        ended = ends.expect("S")
        registrations.register(_exited("S", children))
        assert ended.wait(_GATE_TIMEOUT), "the registration was never handled"
        assert _exits_thread_ended(registrations)
        assert opened_on == [_EXITS_THREAD]

    def test_a_close_before_the_queue_opens_leaves_no_queue_open(
        self, tmp_path: Path, ends: _Ends, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        descriptors = psutil.Process().num_fds()
        closed = threading.Event()
        of_kernel = _ExitQueue.of_kernel

        def open_after_the_close() -> _ExitQueue:
            closed.wait(_GATE_TIMEOUT)
            return of_kernel()

        monkeypatch.setattr(_ExitQueue, "of_kernel", staticmethod(open_after_the_close))
        registrations = ClaudeSessionProcesses(tmp_path / "processes", ends)
        registrations.rearm()

        registrations.close()
        closed.set()

        assert _exits_thread_ended(registrations)
        assert psutil.Process().num_fds() == descriptors

    def test_a_kernel_with_neither_kqueue_nor_epoll_awaits_no_exit_and_says_so(
        self,
        tmp_path: Path,
        ends: _Ends,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        children: Callable[[], subprocess.Popen[bytes]],
    ) -> None:
        monkeypatch.setattr("serena.util.claude_session_processes.EVENT_QUEUES", ())
        registrations = ClaudeSessionProcesses(tmp_path / "processes", ends)

        with caplog.at_level(logging.ERROR):
            registrations.register(_exited("S", children))
            assert _exits_thread_ended(registrations)

        assert "no kqueue, or epoll with pidfds" in caplog.text
        assert ends.ended == []


class TestExitQueue:
    def test_a_wake_answers_the_wait_with_no_exit_and_a_wake_to_close_with_the_close(self) -> None:
        exits = _ExitQueue.of_kernel()
        try:
            exits.wake()
            assert exits.wait() == []
            exits.wake_to_close()
            assert exits.wait() is None
        finally:
            exits.close()

    def test_wakes_of_a_closed_queue_do_nothing(self) -> None:
        exits = _ExitQueue.of_kernel()
        exits.close()

        exits.wake()
        exits.wake_to_close()

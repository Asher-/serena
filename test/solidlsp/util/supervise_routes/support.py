"""The helpers more than one module of the routes of :mod:`solidlsp.util.supervise` uses."""

import contextlib
import ctypes
import json
import os
import select
import signal
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from solidlsp.util import supervise
from solidlsp.util.supervise.service import SERVICE, RecordService


class _Signalling:
    """A wakeup that signals each entry into its wait and each return from it, then delegates to the wakeup it wraps."""

    _ENTERED, _RETURNED, _DONE = b"e", b"r", b"d"

    def __init__(self, wakeup: Any) -> None:
        self._wakeup = wakeup
        # the waiter writes a byte for each entry, return and finish to a pipe the test's thread alone reads, and only
        # that thread keeps the counts
        self._events, self._signal = os.pipe()
        self._entries = 0
        self._inside = False
        self._done = False

    @property
    def processes_ended(self) -> bool:
        return self._wakeup.processes_ended

    def wait(self, timeout: float | None = None) -> None:
        os.write(self._signal, self._ENTERED)
        try:
            self._wakeup.wait(timeout)
        finally:
            os.write(self._signal, self._RETURNED)

    def release_on(self, descriptor: int) -> None:
        self._wakeup.release_on(descriptor)

    def release_on_room(self, descriptor: int) -> None:
        self._wakeup.release_on_room(descriptor)

    def exit_seen(self, pid: int) -> None:
        self._wakeup.exit_seen(pid)

    def close(self) -> None:
        self._wakeup.close()

    def finish(self) -> None:
        """Marks that its reader is done and will wait no more."""
        os.write(self._signal, self._DONE)

    def _read_events(self, timeout: float) -> bool:
        """
        :param timeout: the longest to wait for the first event.
        :return: whether any event came within it; every event already written is read and counted.
        """
        if not _readable(self._events, timeout):
            return False
        while _readable(self._events, 0):
            event = os.read(self._events, 1)
            self._entries += event == self._ENTERED
            self._inside = event == self._ENTERED or (self._inside and event == self._DONE)
            self._done = self._done or event == self._DONE
        return True

    def await_blocked(self) -> None:
        """
        Waits until the waiter is in a wait that the record's first reading does not end, or is done: a wakeup's first
        wait reads the record and returns at once, so a waiter is blocked from its second wait on.
        """
        self.await_blocked_after(1)

    @property
    def entries(self) -> int:
        """The number of waits entered so far."""
        self._read_events(0)
        return self._entries

    def await_blocked_after(self, entries: int) -> None:
        """
        Waits until the waiter is in a wait entered after the given number of entries, or is done.

        :param entries: the number of waits entered before the one awaited.
        """
        deadline = time.monotonic() + 60
        self._read_events(0)
        while not (self._done or (self._inside and self._entries > entries)):
            assert self._read_events(max(0.0, deadline - time.monotonic())), "the waiter never waits"

    @property
    def done(self) -> bool:
        """Whether its reader is done."""
        self._read_events(0)
        return self._done


class _Wakeups:
    """The wakeups made while a test runs, each wrapped to signal its waits, handed out in the order they were made."""

    def __init__(self) -> None:
        self._made: list[tuple[bool, _Signalling]] = []
        """each wakeup made, with whether it waits on a process's end alone, appended before its making is signalled."""
        self._known = 0
        """how many makings the test's thread has read."""
        self._taken: set[int] = set()
        # the making thread writes a byte for each wakeup it made to a pipe the test's thread alone reads
        self._makings, self._signal = os.pipe()

    def watching(self, descriptor: int | None, record: Path, processes: supervise.Processes) -> Any:
        """The wakeup factory a test hands its waits and readers: the kernel's wakeup, wrapped to signal its waits."""
        wakeup = _Signalling(supervise.Wakeup.watching(descriptor, record, processes))
        self._made.append((descriptor is None, wakeup))
        os.write(self._signal, b"\0")
        return wakeup

    def _await_made(self, done: Callable[[], bool]) -> None:
        """Reads the makings of wakeups until the condition given holds of those read, for up to a minute."""
        deadline = time.monotonic() + 60
        while not done():
            assert _readable(self._makings, max(0.0, deadline - time.monotonic())), "no wakeup was made"
            self._known += len(os.read(self._makings, 64))

    @property
    def _ends(self) -> set[int]:
        """The positions, among the makings read, of the wakeups that wait on a process's end alone."""
        return {i for i in range(self._known) if self._made[i][0]}

    def next(self) -> _Signalling:
        """:return: the earliest wakeup made and not yet handed out, once it is made."""
        self._await_made(lambda: self._untaken() is not None)
        return self._take(self._untaken())

    def end_wait(self) -> _Signalling:
        """
        :return: the earliest wakeup made that waits on a process's end alone and is not yet handed out, once it is
            made: an adopter's wait while its FIFO has no reader. The test fails at once when a wakeup of an output's
            growth is made first: an adopter makes its readers' wakeups only after its open of the FIFO returned, so its
            open found a reader and it makes no such wait
            (decision://serena/supervise_reader_wakeup/unlinked_adopter_test_injected_enxio).
        """
        self._await_made(lambda: self._untaken(self._ends) is not None or self._growths_made())
        end = self._untaken(self._ends)
        assert end is not None, "the adopter's open found a reader: it made no wait on the process's end"
        return self._take(end)

    def _untaken(self, among: Any = None) -> int | None:
        """:return: the earliest position read and not yet handed out, among the positions given or all."""
        return next((i for i in range(self._known) if i not in self._taken and (among is None or i in among)), None)

    def _growths_made(self) -> bool:
        """:return: whether a wakeup of an output's growth was made."""
        return self._known > len(self._ends)

    def _take(self, position: int | None) -> _Signalling:
        assert position is not None
        self._taken.add(position)
        return self._made[position][1]


class _Go:
    """
    A FIFO that the processes a test starts block reading until the test lets them on. The test holds it open, so a
    process that opens it after the test let it on still reads its line.
    """

    def __init__(self, directory: Path) -> None:
        self._path = directory / "go"
        os.mkfifo(self._path)
        self._fd = os.open(self._path, os.O_RDWR)

    @property
    def wait(self) -> str:
        """The shell command that blocks until the test lets one process on."""
        return f'read _ < "{self._path}"'

    def fire(self, processes: int = 1) -> None:
        """
        :param processes: how many processes to let on.
        """
        os.write(self._fd, b"\n" * processes)

    def close(self) -> None:
        os.close(self._fd)


class _Flag:
    """
    A flag one thread raises and another waits on, made of a pipe and holding no lock: raising it writes a byte,
    lowering it reads every byte written, and a wait returns once a byte is there or its timeout passes. The pipe is left
    open, since a thread raising it may outlive its test.
    """

    def __init__(self) -> None:
        self._read, self._write = os.pipe()
        os.set_blocking(self._read, False)
        os.set_blocking(self._write, False)

    def set(self) -> None:
        # a pipe already full holds the flag raised
        with contextlib.suppress(BlockingIOError):
            os.write(self._write, b"\0")

    def clear(self) -> None:
        with contextlib.suppress(BlockingIOError):
            while os.read(self._read, 4096):
                pass

    def wait(self, timeout: float | None = None) -> bool:
        poll = select.poll()
        poll.register(self._read, select.POLLIN)
        return bool(poll.poll(None if timeout is None else timeout * 1000))

    def is_set(self) -> bool:
        return self.wait(0)


class _Trace:
    """
    Monotonic timestamps of the steps of a deadline-bounded wait, shown only in the message of a failed assertion
    (decision://serena/supervise_reader_wakeup/deadline_bound_overrun_instrument_first).
    """

    def __init__(self) -> None:
        self._started = time.monotonic()
        self._marks: list[tuple[float, str, str]] = []
        self.sent: list[float] = []
        """the time.monotonic() at which each signal :meth:`kill` sent was sent, in order."""

    def mark(self, step: str) -> None:
        """:param step: what happened now."""
        self._marks.append((time.monotonic(), threading.current_thread().name, step))

    def watching(self, watching: Any) -> Any:
        """:return: the wakeup factory given, each wakeup it makes marking its waits."""

        def traced(descriptor: int | None, record: Path, processes: supervise.Processes) -> Any:
            self.mark(f"wakeup made for {record.name}")
            return _TracedWakeup(watching(descriptor, record, processes), self)

        return traced

    def kill(self, pid: int, signal_number: int) -> None:
        """Sends the signal to the process group as :func:`os.killpg` does, marking the moments just before and after."""
        self.mark(f"signal {signal.Signals(signal_number).name} to group {pid} sending")
        try:
            os.killpg(pid, signal_number)
        finally:
            self.sent.append(time.monotonic())
            self.mark(f"signal {signal.Signals(signal_number).name} to group {pid} sent")

    def __str__(self) -> str:
        return "; ".join(f"+{at - self._started:.3f}s [{thread}] {step}" for at, thread, step in self._marks)


class _TracedWakeup:
    """A wakeup marking on its trace each wait's entry, timeout and return, with what the wakeup then knows."""

    def __init__(self, wakeup: Any, trace: _Trace) -> None:
        self._wakeup = wakeup
        self._trace = trace

    @property
    def processes_ended(self) -> bool:
        return self._wakeup.processes_ended

    def wait(self, timeout: float | None = None) -> None:
        self._trace.mark(f"wait entered, timeout {timeout}")
        self._wakeup.wait(timeout)
        state = {name: getattr(self._unwrapped(), name, None) for name in ("_exits_pending", "_record_unread", "_record_armed")}
        self._trace.mark(f"wait returned, processes_ended {self._wakeup.processes_ended}, {state}")

    def _unwrapped(self) -> Any:
        wakeup = self._wakeup
        while hasattr(wakeup, "_wakeup"):
            wakeup = wakeup._wakeup
        return wakeup

    def release_on(self, descriptor: int) -> None:
        self._wakeup.release_on(descriptor)

    def release_on_room(self, descriptor: int) -> None:
        self._wakeup.release_on_room(descriptor)

    def exit_seen(self, pid: int) -> None:
        self._wakeup.exit_seen(pid)
        self._trace.mark(f"exit of {pid} applied from its first-read registration")

    def close(self) -> None:
        self._wakeup.close()
        self._trace.mark("wakeup closed")


_EXIT_OBSERVER = textwrap.dedent(
    """
    import os, select, sys, time
    pid = int(sys.argv[1])
    if hasattr(select, "kqueue"):
        queue = select.kqueue()
        queue.control([select.kevent(pid, filter=select.KQ_FILTER_PROC, flags=select.KQ_EV_ADD, fflags=select.KQ_NOTE_EXIT)], 0)
        print("ready", flush=True)
        queue.control(None, 1, None)
    else:
        poll = select.poll()
        poll.register(os.pidfd_open(pid), select.POLLIN)
        print("ready", flush=True)
        poll.poll()
    print(time.monotonic(), flush=True)
    """
)
"""A process that reports, on its stdout, the monotonic time at which the kernel reports the exit of the pid it is given."""


class _ExitObserver:
    """
    An observer outside the test's process of a process's exit, so a delay inside the test's process cannot delay what
    it reports (decision://serena/supervise_reader_wakeup/stop_signal_in_process_and_exit_bound_observer).
    """

    def __init__(self, pid: int) -> None:
        self._observer = subprocess.Popen([sys.executable, "-I", "-S", "-c", _EXIT_OBSERVER, str(pid)], stdout=subprocess.PIPE, text=True)
        assert self._observer.stdout is not None
        assert self._observer.stdout.readline() == "ready\n", "the exit observer did not watch the process"

    def exits_within(self, seconds: float) -> bool:
        """:return: whether the observer reports the exit within the time; nothing is read of the report."""
        assert self._observer.stdout is not None
        return _readable(self._observer.stdout.fileno(), seconds)

    def exited_at(self) -> float:
        """:return: the time.monotonic() at which the observer saw the exit, which it reports once the process exits."""
        assert self._observer.stdout is not None
        exited = float(self._observer.stdout.readline())
        self._observer.wait()
        return exited


class _TracedStarts(supervise.Processes):
    """A reader of start times marking on its trace each read's start and answer, reading through the reader given."""

    def __init__(self, processes: supervise.Processes, trace: _Trace) -> None:
        super().__init__()
        self._processes = processes
        self._trace = trace

    def start_time(self, pid: int) -> str | None:
        self._trace.mark(f"start-time read of {pid} begun")
        start = self._processes.start_time(pid)
        self._trace.mark(f"start-time read of {pid} answered {start!r}")
        return start


def _readable(descriptor: int, seconds: float) -> bool:
    """
    :param descriptor: the reading end of a test's hand-off pipe.
    :param seconds: the longest to wait.
    :return: whether the pipe holds a byte, or its writer is closed, within the time; nothing is read from it.
    """
    return bool(select.select([descriptor], [], [], seconds)[0])


_DARWIN_P_PID = 1
"""waitid's idtype for one pid, from macOS <sys/wait.h>."""
_DARWIN_WEXITED = 0x04
"""waitid's option to wait for an exit, from macOS <sys/wait.h>."""
_DARWIN_WNOWAIT = 0x20
"""waitid's option to leave the child waitable, unreaped, from macOS <sys/wait.h>."""
_SIGINFO_BYTES = 128
"""Room for a siginfo_t, which is 104 bytes on macOS."""


def _await_zombie(pid: int) -> None:
    """
    Waits until a child is a zombie, leaving it unreaped: waitid(P_PID, WEXITED|WNOWAIT) returns only then, while the
    kernel posts a child's exit event before (decision://serena/supervise_reader_wakeup/zombie_oracle_waitid_via_libc).
    Python's os.waitid where it has one, and libc's otherwise, as on macOS.

    :param pid: a child of this process.
    :raises OSError: the errno waitid failed with.
    """
    if hasattr(os, "waitid"):
        os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT)
        return
    libc = ctypes.CDLL(None, use_errno=True)
    libc.waitid.argtypes = [ctypes.c_int, ctypes.c_uint, ctypes.c_void_p, ctypes.c_int]
    libc.waitid.restype = ctypes.c_int
    info = ctypes.create_string_buffer(_SIGINFO_BYTES)
    if libc.waitid(_DARWIN_P_PID, pid, info, _DARWIN_WEXITED | _DARWIN_WNOWAIT) == -1:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def _open_descriptors() -> int:
    """:return: how many descriptors this process has open."""
    return len(os.listdir("/proc/self/fd" if os.path.isdir("/proc/self/fd") else "/dev/fd"))


def _returns_within(call: Callable[[], Any], seconds: float) -> bool:
    """:return: whether the call, made on a thread of its own, returns within the seconds."""
    thread = threading.Thread(target=call, daemon=True)
    thread.start()
    thread.join(seconds)
    return not thread.is_alive()


def _closing(record: supervise.Record, use: Callable[[supervise.Record], Any]) -> Any:
    """:return: what ``use`` answers of the record, which is closed after."""
    with record:
        return use(record)


def _naming(pid: int, start: str | None = None) -> dict[str, Any]:
    """:return: record fields naming the process both as itself and as its own stand-in supervisor."""
    start = supervise.start_time(pid) if start is None else start
    return {"pid": pid, "start": start, "supervisor_pid": pid, "supervisor_start": start}


class _SilentChild:
    """
    A child of this process that writes nothing until it is signalled, with a record naming it as the process and its
    stand-in supervisor, and a file it would append to. It is a small program spawned afresh, not a fork of this test
    process, whose exit would tear down a copy of all this process's memory: a fork's exit after SIGKILL has taken 0.83 s
    (symptom://serena/supervise/test/deadline/bound/overrun).
    """

    PROGRAM = "/bin/sleep"
    """the program the child runs."""

    def __init__(self, directory: Path) -> None:
        # the child holds none of this process's output open, so nothing waiting on that output waits on the child
        devnull = [(os.POSIX_SPAWN_OPEN, fd, os.devnull, os.O_RDWR, 0) for fd in (0, 1, 2)]
        self.pid = os.posix_spawn(self.PROGRAM, [self.PROGRAM, "3600"], os.environ, file_actions=devnull)
        self.ended = False
        self.record = directory / "test" / "process" / "silent.json"
        write_record(self.record, _naming(self.pid))
        self.output = directory / "silent.out"
        self.output.write_bytes(b"")

    def reader(self, watching: Any) -> Any:
        """
        :param watching: the factory of the reader's wakeup.
        :return: a reader of the child's output file, which reads end of file once the record holds an end.
        """
        return supervise._Follow(self.output, self.record, lambda: supervise.read_outcome(self.record).ended, watching=watching)

    def end(self, signal_number: int) -> None:
        if not self.ended:
            self.ended = True
            os.kill(self.pid, signal_number)
            os.waitpid(self.pid, 0)


def _counting(ended: Any) -> tuple[Any, list[int]]:
    """:return: the answer to whether the process has ended, counting how often it is asked, and the count."""
    asked = [0]

    def answer() -> bool:
        asked[0] += 1
        return ended()

    return answer, asked


def _supervised_by(pid: int, supervisor_pid: int) -> dict[str, Any]:
    """:return: record fields naming the pid's process, supervised by the supervisor pid's, each with its start time."""
    return {
        "pid": pid,
        "start": supervise.start_time(pid),
        "supervisor_pid": supervisor_pid,
        "supervisor_start": supervise.start_time(supervisor_pid),
    }


def write_record(record: Path, fields: dict[str, Any]) -> None:
    """
    Writes the fields as the row the record path names, <root>/<owner>/process/<id>.json, in place of any row it names
    (task://zero_leak_sources.32).
    """
    root, owner, identifier = record.parent.parent.parent, record.parent.parent.name, record.stem
    assert record.parent.name == "process" and record.suffix == ".json", f"{record} names no record"
    # the record's stream files live beside the path that names its row
    record.parent.mkdir(parents=True, exist_ok=True)
    SERVICE.save({**fields, "root": str(root), "owner": owner, "id": identifier})


class _RowStates(threading.local):
    """
    The state column of supervise_records, which ``brain-supervise serve`` shows none of: the holder a hold named and
    the stop a stop left for the supervisor. Each thread reads it through one psql session of its own, held for the
    thread's life rather than started per read.
    """

    _DONE = "-- read --"

    def __init__(self) -> None:
        self._session: subprocess.Popen[str] | None = None

    def of(self, record: Path) -> dict[str, Any] | None:
        """:return: the state of the row the record path names; None when no row has it."""
        root, owner, identifier = (_literal(str(part)) for part in (record.parent.parent.parent, record.parent.parent.name, record.stem))
        session = self._started()
        assert session.stdin is not None and session.stdout is not None
        session.stdin.write(f"select state from supervise_records where root = {root} and owner = {owner} and id = {identifier};\n")
        session.stdin.write(f"\\echo '{self._DONE}'\n")
        session.stdin.flush()
        lines: list[str] = []
        while (line := session.stdout.readline()) != f"{self._DONE}\n":
            assert line, f"the psql session ended with exit code {session.wait()} before it answered"
            lines.append(line)
        return json.loads(lines[0]) if lines else None

    def _started(self) -> "subprocess.Popen[str]":
        if self._session is None:
            database = os.environ["STRONGAI_DATABASE_URL"]
            self._session = subprocess.Popen(
                ["psql", "-X", "-At", "-q", "-v", "ON_ERROR_STOP=0", "-d", database],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
            )
        return self._session


def _literal(value: str) -> str:
    """:return: the value as an SQL string literal."""
    return "'" + value.replace("'", "''") + "'"


ROW_STATES = _RowStates()
"""The state of a row, read through this thread's psql session."""


def rows(root: Path) -> list[tuple[Path, dict[str, Any]]]:
    """:return: the path and fields of every record serena owns under the root whose outcome is unconsumed, by id."""
    found = [(root / supervise.OWNER / "process" / f"{fields['id']}.json", fields) for fields in SERVICE.list(root, supervise.OWNER)]
    return sorted(found, key=lambda row: row[0])


def states_left_at_forget(monkeypatch: pytest.MonkeyPatch, states_left: Callable[[], bool]) -> list[bool]:
    """
    :param states_left: answers whether a kept state of the process is still there.
    :return: for each forget the record service is asked, on any thread, whether a kept state was still there then,
        the forget then made: a state goes before its row, so a crash between never leaves a state naming no row.
    """
    seen: list[bool] = []
    forget = RecordService.forget

    def observed(service: RecordService, record: Path | str) -> None:
        seen.append(states_left())
        forget(service, record)

    monkeypatch.setattr(RecordService, "forget", observed)
    return seen


def ended_with_test(request: pytest.FixtureRequest, process: supervise.Popen) -> supervise.Popen:
    """
    :param request: the running test's request.
    :param process: a process the test started.
    :return: the process, which the test's own cleanup releases, stopping it and waiting for its end if it still runs, by
        the test's return or failure alike (as decision://macos/zero_leak_sources/t3_per_test_cli_cleanup rules for t3).
    """
    request.addfinalizer(process.release)
    return process


def stopped_with_test(request: pytest.FixtureRequest, record: Path) -> None:
    """
    :param request: the running test's request.
    :param record: the record of a process the test caused to be started, as by an instance of its own.
    The test's own cleanup stops that process's group and waits for its end; a record no row has any more is passed over.
    """

    def stop() -> None:
        with contextlib.suppress(FileNotFoundError), supervise.Record.load(record) as loaded:
            loaded.stop()

    request.addfinalizer(stop)


STARTS_ENV = "SUPERVISE_TEST_STARTS"
"""names the file a child whose code begins with :data:`NOTING_STARTS` notes its starts in."""

NOTING_STARTS = textwrap.dedent(
    """
    import threading as _threading
    _REPORTING = _threading.local()
    def _note_starts():
        import os
        from solidlsp.util import supervise
        place, start = supervise.Popen._place_record, supervise.Popen.__init__
        def note(stage, record):
            if os.environ.get("SUPERVISE_TEST_STARTS"):
                with open(os.environ["SUPERVISE_TEST_STARTS"], "a") as noted:
                    noted.write(f"{stage} {record}\\n")
        def placed(process):
            place(process)
            note("placed", process.record)
            _REPORTING.record = process.record
        def started(process, args, **options):
            try:
                start(process, args, **options)
            finally:
                if hasattr(process, "record"):
                    note("started", process.record)
        supervise.Popen._place_record, supervise.Popen.__init__ = placed, started
    _note_starts()
    del _note_starts
    def _report_supervisors():
        import os, subprocess, types
        from solidlsp.util.supervise import popen
        def supervising(args, **options):
            record, _REPORTING.record = getattr(_REPORTING, "record", None), None
            if record is None or not os.environ.get("SUPERVISE_TEST_STARTS"):
                return subprocess.Popen(args, **options)
            fifo = f"{os.environ['SUPERVISE_TEST_STARTS']}.{os.path.basename(record)}.reported"
            os.mkfifo(fifo)
            # the supervisor's stderr, which it closes once it has reported the start or ended
            reported = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)
            try:
                return subprocess.Popen(args, **{**options, "stderr": reported})
            finally:
                os.close(reported)
        shim = types.ModuleType("subprocess")
        shim.__getattr__, shim.Popen = lambda name: getattr(subprocess, name), supervising
        popen.subprocess = shim
    _report_supervisors()
    del _report_supervisors
    """
)
"""the start of a child's code by which it notes, in the file STARTS_ENV names when it names one, the record of each
process it starts through :class:`supervise.Popen`: as ``placed`` when the record is named, before the start, so that a
child killed while it starts a process has noted it, and as ``started`` once the start has returned or raised. The
supervisor of each start writes its stderr to the FIFO :func:`_reported_fifo` names, which reads to its end once the
supervisor has reported the start or ended. It leaves no name in the child's module but ``_REPORTING`` and
``_threading``."""


def _kill(record: Path) -> None:
    """Kills the process group of the record's row, as the program checks it, unless the row holds its end or is gone."""
    # a stop is best effort, as the program refuses one of a row that is gone
    with contextlib.suppress(OSError):
        SERVICE.stop(record, signal.SIGKILL)


def killed_with_test(request: pytest.FixtureRequest, record: Path) -> Path:
    """
    :param request: the running test's request.
    :param record: the record of a process the test started, or had an instance of its own start.
    :return: the record, whose process the test's own cleanup kills, as its row names it, whatever the test left running.
    """
    request.addfinalizer(lambda: _kill(record))
    return record


def starts_killed_with_test(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    :param request: the running test's request.
    Each process the test starts in this process through :class:`supervise.Popen` is killed by the test's own cleanup, as
    :func:`killed_with_test` kills it; it is registered as its record is named, before the start, so that a start that
    raises once the process runs is killed too.
    """
    place = supervise.Popen._place_record

    def placed(process: supervise.Popen) -> None:
        place(process)
        killed_with_test(request, process.record)

    monkeypatch.setattr(supervise.Popen, "_place_record", placed)


def noted_starts_killed_with_test(request: pytest.FixtureRequest, noted: Path) -> Path:
    """
    :param request: the running test's request.
    :param noted: the file the test's children, their code begun with :data:`NOTING_STARTS`, note their starts in.
    :return: the file; the process of each record noted in it is killed by the test's own cleanup, as
        :func:`killed_with_test` kills it; one whose start the child did not finish once a row has the record.
    """

    def kill() -> None:
        notes = [line.split(" ", 1) for line in (noted.read_text().splitlines() if noted.exists() else [])]
        started = {record for stage, record in notes if stage == "started"}
        for record in (record for stage, record in notes if stage == "placed"):
            if record in started:
                _kill(Path(record))
            else:
                # a start the child did not finish, as when it was killed, may make the record's row after the test ends
                _kill_once_reported(Path(record), _reported_fifo(noted, record))

    request.addfinalizer(kill)
    return noted


def _reported_fifo(noted: Path, record: str) -> Path:
    """:return: the FIFO the supervisor of the record's start, by a child noting its starts in noted, has as its stderr."""
    return noted.with_name(f"{noted.name}.{Path(record).name}.reported")


def _kill_once_reported(record: Path, fifo: Path) -> None:
    """
    Kills the process of the record as :func:`_kill` does, once the supervisor started for it has reported the start or
    ended, which closes the FIFO, its stderr: its row then has the record, or never will.
    """
    if fifo.exists():
        with open(os.open(fifo, os.O_RDONLY | os.O_NONBLOCK), "rb") as reported:
            os.set_blocking(reported.fileno(), True)
            reported.read()
    _kill(record)


def pid_ended_with_test(request: pytest.FixtureRequest, pid: int) -> int:
    """
    :param request: the running test's request.
    :param pid: a process the test started, or had an instance of its own start, the leader of a process group of its own.
    :return: the pid, whose group the test's own cleanup kills while the live process of that pid is the one that had it
        when the test registered it; a pid the kernel has since given another process is passed over.
    """
    start = supervise.start_time(pid)

    def end() -> None:
        if start and supervise.start_time(pid) == start:
            # a group whose only member is exiting refuses the signal on macOS
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(pid, signal.SIGKILL)

    request.addfinalizer(end)
    return pid


def has_row(record: Path) -> bool:
    """:return: whether a row of supervise_records has the record path (task://zero_leak_sources.32)."""
    try:
        SERVICE.show(record)
    except FileNotFoundError:
        return False
    return True


def _replace_holding(record: Path, fields: dict[str, Any]) -> None:
    """Replaces the record by one holding the fields."""
    write_record(record, fields)


class _BlockingStarts(supervise.Processes):
    """
    The kernel's reports of processes, read as they are until the test arms the reader; after that, a read of a start
    time blocks until the test releases it, as a slow read of the kernel's process table does
    (symptom://serena/supervise/wait/deadline/start_time/read).
    """

    def __init__(self) -> None:
        super().__init__()
        self.armed = False
        self.blocked = 0
        """how many reads have blocked since the reader was armed."""
        self._held, self._releaser = os.pipe()

    def start_time(self, pid: int) -> str | None:
        if self.armed:
            self.blocked += 1
            # a read of the pipe returns once the test closes its writing end
            os.read(self._held, 1)
        return super().start_time(pid)

    def release(self) -> None:
        """Lets every blocked read on, and every later one return at once."""
        os.close(self._releaser)


def _waited(wait: Callable[[], Any], bound: float) -> tuple[float | None, list[Any]]:
    """
    :param wait: a wait to run on a thread of its own.
    :param bound: the longest the test waits for it.
    :return: how long the wait took, or None when it had not returned within the bound, and what it returned or raised.
    """
    outcome: list[Any] = []
    returned, returning = os.pipe()

    def run() -> None:
        try:
            outcome.append(wait())
        except BaseException as error:  # the wait's raise is the outcome under test
            outcome.append(error)
        os.close(returning)

    started = time.monotonic()
    threading.Thread(target=run, daemon=True).start()
    # the pipe turns readable, at its end of file, once the wait has returned
    ready, _, _ = select.select([returned], [], [], bound)
    took = time.monotonic() - started if ready else None
    os.close(returned)
    return took, outcome


class _CountedStarts(supervise.Processes):
    """The kernel's reports of processes, read as they are, each pid's start-time reads counted."""

    def __init__(self) -> None:
        super().__init__()
        self.reads: dict[int, int] = {}

    def start_time(self, pid: int) -> str | None:
        self.reads[pid] = self.reads.get(pid, 0) + 1
        return super().start_time(pid)


def _started_daemons(*targets: Callable[[], object]) -> list[threading.Thread]:
    """:return: a started daemon thread running each target, in the order of the targets."""
    threads = [threading.Thread(target=target, daemon=True) for target in targets]
    for thread in threads:
        thread.start()
    return threads


def _record_gone_while_it_runs(watching: Callable[..., Any]) -> tuple[supervise.Popen, dict[str, Any]]:
    """
    :param watching: the wakeup factory of the process's waits.
    :return: a process whose output is read and whose supervisor has ended before writing its end, its record removed
        while the process runs on, with the fields its record held.
    """
    process = supervise.Popen(["/bin/sleep", "300"], stdout=subprocess.PIPE, keep=True, seams=supervise.Seams(watching=watching))
    fields = supervise._fields(process.record)
    os.kill(fields["supervisor_pid"], signal.SIGKILL)
    SERVICE.forget(process.record)
    return process, fields

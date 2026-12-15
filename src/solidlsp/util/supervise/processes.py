"""
What the supervised processes rest on: the supervisor's program and records' root, a process's outcome as its record
holds it, the start times that tell a process from a later one given its pid, and the exits of the processes a record
names as the kernel's event queue reports them.
"""

import contextvars
import ctypes
import errno
import importlib
import os
import select
import signal
import sys
from collections.abc import Callable, Collection
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

import psutil

from solidlsp.util.descriptor_exhaustion import DescriptorExhaustion
from solidlsp.util.supervise.service import SERVICE

ROOT_ENV = "BRAIN_RESTART_ROOT"
"""The environment variable naming the directory that holds every server's records."""

CALL_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar("solidlsp_supervise_call_id", default=None)
"""
The call on whose behalf the running code starts processes, set while serena serves a journaled call. A :class:`Popen`
that names no call records this one, so every process started for a call names it (pg://brain/daemon/restart/record).
"""

INLINE_KIND = "solidlsp.inline"
"""
The waiting kind of a process a call waits on inline and that names no continuation of its own: serena's next instance
waits on it, discards it and answers its call with the restart failure (decision://brain/daemon_restart_survival/journal/continuation).
"""

RECLAIM_BYTES = 1 << 20
"""How much of a stream file a reader consumes before it frees the blocks holding what it consumed."""

_READ_ONLY_STDIN = 'exec 3<>"$0" <"$0"; exec "$@"'
"""
The shell program that runs a command with its FIFO, $0, opened read-write on descriptor 3 and read-only
on descriptor 0. On macOS FIONREAD answers 0 for a FIFO opened read-write, so a program that sizes its
reads with it never reads that descriptor. The process still holds a writer of its own on descriptor 3,
so it reads no end of file when serena ends, and ``exec`` keeps the pid the supervisor recorded.
"""

_SIGNALS = {
    name: getattr(signal, constant)
    for name, constant in (
        ("hangup", "SIGHUP"),
        ("interrupt", "SIGINT"),
        ("quit", "SIGQUIT"),
        ("illegal instruction", "SIGILL"),
        ("abort trap", "SIGABRT"),
        ("aborted", "SIGABRT"),
        ("killed", "SIGKILL"),
        ("bus error", "SIGBUS"),
        ("segmentation fault", "SIGSEGV"),
        ("broken pipe", "SIGPIPE"),
        ("terminated", "SIGTERM"),
    )
    if hasattr(signal, constant)
}
"""The signal numbers of the names a record holds, which are the names Go gives signals, each where the platform's
signal module has its signal: Windows has no SIGHUP, SIGQUIT, SIGKILL, SIGBUS or SIGPIPE."""

_STOP_SECONDS = 2.0
"""How long a process has to end on its terminate signal before it is killed."""


_F_PUNCHHOLE = 99
"""The fcntl command that frees the blocks of a range of a file on macOS, from <sys/fcntl.h>."""

_FCNTL: ModuleType | None
"""The fcntl module, or None where Python has none, as on Windows: the one place that decides whether fcntl is there."""
try:
    _FCNTL = importlib.import_module("fcntl")
except ModuleNotFoundError:
    _FCNTL = None

_F_SETNOSIGPIPE: int | None = None if _FCNTL is None else getattr(_FCNTL, "F_SETNOSIGPIPE", 73 if sys.platform == "darwin" else None)
"""The fcntl command that makes a write on a descriptor with no reader fail with EPIPE alone, raising no SIGPIPE: fcntl's
own where it exports one, else macOS's from <sys/fcntl.h>, else None where the platform has none or has no fcntl."""

WITHHOLDS_SIGPIPE: bool = _F_SETNOSIGPIPE is not None
"""Whether a writer this module gives a supervised process withholds SIGPIPE from its writes through a descriptor flag.
Where it does not, a write whose reader is gone raises :class:`BrokenPipeError` as long as this process ignores SIGPIPE
(decision://serena/supervise_reader_wakeup/sigpipe_capability_owned_by_supervise)."""

_FALLOC_PUNCH_HOLE = 0x02 | 0x01
"""The fallocate mode that frees the blocks of a range of a file on Linux and keeps its size, from <linux/falloc.h>."""


def restart_root() -> Path:
    """
    :return: the directory that holds every server's records, ``~/.brain/restart`` unless overridden.
    """
    return Path(os.environ.get(ROOT_ENV) or Path.home() / ".brain" / "restart")


@dataclass(frozen=True)
class Outcome:
    """How a supervised process ended, as its record states it."""

    ended: bool
    """whether the record holds an end."""
    returncode: int | None
    """the exit code, or the negative signal number, once ended."""


def read_outcome(record: Path, processes: "Processes | None" = None) -> Outcome:
    """
    :param record: the path of a process record.
    :param processes: the reader of the processes the record names; None reads them as they are.
    :return: what the record states of how the process ended. A record that holds no end, whose process
        and supervisor are both gone, is an end with return code -1: nothing is left to record one.
    :raises OSError: what :func:`alive` raises when the record holds no end.
    """
    processes = processes or PROCESSES
    fields = _fields(record)
    recorded = _recorded_end(fields)
    if recorded is not None:
        return recorded
    if alive(fields.get("pid", 0), fields.get("start", ""), processes) or alive(
        fields.get("supervisor_pid", 0), fields.get("supervisor_start", ""), processes
    ):
        return Outcome(False, None)

    # the supervisor writes the end before it exits, so a record read before that exit is read again once both are gone
    recorded = _recorded_end(_fields(record))
    return recorded if recorded is not None else Outcome(True, -1)


def _recorded_end(fields: dict[str, Any]) -> Outcome | None:
    """
    :param fields: the fields of a process record.
    :return: the end the record holds, or None when it holds none.
    """
    if not fields.get("ended_at"):
        return None
    code = fields.get("exit_code")
    if code is not None:
        return Outcome(True, code)
    return Outcome(True, -_SIGNALS.get(fields.get("signal", ""), signal.SIGKILL))


class Processes:
    """
    The kernel's reports of processes that supervise reads: each process's start time, which with its pid names it.
    Every read of a process goes through one of these, so a caller hands supervise another reader as it hands it a
    wakeup factory (convention://global/testing/fake/seam). The reads are those of psutil, and of the process's stat
    under /proc on Linux, where brain-supervise records the stat field.
    """

    def __init__(
        self,
        process: Callable[[int], psutil.Process] = psutil.Process,
        read_stat: Callable[[Path], str] = Path.read_text,
        linux: bool = sys.platform.startswith("linux"),
    ) -> None:
        """
        :param process: gives psutil's view of the process of a pid.
        :param read_stat: reads a file under /proc.
        :param linux: whether start times are those of /proc's stat files, as brain-supervise records them on Linux,
            rather than psutil's.
        """
        self._process = process
        self._read_stat = read_stat
        self._linux = linux

    def start_time(self, pid: int) -> str | None:
        """
        :param pid: a process id.
        :return: the kernel start time of the live, non-zombie process of that id, as :func:`start_time` gives it; "" for
            no such process or a zombie; None when the read failed otherwise, showing nothing of whether it lives: on Linux
            an OSError of the /proc read but ENOENT, which :class:`DescriptorExhaustion` reports; elsewhere a psutil.Error.
        :raises OSError: on psutil's reads, an OSError psutil raises that is no :class:`psutil.Error`, as it was raised.
        """
        if pid <= 0:
            return ""
        if self._linux:
            return self._linux_start_time(pid)

        # the kernel's start time, seconds and microseconds, which psutil gives as their sum
        try:
            process = self._process(pid)
            if process.status() == psutil.STATUS_ZOMBIE:
                return ""
            created = process.create_time()
        except psutil.NoSuchProcess:
            return ""
        except psutil.Error:
            return None
        return self._stated(created)

    def record_fields(self) -> dict[str, Any] | None:
        """
        :return: the fields of the record these reports were first read for, which name its processes once the record is
            gone; None, since the kernel's own reports read no record.
        """
        return None

    @staticmethod
    def _stated(created: float) -> str:
        """
        :param created: a start time as psutil gives it, the sum of the kernel's seconds and microseconds.
        :return: the start time as brain-supervise records it: the seconds, a point, and six digits of microseconds.
        """
        seconds = int(created)
        microseconds = round((created - seconds) * 1_000_000)
        if microseconds == 1_000_000:
            seconds, microseconds = seconds + 1, 0
        return f"{seconds}.{microseconds:06d}"

    def _linux_start_time(self, pid: int) -> str | None:
        """
        :param pid: a positive process id.
        :return: the start time field of the process's stat, as brain-supervise records it; "" for no live process;
            None when the read failed otherwise, a failure :class:`DescriptorExhaustion` reports when descriptors ran out.
        """
        try:
            stat = self._read_stat(Path(f"/proc/{pid}/stat"))
        except (FileNotFoundError, ProcessLookupError):
            return ""
        except OSError as error:
            DescriptorExhaustion.report(error, f"reading the start time of process {pid}")
            return None

        # the fields after the command name, which is parenthesised and may hold spaces: the state, and the start time 22nd
        fields = stat[stat.rindex(")") + 1 :].split()
        if fields[0] == "Z":
            return ""
        return fields[22 - 3]


PROCESSES = Processes()
"""The kernel's reports of processes, read as they are."""


def start_time(pid: int, processes: Processes = PROCESSES) -> str:
    """
    :param pid: a process id.
    :param processes: the reader of the process's start time.
    :return: the kernel start time of the live process of that id that is not a zombie, in the form brain-supervise
        records it, or "" when there is none or the read of it failed as :meth:`Processes.start_time` answers with None.
        With the pid it names one process, so a pid the kernel has since given another process never passes for the one
        it named.
    :raises OSError: what :meth:`Processes.start_time` raises.
    """
    return processes.start_time(pid) or ""


def own_start_time(processes: Processes = PROCESSES) -> str:
    """
    :param processes: the reader of this process's start time.
    :return: the kernel start time of this process, as :func:`start_time` gives it, for a record naming this instance.
    :raises OSError: when the read of it failed: a start time recorded as none would name no process, so this live
        instance would pass for one that ended
        (decision://serena/supervise_reader_wakeup/liveness_unknown_corner_and_recorders).
    """
    pid = os.getpid()
    start = processes.start_time(pid)
    if not start:
        raise OSError(errno.EAGAIN, f"the start time of this process ({pid}) could not be read")
    return start


def _names_a_process(pid: Any, start: Any) -> bool:
    """
    :param pid: a pid field of a record, of any type.
    :param start: the start field recorded with it, of any type.
    :return: whether the fields name a process: a positive int pid with a non-empty string start.
    """
    return isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 and isinstance(start, str) and start != ""


def alive(pid: int, start: str, processes: Processes = PROCESSES) -> bool:
    """
    :param pid: a process id.
    :param start: the kernel start time of the process it named, as :func:`start_time` gives it.
    :param processes: the reader of the process's start time.
    :return: whether that process may be alive: it has ended only when the kernel reports no live process of the pid,
        or one with another start time. A read that fails otherwise shows no end, so the process counts as alive and
        its exit event decides (decision://serena/supervise_reader_wakeup/failed_liveness_read_is_never_an_end). So a
        pid the kernel has given an unrelated process, whose reads fail every time, counts as alive until that process
        exits; reads fail every time only on a lasting error. On Linux, descriptor exhaustion is such an error: the /proc
        read reports it through :class:`DescriptorExhaustion` and the process counts as alive. On psutil's reads, an
        OSError that is no psutil.Error raises from here, as :meth:`Processes.start_time` says; psutil's macOS reads of
        status and start time need no descriptor and succeed with none left
        (decision://serena/supervise_reader_wakeup/liveness_unknown_corner_and_recorders).
    :raises OSError: what :meth:`Processes.start_time` raises.
    """
    return start != "" and processes.start_time(pid) in (None, start)


class _CheckedStarts(Processes):
    """
    The start times of the processes a record named when it was first read, each read once then and kept, so a
    deadline-bounded wait reads none again and takes their ends from the kernel's exit events
    (decision://serena/supervise_reader_wakeup/deadline_wait_reads_no_liveness). A pid it did not read is unknown, which
    :func:`alive` counts as alive, so its end too comes from its exit event.
    """

    def __init__(
        self, processes: Processes, record: Path, exits: "_FirstReadExits | None" = None, fields: dict[str, Any] | None = None
    ) -> None:
        """
        :param processes: the reader of the start times, read here once for each process the record names.
        :param record: the record, read now unless its fields are given; one that cannot be read names no process, and one
            that holds its end names none whose liveness any wait reads, so neither has a start time read.
        :param exits: where each process's exit is registered before its start time is read, so a start time the record
            states proves the registration is of the record's process; None registers none. Its owner releases it
            (decision://serena/supervise_reader_wakeup/stop_signal_first_read_exit_handle).
        :param fields: the record's fields as a listing of the rows gave them, read in place of the record; None reads it.
        :raises OSError: what :meth:`Processes.start_time` raises, and what registering an exit raises but a process
            already gone.
        """
        super().__init__()
        self._starts: dict[int, str | None] = {}
        self._fields = self._first_read(record) if fields is None else fields
        for pid, start in self._named(self._fields):
            if pid not in self._starts:
                self._check(processes, pid, start, exits)

    @staticmethod
    def _first_read(record: Path) -> dict[str, Any] | None:
        """
        :param record: a record, read now.
        :return: its fields, or None when it is gone or cannot be read whole.
        """
        try:
            return _fields(record)
        except (FileNotFoundError, ValueError):
            return None

    @staticmethod
    def _named(fields: dict[str, Any] | None) -> list[tuple[int, str]]:
        """
        :param fields: a record's fields as first read, or None for one that could not be read.
        :return: the processes they name whose liveness a wait reads, the process then its supervisor, each with the
            start time they state: none for a record that could not be read or that holds its end.
        """
        if fields is None or _recorded_end(fields) is not None:
            return []
        named = [(fields.get("pid"), fields.get("start")), (fields.get("supervisor_pid"), fields.get("supervisor_start"))]
        return [(pid, start) for pid, start in named if _names_a_process(pid, start)]

    def _check(self, processes: Processes, pid: int, start: str, exits: "_FirstReadExits | None") -> None:
        """
        Registers the exit of the process of a pid, then reads its start time once and keeps it.

        :param processes: the reader of the start time.
        :param pid: a process the record names.
        :param start: the start time the record states for it.
        :param exits: where the exit is registered; None registers none.
        """
        if exits is not None:
            exits.register(pid)
        self._starts[pid] = processes.start_time(pid)
        # a start read that is another process's shows the registration names that other process
        # (decision://serena/supervise_reader_wakeup/stop_gate_linux_pidfd_poll)
        if exits is not None and self._starts[pid] not in (None, start):
            exits.release(pid)

    def start_time(self, pid: int) -> str | None:
        """
        :param pid: a process id.
        :return: its start time as read when the record was first read, or None for a pid not read then.
        """
        return self._starts.get(pid)

    def none_lives(self, processes: Processes) -> bool:
        """
        :param processes: the reader of the start times, read now.
        :return: whether the record named processes when first read and none of them may live now: each is read against
            the start time the record stated for it, and one whose start cannot be read may live
            (decision://serena/supervise_reader_wakeup/failed_liveness_read_is_never_an_end).
        """
        named = self._named(self._fields)
        return bool(named) and not any(alive(pid, start, processes) for pid, start in named)

    def record_fields(self) -> dict[str, Any] | None:
        """:return: the record's fields as first read, which name its processes once it is gone; None when unread."""
        return self._fields


class _FirstReadExits:
    """
    The exits of the processes a record named when it was first read, each registered on the kernel before its start
    time was read: a one-shot NOTE_EXIT on a kqueue where the kernel has kqueue, and otherwise a pidfd. A start time read
    after the registration that matches the record proves the registration is of the record's process, so its exit is
    known however the pid is later reused (decision://serena/supervise_reader_wakeup/stop_signal_first_read_exit_handle).
    """

    def __init__(self, event_queues: Collection[str] | None = None, pidfd_open: "_PidfdOpener | None" = None) -> None:
        """
        :param event_queues: the kernel's event queues, as :data:`EVENT_QUEUES` names those it has, which None stands
            for; with neither kqueue nor epoll, nothing is registered.
        :param pidfd_open: opens a pidfd on a process, as :func:`os.pidfd_open` does, where there is no kqueue.
        """
        event_queues = EVENT_QUEUES if event_queues is None else event_queues
        self._queue: Any = None
        self._pidfd_open = (pidfd_open or _pidfd_open) if "kqueue" not in event_queues and "epoll" in event_queues else None
        self._pidfds: dict[int, int] = {}
        self._registered: set[int] = set()
        self._exited: set[int] = set()
        if "kqueue" in event_queues:
            with DescriptorExhaustion.watched("registering the exits of a supervised process's record"):
                self._queue = select.kqueue()

    def register(self, pid: int) -> None:
        """
        :param pid: a live process; one already gone is not registered, and its start time shows it gone.
        :raises OSError: what the registration raises but a process already gone.
        """
        try:
            with DescriptorExhaustion.watched("registering the exit of a supervised process"):
                if self._queue is not None:
                    self._queue.control(
                        [
                            select.kevent(
                                pid, filter=select.KQ_FILTER_PROC, flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT, fflags=select.KQ_NOTE_EXIT
                            )
                        ],
                        0,
                    )
                elif self._pidfd_open is not None:
                    self._pidfds[pid] = self._pidfd_open(pid)
                else:
                    return
        except ProcessLookupError:
            return
        self._registered.add(pid)

    def release(self, pid: int) -> None:
        """
        Drops the registration of a pid, which names a process other than the record's: its pidfd is closed, or its
        NOTE_EXIT removed from the kqueue.

        :param pid: a registered pid.
        """
        if pid not in self._registered:
            return
        self._registered.discard(pid)
        if self._queue is not None:
            # a one-shot registration whose exit has already fired is gone from the queue
            try:
                self._queue.control([select.kevent(pid, filter=select.KQ_FILTER_PROC, flags=select.KQ_EV_DELETE)], 0)
            except (FileNotFoundError, ProcessLookupError):
                pass
        elif pid in self._pidfds:
            os.close(self._pidfds.pop(pid))

    def holds(self, pid: int) -> bool:
        """:return: whether the exit of the process of the pid is registered."""
        return pid in self._registered

    def exited(self, pid: int) -> bool:
        """
        :param pid: a registered process.
        :return: whether the kernel has reported its exit, read now without waiting.
        """
        if self._queue is not None:
            # each registration reports its exit once, so one read with room for all of them reads every exit held
            for event in self._queue.control(None, len(self._registered) + 1, 0):
                self._exited.add(event.ident)
        elif pid in self._pidfds:
            poll = select.poll()
            poll.register(self._pidfds[pid], select.POLLIN)
            if poll.poll(0):
                self._exited.add(pid)
        return pid in self._exited

    def await_exit(self, pid: int) -> None:
        """
        :param pid: a registered process, waited on until the kernel reports its exit.
        """
        while not self.exited(pid):
            if self._queue is not None:
                for event in self._queue.control(None, 1, None):
                    self._exited.add(event.ident)
            else:
                poll = select.poll()
                poll.register(self._pidfds[pid], select.POLLIN)
                poll.poll()

    def close(self) -> None:
        """Releases the kqueue or the pidfds."""
        if self._queue is not None:
            self._queue.close()
            self._queue = None
        for pidfd in self._pidfds.values():
            os.close(pidfd)
        self._pidfds = {}


_Opener = Callable[[str, int], int]
"""Opens a path with the flags given and returns the descriptor, as :func:`os.open` does."""

_PidfdOpener = Callable[[int], int]
"""Opens a pidfd on the process of the pid given and returns the descriptor, as :func:`os.pidfd_open` does."""

_LibcLoader = Callable[[], Any]
"""Loads the C library whose calls set errno, as ``ctypes.CDLL(None, use_errno=True)`` does."""


EVENT_QUEUES: frozenset[str] = frozenset(
    name
    for name, present in (
        ("kqueue", hasattr(select, "kqueue")),
        ("epoll", hasattr(select, "epoll") and hasattr(os, "pidfd_open")),
    )
    if present
)
"""The kernel event queues a wakeup can wait on here: kqueue, and epoll with pidfds."""


def _load_libc() -> Any:
    """:return: the C library this process runs on, its calls setting errno."""
    return ctypes.CDLL(None, use_errno=True)


def listed_pids(listing: int, value: int) -> list[int]:
    """
    :param listing: the type of libproc's proc_listpids listing (sys/proc_info.h), such as PROC_PGRP_ONLY (2), the members
        of one process group, or PROC_PPID_ONLY (6), the children of one parent.
    :param value: the group, parent or other value the listing is of.
    :return: the pids macOS's kernel lists, no other process being read.
    :raises OSError: when the kernel refuses the listing.
    """
    libc = _load_libc()  # libSystem, which holds libproc's calls
    libc.proc_listpids.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int]
    # the first call states a size the listing fits in, with room for processes joining it before the second
    size = libc.proc_listpids(listing, value, None, 0)
    if size < 0:
        raise OSError(ctypes.get_errno(), os.strerror(ctypes.get_errno()))
    pids = (ctypes.c_int * (size // ctypes.sizeof(ctypes.c_int) + 64))()
    filled = libc.proc_listpids(listing, value, pids, ctypes.sizeof(pids))
    if filled < 0:
        raise OSError(ctypes.get_errno(), os.strerror(ctypes.get_errno()))
    return [pid for pid in pids[: filled // ctypes.sizeof(ctypes.c_int)] if pid > 0]


def _pidfd_open(pid: int) -> int:
    """
    :param pid: a process id.
    :return: a pidfd on the process, as :func:`os.pidfd_open` opens it.
    """
    return os.pidfd_open(pid)


def await_exit(process: psutil.Process) -> None:
    """
    Waits, in the kernel and without a timeout, until a process exits: on its NOTE_EXIT where the kernel has kqueue, on
    its pidfd under epoll, and on its process handle on Windows. The exit is registered, or the handle opened, before
    the process's identity is checked, so a registration or handle that outlives a check of the process's start time is
    of that process.

    :param process: the process waited on; one already gone returns at once.
    :raises OSError: ENOSYS where the kernel has neither kqueue, epoll with pidfds, nor Windows process handles.
    """
    if sys.platform == "win32":
        _await_exit_on_handle(process)
        return
    if not EVENT_QUEUES:
        raise OSError(errno.ENOSYS, f"no kqueue, or epoll with pidfds, to wait on a process's exit on {sys.platform}")

    exits = _FirstReadExits()
    try:
        exits.register(process.pid)
        if not exits.holds(process.pid) or not process.is_running():
            return
        exits.await_exit(process.pid)
    finally:
        exits.close()


if sys.platform == "win32":
    _SYNCHRONIZE = 0x00100000
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _INFINITE = 0xFFFFFFFF
    _UNIX_EPOCH_AS_FILETIME = 116444736000000000
    """the Unix epoch in FILETIME units: 100 ns intervals since 1601-01-01"""
    _CREATION_TICKS_TOLERANCE = 10
    """the FILETIME ticks (1 µs) by which a creation time may differ from a float of it and still name the same process:
    a float of seconds since the epoch holds the time to about 2 ticks, and a process the kernel gives a reused pid is
    created after the earlier one has exited"""

    def _await_exit_on_handle(process: psutil.Process) -> None:
        """
        Waits on the process's handle, in the kernel and without a timeout, until the process exits. The handle is opened
        before the process's identity is checked: one whose creation time is not the process's own, compared in FILETIME
        ticks within :data:`_CREATION_TICKS_TOLERANCE`, is of a later process the kernel gave the pid, so the process has
        exited, as it has when no handle can be opened or its creation time cannot be read.

        :param process: the process waited on.
        """
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = ctypes.c_void_p
        handle = ctypes.c_void_p(kernel32.OpenProcess(_SYNCHRONIZE | _PROCESS_QUERY_LIMITED_INFORMATION, False, process.pid))
        if not handle.value:
            return
        try:
            created = _creation_time(kernel32, handle)
            if created is not None and abs(created - round(process.create_time() * 10_000_000)) <= _CREATION_TICKS_TOLERANCE:
                kernel32.WaitForSingleObject(handle, _INFINITE)
        finally:
            kernel32.CloseHandle(handle)

    def _creation_time(kernel32: Any, handle: ctypes.c_void_p) -> int | None:
        """
        :param kernel32: the kernel32 library.
        :param handle: a process handle opened with PROCESS_QUERY_LIMITED_INFORMATION.
        :return: the process's creation time in FILETIME ticks (100 ns) since the Unix epoch, or None when it cannot be
            read.
        """
        created, exited, kernel, user = (ctypes.c_ulonglong() for _ in range(4))
        if not kernel32.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited), ctypes.byref(kernel), ctypes.byref(user)):
            return None
        return created.value - _UNIX_EPOCH_AS_FILETIME


def _fields(record: Path) -> dict[str, Any]:
    """
    :param record: a record, the path brain-supervise names its row by.
    :return: its fields, as its row of supervise_records holds them, read through brain-supervise
        (task://zero_leak_sources.32).
    :raises FileNotFoundError: when no record has the path.
    :raises OSError: when it could not be read.
    """
    return SERVICE.show(record)


def _read_fields(record: Path) -> dict[str, Any] | None:
    """
    :param record: a record.
    :return: its fields, or None when it cannot be read whole or is not an object.
    """
    try:
        return _fields(record)
    except (OSError, ValueError):
        return None

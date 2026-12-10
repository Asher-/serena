"""
The Claude Code processes whose exit ends their sessions.

The brain SessionStart hook registers the Claude Code process of each session it starts, named by its pid and its start
time. A Claude Code process that ends without its SessionEnd hook running, as one that crashes or is killed does, ends its
session by its exit, which the kernel reports on its event queue: a one-shot NOTE_EXIT on a kqueue where the kernel has
kqueue, and otherwise a pidfd on epoll, as :mod:`solidlsp.util.supervise.wakeup` waits on the exits of supervised
processes. A process is its pid with its start time, so the exit of a process whose pid is later reused never ends a
session (plan://serena/explicit_activation_record_events).
"""

import contextlib
import errno
import hashlib
import json
import os
import queue
import secrets
import select
import threading
import time
import weakref
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import psutil
from sensai.util import logging

from serena.config.config_records import RecordFile
from solidlsp.util.supervise.processes import EVENT_QUEUES, _pidfd_open

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ClaudeProcess:
    """
    The Claude Code process of a session, as the brain SessionStart hook registers it.
    """

    claude_session_id: str
    """the id of the Claude Code session the process runs"""
    pid: int
    """the process's id"""
    process_start: str
    """
    the process's start time in UTC, as Claude Code records it as ``procStart`` in ``~/.claude/sessions/<pid>.json``: the
    text ``ps -o lstart`` prints under ``TZ=UTC`` (fact://serena/explicit_activation_record_events/claude_code_procstart_is_lstart_in_utc),
    compared to the second (pg://serena/session/start)
    """

    @classmethod
    def of_fields(cls, fields: Any) -> "ClaudeProcess | None":
        """
        :param fields: the fields of a registration, as read from JSON
        :return: the process they name, or None unless they hold a non-empty string session id, an int pid and a string
            start time (pg://serena/session/start)
        """
        if not isinstance(fields, dict):
            return None
        session_id, pid, start = fields.get("claude_session_id"), fields.get("pid"), fields.get("process_start")
        if not (isinstance(session_id, str) and session_id and isinstance(start, str)):
            return None
        if not isinstance(pid, int) or isinstance(pid, bool):
            return None
        return cls(session_id, pid, start)

    def runs(self) -> bool:
        """
        :return: whether the process of the pid is running, no zombie, and started at :attr:`process_start`, read in UTC; a
            process whose start time cannot be read, or a pid no process can have, does not run
        """
        try:
            process = psutil.Process(self.pid)
            if process.status() == psutil.STATUS_ZOMBIE:
                return False
            started = time.strftime("%a %b %e %H:%M:%S %Y", time.gmtime(process.create_time()))
        except (psutil.Error, ValueError):
            return False
        return started.split() == self.process_start.split()


class _ExitQueue(ABC):
    """
    The kernel's event queue, on which a waiter is woken by the exit of a process registered on it, or by its close.
    """

    def __init__(self) -> None:
        self._wake_read, self._wake_write = os.pipe()
        # the write end outlives the close until no waker holds the queue, so no wake ever writes to a reused descriptor
        weakref.finalize(self, os.close, self._wake_write)

    @staticmethod
    def of_kernel() -> "_ExitQueue":
        """
        :return: an exit queue on the kernel's event queue: kqueue where there is one, else epoll with pidfds
        :raises OSError: where the kernel has neither
        """
        if "kqueue" in EVENT_QUEUES:
            return _KqueueExits()
        if "epoll" in EVENT_QUEUES:
            return _EpollExits()
        raise OSError(errno.ENOSYS, "no kqueue, or epoll with pidfds, to wait on the exit of a Claude Code process")

    @abstractmethod
    def register(self, pid: int) -> bool:
        """
        :param pid: a process whose exit is to be reported
        :return: whether its exit is registered; False when there is no process of the pid
        """

    @abstractmethod
    def wait(self) -> list[int] | None:
        """
        Waits until a registered process exits or the queue is woken to close.

        :return: the pids of the processes whose exits were reported, or None once the queue is to close
        """

    def wake(self) -> None:
        """Wakes the waiter, whose wait then answers with no exit; a wake of a closed queue does nothing."""
        with contextlib.suppress(BrokenPipeError):
            os.write(self._wake_write, b"a")

    def wake_to_close(self) -> None:
        """Wakes the waiter, whose wait then answers that the queue is to close; a wake of a closed queue does nothing."""
        with contextlib.suppress(BrokenPipeError):
            os.write(self._wake_write, b"c")

    def _closing(self) -> bool:
        """:return: whether the wakes waiting on the queue's pipe, which this reads, include one to close"""
        return b"c" in os.read(self._wake_read, 4096)

    def close(self) -> None:
        """Releases the queue's descriptors, but for the write end of its pipe, released once the queue is unreachable."""
        os.close(self._wake_read)


class _KqueueExits(_ExitQueue):
    """An exit queue on a kqueue, each exit a one-shot NOTE_EXIT."""

    def __init__(self) -> None:
        super().__init__()
        self._queue = select.kqueue()
        self._queue.control([select.kevent(self._wake_read, filter=select.KQ_FILTER_READ, flags=select.KQ_EV_ADD)], 0)

    def register(self, pid: int) -> bool:
        flags = select.KQ_EV_ADD | select.KQ_EV_ONESHOT
        try:
            self._queue.control([select.kevent(pid, filter=select.KQ_FILTER_PROC, flags=flags, fflags=select.KQ_NOTE_EXIT)], 0)
        except ProcessLookupError:
            return False
        return True

    def wait(self) -> list[int] | None:
        events = self._queue.control(None, 16, None)
        if any(event.filter == select.KQ_FILTER_READ for event in events) and self._closing():
            return None
        return [event.ident for event in events if event.filter == select.KQ_FILTER_PROC]

    def close(self) -> None:
        self._queue.close()
        super().close()


class _EpollExits(_ExitQueue):
    """An exit queue on epoll, each exit reported by a pidfd on the process, closed once its exit is reported."""

    def __init__(self) -> None:
        super().__init__()
        self._queue = select.epoll()
        self._queue.register(self._wake_read, select.EPOLLIN)
        self._pids_by_pidfd: dict[int, int] = {}

    def register(self, pid: int) -> bool:
        try:
            pidfd = _pidfd_open(pid)
        except ProcessLookupError:
            return False
        self._pids_by_pidfd[pidfd] = pid
        self._queue.register(pidfd, select.EPOLLIN | select.EPOLLONESHOT)
        return True

    def wait(self) -> list[int] | None:
        descriptors = [descriptor for descriptor, _mask in self._queue.poll()]
        if self._wake_read in descriptors and self._closing():
            return None
        exited = [descriptor for descriptor in descriptors if descriptor != self._wake_read]
        pids = [self._pids_by_pidfd.pop(descriptor) for descriptor in exited]
        for descriptor in exited:
            os.close(descriptor)
        return pids

    def close(self) -> None:
        for pidfd in self._pids_by_pidfd:
            os.close(pidfd)
        self._queue.close()
        super().close()


class ClaudeSessionProcesses:
    """
    The registered Claude Code process of each session, one file per session in a directory of its own, named by the
    SHA-256 of ``session/<id>`` and replaced by each later registration of the session. The exit of a registered process
    ends its session, but only while the session's file still names that process; so does a registration that names no
    running process, or a process of another start time. One thread, started with the registrations, takes each
    registration, rearm and close handed to it in order; at the first it opens the kernel's event queue and then waits on
    it for the exits. Each session it ends is ended on a thread of its own.

    Bound (convention://global/code/storage/bounded): one file per session whose registered process runs or whose end has
    not completed, replaced by each later registration of the session; a file ends with its session's end, with the exit
    of its process, or, for a process that exited while no daemon ran, at the next daemon's rearm. The processes awaited
    in memory are the registered processes that run, each dropped at its exit.
    """

    def __init__(self, directory: Path, end_session: Callable[[str], object]) -> None:
        """
        :param directory: the directory of the registrations' files; created on first registration
        :param end_session: ends the Claude Code session of the id given, leaving its registration, which is taken away
            once the end returns
        """
        self._directory = directory
        self._end_session = end_session
        self._exits: _ExitQueue | None = None
        """the kernel's event queue for the exits, published by the thread awaiting them once open; None before and after"""
        self._waiting: dict[int, set[ClaudeProcess]] = {}
        """the registered processes whose exits are awaited, by pid; read and written by the exits thread alone"""
        self._arms: queue.SimpleQueue[ClaudeProcess | str] = queue.SimpleQueue()
        """the registrations handed to the exits thread, which awaits each, with ``"rearm"`` and ``"close"`` for each rearm and close"""
        self._thread = threading.Thread(target=self._run, name="claude-session-exits", daemon=True)
        """the thread awaiting the exits"""
        self._thread.start()

    def register(self, process: ClaudeProcess) -> None:
        """
        Records ``process`` as the Claude Code process of its session, replacing any earlier one, and awaits its exit.

        :param process: the process the brain SessionStart hook registers
        """
        try:
            RecordFile(self._file(process.claude_session_id)).replace(json.dumps(asdict(process)))
        except OSError as e:
            log.warning(f"Could not record the Claude Code process of session {process.claude_session_id!r}: {e}")
            return
        self._arms.put(process)

        # a queue not yet published takes this registration once published
        exits = self._exits
        if exits is not None:
            exits.wake()

    def rearm(self) -> None:
        """
        Awaits the exit of each process the directory records, as at the start of a daemon, which waits on none yet. The
        registrations are read on the thread awaiting the exits, not on the calling thread.
        """
        self._arms.put("rearm")
        exits = self._exits
        if exits is not None:
            exits.wake()

    def _rearm_recorded(self, exits: "_ExitQueue") -> None:
        """
        Awaits the exit of each process the directory records.

        :param exits: the kernel's event queue for the exits
        """
        try:
            names = os.listdir(self._directory)
        except FileNotFoundError:
            return
        except OSError as e:
            log.error(f"Could not read the registered Claude Code processes in {str(self._directory)!r}: {e}")
            return
        for name in names:
            # a candidate a registration is writing is published whole under the registration's own name
            process = None if name.startswith(".") else self._read(self._directory / name)
            if process is not None:
                self._await(exits, process)

    def registers(self, claude_session_id: str) -> bool:
        """
        :param claude_session_id: the id of a Claude Code session
        :return: whether the directory holds a registration of the session's Claude Code process
        """
        return self._read(self._file(claude_session_id)) is not None

    def forget(self, claude_session_id: str) -> None:
        """
        Removes the registration of a session whose session has ended. A later exit of its process ends the session
        again, as the exit of a registered process does unless a later registration has replaced its own.

        :param claude_session_id: the id of the session
        """
        try:
            RecordFile(self._file(claude_session_id)).remove()
        except OSError as e:
            log.warning(f"Could not remove the Claude Code process of session {claude_session_id!r}: {e}")

    def close(self) -> None:
        """Stops awaiting exits; the thread awaiting them releases the kernel's event queue. Idempotent."""
        self._arms.put("close")
        exits = self._exits
        if exits is not None:
            exits.wake_to_close()

    def _await(self, exits: "_ExitQueue", process: ClaudeProcess) -> None:
        """
        Awaits the exit of ``process``, ending its session at once when it does not run, also when its exit cannot be
        registered; a running process whose exit cannot be registered is left to the next rearm. Its liveness is read
        after its exit is registered and the process noted, so an exit is never missed between the two; a process that
        does not run is no longer awaited, so the later exit of whatever process has its pid ends nothing.

        :param exits: the kernel's event queue for the exits
        :param process: a registered process
        """
        try:
            if not exits.register(process.pid):
                self._end_apart(process)
                return
        except (OSError, ValueError, OverflowError) as e:
            log.warning(f"Could not await the Claude Code process of session {process.claude_session_id!r}: {e}")
            if not process.runs():
                self._end_apart(process)
            return
        self._waiting.setdefault(process.pid, set()).add(process)
        if not process.runs():
            self._waiting[process.pid].discard(process)
            self._end_apart(process)

    def _run(self) -> None:
        """
        Waits for the first registration, rearm or close handed over; unless it is the close, opens the kernel's event
        queue for the exits, publishes it for the wakes of later ones and takes those handed over, then awaits the exits,
        until the registrations are closed. The queue is withdrawn and released once closed.
        """
        first = self._arms.get()
        exits = None if first == "close" else self._open_exits()
        if exits is None:
            return

        # published before the registrations are taken, so one handed over unseen by a waker is taken here
        self._exits = exits
        if self._take_arms(exits, first):
            self._await_exits(exits)
        self._exits = None
        exits.close()

    @staticmethod
    def _open_exits() -> "_ExitQueue | None":
        """:return: the kernel's event queue for the exits; None when the kernel offers no such queue"""
        try:
            return _ExitQueue.of_kernel()
        except OSError as e:
            log.error(f"Could not await the exits of Claude Code processes: {e}")
            return None

    def _take_arms(self, exits: "_ExitQueue", taken: ClaudeProcess | str | None = None) -> bool:
        """
        Awaits ``taken`` and each registration handed to the exits thread, which this runs on, and reads the recorded ones
        on each rearm handed over.

        :param exits: the kernel's event queue for the exits
        :param taken: a registration, rearm or close already taken from those handed over
        :return: False once a close is handed over
        """
        while taken is not None or not self._arms.empty():
            process = self._arms.get_nowait() if taken is None else taken
            taken = None
            if process == "close":
                return False
            if not isinstance(process, ClaudeProcess):
                self._rearm_recorded(exits)
                continue
            self._await(exits, process)
        return True

    def _await_exits(self, exits: "_ExitQueue") -> None:
        """
        Ends the session of each registered process whose exit the kernel reports, until the queue is closed.

        :param exits: the kernel's event queue for the exits
        """
        while (pids := exits.wait()) is not None and self._take_arms(exits):
            for pid in pids:
                for process in self._waiting.pop(pid, set()):
                    self._end_apart(process)

    def _end_apart(self, process: ClaudeProcess) -> None:
        """
        Ends the session of a process that has exited, or that never ran, on a thread of its own, so the thread awaiting
        the exits never waits on the end of a session. A session whose end cannot be started keeps its registration, so
        the next start of a daemon ends it.

        :param process: the registered process
        """
        try:
            threading.Thread(target=self._exited, args=(process,), name="claude-session-end", daemon=True).start()
        except RuntimeError as e:
            log.error(f"Could not end session {process.claude_session_id} on the exit of its process: {e}")

    def _exited(self, process: ClaudeProcess) -> None:
        """
        Ends the session of a process that has exited, or that never ran, unless its session's file names another process,
        and only then takes the registration away; a registration whose end fails or is cut short stays, so the next
        start of a daemon ends the session again.

        :param process: the registered process
        """
        file = self._file(process.claude_session_id)
        if self._read(file) != process and file.exists():
            return
        log.info(f"The Claude Code process {process.pid} of session {process.claude_session_id} has ended; ending the session")
        try:
            self._end_session(process.claude_session_id)
        except Exception as e:
            log.error(f"Could not end session {process.claude_session_id} on the exit of its process: {e}", exc_info=e)
            return
        self._take(process)

    def _take(self, process: ClaudeProcess) -> None:
        """
        Takes the registration of the process's session away, if it names the process: the file is first moved aside,
        so a later registration written meanwhile is never lost, and is put back when it names another process, unless a
        still later registration has been written since. A registration already gone, taken by another process awaiting
        the same exit or removed by the session's end, is left gone.

        :param process: the registered process
        """
        file = self._file(process.claude_session_id)
        taken = file.with_name(f".{file.name}.{secrets.token_hex(8)}.taken")
        try:
            os.rename(file, taken)
        except FileNotFoundError:
            return
        try:
            if self._read(taken) != process:
                with contextlib.suppress(FileExistsError):
                    os.link(taken, file)
        finally:
            taken.unlink(missing_ok=True)

    def _file(self, claude_session_id: str) -> Path:
        """:return: the file of the registration of the session of the given id"""
        return self._directory / f"{hashlib.sha256(f'session/{claude_session_id}'.encode()).hexdigest()}.json"

    @staticmethod
    def _read(path: Path) -> ClaudeProcess | None:
        """:return: the process the file registers, or None if it is absent, unreadable or malformed"""
        try:
            return ClaudeProcess.of_fields(json.loads(RecordFile(path).read() or "null"))
        except (OSError, ValueError) as e:
            log.debug(f"Ignoring the Claude Code process registration at {str(path)!r}: {e}")
            return None

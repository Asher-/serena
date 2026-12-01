"""
The waits of supervised processes on the kernel's event queue: kqueue on macOS, epoll with inotify on Linux, woken by
an output file's growth, the exit of a process a record names, or a change to the record.
"""

import contextlib
import ctypes
import errno
import os
import select
import struct
import sys
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Collection
from pathlib import Path
from typing import Any

from solidlsp.util.descriptor_exhaustion import DescriptorExhaustion
from solidlsp.util.supervise.processes import (
    EVENT_QUEUES,
    PROCESSES,
    Processes,
    _LibcLoader,
    _load_libc,
    _names_a_process,
    _Opener,
    _pidfd_open,
    _PidfdOpener,
    _read_fields,
    alive,
)


class Wakeup(ABC):
    """
    Waits for a process's output file to grow, for a process its record names to exit, or for its record to change, on
    the kernel's event queue alone or until a waiter's deadline passes. :meth:`watching` gives the wakeup the kernel
    has.

    The record is watched by the kind of change: its removal or rename always, and its writes only once the process it
    names has exited or when it names no live process. The process's end is written when the process exits, so a
    rewrite made before then cannot carry it, and an idle reader of a live process is not woken by one.
    """

    def __init__(
        self,
        descriptor: int | None,
        record: Path,
        processes: Processes = PROCESSES,
        *,
        opener: _Opener = os.open,
        pidfd_open: _PidfdOpener = _pidfd_open,
        libc: _LibcLoader = _load_libc,
    ) -> None:
        """
        :param descriptor: the descriptor of the output file, or None for a wait on the process's end alone.
        :param record: the record of the process writing the file, which names the process and its supervisor.
        :param processes: the reader of the processes the record names.
        :param opener: opens the record and its directories for their change events, as :func:`os.open` does.
        :param pidfd_open: opens a pidfd on a named process, as :func:`os.pidfd_open` does, where exits are waited on
            through pidfds.
        :param libc: loads the C library an inotify instance is opened through, where changes are waited on through
            inotify (decision://serena/supervise_reader_wakeup/audit_40ff44f8_rulings).
        """
        self._keep(record, processes, opener, pidfd_open, libc)
        self._know_nothing()
        self._open(descriptor)

    def _keep(self, record: Path, processes: Processes, opener: _Opener, pidfd_open: _PidfdOpener, libc: _LibcLoader) -> None:
        """
        Keeps the record and the seams the wakeup was made with, and the record's fields as read now or, for a record
        gone, as the processes reader first read them.

        :param record: the record of the process.
        :param processes: the reader of the processes the record names.
        :param opener: opens the record and its directories for their change events.
        :param pidfd_open: opens a pidfd on a named process.
        :param libc: loads the C library an inotify instance is opened through.
        """
        self._record, self._processes = record, processes
        self._opener, self._pidfd_open, self._libc = opener, pidfd_open, libc
        self._fields_when_made = _read_fields(record) or processes.record_fields()
        """the record's fields when this wakeup was made, or as first read when it could not be read then, or None."""

    def _know_nothing(self) -> None:
        """Sets what the wakeup knows of the record and of the processes it names to what it knows before any read."""
        self._registered: dict[int, str] = {}
        self._supervisor: int | None = None
        self._process: int | None = None
        self._exits_pending: set[int] = set()
        self._exit_unseen = False
        self._record_armed = False
        self._writes_watched = False
        self._record_unread = True
        """whether a change to the record, or to the directory watched while it does not exist, has been reported and
        the record has not been read since, as it has not before its first read: until it is, what the wakeup knows of
        the processes the record names may be the replaced record's."""

    @staticmethod
    def watching(
        descriptor: int | None,
        record: Path,
        processes: Processes = PROCESSES,
        opener: _Opener = os.open,
        pidfd_open: _PidfdOpener = _pidfd_open,
        libc: _LibcLoader = _load_libc,
        event_queues: Collection[str] = EVENT_QUEUES,
    ) -> "Wakeup":
        """
        :param descriptor: the descriptor of the output file, or None for a wait on the process's end alone.
        :param record: the record of the process writing the file, which names the process and its supervisor.
        :param processes: the reader of the processes the record names.
        :param opener: opens the record and its directories for their change events, as :func:`os.open` does.
        :param pidfd_open: opens a pidfd on a named process, as :func:`os.pidfd_open` does, on epoll.
        :param libc: loads the C library an inotify instance is opened through, on epoll.
        :param event_queues: the kernel's event queues, as :data:`EVENT_QUEUES` names those it has.
        :return: a wakeup on the kernel's event queue: kqueue where there is one, else epoll with pidfds and inotify.
        :raises OSError: where the kernel has neither, naming the platform: no wait falls back to a timer.
        """
        if not {"kqueue", "epoll"} & set(event_queues):
            raise OSError(errno.ENOSYS, f"no kqueue, or epoll with pidfds, to wait on a supervised process on {sys.platform}")
        wakeup = _KqueueWakeup if "kqueue" in event_queues else _EpollWakeup
        return wakeup(descriptor, record, processes, opener=opener, pidfd_open=pidfd_open, libc=libc)

    @property
    def processes_ended(self) -> bool:
        """
        Whether the record names a supervisor and every process it names, the supervisor among them, has exited, as
        their exits report it: the supervisor writes the process's end before it exits, so a record whose process and
        supervisor are both gone holds an end whatever else it says (see :func:`read_outcome`). A record that names no
        supervisor ends by what it states alone. No end is read from the exits while a change to the record has been
        reported and the record not read since, since the processes known are then those of the record it replaced
        (bug://serena/supervise/wakeup/record/stale/end).
        """
        return not self._record_unread and self._supervisor is not None and not self._exits_pending

    @property
    def _writes_carry_the_end(self) -> bool:
        """
        Whether a write to the record may carry the process's end: the process it names has exited, none live is named,
        or no supervisor is named, so that the record ends by what it states alone.
        """
        return self._supervisor is None or self._process is None or self._process not in self._exits_pending

    def wait(self, timeout: float | None = None) -> None:
        """
        :param timeout: the longest to wait, for a waiter with a deadline; None waits for an event however long.
        """
        # the record is watched and read whenever it may have changed or its writes have come to matter, and the end is
        # read again at once after
        if not self._record_armed or (self._writes_carry_the_end and not self._writes_watched):
            self._read_record()
            return

        # an exit no event will report is answered by reading the end again at once
        if self._exit_unseen:
            self._exit_unseen = False
            return

        self._poll(timeout)

    def exit_seen(self, pid: int) -> None:
        """
        Applies an exit reported elsewhere: reads the record if it has not been read, then counts the process of the pid
        as exited, so no wait waits on it again, even where the pid now names another process.

        :param pid: a process the record names, whose exit was reported.
        """
        if not self._record_armed:
            self._read_record()
        self._exits_pending.discard(pid)

    def _read_record(self) -> None:
        """
        Watches the record, then reads the processes it names and waits on their exits. The watch, its writes among
        what it reports, is registered before the read, so a change made before it is not slept through; it then stops
        reporting writes while the process the record names is a live pending exit.
        """
        self._arm_record_watches(writes=True)
        self._watch_exits()
        self._record_unread = False
        if not self._writes_carry_the_end:
            self._arm_record_watches(writes=False)

    def _watch_exits(self) -> None:
        """
        Registers the exit of each process the record names that is not registered yet: the process and its
        supervisor, which may be one pid. A pid the record no longer names is dropped with its exit, and a process or
        supervisor the record no longer names is none. A process is its pid with its start time, so a pid registered
        with another start names a process that has exited: its registration is dropped and the process now named is
        registered. A named process that is already gone, or whose pid now names another process, leaves an exit
        unseen, which the next wait answers at once.
        """
        fields = self._named_fields()
        if fields is None:
            return
        process = (fields.get("pid"), fields.get("start"))
        supervisor = (fields.get("supervisor_pid"), fields.get("supervisor_start"))
        self._drop_unnamed({pid for pid, start in (process, supervisor) if _names_a_process(pid, start)})
        # the process and the supervisor are those this reading names, so a record that stops naming either has none
        self._process = process[0] if _names_a_process(*process) else None
        self._supervisor = supervisor[0] if _names_a_process(*supervisor) else None
        for pid, start in (process, supervisor):
            if _names_a_process(pid, start) and self._registered.get(pid) != start:
                self._register_named(pid, start)

    def _named_fields(self) -> dict[str, Any] | None:
        """
        :return: the record's fields as read now or, while it cannot be read and no process of it was registered, as
            read when this wakeup was made: a record removed before the first wait names the processes it named then,
            whose exits the wait is then woken by. None when neither read gave them.
        """
        fields = _read_fields(self._record)
        return self._fields_when_made if fields is None and not self._registered else fields

    def _drop_unnamed(self, named: set[int]) -> None:
        """
        Drops the registration of each pid the record no longer names: it is no process of the record's, so its exit is
        not waited on.

        :param named: the pids the record names now.
        """
        for pid in [pid for pid in self._registered if pid not in named]:
            del self._registered[pid]
            self._exits_pending.discard(pid)
            self._unregister_exit(pid)

    def _register_named(self, pid: int, start: str) -> None:
        """
        Registers the exit of a process the record names, in place of any registration of its pid with another start.

        :param pid: the process's pid.
        :param start: the start time the record states for it.
        """
        if pid in self._registered:
            self._exits_pending.discard(pid)
            self._unregister_exit(pid)
        self._registered[pid] = start
        try:
            self._register_exit(pid)
        except ProcessLookupError:
            self._exit_unseen = True
            return
        # checked after the registration: a process that ended before it would leave no event to wake on
        if alive(pid, start, self._processes):
            self._exits_pending.add(pid)
        else:
            self._exit_unseen = True

    def _arm_record_watches(self, writes: bool) -> None:
        """
        Watches the record or, while it does not exist, the nearest existing directory on its path, replacing what an
        earlier arming watched. The record is watched for its removal or rename, and for its writes when asked; a
        directory for an entry created in it or moved into it, or its own removal.

        :param writes: whether the record's writes are watched.
        """
        # the record or a directory on its path created before the watch of its parent was registered made no event:
        # the watches are registered again until what exists is what is watched
        watched = None
        while (state := self._watch_target()) != watched:
            watched = state
            self._release_record_watches()
            with DescriptorExhaustion.watched("watching the record of a supervised process"):
                try:
                    self._watch(state, state == self._record, writes)
                except FileNotFoundError:
                    # gone between the check and the watch: what exists now is found and watched instead
                    watched = None
                    continue
        self._record_armed = True
        self._writes_watched = writes

    def _watch_target(self) -> Path:
        """:return: the record file where it exists, and otherwise the nearest existing directory on its path."""
        if self._record.exists():
            return self._record
        ancestor = self._record.parent
        while not ancestor.is_dir() and ancestor != ancestor.parent:
            ancestor = ancestor.parent
        return ancestor

    @abstractmethod
    def release_on(self, descriptor: int) -> None:
        """
        Ends every wait once a descriptor turns readable, as a pipe's read end does once its other end is written.

        :param descriptor: the descriptor, which the caller owns and closes after this wakeup.
        """

    @abstractmethod
    def release_on_room(self, descriptor: int) -> None:
        """
        Ends every wait once a descriptor turns writable, as a FIFO's write end does once its reader makes room.

        :param descriptor: the descriptor, which the caller owns and closes after this wakeup.
        """

    @abstractmethod
    def _open(self, descriptor: int | None) -> None:
        """
        Opens the kernel's event queue and watches the output file's growth on it.

        :param descriptor: the descriptor of the output file, or None for a wait on the process's end alone.
        """

    @abstractmethod
    def _register_exit(self, pid: int) -> None:
        """
        Registers the exit of a process on the kernel's event queue.

        :param pid: the process.
        :raises ProcessLookupError: when no process has the pid.
        """

    @abstractmethod
    def _unregister_exit(self, pid: int) -> None:
        """
        Drops the registration of a process's exit, and any exit of it the queue holds unread: the pid now names
        another process, whose exit is registered anew.

        :param pid: the pid registered.
        """

    @abstractmethod
    def _watch(self, path: Path, record: bool, writes: bool) -> None:
        """
        Watches a path on the kernel's event queue.

        :param path: the record or the nearest existing directory on its path.
        :param record: whether the path is the record, watched for its removal or rename and, when asked, its writes;
            otherwise a directory, watched for an entry created or moved into it or its own removal.
        :param writes: whether the record's writes are watched.
        :raises FileNotFoundError: when nothing exists at the path.
        """

    @abstractmethod
    def _release_record_watches(self) -> None:
        """Stops watching the record or its directory, and marks the record unwatched."""

    @abstractmethod
    def _poll(self, timeout: float | None) -> None:
        """
        Waits on the kernel's event queue for an exit, a change to what of the record is watched or the output's
        growth, or until the timeout, and notes what the event reports.

        :param timeout: the longest to wait; None waits for an event however long.
        """

    @abstractmethod
    def close(self) -> None:
        """Releases the event queue and everything registered on it."""


class _KqueueWakeup(Wakeup):
    """A wakeup on kqueue (macOS): a named process's NOTE_EXIT, and vnode events of the output file and the record."""

    _RECORD_REMOVAL = (select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME) if hasattr(select, "kqueue") else 0
    """the record removed or replaced by a rename."""
    _WRITES = (select.KQ_NOTE_WRITE | select.KQ_NOTE_EXTEND) if hasattr(select, "kqueue") else 0
    """a file written in place or extended; on a directory, an entry created, removed or moved into it."""

    def _open(self, descriptor: int | None) -> None:
        self._queue = select.kqueue()
        self._fd = descriptor
        self._record_fds: list[int] = []
        if descriptor is not None:
            # registered before the first read, so a write after that read is an event pending at the wait
            self._queue.control([self._vnode(descriptor, self._WRITES)], 0)

    @staticmethod
    def _vnode(descriptor: int, fflags: int) -> Any:
        """:return: the kevent registering the vnode events fflags names on the descriptor."""
        return select.kevent(descriptor, filter=select.KQ_FILTER_VNODE, flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR, fflags=fflags)

    def _register_exit(self, pid: int) -> None:
        self._queue.control(
            [select.kevent(pid, filter=select.KQ_FILTER_PROC, flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT, fflags=select.KQ_NOTE_EXIT)],
            0,
        )

    def _unregister_exit(self, pid: int) -> None:
        # a one-shot registration whose exit was already read is gone, so there is nothing to drop
        try:
            self._queue.control([select.kevent(pid, filter=select.KQ_FILTER_PROC, flags=select.KQ_EV_DELETE)], 0)
        except FileNotFoundError:
            pass

    def _watch(self, path: Path, record: bool, writes: bool) -> None:
        fd = self._opener(str(path), os.O_RDONLY | getattr(os, "O_EVTONLY", 0))
        self._record_fds.append(fd)
        fflags = self._RECORD_REMOVAL | (self._WRITES if writes or not record else 0)
        self._queue.control([self._vnode(fd, fflags)], 0)

    def _release_record_watches(self) -> None:
        for fd in self._record_fds:
            os.close(fd)
        self._record_fds = []
        self._record_armed = False

    def release_on(self, descriptor: int) -> None:
        self._queue.control([select.kevent(descriptor, filter=select.KQ_FILTER_READ, flags=select.KQ_EV_ADD)], 0)

    def release_on_room(self, descriptor: int) -> None:
        self._queue.control([select.kevent(descriptor, filter=select.KQ_FILTER_WRITE, flags=select.KQ_EV_ADD)], 0)

    def _poll(self, timeout: float | None) -> None:
        for event in self._queue.control(None, 4, timeout):
            if event.filter == select.KQ_FILTER_PROC:
                self._exits_pending.discard(event.ident)
            elif event.filter == select.KQ_FILTER_VNODE and event.ident != self._fd:
                self._record_armed = False
                self._record_unread = True

    def close(self) -> None:
        self._release_record_watches()
        self._queue.close()


class _EpollWakeup(Wakeup):
    """
    A wakeup on a kernel with epoll and pidfds but no kqueue (Linux): a named process's exit makes its pidfd readable,
    and inotify reports the output file's growth and the record's changes, all on one epoll.
    """

    def _open(self, descriptor: int | None) -> None:
        self._inotify = _Inotify(self._libc)
        self._epoll = select.epoll()
        self._epoll.register(self._inotify.fd, select.EPOLLIN)
        self._pidfds: dict[int, int] = {}
        self._record_watch: int | None = None
        self._output_watch: int | None = None
        self._releases: set[int] = set()
        if descriptor is not None:
            # registered before the first read, so a write after that read is an event pending at the wait
            self._output_watch = self._inotify.add(f"/proc/self/fd/{descriptor}", _Inotify.IN_MODIFY)

    def _register_exit(self, pid: int) -> None:
        """
        Opens a pidfd on the process, which turns readable once it exits, and registers it on the epoll.

        :param pid: the process.
        :raises ProcessLookupError: when no process has the pid.
        """
        with DescriptorExhaustion.watched("waiting on the exit of a supervised process"):
            pidfd = self._pidfd_open(pid)
        self._pidfds[pidfd] = pid
        self._epoll.register(pidfd, select.EPOLLIN)

    def _unregister_exit(self, pid: int) -> None:
        for pidfd in [pidfd for pidfd, registered in self._pidfds.items() if registered == pid]:
            del self._pidfds[pidfd]
            self._epoll.unregister(pidfd)
            os.close(pidfd)

    def release_on(self, descriptor: int) -> None:
        self._releases.add(descriptor)
        self._epoll.register(descriptor, select.EPOLLIN)

    def release_on_room(self, descriptor: int) -> None:
        self._releases.add(descriptor)
        self._epoll.register(descriptor, select.EPOLLOUT)

    def _watch(self, path: Path, record: bool, writes: bool) -> None:
        if record:
            mask = _Inotify.RECORD_REMOVAL | (_Inotify.RECORD_WRITES if writes else 0)
        else:
            mask = _Inotify.DIRECTORY_CHANGE
        self._record_watch = self._inotify.add(str(path), mask)

    def _release_record_watches(self) -> None:
        if self._record_watch is not None:
            self._inotify.remove(self._record_watch)
            self._record_watch = None
        self._record_armed = False

    def _poll(self, timeout: float | None) -> None:
        # an event of a watch no longer held, such as the removal a released record watch reports, wakes no one: the
        # wait goes on until an exit, a change to the record watched or the output's growth, or the timeout
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            events = self._epoll.poll(-1 if deadline is None else max(0.0, deadline - time.monotonic()))
            # every ready descriptor is read, so none is left to report again at the next wait
            woken = [self._woken_by(fd) for fd, _ in events]
            if not events or any(woken):
                return

    def _woken_by(self, descriptor: int) -> bool:
        """
        :param descriptor: a descriptor the epoll reported ready: a pidfd, a release descriptor, or the inotify instance.
        :return: whether what it reports wakes the waiter: an exit, a release, a change to the record watched, or the
            output's growth; an exit's pidfd is closed and its exit noted, and a change to the record is noted.
        """
        if descriptor in self._pidfds:
            self._exits_pending.discard(self._pidfds.pop(descriptor))
            self._epoll.unregister(descriptor)
            os.close(descriptor)
            return True
        if descriptor in self._releases:
            return True
        changed = self._inotify.changed_watches()
        if self._record_watch in changed:
            self._record_armed = False
            self._record_unread = True
        return self._record_watch in changed or self._output_watch in changed

    def close(self) -> None:
        self._release_record_watches()
        for pidfd in self._pidfds:
            os.close(pidfd)
        self._pidfds = {}
        self._epoll.close()
        self._inotify.close()


class _Inotify:
    """A Linux inotify instance through libc: watches on paths whose changes make its descriptor readable."""

    IN_MODIFY = 0x2
    """The watched file was written."""
    RECORD_REMOVAL = 0x4 | 0x400 | 0x800
    """The record was unlinked or replaced (IN_ATTRIB), deleted or moved."""
    RECORD_WRITES = 0x2 | 0x8
    """The record was written, or closed after a write."""
    DIRECTORY_CHANGE = 0x80 | 0x100 | 0x400 | 0x800
    """An entry was moved into or created in the watched directory, or the directory was deleted or moved."""
    _EVENT = struct.Struct("iIII")
    """The fixed head of an inotify event: watch, mask, cookie and the length of the name that follows."""

    def __init__(self, libc: _LibcLoader = _load_libc) -> None:
        """
        :param libc: loads the C library the instance is opened and its watches made through.
        :raises OSError: what inotify_init1 set, reported as descriptor exhaustion when it is.
        """
        self._libc = libc()
        with DescriptorExhaustion.watched("opening an inotify instance for a supervised process"):
            self.fd = self._checked(self._libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC))

    @staticmethod
    def _checked(result: int) -> int:
        """
        :param result: what a libc call returned.
        :return: the result, when the call succeeded.
        :raises OSError: the error the call set, when it returned -1.
        """
        if result < 0:
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code))
        return result

    def add(self, path: str, mask: int) -> int:
        """
        :param path: the path to watch, followed to the file or directory it names.
        :param mask: the changes to report.
        :return: the watch.
        :raises FileNotFoundError: when nothing exists at the path.
        """
        return self._checked(self._libc.inotify_add_watch(self.fd, os.fsencode(path), mask))

    def remove(self, watch: int) -> None:
        """
        :param watch: a watch to stop; one the kernel already dropped, for a path that is gone, is no error.
        """
        if self._libc.inotify_rm_watch(self.fd, watch) < 0 and ctypes.get_errno() != errno.EINVAL:
            self._checked(-1)

    def changed_watches(self) -> set[int]:
        """:return: the watches of every event pending on the instance, which this reads out."""
        watches: set[int] = set()
        while True:
            try:
                data = os.read(self.fd, 64 * 1024)
            except BlockingIOError:
                return watches
            offset = 0
            while offset < len(data):
                watch, _mask, _cookie, length = self._EVENT.unpack_from(data, offset)
                watches.add(watch)
                offset += self._EVENT.size + length

    def close(self) -> None:
        os.close(self.fd)


_Watching = Callable[[int | None, Path, Processes], Wakeup]
"""
The factory of the wakeups a supervised process's waits, stops and readers wait on, as :meth:`Wakeup.watching` is,
given the output file's descriptor, the record and the reader of the processes the record names.
"""


def _refusing_writer(doing: str) -> int:
    """
    :param doing: what the descriptor is made for, named if descriptors run out.
    :return: the writing end of a pipe whose reading end is closed, which refuses every write with EPIPE as a FIFO with
        no reader does, and never blocks one (decision://serena/supervise_reader_wakeup/readerless_fallback_broken_pipe).
    """
    with DescriptorExhaustion.watched(doing):
        unread, writing = os.pipe()
    os.close(unread)
    return writing


def await_end(
    record: Path,
    ended: Callable[[], bool],
    timeout: float | None,
    watching: _Watching,
    processes: Processes,
    release: int | None = None,
) -> bool:
    """
    Waits for a supervised process to end, on its exit and its record's changes, until the timeout when one is given.

    :param record: the process's record.
    :param ended: answers whether the record holds the process's end, or whatever else ends the wait.
    :param timeout: the longest to wait, in seconds; None waits for as long as the process runs.
    :param watching: the factory of the wakeup waited on.
    :param processes: the reader of the processes the record names.
    :param release: a descriptor whose turning readable makes the wait ask ``ended`` again, or None.
    :return: whether the process ended, or ``ended`` answered so, within the timeout.
    """
    deadline = None if timeout is None else time.monotonic() + timeout
    with contextlib.closing(watching(None, record, processes)) as wakeup:
        if release is not None:
            wakeup.release_on(release)
        return _await_on(wakeup, ended, deadline)


def _await_on(wakeup: Wakeup, ended: Callable[[], bool], deadline: float | None) -> bool:
    """
    Waits on a wakeup the caller holds for a supervised process to end, until the deadline when one is given.

    :param wakeup: the wakeup on the process's record, which the caller closes.
    :param ended: answers whether the record holds the process's end, or whatever else ends the wait.
    :param deadline: the :func:`time.monotonic` time the wait ends by; None waits for as long as the process runs.
    :return: whether the process ended, or ``ended`` answered so, by the deadline.
    """
    while not (wakeup.processes_ended or ended()):
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None and remaining <= 0:
            return False
        wakeup.wait(remaining)
    return True

"""
The records brain-supervise writes of the processes serena starts: what waits on a process's outcome, a record's
fields and the exits it registers at its first read, its stop, release and listing, and the reclaim of a stream
file's consumed blocks.
"""

import contextlib
import ctypes
import errno
import fcntl
import json
import logging
import os
import signal
import struct
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from solidlsp.util import supervise
from solidlsp.util.descriptor_exhaustion import DescriptorExhaustion
from solidlsp.util.supervise.processes import (
    _F_PUNCHHOLE,
    _FALLOC_PUNCH_HOLE,
    _STOP_SECONDS,
    PROCESSES,
    Outcome,
    Processes,
    _CheckedStarts,
    _fields,
    _FirstReadExits,
    _LibcLoader,
    _load_libc,
    _names_a_process,
    _read_fields,
    _recorded_end,
    alive,
    own_start_time,
    program,
    read_outcome,
    restart_root,
)
from solidlsp.util.supervise.service import SERVICE
from solidlsp.util.supervise.wakeup import Wakeup, _await_on, _Watching, await_end

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Waiting:
    """
    What waits on a process's outcome, as serena writes it into the process's record for whichever instance reads the
    record next (decision://brain/daemon_restart_survival/journal/continuation).
    """

    kind: str = ""
    """the name of what consumes the outcome: a kept process's kind, a registered :class:`Continuation`'s kind,
    :data:`INLINE_KIND`, or empty when nothing consumes it."""
    state: Any = None
    """what the consumer needs of the process beyond its record."""
    instance_pid: int = 0
    """the pid of the serena instance that started the process."""
    instance_start: str = ""
    """the kernel start time of that instance."""

    @classmethod
    def of(cls, kind: str, state: Any = None, processes: Processes = PROCESSES) -> "Waiting":
        """
        :param kind: the name of what consumes the outcome.
        :param state: what the consumer needs of the process beyond its record.
        :param processes: the reader of this instance's start time.
        :return: the description of a process this instance starts.
        :raises OSError: when the read of this instance's start time failed, as :func:`own_start_time` raises it.
        """
        return cls(kind, state, os.getpid(), own_start_time(processes))

    @classmethod
    def from_fields(cls, fields: Any) -> "Waiting":
        """
        :param fields: the waiting fields of a record, which a record written by another program may lack or hold others in.
        :return: what they describe; nothing waits on a process whose record describes nothing.
        """
        if not isinstance(fields, dict):
            return cls()
        return cls(
            kind=str(fields.get("kind", "")),
            state=fields.get("state"),
            instance_pid=int(fields.get("instance_pid", 0)),
            instance_start=str(fields.get("instance_start", "")),
        )

    def started_by_a_live_instance(self, processes: Processes = PROCESSES) -> bool:
        """
        :param processes: the reader of the instance's start time.
        :return: whether the instance that started the process is alive, this one included, so the process is that
            instance's to consume.
        :raises OSError: what :func:`alive` raises.
        """
        return alive(self.instance_pid, self.instance_start, processes)


@dataclass(frozen=True)
class _Gate:
    """What a stop's signal is gated on: the wakeup the stop waits on, and the record's first-read starts and exits."""

    wakeup: Wakeup
    """the wakeup, to which an exit the gate finds is applied."""
    checked: "_CheckedStarts"
    """the start times of the processes the record named when it was first read."""
    exits: _FirstReadExits
    """the exits of those processes, registered at that read before their start times were read."""


class _FirstRead:
    """
    The first read of a record by one :class:`Record` instance: the start times of the processes it named then, with
    the registrations of their exits made at that read, which :meth:`close` releases. Each instance owns its own, so a
    copy of a record makes its own registrations at its first use, and closing either leaves the other's
    (decision://serena/supervise_reader_wakeup/b8_kqueue_owner_and_red_test).
    """

    def __init__(self) -> None:
        self._checked: _CheckedStarts | None = None
        self.exits = _FirstReadExits(event_queues=())
        """the exits registered at the first read, before their start times were read; none before it."""

    def starts(self, processes: Processes, record: Path, registering: Callable[[], _FirstReadExits]) -> "_CheckedStarts":
        """
        :param processes: the reader of the start times, read at the first call only.
        :param record: the record, read at the first call only.
        :param registering: makes the registrations of the exits, at the first call only.
        :return: the start times of the processes the record named at the first call, whose exits :attr:`exits` holds.
        :raises OSError: what reading a start time or registering an exit raised, every registration released.
        """
        if self._checked is None:
            exits = registering()
            try:
                self._checked = _CheckedStarts(processes, record, exits)
            except BaseException:
                exits.close()
                raise
            self.exits = exits
        return self._checked

    def close(self) -> None:
        """Releases the registered exits; a second close releases nothing more."""
        self.exits.close()


@dataclass(frozen=True)
class Record:
    """
    A process record serena holds under ``<root>/serena/process``, as brain-supervise writes it. It holds the kernel's
    registrations of the exits of the processes it named when first read, which :meth:`close` releases: whoever loads
    or makes one closes it, in a with block or a finally
    (decision://serena/supervise_reader_wakeup/stop_signal_first_read_exit_handle).
    """

    path: Path
    """where the record is."""
    call_id: str
    """the call waiting on the process's outcome, or empty."""
    waiting: Waiting
    """what waits on the outcome."""
    stdout: str
    """the path of the process's stdout file, or empty when its stdout is no file of the record's."""
    stderr: str
    """the path of its stderr file, or empty likewise."""
    watching: _Watching = field(default=Wakeup.watching, kw_only=True, compare=False, repr=False)
    """the factory of the wakeups the record's waits and stops wait on."""
    processes: Processes = field(default=PROCESSES, kw_only=True, compare=False, repr=False)
    """the reader of the processes the record names."""
    run: Callable[..., Any] | None = field(default=None, kw_only=True, compare=False, repr=False)
    """runs the brain-supervise program, as :func:`subprocess.run` does; None runs it through :func:`subprocess.run`."""
    kill: Callable[[int, int], None] = field(default=os.killpg, kw_only=True, compare=False, repr=False)
    """sends a signal to a process group, as :func:`os.killpg` does."""
    registering: Callable[[], _FirstReadExits] = field(default=_FirstReadExits, kw_only=True, compare=False, repr=False)
    """makes the registrations of the exits of the processes the record names: at its first read, and anew for a stop."""
    _first_read: _FirstRead = field(default_factory=_FirstRead, init=False, compare=False, repr=False)
    """this instance's first read of the record, made at its first use; a copy makes its own."""

    def _checked_starts(self) -> "_CheckedStarts":
        """
        :return: the start times of the processes the record named when this instance first read it, which its waits
            read in place of the processes (decision://serena/supervise_reader_wakeup/deadline_wait_reads_no_liveness).
        """
        return self._first_read.starts(self.processes, self.path, self.registering)

    def close(self) -> None:
        """Releases the registrations of the exits of the processes the record named when this instance first read it."""
        self._first_read.close()

    def __enter__(self) -> "Record":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _recorded_outcome(self) -> Outcome | None:
        """
        :return: the end the record holds, read with no read of any process's liveness; a record that is gone holds an end
            no one can read, and one rewritten in place, or that is not an object, holds none until its change is read.
        """
        try:
            fields = _fields(self.path)
        except FileNotFoundError:
            return Outcome(True, -1)
        except ValueError:
            return None
        return _recorded_end(fields)

    @classmethod
    def load(
        cls,
        path: Path,
        watching: _Watching = Wakeup.watching,
        processes: Processes = PROCESSES,
        *,
        run: Callable[..., Any] | None = None,
        kill: Callable[[int, int], None] = os.killpg,
        registering: Callable[[], _FirstReadExits] = _FirstReadExits,
    ) -> "Record":
        """
        :param path: where the record is.
        :param watching: the factory of the wakeups the record's waits and stops wait on.
        :param processes: the reader of the processes the record names.
        :param run, kill, registering: as the record's fields of those names take them.
        :return: the record, which the caller closes.
        """
        fields = _fields(path)
        stated = (fields.get("call_id", ""), Waiting.from_fields(fields.get("waiting")), fields.get("stdout", ""), fields.get("stderr", ""))
        record = cls(path, *stated, watching=watching, processes=processes, run=run, kill=kill, registering=registering)
        # checked once, as first read, and never again by a wait; each exit registered before its start time is read
        record._checked_starts()
        return record

    def outcome(self) -> Outcome:
        """
        :return: what the record states of how the process ended; a record that is gone holds an end no one can read.
        """
        try:
            return read_outcome(self.path, self.processes)
        except FileNotFoundError:
            return Outcome(True, -1)

    def wait(self) -> Outcome:
        """
        :return: the outcome, once the record holds one.
        """
        # the end comes from the exits of the processes as first read or the record's written end, with no liveness read
        # (decision://serena/supervise_reader_wakeup/deadline_wait_reads_no_liveness)
        await_end(self.path, lambda: self._recorded_outcome() is not None, None, self.watching, self._checked_starts())
        # an end seen by the exits alone is read from the record the supervisor wrote it to before it exited
        return self._recorded_outcome() or Outcome(True, -1)

    def read(self, stream: str) -> bytes:
        """
        :param stream: :attr:`stdout` or :attr:`stderr`.
        :return: everything the process wrote to it.
        """
        try:
            return Path(stream).read_bytes() if stream else b""
        except FileNotFoundError:
            return b""

    def stop(self, stop_seconds: float = _STOP_SECONDS) -> Outcome:
        """
        Ends the process by its terminate signal, or by its kill signal when it has not ended within the time a process
        has to end on the first, and returns once its supervisor has written its end and exited.

        :param stop_seconds: the time the process has to end on its terminate signal before it is killed.
        :return: the outcome.
        """
        # the grace ends on the exits of the processes as first read, or its deadline, with no liveness read
        # (decision://serena/supervise_reader_wakeup/deadline_wait_reads_no_liveness); one wakeup serves both waits, and
        # an exit the signals' gate finds is applied to it
        checked = self._checked_starts()
        with contextlib.closing(self.watching(None, self.path, checked)) as wakeup:
            exiting = self._signal(signal.SIGTERM, wakeup, checked)
            if not _await_on(wakeup, self._ended_unsupervised, time.monotonic() + stop_seconds):
                exiting = self._signal(signal.SIGKILL, wakeup, checked) or exiting
                _await_on(wakeup, self._ended_unsupervised, None)
            # a process that is exiting has not ended until its registered exit is reported
            # (decision://serena/supervise_reader_wakeup/esrch_registration_is_exit_evidence)
            if exiting is not None:
                self._first_read.exits.await_exit(exiting)
        return self._recorded_outcome() or Outcome(True, -1)

    def _exiting(self, pid: int) -> bool:
        """
        :param pid: a process whose exit was registered at first read with the start time the record states.
        :return: whether the kernel refuses a new registration of its exit with ESRCH: it is exiting or gone.
        :raises OSError: what else the registration raises.
        """
        anew = self.registering()
        try:
            anew.register(pid)
            return not anew.holds(pid)
        finally:
            anew.close()

    def _signal(self, signal_number: int, wakeup: Wakeup, checked: _CheckedStarts) -> int | None:
        """
        Sends a signal to the whole group of the process the record names, case by case as brain-supervise's Stop does
        (shared-core/supervise/supervise.go:448-480; decision://serena/supervise_reader_wakeup/stop_signal_pid_zero_keeps_program).
        A record holding its end, or naming a process with no start time, is sent nothing; one naming no pid, or a pid
        not named when first read, is signalled through the program, which leaves the signal for the supervisor to read
        once it records the pid. A process whose start time checked at first read is not the record's has ended.

        :param signal_number: the signal.
        :param wakeup: the wakeup the stop waits on.
        :param checked: the start times of the processes the record named when it was first read, with their exits.
        :return: the process no signal is sent to because it is exiting, its exit not yet reported; otherwise None.
        :raises PermissionError: when the signal is refused and the process is neither exiting nor ended.
        """
        fields = _read_fields(self.path)
        if fields is None or _recorded_end(fields) is not None:
            return None
        pid, start = fields.get("pid"), fields.get("start")
        if pid in (None, 0) or (_names_a_process(pid, start) and checked.start_time(pid) is None):
            _signal(self.path, signal_number, self.run)
            return None
        if not _names_a_process(pid, start) or checked.start_time(pid) != start:
            return None
        return self._signal_checked(signal_number, _Gate(wakeup, checked, self._first_read.exits), pid, start)

    def _signal_checked(self, signal_number: int, gate: "_Gate", pid: int, start: str) -> int | None:
        """
        Signals a process whose start time checked at first read is the record's. One whose exit was registered at
        first read, before that start time was read, has its group signalled directly unless a read of that
        registration, made now without waiting, finds the exit: then nothing is sent and the exit is applied to the
        wakeup, so the pid's reuse is never signalled or waited on. Where the kernel registered no exit, the program
        signals it (decision://serena/supervise_reader_wakeup/stop_signal_first_read_exit_handle).

        :param signal_number: the signal.
        :param gate: the stop's wakeup and the record's first-read starts.
        :param pid: the process.
        :param start: its start time, as the record states it and its first read checked it.
        :return: the pid when the process is exiting, its exit not yet reported; otherwise None.
        :raises PermissionError: when the signal is refused and the process is neither exiting nor ended.
        """
        if not gate.exits.holds(pid):
            _signal(self.path, signal_number, self.run)
            return None
        if gate.exits.exited(pid):
            gate.wakeup.exit_seen(pid)
            return None
        return pid if self._exiting(pid) else self._kill_group(signal_number, gate, pid, start)

    def _kill_group(self, signal_number: int, gate: "_Gate", pid: int, start: str) -> int | None:
        """
        Sends the signal to the process's group. macOS refuses a signal to a group whose only member is exiting or a
        zombie with EPERM: its registered exit, read again, or a read of the one pid, shows it ended, and a refused new
        registration of its exit shows it exiting (decision://serena/supervise_reader_wakeup/stop_eperm_and_grace_bound,
        decision://serena/supervise_reader_wakeup/esrch_registration_is_exit_evidence).

        :param signal_number, gate, pid, start: as :meth:`_signal_checked` takes them.
        :return: the pid when the process is exiting, its exit not yet reported; otherwise None.
        :raises PermissionError: when the signal is refused and the process is neither exiting nor ended.
        """
        try:
            self.kill(pid, signal_number)
        except ProcessLookupError:
            pass
        except PermissionError:
            if gate.exits.exited(pid) or self.processes.start_time(pid) not in (None, start):
                gate.wakeup.exit_seen(pid)
                return None
            if self._exiting(pid):
                return pid
            raise
        return None

    def _ended_unsupervised(self) -> bool:
        """
        :return: whether neither the supervisor nor the process the record names is live: a supervisor writes the end
            before it exits, and the process may outlive the end it wrote. A record that is gone names no one; one that
            cannot be read whole, or is not an object, is read again on the change that completes it.
        """
        try:
            fields = _fields(self.path)
        except FileNotFoundError:
            return True
        except (OSError, ValueError):
            return False

        # a record naming no supervisor has no one to write its end: it ends on the end it states, or on its process's
        # exit read fresh, a pid whose start time no longer matches having exited
        if not _names_a_process(fields.get("supervisor_pid"), fields.get("supervisor_start")):
            pid, start = fields.get("pid"), fields.get("start")
            return _recorded_end(fields) is not None or not (_names_a_process(pid, start) and alive(pid, start, self.processes))

        # the stop is done once neither the supervisor nor the process the record names runs
        supervised = self._names_live(fields.get("supervisor_pid"), fields.get("supervisor_start"))
        return not (supervised or self._names_live(fields.get("pid"), fields.get("start")))

    def _names_live(self, pid: Any, start: Any) -> bool:
        """
        :param pid: a pid field of a record, of any type.
        :param start: the start field recorded with it, of any type.
        :return: whether the fields name a live process: a positive int pid with a non-empty string start it still has.
        """
        return _names_a_process(pid, start) and alive(pid, start, self._checked_starts())

    def discard(self) -> None:
        """Removes the record and its streams: its outcome has been consumed, and nothing will read them again."""
        _discard(self.path.parent, self.path.stem)


def records(load: Callable[[Path], Record] = Record.load) -> list[Record]:
    """
    :param load: loads the record at a path, as :meth:`Record.load` does.
    :return: every record serena holds whose outcome no instance has consumed, oldest first. Serena discards a record
        once it has consumed the outcome, so this is every record but one another server marked consumed. The records are
        the rows brain-supervise lists as unconsumed under serena's root, each read by the path that names it. The caller
        closes each.
    """
    root = restart_root()
    found: list[Record] = []
    try:
        for fields in sorted(SERVICE.list(root, supervise.OWNER), key=lambda listed: str(listed.get("id", ""))):
            path = root / supervise.OWNER / "process" / f"{fields.get('id')}.json"
            try:
                found.append(load(path))
            except FileNotFoundError:
                # a row forgotten since it was listed
                continue
    except BaseException:
        for record in found:
            record.close()
        raise
    return found


def _punch_hole(libc: Any, descriptor: int, length: int) -> None:
    """
    Frees the blocks of a file's first bytes through Linux's fallocate.

    :param libc: the C library, its calls setting errno.
    :param descriptor: a descriptor writing the file.
    :param length: how many first bytes, a whole number of blocks.
    :raises OSError: what the call failed with.
    """
    if libc.fallocate(descriptor, _FALLOC_PUNCH_HOLE, ctypes.c_int64(0), ctypes.c_int64(length)) != 0:
        raise OSError(ctypes.get_errno(), os.strerror(ctypes.get_errno()))


def reclaim(path: str | os.PathLike, consumed: int, platform: str = sys.platform, libc: _LibcLoader = _load_libc) -> None:
    """
    Frees the disk blocks of a stream file that hold only bytes its reader has consumed: every whole block below
    ``consumed``. The file keeps its size and each byte its offset, so an instance taking the process over reads on from
    the offset its state names, and the freed prefix reads as zeros (bug://brain/multiplexer/stdio/stdout/file/growth).
    A file system that frees no blocks so leaves the file as it was.

    :param path: the stream file.
    :param consumed: the first offset the reader has not consumed.
    :param platform: the platform whose call frees the blocks, as :data:`sys.platform` names it.
    :param libc: loads the C library whose fallocate frees them on Linux.
    """
    with DescriptorExhaustion.watched("freeing the consumed prefix of a stream file"):
        fd = os.open(path, os.O_WRONLY)
    try:
        length = consumed // os.fstatvfs(fd).f_frsize * os.fstatvfs(fd).f_frsize
        if length == 0:
            return
        if platform == "darwin":
            fcntl.fcntl(fd, _F_PUNCHHOLE, struct.pack("IIqq", 0, 0, 0, length))
        elif platform.startswith("linux"):
            _punch_hole(libc(), fd, length)
    except OSError as e:
        log.debug("Could not free the consumed prefix of %s: %s", path, e)
    finally:
        os.close(fd)


def name_holder(record: Path | str, pid: int, start: str, run: Callable[..., Any] | None = None) -> None:
    """
    Names the process ``pid``, started at ``start``, as the holder of the process ``record`` names, so its supervisor
    does not end it while that holder lives (bug://serena/supervise/language/server/orphan).

    :param record: a process record.
    :param pid: the holder's pid.
    :param start: the holder's kernel start time, as :func:`own_start_time` gives it.
    :param run: runs the program, as :func:`subprocess.run` does; None runs it through :func:`subprocess.run`.
    :raises FileNotFoundError: when no record has the path, so there is no process to hold.
    :raises OSError: when the program did not record the holder.
    """
    if run is None:
        SERVICE.hold(record, pid, start)
        return
    done = run([program(), "hold", "-pid", str(pid), "-start", start, str(record)], check=False, stderr=subprocess.PIPE)
    if done.returncode == 0:
        return
    message = (done.stderr or b"").decode(errors="replace").strip()
    if done.returncode == _HOLD_NO_RECORD:
        raise FileNotFoundError(errno.ENOENT, message, str(record))
    raise OSError(errno.EIO, f"brain-supervise hold of {record} exited {done.returncode}: {message}")


_HOLD_NO_RECORD = 3
"""The exit code of ``brain-supervise hold`` when no record has the path it names."""


def _signal(record: Path, signal_number: int, run: Callable[..., Any] | None = None) -> None:
    """
    :param record: a process record.
    :param signal_number: the signal to send to the process's whole group, once the program has checked the pid and start time.
    :param run: runs the program, as :func:`subprocess.run` does; None runs it through :func:`subprocess.run`.
    """
    if run is None:
        # a stop is best effort, as a stop through the program whose exit is not read is
        with contextlib.suppress(OSError):
            SERVICE.stop(record, signal_number)
        return
    name = signal.Signals(signal_number).name
    run([program(), "stop", "-signal", name, str(record)], check=False, stderr=subprocess.DEVNULL)


class LiveIndex:
    """
    The index of an owner's live records: the ids of its records whose outcome is unconsumed. Each id is an entry file of
    its own, made empty by an exclusive create and removed by unlink, so concurrent writers never contend for one file.
    brain-supervise also appends every id it starts to its legacy whole-file index, ``live/process.json``, and never
    removes it: each read takes the legacy ids whose record exists into entries of their own and removes the legacy file,
    so it holds only the ids appended since the last read. An id appended after a read is held by the entry serena made
    before starting its process, so the removal loses none.
    """

    def __init__(self, owner: Path) -> None:
        """
        :param owner: an owner's directory under the restart root.
        """
        self._entries = owner / "live" / "process"
        self._legacy = owner / "live" / "process.json"
        self._records = owner / "process"

    def enter(self, identifier: str) -> None:
        """
        :param identifier: the id of a record about to be written.
        """
        with DescriptorExhaustion.watched("the restart journal's index of live records"):
            self._entries.mkdir(parents=True, exist_ok=True)
            try:
                os.close(os.open(self._entries / identifier, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))
            except FileExistsError:
                pass

    def forget(self, identifier: str) -> None:
        """
        :param identifier: the id of a removed record.
        """
        (self._entries / identifier).unlink(missing_ok=True)

    def ids(self) -> list[str]:
        """
        Takes the ids of the legacy index whose record exists into entries of their own, removes the legacy index, and
        reads the entries.

        :return: every id held, in order.
        """
        for identifier in self._legacy_ids():
            if (self._records / f"{identifier}.json").exists():
                self.enter(identifier)
        self._legacy.unlink(missing_ok=True)
        try:
            return sorted(os.listdir(self._entries))
        except FileNotFoundError:
            return []

    def _legacy_ids(self) -> list[str]:
        """
        :return: the ids brain-supervise's legacy index holds; none when it has none.
        """
        try:
            return list(json.loads(self._legacy.read_text()))
        except FileNotFoundError:
            return []


def _discard(directory: Path, identifier: str) -> None:
    """
    :param directory: the directory of a process record.
    :param identifier: the record's id, which leaves the index of live records once the record is removed. The second
        name a fresh start holds its FIFO by while its open waits goes too, which an instance that ended during that open
        left behind (decision://serena/supervise_reader_wakeup/audit_40ff44f8_rulings).
    """
    for suffix in (".in", ".in.held", ".out", ".err"):
        (directory / f"{identifier}{suffix}").unlink(missing_ok=True)
    with contextlib.suppress(FileNotFoundError):
        SERVICE.forget(directory / f"{identifier}.json")
    LiveIndex(directory.parent).forget(identifier)

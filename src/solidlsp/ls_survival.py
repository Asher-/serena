"""
What the next instance needs to take over a kept process: a supervised language server or structural bridge outlives
serena, so the next instance adopts it and takes over its state rather than starting a second process
(pg://brain/daemon/restart/readoption). Each kept process has a state file of its own, whose name says which instance
holds it. No claim is ever held: every change of hands is one rename, which of all the instances making it one makes,
and the others see its source gone at once and wait for nothing
(decision://serena/supervise_reader_wakeup/audit_f14aa0ce_a_claim_redesign). Serena takes over every abandoned one when
it starts and holds it for the first use of its command, which attaches to it; one that ends first has its outcome
consumed.
"""

import contextlib
import errno
import hashlib
import json
import logging
import os
import secrets
import select
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from threading import Event
from typing import Any, ClassVar, Generic, TypeVar

from solidlsp.util import supervise
from solidlsp.util.descriptor_exhaustion import DescriptorExhaustion

log = logging.getLogger(__name__)

LANGUAGE_SERVER_KIND = "solidlsp.language_server"
"""The waiting kind of a language server's record."""


@dataclass
class KeptState:
    """What an instance holds of a kept process, and what every state a next instance takes over begins with."""

    record: str
    """the path of the process's record."""
    instance_pid: int
    """the pid of the serena instance that last held the process."""
    instance_start: str = ""
    """the kernel start time of that instance, which with the pid names it."""

    @classmethod
    def from_fields(cls, fields: dict[str, Any]) -> "KeptState":
        """
        :param fields: the fields of a state file.
        :return: the state they hold.
        """
        return cls(**fields)

    def hold(self, processes: supervise.Processes = supervise.PROCESSES) -> None:
        """
        Names this instance as the one holding the process, in the state and as the holder its supervisor reads, so
        the supervisor does not end the process while this instance lives.

        :param processes: the reader of this instance's start time.
        :raises OSError: when this instance's start time could not be read or the holder could not be recorded; the
            state then names no new holder. A record no longer stored names no process, so it has no holder to record.
        :raises NotHeld: when the process's spec names no holder, which no kept process serena starts does.
        """
        start = supervise.own_start_time(processes)
        supervise.name_holder_where_watched(self.record, os.getpid(), start)
        self.instance_pid = os.getpid()
        self.instance_start = start

    def take(self, processes: supervise.Processes = supervise.PROCESSES) -> None:
        """
        Names this instance in the state as the one holding the process, and not yet as the holder its supervisor reads:
        a take-over names it there once its claim of the state has won (see :meth:`name_holder`).

        :param processes: the reader of this instance's start time.
        :raises OSError: when this instance's start time could not be read.
        """
        self.instance_start = supervise.own_start_time(processes)
        self.instance_pid = os.getpid()

    def name_holder(self) -> None:
        """
        Names the instance the state names as the holder its supervisor reads, once its take-over has won.

        :raises NotHeld: when the process's spec names no holder, which no kept process serena starts does.
        :raises OSError: when the holder could not be recorded; the supervisor would then end the process once the grace
            passes with no holder it reads alive, so the state is not this instance's to keep.
        """
        supervise.name_holder_where_watched(self.record, self.instance_pid, self.instance_start)

    def adoptable(self) -> bool:
        """
        :return: whether a next instance can take over the live process this state describes.
        """
        return True


S = TypeVar("S", bound=KeptState)

KEPT_ENTRIES_BOUND = 8192
"""
The most entries one kind's directory of kept states holds: its command directories and their state files together. A
write of a new state into a kind's directory at the bound is refused. A state leaves when its process's outcome is consumed
or it is removed, and a state naming a record no row has is removed when an instance claims it, as every instance does at
its start (:meth:`KeptStates.hold_everywhere`); a command directory leaves with its last state. Each state left names a row
of its own in supervise_records, which holds at most 4096 rows under the restart root, so 8192 holds every state and its
command directory.
"""


SAVE_ATTEMPTS = 3
"""
The most writes :meth:`KeptStates.save` makes of one state. A write fails only when another instance, removing the
command's last state, removed the command directory between this write's making of it and its writing into it; each
attempt makes the directory again, and a state that fails every attempt is refused with EAGAIN, said to its caller.
"""


class KeptStates(Generic[S]):
    """
    The state files of the kept processes one command runs, one file per process named by its record, under a directory
    of the command's own. One command runs in as many processes as serena has uses for it.
    """

    KIND: ClassVar[str]
    """the name of the directory holding the command directories of one kind of kept process."""
    STATE_TYPE: ClassVar[type[KeptState]]
    """the type of the states."""

    def __init__(self, key: Any, processes: supervise.Processes = supervise.PROCESSES) -> None:
        """
        :param key: what names the command, as JSON.
        :param processes: the reader of the start times of the instances the states name, this one included.
        """
        digest = hashlib.sha256(json.dumps(key, default=str).encode()).hexdigest()[:32]
        self._directory = self.kind_directory() / digest
        self._processes = processes

    @classmethod
    def kind_directory(cls) -> Path:
        """
        :return: the directory holding the command directories of this kind.
        """
        return supervise.restart_root() / supervise.OWNER / cls.KIND

    @classmethod
    def everywhere(cls) -> list["KeptStates[S]"]:
        """
        :return: the state files of every command of this kind that has any.
        """
        found = []
        directory = cls.kind_directory()
        for command_directory in sorted(directory.iterdir()) if directory.is_dir() else ():
            if command_directory.is_dir():
                states = cls.__new__(cls)
                states._directory = command_directory
                states._processes = supervise.PROCESSES
                found.append(states)
        return found

    @classmethod
    def named_records(cls) -> set[Path]:
        """
        :return: the records some state of this kind names, whichever instance holds it.
        """
        return {Path(state.record) for states in cls.everywhere() for state in states._states()}

    @classmethod
    def hold_everywhere(cls) -> None:
        """
        Takes over every live process of this kind an ended instance held, each held for the first use of its command, and
        consumes the outcome of each that has ended. Serena does this when it starts, so a process it never uses is owned.
        Each command's take-over is elected in :data:`PENDING_COMMANDS`, so that its first use waits for that command alone,
        and a command a first use is taking over already is left to it, which holds the command's other live processes.
        """
        for states in cls.everywhere():
            if PENDING_COMMANDS.mark(states):
                try:
                    while (state := states.take_over()) is not None:
                        HOLDINGS.hold(states, state)
                finally:
                    PENDING_COMMANDS.clear(states)

    @property
    def key(self) -> str:
        """The name of the command's state files, the same in every instance."""
        return str(self._directory)

    def _states(self) -> list[S]:
        return [state for path in self.paths() if (state := self.load(path)) is not None]

    def paths(self) -> list[Path]:
        """
        :return: the command's state files, in order.
        """
        return sorted(self._directory.glob("*.json"))

    def own_paths(self) -> list[Path]:
        """
        :return: the command's state files whose names say this instance holds them, in order.
        :raises OSError: when this instance's start time could not be read.
        """
        mark = f"@{os.getpid()}@{supervise.own_start_time(self._processes)}.json"
        return [path for path in self.paths() if path.name.endswith(mark)]

    def _with_holders_name(self, path: Path) -> Path:
        """
        :param path: a state file, as a listing of the command's state files reads it.
        :return: the path naming the instance that holds it. A file an earlier serena named by its process's record alone
            is renamed there as it is read: of the instances renaming one file, one renames it and the others find it
            gone and read it at the name it was given. A file holding no whole state keeps its name.
        """
        if self._holder(path) is not None or (state := self.load(path)) is None:
            return path
        named = self.path_of(state)
        with contextlib.suppress(FileNotFoundError):
            path.rename(named)
        return named

    @staticmethod
    def _holder(path: Path) -> tuple[int, str] | None:
        """
        :param path: a state file.
        :return: the pid and start time of the instance its name says holds it; None when its name says no holder.
        """
        named = path.name.removesuffix(".json").split("@")
        return (int(named[1]), named[2]) if len(named) == 3 and named[1].isdigit() else None

    def take_over(self) -> S | None:
        """
        :return: the state of a live process an ended instance held, now this instance's, or None when there is none. On
            the way, each such process that has ended has its outcome consumed, each that cannot be taken over is
            stopped, and each state naming a record no row has is removed.
        """
        while (state := self.claim()) is not None:
            if not self._gone(state):
                return state
        return None

    def _gone(self, state: S) -> bool:
        """
        :param state: a state this instance has claimed.
        :return: whether its process is gone, its state then removed: one that has ended has its outcome consumed, and one
            that cannot be taken over is stopped first. A record no row has names no process: a row is deleted only once
            its outcome is consumed, or once its process has ended and a write under its root needs its room.
        """
        try:
            record = supervise.Record.load(Path(state.record))
        except FileNotFoundError:
            log.info("Removing the state of %s, which no row has", state.record)
            self.remove(state)
            return True
        with record:
            if not record.outcome().ended:
                if state.adoptable():
                    return False
                log.info("Stopping %s, which no instance can take over", state.record)
            self._end(state, record)
            return True

    def _end(self, state: S, record: supervise.Record) -> None:
        """
        Stops the process if it still runs, then removes its state and consumes its outcome.

        :param state: a state this instance has claimed.
        :param record: the process's record.
        """
        if not record.outcome().ended:
            record.stop()
        # the state goes before the row, so a crash between leaves no state naming no row
        self.remove(state)
        record.discard()

    def stop_held(self, ended: Callable[[S], bool]) -> None:
        """
        Stops every process of the command this instance holds for a first use (see :class:`Holdings`) that no first use
        will come for, as the instance that started it would have.

        :param ended: tells of a state whether the use its process was kept for has ended.
        """
        while (state := HOLDINGS.take(self, ended)) is not None:
            try:
                record = supervise.Record.load(Path(state.record))
            except FileNotFoundError:
                self.remove(state)
                continue
            log.info("Stopping %s, whose use has ended", state.record)
            with record:
                self._end(state, record)

    def claim(self) -> S | None:
        """
        :return: the state of a process whose last instance has ended, now held by this instance, or None when there is
            none. A process another live instance holds is that instance's.
        """
        for path in self.paths():
            state = self._taken_over(self._with_holders_name(path))
            if state is not None:
                return state
        return None

    def _taken_over(self, path: Path) -> S | None:
        """
        :param path: a state file.
        :return: its state, now this instance's, when its named holder has ended and this instance's rename of the file to
            a name saying it holds it is the one made; None when its holder is alive, or another instance's rename came
            first. The name, not what the file holds, says who holds it, so a file another instance has just renamed to
            its own name is never taken from it before it has written its state there.
        :raises OSError: when this instance's start time could not be read, or the holder could not be recorded.
        """
        holder = self._holder(path)
        if holder is None or supervise.alive(*holder, self._processes) or (state := self.load(path)) is None:
            return None
        state.take(self._processes)
        try:
            # of the instances renaming the ended holder's file, one renames it: the others find it gone
            path.rename(self.path_of(state))
        except FileNotFoundError:
            return None
        self.save(state)
        _unlink_hold_names(path)
        # named once this instance's rename has won, so an instance whose rename lost never names itself the holder
        self._hold_or_give_up(state, path)
        return state

    def _hold_or_give_up(self, state: S, ended: Path) -> None:
        """
        Names the state's instance the holder its supervisor reads, once its take-over has won. A holder that could not be
        recorded gives the state back to the ended holder it was taken from, so a later instance takes it over.

        :param state: the state taken over, at the name saying this instance holds it.
        :param ended: its name before, naming the ended holder.
        :raises OSError: when the holder could not be recorded.
        """
        try:
            state.name_holder()
        except OSError:
            with contextlib.suppress(FileNotFoundError):
                self.path_of(state).rename(ended)
            raise

    def load(self, path: Path) -> S | None:
        """
        :param path: a state file.
        :return: the state it holds, or None when it is gone or holds no whole state.
        """
        try:
            return self.STATE_TYPE.from_fields(json.loads(path.read_text()))  # type: ignore[return-value]
        except (FileNotFoundError, ValueError, TypeError):
            return None

    def save(self, state: S) -> None:
        """
        :param state: the state to hold, written by rename so a reader sees one whole state. A new one is written only
            within :data:`KEPT_ENTRIES_BOUND`.
        :raises OSError: ENOSPC when the kind's directory is at its bound with every entry in use; EAGAIN when another
            instance's removal of the command directory's last state removed the directory under each of
            :data:`SAVE_ATTEMPTS` writes.
        """
        path = self.path_of(state)
        if not path.exists() and _entries(self.kind_directory()) >= KEPT_ENTRIES_BOUND:
            raise OSError(errno.ENOSPC, f"{self.kind_directory()} holds {KEPT_ENTRIES_BOUND} kept states and directories")
        for _ in range(SAVE_ATTEMPTS):
            if self._written(state, path):
                return
        raise OSError(errno.EAGAIN, f"{self._directory} was removed under each of {SAVE_ATTEMPTS} writes of a state")

    def _written(self, state: S, path: Path) -> bool:
        """
        :param state: the state to write.
        :param path: its state file, written by rename from a temporary beside it.
        :return: whether the state was written; False when another instance's removal of the command's last state
            removed the command directory under the write.
        :raises OSError: when the write fails otherwise, once its temporary and the command directory, if that holds
            nothing, are removed.
        """
        temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        self._directory.mkdir(parents=True, exist_ok=True)
        try:
            temporary.write_text(json.dumps(asdict(state)))
        except FileNotFoundError:
            return False
        except OSError:
            # a command directory left empty by the failed write would count against the bound with no state to remove it
            temporary.unlink(missing_ok=True)
            self.remove_if_empty()
            raise
        temporary.replace(path)
        return True

    def remove(self, state: S) -> None:
        """
        :param state: the state of a process that is gone, removed with any release FIFO an ended watcher left beside it,
            and with the command directory once it holds nothing.
        """
        # the release FIFO's names go before the state, so no crash between leaves them in a directory no state names
        _unlink_hold_names(self.path_of(state))
        self.path_of(state).unlink(missing_ok=True)
        self.remove_if_empty()

    def remove_if_empty(self) -> None:
        """
        Removes the command directory when it holds nothing, whichever code left it so; one holding an entry is left.
        """
        _remove_if_empty(self._directory)

    def path_of(self, state: S) -> Path:
        """
        :param state: a state of the command's.
        :return: the path of its state file, named by its process's record and by the instance holding it.
        """
        return self._directory / f"{Path(state.record).stem}@{state.instance_pid}@{state.instance_start}.json"


class Holdings:
    """
    The kept processes this instance took over when it started that no first use of their command has attached yet. Each
    is owned from the start: its state names this instance, and a watcher consumes the outcome of one that ends unattached,
    as the instance that started it would have (pg://brain/daemon/restart/readoption). A watcher waits on the process's
    end through the kernel's event queue, and a first use that takes the process ends its wait
    (decision://serena/supervise_reader_wakeup/audit_40ff44f8_rulings).

    Nothing of a holding is shared between threads in memory, and nothing holds a claim: a held state is one whose state
    file has a release FIFO beside it, whose reader is the state's watcher. A first use and the watcher each end the hold
    by renaming the FIFO's name, which one of them renames; the other finds the name gone and leaves the state to it
    (decision://serena/supervise_reader_wakeup/audit_f14aa0ce_a_claim_redesign,
    decision://serena/supervise_reader_wakeup/holdings_release_fifo_discovery).
    """

    def __init__(
        self,
        watching: Callable[..., Any] = supervise.Wakeup.watching,
        processes: supervise.Processes = supervise.PROCESSES,
        opener: Callable[[str, int], int] = os.open,
    ) -> None:
        """
        :param watching: the factory of the wakeups the watchers wait on, as :class:`supervise.Popen` takes it.
        :param processes: the reader of the processes the held records name.
        :param opener: opens a release FIFO, for a hold's read and write as :meth:`hold` opens it and for a first use's
            write as :meth:`_release` takes it.
        """
        self._watching = watching
        self._processes = processes
        self._opener = opener

    def hold(self, states: KeptStates[S], state: S) -> None:
        """
        :param states: the state files of the process's command.
        :param state: the process's state, which names this instance and whose file is saved.
        """
        release = release_path(states.path_of(state))
        # a FIFO an ended instance left is no reader's; the watcher holds both ends of its own, so the FIFO never reads end
        # of file, turns readable only on a first use's byte, and refuses a first use's open with ENXIO once it is closed
        release.unlink(missing_ok=True)
        with DescriptorExhaustion.watched(f"holding {state.record}"):
            os.mkfifo(release)
            try:
                released = self._opener(str(release), os.O_RDWR | os.O_NONBLOCK)
            except FileNotFoundError:
                # a first use's rename of the FIFO's name ended the hold before it was watched: the state is that first use's
                return
        threading.Thread(target=self._watch, args=(states, state, released), name=f"held-{Path(state.record).stem}", daemon=True).start()

    def take(self, states: KeptStates[S], wanted: Callable[[S], bool] = lambda state: True) -> S | None:
        """
        :param states: the state files of a command.
        :param wanted: tells of a held state whether the caller takes it; any other stays held.
        :return: the wanted state of a live process of that command this instance holds, now the caller's, or None. A
            wanted process found ended has its outcome consumed.
        """
        for path in states.own_paths():
            if not release_path(path).exists() or (held := states.load(path)) is None or not wanted(held):
                continue
            state = self._take_one(states, path)
            if state is not None:
                return state
        return None

    def take_or_take_over(self, states: KeptStates[S], wanted: Callable[[S], bool] = lambda state: True) -> S | None:
        """
        Takes a command's process for its first use, once elected in :data:`PENDING_COMMANDS`, so that it waits for that
        command's take-over in flight alone: every live process of the command an ended instance held is first taken over
        and held, so that none is left unowned, and one this instance holds is then taken.

        :param states: the state files of the command.
        :param wanted: tells of a held state whether the caller takes it; any other stays held.
        :return: the wanted state of a live process of that command, now the caller's: one this instance holds, else one an
            ended instance held; None when there is none.
        """
        while not PENDING_COMMANDS.mark(states):
            PENDING_COMMANDS.await_clear(states)
        try:
            while (state := states.take_over()) is not None:
                self.hold(states, state)
            return self.take(states, wanted)
        finally:
            PENDING_COMMANDS.clear(states)

    def _take_one(self, states: KeptStates[S], path: Path) -> S | None:
        """
        :param states: the state files of a command.
        :param path: one of them that this instance holds, with a release FIFO beside it.
        :return: the state, now the caller's, of a live process this instance holds, or None when the watcher ended the
            hold first or the process has ended, its outcome then consumed as the instance that started it would have.
        """
        taken = _won(release_path(path), "take")
        if taken is None:
            return None
        # the watcher's wait ends on the byte, or it has ended its wait already; the FIFO is then nobody's
        try:
            self._release(taken, self._opener)
        except OSError as error:
            # the won rename is final: the state is this first use's, and its watcher, left waiting, loses its own rename
            log.warning("Taking %s with its watcher not released: %s", path, error)
        taken.unlink(missing_ok=True)
        state = states.load(path)
        if state is None or not self._ended(Path(state.record)):
            return state
        self._consume(path, Path(state.record))
        _remove_if_empty(path.parent)
        return None

    @staticmethod
    def _release(release: Path, opener: Callable[[str, int], int] = os.open) -> None:
        """
        Ends the wait of the watcher reading the FIFO, if one still reads it.

        :param release: the path of the FIFO.
        :param opener: opens a path with the flags given and returns the descriptor, as :func:`os.open` does.
        :raises OSError: what the open raises, unless it shows no watcher reads the FIFO.
        """
        try:
            with DescriptorExhaustion.watched(f"releasing {release}"):
                descriptor = opener(str(release), os.O_WRONLY | os.O_NONBLOCK)
        except OSError as error:
            # ENXIO: no watcher holds it; ENOENT: its watcher has ended and removed it
            if error.errno in (errno.ENXIO, errno.ENOENT):
                return
            raise
        try:
            os.write(descriptor, b"\0")
        except BrokenPipeError:
            # the watcher closed its FIFO after the open: its wait has ended already
            pass
        finally:
            os.close(descriptor)

    def _watch(self, states: KeptStates[S], state: S, released: int) -> None:
        """
        Waits for the held process's end, unless a first use takes the process first, and consumes the outcome of a
        process that ended held.

        :param states: the state files of the process's command.
        :param state: the process's state.
        :param released: both ends of the state's release FIFO, which turns readable once a first use takes the process;
            this watcher closes it and removes the FIFO.
        """
        record = Path(state.record)
        # the FIFO's name marks the state held until a first use or this watcher renames it; a watcher whose wait raises
        # leaves it, so a first use still takes the state
        try:
            supervise.await_end(record, lambda: _readable(released) or self._ended(record), None, self._watching, self._processes, released)
            if not _readable(released):
                self._settle(states.path_of(state), record)
        finally:
            os.close(released)

    def _settle(self, path: Path, record: Path) -> None:
        """
        Consumes the outcome of a held process whose wait ended on its end, unless a first use's rename ended the hold
        first: that first use then consumes it.

        :param path: the process's state file.
        :param record: the process's record.
        """
        consumed = _won(release_path(path), "watch")
        if consumed is None:
            return
        self._consume(path, record)
        consumed.unlink(missing_ok=True)
        _remove_if_empty(path.parent)

    def _consume(self, path: Path, record: Path) -> None:
        """
        Removes the state of a held process that has ended, then its record: a crash between leaves a row no state names,
        whose supervisor ends its process.

        :param path: the process's state file.
        :param record: the process's record.
        """
        path.unlink(missing_ok=True)
        self._discard(record)

    def _discard(self, record: Path) -> None:
        """
        :param record: the record of a held process whose outcome is consumed, removed with its streams; a record that is
            gone, or rewritten torn, is left to whoever removed or rewrites it.
        """
        try:
            loaded = supervise.Record.load(record, self._watching, self._processes)
        except (FileNotFoundError, ValueError):
            return
        with loaded:
            loaded.discard()

    def _ended(self, record: Path) -> bool:
        """
        :param record: a held process's record.
        :return: whether the process has ended, or its record is gone, so nothing is left to watch; a record read torn
            holds no end until the change that completes it.
        """
        try:
            return supervise.read_outcome(record, self._processes).ended
        except FileNotFoundError:
            return True
        except ValueError:
            return False


def _entries(kind: Path) -> int:
    """
    :return: the command directories under a kind's directory and the state files they hold, counted together. This
        count, taken for each new state, is the bound check itself and no walk, and no durable counter stands in for it
        (decision://macos/zero_leak_sources/t6_kept_state_bound_counts_directory_entries).
    """
    directories = [directory for directory in kind.iterdir() if directory.is_dir()] if kind.is_dir() else []
    return sum(1 + len(list(directory.glob("*.json"))) for directory in directories)


def _remove_if_empty(directory: Path) -> None:
    """:param directory: a command directory, removed when it holds nothing; one holding an entry is left."""
    with contextlib.suppress(OSError):
        directory.rmdir()


def release_path(state_file: Path) -> Path:
    """
    :param state_file: the path of a held state's file.
    :return: the path of the FIFO beside it whose reader is the state's watcher.
    """
    return state_file.with_name(f"{state_file.name}.release")


_ENDERS = ("take", "watch")
"""what ends a hold by renaming its release FIFO's name: a first use, or the state's watcher."""


def _won(release: Path, by: str) -> Path | None:
    """
    :param release: the name of a held state's release FIFO.
    :param by: what ends the hold, one of :data:`_ENDERS`.
    :return: the FIFO's new name when this caller's rename is the one that ended the hold, or None when another's came
        first: the name is then gone, and nothing is waited for.
    """
    # each ender renames to a name of its own, so of the renames of the one source exactly one succeeds and the others find
    # it gone; a rename to a name another rename already gave the same file would succeed having done nothing
    won = release.with_name(f"{release.name}.{by}.{secrets.token_hex(8)}")
    try:
        release.rename(won)
    except FileNotFoundError:
        return None
    return won


def _unlink_hold_names(state_file: Path) -> None:
    """
    Removes the release FIFO's name beside a state file that is gone or renamed. A name an end of its hold gave the FIFO
    is the ender's own, which removes it (see _won).

    :param state_file: the path of the state file.
    """
    release_path(state_file).unlink(missing_ok=True)


def _readable(descriptor: int) -> bool:
    """
    :param descriptor: the reader of a release FIFO.
    :return: whether a first use's byte is in it, looked at once with no wait.
    """
    poll = select.poll()
    poll.register(descriptor, select.POLLIN)
    return bool(poll.poll(0))


HOLDINGS = Holdings()
"""The kept processes this instance holds for the first use of their command."""


class PendingCommands:
    """
    The take-over in flight of each kept command, at startup or by its first use: one is elected per command, and a first
    use of a command waits for that command's take-over alone.
    """

    def __init__(self) -> None:
        self._events: dict[str, Event] = {}
        """the event of each command whose take-over is in flight, by its states' key, elected by one setdefault and removed
        as that take-over ends: one entry per take-over in flight"""

    def mark(self, states: KeptStates[Any]) -> bool:
        """
        :param states: the state files of a command.
        :return: whether the caller is elected to take the command over, its take-over now in flight; False while another
            take-over of the command is in flight.
        """
        event = Event()
        return self._events.setdefault(states.key, event) is event

    def clear(self, states: KeptStates[Any]) -> None:
        """
        Ends the take-over of a command :meth:`mark` elected the caller to run, releasing those waiting on it.

        :param states: the state files of the command.
        """
        self._events.pop(states.key).set()

    def await_clear(self, states: KeptStates[Any]) -> None:
        """
        Waits until the take-over of a command in flight, if any, ends.

        :param states: the state files of the command.
        """
        if (event := self._events.get(states.key)) is not None:
            event.wait()


PENDING_COMMANDS = PendingCommands()
"""The take-over in flight of each kept command."""


@dataclass
class OpenDocument:
    """A document the language server holds open."""

    version: int
    """the version the server last received."""
    digest: str | None
    """the sha256 of the text the server holds, or None when an incremental change left it unknown."""


@dataclass
class LanguageServerState(KeptState):
    """What a client knows of the language server it talks to."""

    initialize_result: Any = None
    """the server's answer to initialize."""
    request_id: int = 1
    """the next JSON-RPC id."""
    stdout_offset: int = 0
    """the first offset of the server's stdout not yet consumed."""
    open_documents: dict[str, OpenDocument] = field(default_factory=dict)
    """the documents the server holds open, by URI."""

    @classmethod
    def from_fields(cls, fields: dict[str, Any]) -> "LanguageServerState":
        documents = {uri: OpenDocument(**document) for uri, document in fields.pop("open_documents", {}).items()}
        return cls(open_documents=documents, **fields)

    def adoptable(self) -> bool:
        """
        :return: whether the server answered initialize: a server that never did has no capabilities to hand a next client.
        """
        return self.initialize_result is not None


class LanguageServerStates(KeptStates[LanguageServerState]):
    """The state files of the language servers one command runs in one directory, which is the project they serve."""

    KIND = "language_server"
    STATE_TYPE = LanguageServerState

    def __init__(self, command: Any, directory: str | None, processes: supervise.Processes = supervise.PROCESSES) -> None:
        """
        :param command: the command that starts the servers.
        :param directory: the directory they run in.
        :param processes: the reader of the start times of the instances the states name, this one included.
        """
        super().__init__([command, directory], processes)


def text_digest(text: str) -> str:
    """
    :param text: the text of a document.
    :return: its sha256.
    """
    return hashlib.sha256(text.encode()).hexdigest()

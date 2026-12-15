"""
The routes of the kept processes' take-over no other test takes, against the real brain-supervise program named by
BRAIN_SUPERVISE: a held process whose record is gone or that a first use takes, a state a rival removes or whose record
is gone, the notifications a client sends a server it started or adopted, and a bridge whose FIFO is gone, that will not
end on its terminate signal, or that is closed before it ever started.
"""

import contextlib
import errno
import json
import logging
import os
import resource
import select
import signal
import subprocess
import sys
import textwrap
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from solidlsp import ls_survival
from solidlsp.ls_config import LanguageServerId
from solidlsp.ls_process import ProcessLaunchInfo, StdioLanguageServer
from solidlsp.ls_survival import (
    HOLDINGS,
    PENDING_COMMANDS,
    Holdings,
    LanguageServerState,
    LanguageServerStates,
    _unlink_hold_names,
    release_path,
)
from solidlsp.structural.bridge_process import BridgeState, BridgeStates, StructuralBridge
from solidlsp.util import supervise
from solidlsp.util.supervise.service import SERVICE, RecordService
from test.event_waits import observed_event_waits
from test.solidlsp.util.supervise_routes.support import (
    ROW_STATES,
    ended_with_test,
    has_row,
    starts_killed_with_test,
    states_left_at_forget,
    write_record,
)

pytestmark = pytest.mark.skipif(not os.environ.get(supervise.PROGRAM_ENV), reason="BRAIN_SUPERVISE names no program")

SERVER = textwrap.dedent(
    """
    import json, sys
    journal = open(sys.argv[1], "a", buffering=1)
    def read():
        length = 0
        while True:
            line = sys.stdin.buffer.readline()
            if not line.strip():
                break
            if line.lower().startswith(b"content-length:"):
                length = int(line.split(b":")[1])
        return json.loads(sys.stdin.buffer.read(length))
    while True:
        message = read()
        journal.write(json.dumps(message) + "\\n")
        if "id" in message:
            body = json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": {"capabilities": {}}}).encode()
            sys.stdout.buffer.write(b"Content-Length: %d\\r\\n\\r\\n" % len(body) + body)
            sys.stdout.buffer.flush()
    """
)

BRIDGE = textwrap.dedent(
    """
    import json, os, signal, struct
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    while True:
        (length,) = struct.unpack("<I", os.read(0, 4))
        request = json.loads(os.read(0, length))
        encoded = json.dumps({"value": request.get("value", request["op"]), "pid": os.getpid()}).encode()
        os.write(1, struct.pack("<I", len(encoded)) + encoded)
    """
)


@pytest.fixture(autouse=True)
def root(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The records' root; each process the test starts is ended after it whatever it left running."""
    directory = tmp_path / "restart"
    monkeypatch.setenv(supervise.ROOT_ENV, str(directory))
    starts_killed_with_test(request, monkeypatch)
    return directory


def _readable(descriptor: int, seconds: float) -> bool:
    """
    :param descriptor: the reading end of a test's hand-off pipe.
    :param seconds: the longest to wait.
    :return: whether the pipe holds a byte, or its writer is closed, within the time; nothing is read from it.
    """
    return bool(select.select([descriptor], [], [], seconds)[0])


class _HeldWait:
    """
    The wakeup factory a test hands Holdings for its watchers: each wakeup is the kernel's, and a wait after the first,
    which reads the record and returns at once, signals its entry and goes on to the kernel's wait only once the test lets
    the watcher on, so what the test does meanwhile is waiting for the watcher when it wakes.
    """

    def __init__(self) -> None:
        # the hand-offs are pipes, left open since a watcher may outlive its test: each entry writes a byte the test reads,
        # and the release writes one byte no one reads, so the go pipe stays readable from then on
        self._entered, self._enter = os.pipe()
        self._go, self._let_on = os.pipe()

    def __call__(self, descriptor: int | None, record: Path, processes: supervise.Processes) -> Any:
        return _HeldWakeup(supervise.Wakeup.watching(descriptor, record, processes), self._enter, self._go)

    def await_entered(self) -> None:
        """Waits until a watcher enters a wait on its process after the first, held or let on, and reads its entry."""
        assert _readable(self._entered, 60), "the watcher did not wait on the process"
        os.read(self._entered, 1)

    def release(self) -> None:
        """Lets every watcher held in its wait go on to the kernel's wait, and every later wait go there at once."""
        os.write(self._let_on, b"\0")


class _HeldWakeup:
    """A kernel wakeup whose waits after the first signal their entry and are held until the test lets them on."""

    def __init__(self, wakeup: Any, enter: int, go: int) -> None:
        """
        :param wakeup: the kernel's wakeup.
        :param enter: the writer of the pipe each entry into a held wait writes a byte to.
        :param go: the reader of the pipe whose turning readable lets the held waits on.
        """
        self._wakeup = wakeup
        self._enter = enter
        self._go = go
        self._waits = 0

    @property
    def processes_ended(self) -> bool:
        return self._wakeup.processes_ended

    def wait(self, timeout: float | None = None) -> None:
        self._waits += 1
        if self._waits > 1:
            os.write(self._enter, b"\0")
            assert _readable(self._go, 60), "the test never let the watcher on"
        self._wakeup.wait(timeout)

    def release_on(self, descriptor: int) -> None:
        self._wakeup.release_on(descriptor)

    def close(self) -> None:
        self._wakeup.close()


def _watcher(state: LanguageServerState) -> threading.Thread | None:
    """:return: the watcher of the state's process while it runs, or None once it has ended."""
    running = [thread for thread in threading.enumerate() if thread.name == f"held-{Path(state.record).stem}"]
    return running[0] if running else None


def _held(
    tmp_path: Path, processes: supervise.Processes = supervise.PROCESSES
) -> tuple[LanguageServerStates, LanguageServerState, supervise.Popen]:
    """
    :param processes: the reader the states read the start times of their holders through.
    :return: the states of a command and the state of a live process of it, held by this instance.
    """
    states = LanguageServerStates(["held"], str(tmp_path), processes)
    process = supervise.Popen(["/bin/sleep", "300"], call_id="", keep=True, held=True)
    state = LanguageServerState(record=str(process.record), instance_pid=0)
    state.hold()
    states.save(state)
    return states, state, process


def _left(states: LanguageServerStates) -> list[str]:
    """:return: the names of every file under the states' kind directory: states, release FIFOs and the names an end of a hold gave them alike."""
    return sorted(path.name for path in states.kind_directory().rglob("*") if not path.is_dir())


def test_a_held_process_whose_record_is_gone_is_released_by_its_watcher_and_its_state_removed(tmp_path: Path) -> None:
    states = LanguageServerStates(["gone"], str(tmp_path))
    state = LanguageServerState(record=str(tmp_path / "absent.json"), instance_pid=0)
    states.save(state)
    holdings = Holdings()

    holdings.hold(states, state)
    # a watcher of a record that is gone ends without a wait, having removed the state and its release FIFO
    watcher = _watcher(state)
    if watcher is not None:
        watcher.join(60)

    assert watcher is None or not watcher.is_alive()
    assert _left(states) == []
    assert holdings.take(states) is None


def test_a_held_process_a_first_use_takes_is_left_by_its_watcher(tmp_path: Path) -> None:
    states, state, process = _held(tmp_path)
    holdings = Holdings()
    holdings.hold(states, state)

    # the watcher, found while it runs: once the process is taken it can end at any moment
    watcher = _watcher(state)
    assert watcher is not None
    assert holdings.take(states) == state
    watcher.join(60)

    assert not watcher.is_alive()
    assert process.poll() is None
    assert _left(states) == [states.path_of(state).name]
    # a state taken is held no more, so a second first use finds nothing to take
    assert holdings.take(states) is None
    process.kill()
    process.wait()


def test_a_state_whose_holder_ended_is_taken_over_under_a_name_that_says_this_instance_holds_it(tmp_path: Path) -> None:
    states = LanguageServerStates(["ended holder"], str(tmp_path))
    process = supervise.Popen(["/bin/sleep", "300"], call_id="", keep=True, held=True)
    state = LanguageServerState(record=str(process.record), instance_pid=0, initialize_result={})
    states.save(state)

    taken = states.take_over()

    assert taken is not None and taken.record == state.record and taken.instance_pid == os.getpid()
    assert states.paths() == [states.path_of(taken)] == states.own_paths()
    assert states.load(states.path_of(taken)) == taken
    process.kill()
    process.wait()


def test_a_state_file_an_earlier_serena_named_is_renamed_taken_over_and_held_for_a_first_use(tmp_path: Path) -> None:
    states = LanguageServerStates(["unnamed"], str(tmp_path))
    process = supervise.Popen(["/bin/sleep", "300"], call_id="", keep=True, held=True)
    state = LanguageServerState(record=str(process.record), instance_pid=1, instance_start="1.000000", initialize_result={})
    states.save(state)
    # the name an earlier serena gave it: the record's stem alone
    states.path_of(state).rename(states.path_of(state).with_name(process.record.name))

    LanguageServerStates.hold_everywhere()

    # its holder has ended, so the file is renamed to its holder's name, then taken over under this instance's
    [held] = states.own_paths()
    assert states.paths() == [held] and release_path(held).exists() and _watcher(state) is not None
    taken = HOLDINGS.take(states)
    assert taken is not None and taken.record == state.record and taken.instance_pid == os.getpid()
    process.kill()
    process.wait()


def test_a_state_file_an_earlier_serena_named_is_taken_over_by_the_listing_that_reads_it(tmp_path: Path) -> None:
    states = LanguageServerStates(["listed"], str(tmp_path))
    state = LanguageServerState(record=str(tmp_path / "test" / "process" / "a.json"), instance_pid=1, instance_start="1.000000")
    states.save(state)
    # the name an earlier serena gave it: the record's stem alone
    states.path_of(state).rename(states.path_of(state).with_name("a.json"))

    claimed = states.claim()

    # renamed to its ended holder's name as the listing reads it, then taken over under this instance's
    assert claimed is not None and claimed.record == state.record and claimed.instance_pid == os.getpid()
    assert states.paths() == states.own_paths() == [states.path_of(claimed)]


def test_a_state_file_an_earlier_serena_named_that_holds_no_whole_state_keeps_its_name(tmp_path: Path) -> None:
    states = LanguageServerStates(["torn"], str(tmp_path))
    states.save(LanguageServerState(record=str(tmp_path / "test" / "process" / "a.json"), instance_pid=0))
    torn = states.paths()[0].with_name("a.json")
    states.paths()[0].rename(torn)
    torn.write_text("{")

    assert states.claim() is None
    assert states.paths() == [torn]


class _RenamedByARival(LanguageServerStates):
    """States whose every load is followed, before this instance renames the file, by a rival's rename of it to its state's name."""

    def load(self, path: Path) -> LanguageServerState | None:
        state = super().load(path)
        if state is not None and path.exists():
            path.rename(self.path_of(state))
        return state


def test_an_earlier_name_a_rival_renames_first_is_taken_over_from_the_name_the_rival_gave(tmp_path: Path) -> None:
    states = _RenamedByARival(["rival"], str(tmp_path))
    state = LanguageServerState(record=str(tmp_path / "test" / "process" / "a.json"), instance_pid=0)
    states.save(state)
    states.path_of(state).rename(states.path_of(state).with_name("a.json"))

    claimed = states.claim()

    # this instance's rename of the earlier name finds it gone, and the listing reads the file at its holder's name
    assert claimed is not None and claimed.instance_pid == os.getpid()
    assert states.paths() == states.own_paths()


def test_a_claim_takes_the_first_state_whose_holder_ended_and_leaves_the_other_as_it_was(tmp_path: Path) -> None:
    states = LanguageServerStates(["two states"], str(tmp_path))
    first = LanguageServerState(record=str(tmp_path / "test" / "process" / "a.json"), instance_pid=0)
    second = LanguageServerState(record=str(tmp_path / "test" / "process" / "b.json"), instance_pid=0)
    states.save(first)
    states.save(second)

    claimed = states.claim()

    assert claimed is not None and claimed.record == first.record
    assert states.load(states.path_of(second)) == second


class _OwnStartUnread(supervise.Processes):
    """The kernel's reports of processes, where this instance's own start time never reads."""

    def start_time(self, pid: int) -> str | None:
        return "" if pid == os.getpid() else supervise.PROCESSES.start_time(pid)


def test_a_claim_that_cannot_name_this_instance_the_holder_leaves_the_state_file_as_it_was(tmp_path: Path) -> None:
    states = LanguageServerStates(["unnamed holder"], str(tmp_path), _OwnStartUnread())
    state = LanguageServerState(record=str(tmp_path / "absent.json"), instance_pid=0)
    states.save(state)

    # naming this instance the holder reads its start time, before any rename
    with pytest.raises(OSError):
        states.claim()

    assert states.paths() == [states.path_of(state)]
    assert states.load(states.path_of(state)) == state


class _Gate:
    """A hand-off one thread opens and another waits on, made of a pipe."""

    def __init__(self) -> None:
        self._read, self._write = os.pipe()

    def open(self) -> None:
        os.write(self._write, b"\0")

    def wait(self) -> None:
        assert _readable(self._read, 10), "the gate never opened"
        os.read(self._read, 1)


class _MetBeforeTheRename(supervise.Processes):
    """
    Start-time reads. A caller reads its own start time as it names itself the holder of a state it has loaded, just before
    it renames the state's file; that read waits there until the test lets every caller go on.
    """

    def __init__(self, arrived: _Gate, go: _Gate) -> None:
        super().__init__()
        self._arrived, self._go = arrived, go

    def start_time(self, pid: int) -> str | None:
        if pid == os.getpid():
            self._arrived.open()
            self._go.wait()
        return supervise.PROCESSES.start_time(pid)


def test_three_live_callers_of_a_dead_instance_s_state_adopt_it_once(tmp_path: Path) -> None:
    # the holder's pid names a live process whose start time is not the one the state names, as a reused pid does
    ended = subprocess.Popen(["/bin/sleep", "60"])
    LanguageServerStates(["three"], str(tmp_path)).save(
        LanguageServerState(record=str(tmp_path / "test" / "process" / "a.json"), instance_pid=ended.pid, instance_start="dead")
    )
    arrived, go, adopted = _Gate(), _Gate(), {}
    every_states = {name: LanguageServerStates(["three"], str(tmp_path), _MetBeforeTheRename(arrived, go)) for name in "ABC"}
    callers = [threading.Thread(target=lambda n=name, s=states: adopted.__setitem__(n, s.claim())) for name, states in every_states.items()]
    for caller in callers:
        caller.start()
    # all three have loaded the state before any renames its file, so all three make the rename and two lose it
    for _ in callers:
        arrived.wait()
    for _ in callers:
        go.open()
    for caller in callers:
        caller.join(10)
    ended.kill()
    ended.wait()

    assert len(adopted) == 3 and [taken is not None for taken in adopted.values()].count(True) == 1, adopted


def test_a_state_a_live_instance_holds_is_left_to_it_by_a_later_claim(tmp_path: Path) -> None:
    states = LanguageServerStates(["live holder"], str(tmp_path))
    state = LanguageServerState(record=str(tmp_path / "absent.json"), instance_pid=0)
    state.hold()
    states.save(state)

    assert states.claim() is None

    assert states.paths() == [states.path_of(state)]
    assert states.load(states.path_of(state)) == state


@contextlib.contextmanager
def _low_descriptors_taken(below: int) -> Iterator[None]:
    """Holds every descriptor number under the one given, so the next descriptor opened is numbered at or above it."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (max(soft, below + 256), hard))
    # the descriptor duplicated is held too, so no number under the one given is free until the block ends
    taken = [os.open(os.devnull, os.O_RDONLY)]
    try:
        while (fd := os.dup(taken[0])) < below:
            taken.append(fd)
        os.close(fd)
        yield
    finally:
        for fd in taken:
            os.close(fd)


# a watcher that raises, as one whose readiness check refuses a descriptor at or above FD_SETSIZE does, has ended too:
# its exception is the failure
@pytest.mark.filterwarnings("error::pytest.PytestUnhandledThreadExceptionWarning")
def test_a_held_process_whose_release_descriptor_is_numbered_above_1024_is_taken_by_a_first_use(tmp_path: Path) -> None:
    states, state, process = _held(tmp_path)
    holdings = Holdings()
    with _low_descriptors_taken(1100):
        holdings.hold(states, state)

    watcher = _watcher(state)
    assert watcher is not None
    assert holdings.take(states) == state
    watcher.join(60)

    assert not watcher.is_alive()
    assert process.poll() is None
    process.kill()
    process.wait()


def test_a_first_use_takes_a_held_state_whose_release_fifo_no_watcher_reads(tmp_path: Path) -> None:
    states, state, process = _held(tmp_path)
    # a release FIFO with no reader, as one whose watcher has closed it but not yet removed it: its open fails with ENXIO
    release = release_path(states.path_of(state))
    os.mkfifo(release)

    taken = Holdings().take(states)

    assert taken == state
    assert _left(states) == [states.path_of(state).name]
    process.kill()
    process.wait()


def test_a_release_fifo_an_ended_watcher_left_is_removed_with_its_state_and_replaced_by_a_new_hold(tmp_path: Path) -> None:
    states, state, process = _held(tmp_path)
    os.mkfifo(release_path(states.path_of(state)))
    holdings = Holdings()

    # a hold over the leftover FIFO makes one of its own, which its watcher reads
    holdings.hold(states, state)
    watcher = _watcher(state)
    assert holdings.take(states) == state
    if watcher is not None:
        watcher.join(60)
    states.save(state)
    os.mkfifo(release_path(states.path_of(state)))
    states.remove(state)

    assert watcher is None or not watcher.is_alive()
    assert _left(states) == []
    process.kill()
    process.wait()


def test_the_release_name_beside_a_state_file_is_removed_and_a_name_already_gone_is_passed_over(tmp_path: Path) -> None:
    state_file = tmp_path / "held@1@1.000000.json"
    release = release_path(state_file)
    state_file.write_text("{}")
    os.mkfifo(release)
    # the names that enders of two processes gave the FIFO are each ender's own, removed by that ender, not here
    won = [release.with_name(f"{release.name}.take.101.1"), release.with_name(f"{release.name}.watch.102.1")]
    for name in won:
        name.write_text("")

    _unlink_hold_names(state_file)
    # a second removal finds the name gone and raises nothing
    _unlink_hold_names(state_file)

    assert sorted(path.name for path in tmp_path.iterdir()) == sorted([state_file.name, *(name.name for name in won)])


def test_a_marker_left_by_an_ender_that_ended_mid_election_keeps_no_first_use_from_taking_the_hold(tmp_path: Path) -> None:
    # finding://serena/session.vfe-merge-vfe-lock_removal-0902b4fdd269/auditor/294/b4d10ea9c833: an ender killed between
    # electing itself and ending the hold leaves what it made beside the release FIFO; the hold must still be taken
    states, state, process = _held(tmp_path)
    holdings = Holdings()
    holdings.hold(states, state)
    release = release_path(states.path_of(state))
    release.with_name(f"{release.name}.ending").write_text("")

    assert holdings.take(states) == state
    process.kill()
    process.wait()


class _HandOff:
    """
    A hand-off between a test and a thread of the code under test, through pipes: the thread entering it writes a byte
    the test reads, then goes on only once the test lets it on. The pipes are left open, since the thread may outlive
    its test.
    """

    def __init__(self) -> None:
        self._entered, self._enter = os.pipe()
        self._go, self._let_on = os.pipe()

    def enter(self) -> None:
        """Signals the entry, then waits until the test lets the thread on."""
        os.write(self._enter, b"\0")
        assert _readable(self._go, 60), "the test never let the thread on"

    def await_entered(self) -> None:
        """Waits until a thread enters the hand-off, and reads its entry."""
        assert _readable(self._entered, 60), "no thread entered the hand-off"
        os.read(self._entered, 1)

    def let_on(self) -> None:
        """Lets the thread in the hand-off go on, and every later entry go on at once."""
        os.write(self._let_on, b"\0")


class _EndSeenHandOff(Holdings):
    """Holdings whose watcher, the first time it sees its process's end, enters a hand-off before it acts on it."""

    def __init__(self, hand_off: _HandOff) -> None:
        super().__init__()
        self._hand_off = hand_off
        self._entered = False

    def _ended(self, record: Path) -> bool:
        ended = super()._ended(record)
        if ended and threading.current_thread().name.startswith("held-") and not self._entered:
            self._entered = True
            self._hand_off.enter()
        return ended


def test_a_watcher_that_sees_an_end_after_a_first_use_took_the_state_leaves_the_state_to_it(tmp_path: Path) -> None:
    hand_off = _HandOff()
    states, state, process = _held(tmp_path)
    holdings = _EndSeenHandOff(hand_off)
    # forgotten before the watcher's first read, which then ends its wait (a row reports no change); back before the take
    fields = SERVICE.show(process.record)
    SERVICE.forget(process.record)
    holdings.hold(states, state)
    watcher = _watcher(state)
    assert watcher is not None
    hand_off.await_entered()
    write_record(process.record, fields)
    taken = holdings.take(states)
    hand_off.let_on()
    watcher.join(60)

    # the first use's rename ended the hold and took the live process, so the watcher found its byte and left the state
    assert not watcher.is_alive()
    assert taken == state
    assert process.poll() is None and has_row(process.record)
    assert _left(states) == [states.path_of(state).name]
    assert states.load(states.path_of(state)) == state
    process.kill()
    process.wait()


class _CountedDiscards(Holdings):
    """Holdings counting the consumptions of held processes' outcomes."""

    def __init__(self, wait: Any) -> None:
        super().__init__(wait)
        self.discarded: list[Path] = []

    def _discard(self, record: Path) -> None:
        self.discarded.append(record)
        super()._discard(record)


def test_a_first_use_racing_the_watcher_of_an_ended_held_process_consumes_its_outcome_once(tmp_path: Path) -> None:
    states, state, process = _held(tmp_path)
    wait = _HeldWait()
    holdings = _CountedDiscards(wait)
    holdings.hold(states, state)
    watcher = _watcher(state)
    assert watcher is not None
    wait.await_entered()
    process.kill()
    process.wait()

    # the watcher let on to the end while the first use takes: whichever rename wins consumes the outcome, the other none
    wait.release()
    taken = holdings.take(states)
    watcher.join(60)

    assert taken is None
    assert not watcher.is_alive()
    assert holdings.discarded == [process.record]
    assert not has_row(process.record)
    assert _left(states) == []


class _ReadOnceTheHoldEnded(supervise.Processes):
    """
    The kernel's reports of processes, where the first read of a start time a held watcher makes once its rename ended
    the hold enters a hand-off: a watcher consuming an outcome reads the record's processes as it discards it. Every
    other read is as it is.
    """

    def __init__(self, states: LanguageServerStates, hand_off: _HandOff) -> None:
        super().__init__()
        self._states = states
        self._hand_off = hand_off
        self._entered = False

    def start_time(self, pid: int) -> str | None:
        held = [path for path in self._states.paths() if release_path(path).exists()]
        if threading.current_thread().name.startswith("held-") and not held and not self._entered:
            self._entered = True
            self._hand_off.enter()
        return supervise.PROCESSES.start_time(pid)


def _ended_pid() -> int:
    """:return: the pid of a process that has ended."""
    ended = subprocess.Popen(["/usr/bin/true"])
    ended.wait()
    return ended.pid


def _held_unrecorded_end(tmp_path: Path) -> tuple[LanguageServerStates, LanguageServerState, Path]:
    """
    :return: the states of a command and the state, held by this instance, of a process whose supervisor ended before
        writing its end, so both are gone and none is recorded, with its record.
    """
    states = LanguageServerStates(["consumed"], str(tmp_path))
    record = tmp_path / "test" / "process" / "ended.json"
    pids = {"pid": _ended_pid(), "start": "1.000000", "supervisor_pid": _ended_pid(), "supervisor_start": "1.000000"}
    write_record(record, {"owner": supervise.OWNER, "id": "ended", **pids, **_HELD_BY_ANOTHER})
    state = LanguageServerState(record=str(record), instance_pid=0)
    state.hold()
    states.save(state)
    return states, state, record


def test_a_first_use_while_the_watcher_consumes_an_ended_held_process_takes_nothing(tmp_path: Path) -> None:
    states, state, record = _held_unrecorded_end(tmp_path)
    hand_off = _HandOff()
    holdings = Holdings(processes=_ReadOnceTheHoldEnded(states, hand_off))
    holdings.hold(states, state)
    watcher = _watcher(state)
    assert watcher is not None

    hand_off.await_entered()
    taken = holdings.take(states)
    hand_off.let_on()
    watcher.join(60)

    # the first use's rename lost to the watcher's, which consumed the outcome
    assert not watcher.is_alive()
    assert taken is None
    assert not has_row(record)
    assert _left(states) == []


def _taking(holdings: Holdings, states: LanguageServerStates) -> tuple[threading.Thread, list[LanguageServerState | None]]:
    """:return: a first use's thread taking a held state of the states', started, and what it took once it has."""
    taken: list[LanguageServerState | None] = []
    first_use = threading.Thread(target=lambda: taken.append(holdings.take(states)), daemon=True)
    first_use.start()
    return first_use, taken


def _handing_off(hand_off: _HandOff) -> Callable[[str, int], int]:
    """
    :return: an opener of a release FIFO that, for a first use's write, enters the hand-off before it opens, once the first
        use's rename has ended the hold.
    """

    def opener(path: str, flags: int) -> int:
        if flags & os.O_WRONLY:
            hand_off.enter()
        return os.open(path, flags)

    return opener


def test_a_watcher_whose_rename_comes_after_a_first_use_s_leaves_the_state_to_it(tmp_path: Path) -> None:
    states, state, process = _held(tmp_path)
    wait, hand_off = _HeldWait(), _HandOff()
    holdings = Holdings(wait, opener=_handing_off(hand_off))
    holdings.hold(states, state)
    watcher = _watcher(state)
    assert watcher is not None
    wait.await_entered()
    process.kill()
    process.wait()

    # the watcher's rename loses to the first use's, so it ends and leaves the FIFO's name; the first use's open then
    # finds no reader, and the first use consumes the outcome
    first_use, taken = _taking(holdings, states)
    hand_off.await_entered()
    wait.release()
    watcher.join(60)
    hand_off.let_on()
    first_use.join(60)

    assert taken == [None]
    assert not watcher.is_alive()
    assert not has_row(process.record)
    assert _left(states) == []


def test_a_hold_whose_fifo_a_first_use_takes_before_the_hold_opens_it_leaves_the_state_to_that_first_use(tmp_path: Path) -> None:
    states, state, process = _held(tmp_path)
    taken: list[LanguageServerState | None] = []

    def taking_first(path: str, flags: int) -> int:
        # a first use on another thread takes the state between the hold's making of the FIFO and its open of it
        if not flags & os.O_WRONLY and not taken:
            taken.append(Holdings().take(states))
        return os.open(path, flags)

    Holdings(opener=taking_first).hold(states, state)

    assert taken == [state]
    assert _watcher(state) is None
    assert process.poll() is None
    assert _left(states) == [states.path_of(state).name]
    process.kill()
    process.wait()


def test_a_first_use_waits_for_its_own_commands_take_over_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    waits = observed_event_waits(monkeypatch, ls_survival)
    held_states = LanguageServerStates(["held"], str(tmp_path))
    other_states = LanguageServerStates(["other"], str(tmp_path))
    taking = threading.Thread(target=Holdings().take_or_take_over, args=(held_states,))

    assert PENDING_COMMANDS.mark(held_states)
    try:
        assert Holdings().take_or_take_over(other_states) is None
        taking.start()
        assert waits.get(timeout=60) is taking
    finally:
        PENDING_COMMANDS.clear(held_states)
    taking.join()

    assert not taking.is_alive()


def test_awaiting_a_command_with_no_take_over_in_flight_returns_at_once(tmp_path: Path) -> None:
    states = LanguageServerStates(["idle"], str(tmp_path))

    PENDING_COMMANDS.await_clear(states)

    # nothing was in flight, so the next take-over of the command is elected
    assert PENDING_COMMANDS.mark(states)
    PENDING_COMMANDS.clear(states)


def test_startup_leaves_a_command_a_first_use_is_taking_over_to_it(request: pytest.FixtureRequest, tmp_path: Path) -> None:
    states = LanguageServerStates(["taken by its first use"], str(tmp_path))
    held = [ended_with_test(request, supervise.Popen(["/bin/sleep", "300"], call_id="", keep=True, held=True)) for _ in range(2)]
    for process in held:
        states.save(LanguageServerState(record=str(process.record), instance_pid=1, instance_start="1.000000", initialize_result={}))

    assert PENDING_COMMANDS.mark(states)
    try:
        LanguageServerStates.hold_everywhere()
    finally:
        PENDING_COMMANDS.clear(states)

    # both are left as the ended instance named them; the first use takes one over and holds the other
    assert HOLDINGS.take(states) is None
    state = HOLDINGS.take_or_take_over(states)
    assert state is not None and HOLDINGS.take(states) is not None


def test_a_first_use_leaves_a_held_state_an_ended_instance_names(tmp_path: Path) -> None:
    states = LanguageServerStates(["foreign"], str(tmp_path))
    state = LanguageServerState(record=str(tmp_path / "test" / "process" / "foreign.json"), instance_pid=1, instance_start="1.000000")
    states.save(state)
    os.mkfifo(release_path(states.path_of(state)))

    assert Holdings().take(states) is None
    assert _left(states) == [states.path_of(state).name, release_path(states.path_of(state)).name]
    assert states.load(states.path_of(state)) == state


def test_a_first_use_whose_release_fails_takes_the_state_and_gives_no_hold_back(tmp_path: Path) -> None:
    states, state, process = _held(tmp_path)
    os.mkfifo(release_path(states.path_of(state)))

    def refused(path: str, flags: int) -> int:
        raise PermissionError("the release FIFO refuses this writer")

    # the first use's rename ended the hold for good, so the live state is its own though no watcher was released
    assert Holdings(opener=refused).take(states) == state
    assert _left(states) == [states.path_of(state).name]
    process.kill()
    process.wait()


def test_a_release_whose_fifo_cannot_be_opened_for_another_reason_raises(tmp_path: Path) -> None:
    # a directory in the FIFO's place refuses the open with EISDIR, which shows nothing of a watcher
    (tmp_path / "held.json.release").mkdir()

    with pytest.raises(IsADirectoryError):
        Holdings._release(tmp_path / "held.json.release")


def test_a_release_whose_watcher_closes_its_fifo_after_the_open_ends_quietly(tmp_path: Path) -> None:
    release = tmp_path / "held.json.release"
    os.mkfifo(release)
    descriptors = len(os.listdir("/dev/fd"))
    reader = os.open(release, os.O_RDONLY | os.O_NONBLOCK)

    def open_then_close_the_reader(path: str, flags: int) -> int:
        # the writer opens while the watcher reads, and the watcher then closes, as one ending at that moment does
        fd = os.open(path, flags)
        os.close(reader)
        return fd

    Holdings._release(release, open_then_close_the_reader)

    # the write's broken pipe raised nothing, and the writer was closed
    assert len(os.listdir("/dev/fd")) == descriptors


@pytest.fixture
def silent_child() -> Iterator[int]:
    """A forked child that does nothing until it is killed, which it is, and reaped, after the test."""
    child = os.fork()
    if child == 0:
        while True:
            signal.pause()
    yield child
    os.kill(child, signal.SIGKILL)
    os.waitpid(child, 0)


def _naming_itself(child: int) -> dict[str, Any]:
    """:return: the fields of a record naming the child as its process and as its own supervisor, held by this instance."""
    start = supervise.start_time(child)
    holder = {"holder_pid": os.getpid(), "holder_start": supervise.own_start_time()}
    return {"pid": child, "start": start, "supervisor_pid": child, "supervisor_start": start, **holder}


def _watched_past_its_first_wait(
    tmp_path: Path, record: Path
) -> tuple[LanguageServerStates, LanguageServerState, _HeldWait, threading.Thread]:
    """:return: the states, the held state of the record, the held wait and the watcher, entered on its second wait and let on."""
    states = LanguageServerStates(["torn"], str(tmp_path))
    state = LanguageServerState(record=str(record), instance_pid=0)
    state.hold()
    states.save(state)
    wait = _HeldWait()
    holdings = Holdings(wait)
    holdings.hold(states, state)
    watcher = _watcher(state)
    assert watcher is not None
    wait.await_entered()
    wait.release()
    return states, state, wait, watcher


def test_a_held_record_whose_end_is_written_before_its_supervisor_exits_is_consumed_once_the_supervisor_exits(
    tmp_path: Path, silent_child: int
) -> None:
    # a silent forked child named as the process and its own supervisor, by a record the test alone writes: no
    # brain-supervise run owns it, so the test writes its end
    record = tmp_path / "test" / "process" / "held.json"
    fields = _naming_itself(silent_child)
    write_record(record, fields)
    states, state, wait, watcher = _watched_past_its_first_wait(tmp_path, record)

    # the record rewritten holding the process's end while its supervisor lives: a row reports no change, so the
    # watcher waits on until the supervisor's exit, which its end is written before (task://zero_leak_sources.32: "Wake a
    # wait on the process's exit and on its row's recorded end")
    write_record(record, {**fields, "ended_at": "2026-11-24T00:00:00Z", "exit_code": 0})
    watcher.join(0.5)
    waited_for_the_supervisor = watcher.is_alive() and states.path_of(state).exists()
    # the supervisor exits; the fixture reaps it
    os.kill(silent_child, signal.SIGKILL)
    watcher.join(60)

    assert waited_for_the_supervisor
    assert not watcher.is_alive()
    assert not has_row(record)
    assert _left(states) == []


def test_a_held_process_that_ends_unattached_has_its_outcome_consumed_by_its_watcher_once_it_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    states, state, process = _held(tmp_path)
    forgets = states_left_at_forget(monkeypatch, lambda: bool(states.paths()))
    wait = _HeldWait()
    holdings = Holdings(wait)
    holdings.hold(states, state)
    watcher = _watcher(state)
    assert watcher is not None
    wait.await_entered()

    # the process ends while its watcher waits on it, and the watcher is let on to the kernel's report of the end
    process.kill()
    process.wait()
    wait.release()
    watcher.join(60)

    assert not watcher.is_alive()
    assert not has_row(process.record)
    assert list(states.kind_directory().rglob("*.json")) == []
    assert holdings.take(states) is None
    assert forgets == [False]


def test_a_held_process_whose_record_is_discarded_is_taken_by_no_first_use_and_its_watcher_leaves_it(tmp_path: Path) -> None:
    states, state, process = _held(tmp_path)
    wait = _HeldWait()
    holdings = Holdings(wait)
    holdings.hold(states, state)
    watcher = _watcher(state)
    assert watcher is not None
    wait.await_entered()

    # the record discarded while the watcher waits, and the first use finding nothing to take
    process.release()
    assert holdings.take(states) is None
    wait.release()
    watcher.join(60)

    assert not watcher.is_alive()
    assert list(states.kind_directory().rglob("*.json")) == []


def test_a_held_process_that_ended_before_its_watcher_looked_again_is_taken_by_no_first_use_and_its_record_discarded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    states, state, process = _held(tmp_path)
    forgets = states_left_at_forget(monkeypatch, lambda: bool(states.paths()))
    wait = _HeldWait()
    holdings = Holdings(wait)
    holdings.hold(states, state)
    wait.await_entered()

    process.kill()
    process.wait()

    taken = holdings.take(states)
    record_left = has_row(process.record)
    states_left = list(states.kind_directory().rglob("*.json"))
    wait.release()

    assert taken is None
    assert not record_left
    assert states_left == []
    assert forgets == [False]


class _RivalFirst(supervise.Processes):
    """
    The kernel's reports of processes, where reading the start time of the ended instance a state names lets a rival
    instance act on the state first; every other process is as it is.
    """

    def __init__(self, ended_instance: int, rival: Callable[[], None]) -> None:
        super().__init__()
        self._ended_instance = ended_instance
        self._rival = rival

    def start_time(self, pid: int) -> str | None:
        if pid == self._ended_instance:
            self._rival()
            return ""
        return supervise.PROCESSES.start_time(pid)


def test_a_state_a_rival_removes_before_this_instance_claims_it_is_not_claimed(tmp_path: Path) -> None:
    state = LanguageServerState(record=str(tmp_path / "20261031T000000-a.json"), instance_pid=1, instance_start="1.000000")
    # the rival removes the state between this instance reading it and renaming it
    rival = _RivalFirst(1, lambda: LanguageServerStates(["rival"], str(tmp_path)).remove(state))
    states = LanguageServerStates(["rival"], str(tmp_path), rival)
    states.save(state)

    assert states.claim() is None


def test_a_state_file_that_is_gone_or_holds_no_whole_state_loads_as_no_state(tmp_path: Path) -> None:
    states = LanguageServerStates(["unreadable"], str(tmp_path))
    torn = tmp_path / "torn.json"
    torn.write_text('{"record": ')
    unknown = tmp_path / "unknown.json"
    unknown.write_text(json.dumps({"unknown": 1}))

    assert states.load(tmp_path / "gone.json") is None
    assert states.load(torn) is None
    assert states.load(unknown) is None


def test_no_state_is_found_anywhere_before_any_state_of_the_kind_was_saved() -> None:
    assert LanguageServerStates.everywhere() == []
    assert LanguageServerStates.named_records() == set()


def test_a_state_whose_process_ended_while_no_instance_held_it_has_its_outcome_consumed_and_nothing_is_taken_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    states = LanguageServerStates(["ended"], str(tmp_path))
    forgets = states_left_at_forget(monkeypatch, lambda: bool(states.paths()))
    process = supervise.Popen(["/bin/sleep", "300"], call_id="", keep=True, held=True)
    process.kill()
    process.wait()
    states.save(LanguageServerState(record=str(process.record), instance_pid=0, initialize_result={}))

    assert states.take_over() is None

    assert not has_row(process.record)
    assert _left(states) == []
    assert forgets == [False]


def _rowless_state(states: LanguageServerStates | BridgeStates, directory: Path) -> Path:
    """
    :param states: the state files of a command.
    :param directory: a directory no record is in.
    :return: the path of a state saved there, held by an ended instance, naming a record no row has: one whose row a
        write under its root evicted once its process had ended. Its name sorts before any record serena names.
    """
    state_type = LanguageServerState if isinstance(states, LanguageServerStates) else BridgeState
    state = state_type(record=str(directory / "0-rowless.json"), instance_pid=1, instance_start="1.000000")
    states.save(state)  # type: ignore[arg-type]
    return states.path_of(state)  # type: ignore[arg-type]


def test_a_state_whose_record_no_row_has_is_removed_at_take_over_and_nothing_is_taken_over(tmp_path: Path) -> None:
    states = LanguageServerStates(["rowless"], str(tmp_path))
    _rowless_state(states, tmp_path)

    assert states.take_over() is None

    assert states.paths() == []


def test_a_take_over_removes_a_state_whose_record_no_row_has_and_takes_over_the_next(tmp_path: Path) -> None:
    states = LanguageServerStates(["rowless then live"], str(tmp_path))
    process = supervise.Popen(["/bin/sleep", "300"], call_id="", keep=True, held=True)
    live = LanguageServerState(record=str(process.record), instance_pid=0, initialize_result={})
    states.save(live)
    rowless = _rowless_state(states, tmp_path)
    assert states.paths()[0] == rowless

    taken = states.take_over()

    assert taken is not None and taken.record == live.record
    assert states.paths() == [states.path_of(taken)]
    process.kill()
    process.wait()


def test_a_language_server_starts_with_a_state_whose_record_no_row_has_present(tmp_path: Path) -> None:
    server = tmp_path / "server.py"
    server.write_text(SERVER)
    command = [sys.executable, str(server), str(tmp_path / "journal")]
    _rowless_state(LanguageServerStates(command, str(tmp_path)), tmp_path)
    client = StdioLanguageServer(ProcessLaunchInfo(cmd=command, cwd=str(tmp_path)), LanguageServerId.PYTHON, lambda _: logging.INFO)

    client.start()
    try:
        assert client.is_running() and not client.adopted
        assert [path.name for path in LanguageServerStates(command, str(tmp_path)).paths()] == [
            LanguageServerStates(command, str(tmp_path)).path_of(client._state).name  # type: ignore[arg-type]
        ]
    finally:
        # the server is stopped however the test ends, so none outlives it
        client.stop()


def test_a_bridge_starts_with_a_state_whose_record_no_row_has_present(tmp_path: Path) -> None:
    script = tmp_path / "bridge.py"
    script.write_text(BRIDGE)
    command = [sys.executable, str(script)]
    rowless = _rowless_state(BridgeStates(command), tmp_path)
    bridge = StructuralBridge(command, "rowless", "session-a")

    try:
        assert bridge.call("echo", value="one")["value"] == "one"
        assert not rowless.exists()
    finally:
        # the bridge is closed however the test ends, so none outlives it
        bridge.close()


def test_a_client_keeps_the_documents_a_server_holds_as_it_opens_changes_and_closes_them(tmp_path: Path) -> None:
    server = tmp_path / "server.py"
    server.write_text(SERVER)
    journal = tmp_path / "journal"
    command = [sys.executable, str(server), str(journal)]
    client = StdioLanguageServer(ProcessLaunchInfo(cmd=command, cwd=str(tmp_path)), LanguageServerId.PYTHON, lambda _: logging.INFO)
    client._mark_consumed(10)
    client.start()
    try:
        _keeps_the_documents(client, journal)
    finally:
        # the server is stopped however the test ends, so none outlives it
        client.stop()


def _keeps_the_documents(client: StdioLanguageServer, journal: Path) -> None:
    """Opens, changes and closes documents through the client, and checks the state and journal the server keeps."""
    _open_change_and_close(client)

    [state_file] = LanguageServerStates.kind_directory().rglob("*.json")
    documents = json.loads(state_file.read_text())["open_documents"]
    assert sorted(documents) == ["file:///a", "file:///b"]
    assert documents["file:///a"]["version"] == 2 and documents["file:///a"]["digest"] is not None
    assert documents["file:///b"] == {"version": 2, "digest": None}
    methods = [json.loads(line).get("method") for line in journal.read_text().splitlines()]
    assert methods == ["initialize", "initialized", "$/ping"] + ["textDocument/didOpen"] * 3 + [
        "textDocument/didChange",
        "textDocument/didChange",
        "textDocument/didClose",
        "workspace/didChangeConfiguration",
        "shutdown",
    ]


def _open_change_and_close(client: StdioLanguageServer) -> None:
    """Initializes the client's server, then opens three documents, changes two, closes one and shuts the server down."""
    client.send_request("initialize", {})
    client.send_notification("initialized", {})
    client.send_notification("$/ping", None)
    for uri in ("file:///a", "file:///b", "file:///c"):
        client.send_notification("textDocument/didOpen", {"textDocument": {"uri": uri, "version": 1, "languageId": "python", "text": "x"}})
    client.send_notification(
        "textDocument/didChange", {"textDocument": {"uri": "file:///a", "version": 2}, "contentChanges": [{"text": "y"}]}
    )
    part = {"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}}, "text": "z"}
    client.send_notification("textDocument/didChange", {"textDocument": {"uri": "file:///b", "version": 2}, "contentChanges": [part]})
    client.send_notification("textDocument/didClose", {"textDocument": {"uri": "file:///c"}})
    client.send_notification("workspace/didChangeConfiguration", {"settings": {}})
    client.send_request("shutdown", None)


class _InterruptedClient(StdioLanguageServer):
    """A client whose shutdown request is interrupted, as a signal raising in the stopping thread interrupts it."""

    def _send_shutdown_in_thread(self) -> bool:
        raise KeyboardInterrupt


def _stopping(client: StdioLanguageServer, interrupts: list[BaseException]) -> threading.Thread:
    """:return: a started daemon thread stopping the client, which appends to interrupts the interrupt the stop raises."""

    def stop() -> None:
        try:
            client.stop()
        except KeyboardInterrupt as error:
            interrupts.append(error)

    stopper = threading.Thread(target=stop, daemon=True)
    stopper.start()
    return stopper


def test_a_stop_that_is_interrupted_leaves_no_server_running(tmp_path: Path) -> None:
    # a server that reads nothing and writes nothing, so its output readers wait in the kernel until it ends
    launch = ProcessLaunchInfo(cmd=["/bin/sleep", "60"], cwd=str(tmp_path))
    client = _InterruptedClient(launch, LanguageServerId.PYTHON, lambda _: logging.INFO)
    client.start()
    process = client.process
    assert process is not None
    interrupts: list[BaseException] = []

    stopper = _stopping(client, interrupts)
    try:
        stopper.join(5)
        assert not stopper.is_alive(), "the interrupted stop did not return while the server ran"
        assert len(interrupts) == 1
        with pytest.raises(ProcessLookupError):
            os.kill(process.pid, 0)
    finally:
        process.kill()
        stopper.join()


def _left_as_an_ended_instance_leaves_it(bridge: StructuralBridge, command: list[str]) -> supervise.Popen:
    """:return: the bridge's process, its state saved as an ended instance's and its FIFO gone, the bridge released."""
    assert bridge._state is not None and bridge._process is not None
    # the state file this instance holds goes, and the state is saved under the ended instance's name
    BridgeStates(command).path_of(bridge._state).unlink()
    bridge._state.instance_pid, bridge._state.instance_start = 1, "1.000000"
    BridgeStates(command).save(bridge._state)
    bridge._process.record.with_suffix(".in").unlink()
    left = bridge._process
    # its release ends its owner and stops nothing
    bridge.release()
    return left


def test_a_bridge_whose_fifo_is_gone_is_replaced_and_one_deaf_to_its_terminate_signal_is_killed(tmp_path: Path) -> None:
    script = tmp_path / "deaf.py"
    script.write_text(BRIDGE)
    command = [sys.executable, str(script)]
    never_started = StructuralBridge(command, "deaf", "session-a")
    never_started.close()
    first = StructuralBridge(command, "deaf", "session-a")
    pid = first.call("echo", value="one")["pid"]

    # the first bridge left as an ended instance leaves it, its FIFO gone
    left = _left_as_an_ended_instance_leaves_it(first, command)

    second = StructuralBridge(command, "deaf", "session-a")
    try:
        assert second.call("echo", value="two")["pid"] != pid
    finally:
        # the bridge is closed however the test ends, so none outlives it
        second.close()

    assert left.poll() is None
    left.kill()
    left.wait()
    assert list(BridgeStates(command).kind_directory().rglob("*.json")) == []
    assert BridgeState is not None


def _held_server_that_closed_its_stdin(tmp_path: Path) -> tuple[Path, list[str], supervise.Popen]:
    """:return: the FIFO whose line lets the server exit 3, its command, and the live server, stdin closed, an ended instance held."""
    go = tmp_path / "go"
    os.mkfifo(go)
    command = ["/bin/sh", "-c", f'read line; exec 0<&-; echo closed; read _ < "{go}"; exit 3']
    server = supervise.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        call_id="",
        waiting=supervise.Waiting.of("solidlsp.language_server"),
        keep=True,
        held=True,
    )
    assert server.stdin is not None and server.stdout is not None
    server.stdin.write(b"written\n")
    server.stdin.flush()
    assert server.stdout.readline() == b"closed\n"
    server.close_streams()
    states = LanguageServerStates(command, str(tmp_path))
    states.save(LanguageServerState(record=str(server.record), instance_pid=1, instance_start="1.000000", initialize_result={}))
    return go, command, server


class _MarkingWakeup:
    """A kernel wakeup that writes a byte to a pipe each time a wait on it is entered."""

    def __init__(self, wakeup: Any, change: int) -> None:
        self._wakeup = wakeup
        self._change = change

    @property
    def processes_ended(self) -> bool:
        return self._wakeup.processes_ended

    def wait(self, timeout: float | None = None) -> None:
        os.write(self._change, b"w")
        self._wakeup.wait(timeout)

    def release_on(self, descriptor: int) -> None:
        self._wakeup.release_on(descriptor)

    def close(self) -> None:
        self._wakeup.close()


def _marking_client(command: list[str], cwd: Path, change: int) -> StdioLanguageServer:
    """:return: a client of the command whose wakeups each write a byte to the change pipe as a wait on them is entered."""

    def watching(descriptor: int | None, record: Path, processes: supervise.Processes) -> Any:
        return _MarkingWakeup(supervise.Wakeup.watching(descriptor, record, processes), change)

    class Watched(StdioLanguageServer):
        _SEAMS = supervise.Seams(watching=watching)

    return Watched(ProcessLaunchInfo(cmd=command, cwd=str(cwd)), LanguageServerId.PYTHON, lambda _: logging.INFO)


def _starting(client: StdioLanguageServer, raised: list[BaseException], change: int) -> threading.Thread:
    """
    :return: a started thread starting the client, which appends to raised the RuntimeError the start raises and then
        writes a byte to the change pipe.
    """

    def start() -> None:
        try:
            client.start()
        except RuntimeError as e:
            raised.append(e)
        finally:
            os.write(change, b"s")

    starter = threading.Thread(target=start)
    starter.start()
    return starter


def _let_the_server_end(go: Path, starter: threading.Thread, server: supervise.Popen) -> None:
    """Writes the line the server waits for on its go FIFO, then waits for the start to return and the server to end."""
    fd = os.open(go, os.O_RDWR)
    try:
        os.write(fd, b"\n")
        starter.join(60)
        # the server's end, on its exit event, which the client then reports
        server.wait(60)
    finally:
        os.close(fd)


def _join_stderr_readers_started_since(before: set[threading.Thread]) -> None:
    """Waits for every LSP stderr reader not among the threads given to end."""
    for reader in [thread for thread in threading.enumerate() if thread not in before and thread.name.startswith("LSP-stderr-reader")]:
        reader.join(60)


def _reported_end(client: StdioLanguageServer, record: Path, before: set[threading.Thread]) -> tuple[bool, int | None]:
    """
    :return: whether the client runs once it has read the end of the server's stderr, and the server's return code. The
        client is stopped then: a start that returned leaves it holding the ended server and its owner, which its stop
        releases and retires.
    """
    # the client reports the end once its stderr reader, which polls the process, has read the end of the server's stderr
    _join_stderr_readers_started_since(before)
    running = client.is_running()
    returncode = supervise.read_outcome(record).returncode
    client.stop()
    return running, returncode


def test_an_adopted_server_that_ends_before_its_fifo_is_read_is_reported_as_ended(tmp_path: Path) -> None:
    # a live server an ended instance held, which has closed its stdin and so leaves its FIFO no reader
    go, command, server = _held_server_that_closed_its_stdin(tmp_path)

    # the client's wakeups, each marking when a wait is entered with a byte on a pipe; the start marks its own end so too.
    # The pipe stays open: a reader of the client's may enter a wait after the test returns.
    changed, change = os.pipe()
    client = _marking_client(command, tmp_path, change)
    raised: list[BaseException] = []
    before = set(threading.enumerate())
    starter = _starting(client, raised, change)
    # the adoption waits on no reader of the FIFO: finding none, it waits on the server's end; a reader the shell leaves
    # for a moment after the close lets it open the FIFO at once (decision://serena/supervise_reader_wakeup/adopt_nonblocking_open,
    # decision://serena/supervise_reader_wakeup/related_suite_failures_before_redispatch)
    assert _readable(changed, 60), "the client neither waited on the server's end nor started"
    _let_the_server_end(go, starter, server)
    running, returncode = _reported_end(client, server.record, before)

    assert not starter.is_alive()
    assert raised or not running
    assert returncode == 3
    assert raised == [] or (len(raised) == 1 and "terminated immediately with code 3" in str(raised[0]))


def test_a_hold_of_a_state_whose_record_has_no_row_names_this_instance_and_records_no_holder(tmp_path: Path) -> None:
    state = LanguageServerState(record=str(tmp_path / "test" / "process" / "gone.json"), instance_pid=0)

    state.hold()

    assert state.instance_pid == os.getpid() and state.instance_start == supervise.own_start_time()
    assert not has_row(Path(state.record))


_HELD_BY_ANOTHER = {"holder_pid": 1, "holder_start": "1.000000"}
"""Spec fields naming a holder other than this instance, so the supervisor watches a holder a hold may name in its place."""


def test_a_hold_of_a_state_whose_process_names_no_holder_is_refused_as_not_held_and_records_no_holder(tmp_path: Path) -> None:
    # the deploy ended every process the earlier code started with no holder named, so one is an error now
    record = tmp_path / "test" / "process" / "unheld.json"
    write_record(record, {"pid": 0, "start": ""})
    state = LanguageServerState(record=str(record), instance_pid=0)

    with pytest.raises(supervise.NotHeld):
        state.hold()

    assert state.instance_pid == 0
    row = ROW_STATES.of(record)
    assert row is not None and "holder_pid" not in row


def test_a_hold_of_a_state_names_this_instance_the_holder_its_row_holds(tmp_path: Path) -> None:
    record = tmp_path / "test" / "process" / "held.json"
    write_record(record, {"pid": 0, "start": "", **_HELD_BY_ANOTHER})
    state = LanguageServerState(record=str(record), instance_pid=0)

    state.hold()

    held = ROW_STATES.of(record)
    assert held is not None and (held["holder_pid"], held["holder_start"]) == (os.getpid(), supervise.own_start_time())
    assert (state.instance_pid, state.instance_start) == (os.getpid(), supervise.own_start_time())


class _StartedAt(supervise.Processes):
    """
    Start-time reads in which this process started at the start given, as another instance would have, and which a gate
    holds, when one is given, until the test lets the read go on.
    """

    def __init__(self, start: str, arrived: _Gate | None = None, go: _Gate | None = None) -> None:
        super().__init__()
        self._start, self._arrived, self._go = start, arrived, go

    def start_time(self, pid: int) -> str | None:
        if pid != os.getpid():
            return supervise.PROCESSES.start_time(pid)
        if self._arrived is not None and self._go is not None:
            self._arrived.open()
            self._go.wait()
        return self._start


def test_after_a_contested_take_over_the_row_names_the_instance_whose_claim_won(tmp_path: Path) -> None:
    # two instances, told apart by the start each reads for itself, claim a dead instance's state: the second has loaded
    # the state before the first renames its file, and goes on only once the first has taken the process over
    record = tmp_path / "test" / "process" / "contested.json"
    write_record(record, {"pid": 0, "start": "", **_HELD_BY_ANOTHER})
    ended = subprocess.Popen(["/bin/sleep", "60"])
    LanguageServerStates(["contested"], str(tmp_path)).save(
        LanguageServerState(record=str(record), instance_pid=ended.pid, instance_start="dead")
    )
    arrived, go, lost = _Gate(), _Gate(), []
    loser = threading.Thread(
        target=lambda: lost.append(LanguageServerStates(["contested"], str(tmp_path), _StartedAt("2.000000", arrived, go)).claim())
    )
    loser.start()
    arrived.wait()
    won = LanguageServerStates(["contested"], str(tmp_path), _StartedAt("1.000000")).claim()
    go.open()
    loser.join(10)
    ended.kill()
    ended.wait()

    assert won is not None and lost == [None]
    held = ROW_STATES.of(record)
    assert held is not None and (held["holder_pid"], held["holder_start"]) == (os.getpid(), "1.000000")


def _refused_hold(service: RecordService, record: Path | str, pid: int, start: str) -> None:
    """A hold the record service's program refuses."""
    raise OSError(errno.EIO, "the program could not record the holder")


def test_a_take_over_whose_holder_the_service_cannot_record_raises_and_leaves_the_state_its_ended_holder_s(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ended = subprocess.Popen(["/bin/sleep", "60"])  # a live pid the state names with another start, as a reused pid
    states = LanguageServerStates(["refused hold"], str(tmp_path))
    record = tmp_path / "test" / "process" / "refused.json"
    write_record(record, {"pid": 0, "start": "", **_HELD_BY_ANOTHER})
    states.save(LanguageServerState(record=str(record), instance_pid=ended.pid, instance_start="dead"))
    monkeypatch.setattr(RecordService, "hold", _refused_hold)
    try:
        with pytest.raises(OSError):
            states.claim()
    finally:
        ended.kill()
        ended.wait()

    # the state is not this instance's: a later instance, whose hold may be recorded, takes it over
    assert [path.name for path in states.paths()] == [f"refused@{ended.pid}@dead.json"]


def _rowed(root: Path, identifier: str) -> Path:
    """:return: the record path of a row written under the root, which the test forgets at its end."""
    record = root / supervise.OWNER / "process" / f"{identifier}.json"
    write_record(record, {"pid": 0, "start": ""})
    return record


def test_a_new_state_at_the_bound_is_refused_and_a_state_naming_no_row_is_left_to_its_claim(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ls_survival, "KEPT_ENTRIES_BOUND", 4)
    rowed = _rowed(root, "rowed")
    kept, rowless, new = (LanguageServerStates([name], str(tmp_path)) for name in ("kept", "rowless", "new"))
    kept.save(LanguageServerState(record=str(rowed), instance_pid=0))
    rowless.save(LanguageServerState(record=str(root / "rowless.json"), instance_pid=0))

    with pytest.raises(OSError) as refused:
        new.save(LanguageServerState(record=str(root / "new.json"), instance_pid=0))

    # no walk of the kind's states makes room: the state naming no row is removed when an instance claims it
    assert refused.value.errno == errno.ENOSPC
    assert new.paths() == [] and len(kept.paths()) == 1 and len(rowless.paths()) == 1
    SERVICE.forget(rowed)


def test_the_command_directory_is_removed_with_its_last_state_and_kept_while_it_holds_one(tmp_path: Path) -> None:
    states = LanguageServerStates(["emptied"], str(tmp_path))
    first, second = (LanguageServerState(record=str(tmp_path / f"{name}.json"), instance_pid=0) for name in ("first", "second"))
    states.save(first)
    states.save(second)

    states.remove(first)
    kept = states._directory.is_dir()
    states.remove(second)

    assert kept
    assert not states._directory.exists()


def test_the_command_directory_is_removed_once_the_watcher_consumes_its_last_state(tmp_path: Path) -> None:
    states, state, process = _held(tmp_path)
    wait = _HeldWait()
    holdings = Holdings(wait)
    holdings.hold(states, state)
    watcher = _watcher(state)
    assert watcher is not None
    wait.await_entered()
    process.kill()
    process.wait()

    wait.release()
    watcher.join(60)

    assert not watcher.is_alive()
    assert not has_row(process.record)
    assert not states._directory.exists()


def test_the_command_directory_is_removed_once_a_first_use_consumes_its_last_state(tmp_path: Path) -> None:
    states, state, process = _held(tmp_path)
    wait = _HeldWait()
    holdings = Holdings(wait)
    holdings.hold(states, state)
    watcher = _watcher(state)
    assert watcher is not None
    wait.await_entered()
    process.kill()
    process.wait()

    # the first use's rename wins while the watcher is held in its wait; it finds the process ended and consumes it
    taken = holdings.take(states)
    wait.release()
    watcher.join(60)

    assert taken is None
    assert not has_row(process.record)
    assert not states._directory.exists()


def test_a_new_state_at_the_bound_with_every_entry_naming_a_row_is_refused_and_a_rewrite_is_not(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ls_survival, "KEPT_ENTRIES_BOUND", 2)
    rowed = _rowed(root, "rowed")
    kept, new = LanguageServerStates(["kept"], str(tmp_path)), LanguageServerStates(["new"], str(tmp_path))
    state = LanguageServerState(record=str(rowed), instance_pid=0)
    kept.save(state)

    with pytest.raises(OSError) as refused:
        new.save(LanguageServerState(record=str(root / "new.json"), instance_pid=0))
    kept.save(state)

    assert refused.value.errno == errno.ENOSPC
    assert new.paths() == [] and len(kept.paths()) == 1
    SERVICE.forget(rowed)


def test_a_state_whose_command_directory_another_removal_removes_is_written_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    states = LanguageServerStates(["raced"], str(tmp_path))
    write_text = Path.write_text
    raced: list[Path] = []

    def removed_first(path: Path, text: str) -> int:
        if not raced:
            raced.append(path)
            path.parent.rmdir()
        return write_text(path, text)

    monkeypatch.setattr(Path, "write_text", removed_first)
    states.save(LanguageServerState(record=str(tmp_path / "raced.json"), instance_pid=0))

    assert len(raced) == 1 and len(states.paths()) == 1


def test_a_state_whose_write_fails_is_refused_and_leaves_no_command_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    states = LanguageServerStates(["full"], str(tmp_path))
    write_text = Path.write_text

    def full(path: Path, text: str) -> int:
        write_text(path, "")
        raise OSError(errno.ENOSPC, "no space left on the device")

    monkeypatch.setattr(Path, "write_text", full)
    with pytest.raises(OSError) as refused:
        states.save(LanguageServerState(record=str(tmp_path / "full.json"), instance_pid=0))

    assert refused.value.errno == errno.ENOSPC
    assert list(LanguageServerStates.kind_directory().iterdir()) == []


def test_a_state_whose_command_directory_is_removed_under_each_attempt_is_refused_and_one_raced_fewer_times_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    states = LanguageServerStates(["raced"], str(tmp_path))
    write_text = Path.write_text
    raced: list[Path] = []

    def removed_before(path: Path, text: str) -> int:
        if len(raced) < ls_survival.SAVE_ATTEMPTS:
            raced.append(path)
            path.parent.rmdir()
        return write_text(path, text)

    monkeypatch.setattr(Path, "write_text", removed_before)
    with pytest.raises(OSError) as refused:
        states.save(LanguageServerState(record=str(tmp_path / "raced.json"), instance_pid=0))
    assert refused.value.errno == errno.EAGAIN and len(raced) == ls_survival.SAVE_ATTEMPTS and states.paths() == []
    states.save(LanguageServerState(record=str(tmp_path / "raced.json"), instance_pid=0))
    assert len(states.paths()) == 1

"""
The routes of :mod:`solidlsp.util.supervise.record` no other test takes, each against the real brain-supervise program named
by BRAIN_SUPERVISE: a record's release, stop and signal, its loads and closes, its listing, what waits on it, and the reclaim of
a stream file's consumed blocks.
"""

import contextlib
import ctypes
import dataclasses
import errno
import logging
import os
import select
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psutil
import pytest

from solidlsp.ls_survival import KeptState
from solidlsp.util import supervise
from solidlsp.util.supervise import record as record_module
from solidlsp.util.supervise.service import SERVICE, RecordService, RecordStops
from test.solidlsp.util.supervise_routes.support import (
    ROW_STATES,
    _await_zombie,
    _BlockingStarts,
    _closing,
    _CountedStarts,
    _ExitObserver,
    _naming,
    _open_descriptors,
    _readable,
    _Signalling,
    _SilentChild,
    _Trace,
    _TracedStarts,
    _waited,
    has_row,
    write_record,
)

pytestmark = pytest.mark.skipif(not os.environ.get(supervise.PROGRAM_ENV), reason="BRAIN_SUPERVISE names no program")

_PUNCH_HOLE_KEEPING_SIZE = 3
"""FALLOC_FL_PUNCH_HOLE (2) with FALLOC_FL_KEEP_SIZE (1), from <linux/falloc.h>."""


def _timed_stop(process: supervise.Popen, stop: Callable[[], supervise.Outcome]) -> tuple[float | None, list[Any], list[bool]]:
    """
    Stops a process on a thread of its own, and kills its group when the stop did not return with the end recorded.

    :return: how long the stop took, or None when it had not returned within a minute, what it returned or raised, and
        whether the record held the end once it returned.
    """
    recorded: list[bool] = []

    def stopping() -> supervise.Outcome:
        outcome = stop()
        recorded.append("ended_at" in SERVICE.show(process.record))
        return outcome

    took, outcomes = _waited(stopping, 60)
    if recorded != [True]:
        # a stop that failed may leave the process running, whose exit the observers wait on
        with contextlib.suppress(OSError):
            os.killpg(process.pid, signal.SIGKILL)
    return took, outcomes, recorded


def _bounded_stop(process: supervise.Popen, stop: Callable[[], supervise.Outcome], trace: _Trace) -> supervise.Outcome:
    """
    Stops a process, and checks that it exits within 1.0 s of the stop, as an observer outside this process sees its exit,
    and that the stop returns once the record holds the end
    (decision://serena/supervise_reader_wakeup/grace_bound_all_stop_tests).

    :param process: the process, whose pid the record names.
    :param stop: stops it.
    :param trace: what the checks' messages hold, with the times of the process's and its supervisor's exits.
    :return: the stop's outcome.
    """
    child = _ExitObserver(process.pid)
    supervisor = _ExitObserver(SERVICE.show(process.record)["supervisor_pid"])
    stopped = time.monotonic()
    took, outcomes, recorded = _timed_stop(process, stop)
    exited, supervisor_exited = child.exited_at() - stopped, supervisor.exited_at() - stopped
    ended_at = SERVICE.show(process.record).get("ended_at")
    trace.mark(
        f"process exited {exited:.3f} s after the stop, its supervisor {supervisor_exited:.3f} s, the record's end {ended_at}, "
        f"stop returned after {took} s with {outcomes!r}"
    )
    assert exited <= 1.0, f"the process had not exited within 1.0 s of the stop: {trace}"
    assert took is not None and recorded == [True], f"the stop did not return once the record held the end: {trace}"
    return outcomes[0]


def _grace(deaf: bool, exit_bound: float) -> float:
    """
    :param deaf: whether the process ignores its terminate signal, so that only its kill signal ends it.
    :param exit_bound: the time within which the test bounds the process's exit.
    :return: the grace of the stop: 0.2 s for a deaf process, whose kill the grace times; for one that ends on its terminate
        signal, the exit bound, so how long the kernel takes to end it decides nothing
        (decision://serena/supervise_reader_wakeup/grace_bound_measures_the_stop_not_the_kernel).
    """
    return 0.2 if deaf else exit_bound


def _graced_stop(process: supervise.Popen, stop: Callable[[], supervise.Outcome], trace: _Trace) -> supervise.Outcome:
    """
    Stops a process, and checks that the stop sends its last signal within 1.0 s of the stop, that the process exits
    within a 5.0 s liveness deadline, as an observer outside this process sees its exit, and that the stop returns once
    the record holds the end. The grace bound is of the stop's own signals, the kernel's teardown after them being no
    step of the stop's (decision://serena/supervise_reader_wakeup/grace_bound_measures_the_stop_not_the_kernel).

    :param process: the process, whose pid the record names.
    :param stop: stops it, sending its signals through the trace's kill.
    :param trace: what the checks' messages hold, and the times of the signals the stop sent.
    :return: the stop's outcome.
    """
    child = _ExitObserver(process.pid)
    stopped = time.monotonic()
    took, outcomes, recorded = _timed_stop(process, stop)
    exited = child.exited_at() - stopped
    signalled = trace.sent[-1] - stopped if trace.sent else None
    trace.mark(f"last signal sent {signalled} s after the stop, process exited {exited:.3f} s after, stop returned after {took} s")
    assert signalled is not None and signalled <= 1.0, f"the stop's last signal was not sent within 1.0 s of the stop: {trace}"
    assert exited <= 5.0, f"the process had not exited within 5.0 s of the stop: {trace}"
    assert took is not None and recorded == [True], f"the stop did not return once the record held the end: {trace}"
    return outcomes[0]


def _traced_reads(trace: _Trace) -> tuple[Any, supervise.Processes]:
    """:return: the kernel's wakeup factory and reader of start times, each marking its waits and reads on the trace."""
    return trace.watching(supervise.Wakeup.watching), _TracedStarts(supervise.PROCESSES, trace)


def test_a_release_of_a_running_process_ends_it_and_its_supervisor_before_removing_its_record() -> None:
    process = supervise.Popen(["/bin/sleep", "300"], keep=True)
    fields = SERVICE.show(process.record)
    # the exits watched from before the release. The kernel posts an exit to each watcher in turn, so the release, woken
    # by its own, can return before the test's arrives; the release returning early is pinned by the tests that hold the
    # supervisor stopped (decision://serena/supervise_reader_wakeup/plain_release_test_bounded_exit_oracle)
    exits = [_ExitWatch(fields["pid"]), _ExitWatch(fields["supervisor_pid"])]

    process.release()

    record_gone = not has_row(process.record)
    exited = [watch.exited(0.5) for watch in exits]
    for watch in exits:
        watch.close()
    assert record_gone
    assert exited == [True, True]


class _RefusedRead(supervise.Processes):
    """
    The reader of processes a test hands supervise, refusing one read of a given process once the test names the
    process: a read made inside a wakeup's wait, or one made outside every wait. The read of the process's stat fails
    with EIO where start times are read from /proc, and psutil's view of the process raises
    :class:`psutil.AccessDenied` elsewhere; every other read is the kernel's own.
    """

    def __init__(self, inside_wait: bool) -> None:
        """
        :param inside_wait: whether the read refused is one made inside a wakeup's wait, or one made outside every wait.
        """
        super().__init__(process=self._refusing_process, read_stat=self._refusing_read)
        self.pid = 0
        self.spent = False
        self.waiting = False
        self._inside_wait = inside_wait

    def _refuses(self) -> bool:
        """:return: whether this read is the one refused, which it then spends."""
        if self.waiting == self._inside_wait and not self.spent:
            self.spent = True
            return True
        return False

    def _refusing_process(self, pid: int) -> psutil.Process:
        if pid == self.pid and self._refuses():
            raise psutil.AccessDenied(pid)
        return psutil.Process(pid)

    def _refusing_read(self, path: Path) -> str:
        if str(path) == f"/proc/{self.pid}/stat" and self._refuses():
            raise OSError(errno.EIO, "refused by the test", str(path))
        return path.read_text()


class _MarkingWaits:
    """A wakeup that marks, on the read it may have refused, when supervise is inside its wait; it delegates the rest."""

    def __init__(self, wakeup: Any, refused: _RefusedRead) -> None:
        self._wakeup = wakeup
        self._refused = refused

    @property
    def processes_ended(self) -> bool:
        return self._wakeup.processes_ended

    def wait(self, timeout: float | None = None) -> None:
        self._refused.waiting = True
        try:
            self._wakeup.wait(timeout)
        finally:
            self._refused.waiting = False

    def release_on(self, descriptor: int) -> None:
        self._wakeup.release_on(descriptor)

    def close(self) -> None:
        self._wakeup.close()


@dataclass
class _Ending:
    """How an end of a supervised process went, whose supervisor outlived the process and had one read of it refused."""

    refused: bool
    """whether the read was refused, so the end met the refusal."""
    returned_while_the_supervisor_ran: bool
    """whether the end returned while the supervisor still ran."""
    returned: bool
    """whether the end returned once the supervisor was let on."""
    supervisor_exited_at_return: bool
    """whether the kernel reported the supervisor ended, by either of its reports, by the time the end returned."""
    record: Path
    """the process's record."""
    raised: list[BaseException]
    """what the end raised."""


class _ExitWatch:
    """
    The exit of one live process, watched on a descriptor of the test's own: its NOTE_EXIT on a kqueue where the kernel
    has kqueue, and its pidfd elsewhere.
    """

    def __init__(self, pid: int) -> None:
        """
        :param pid: the process, which must be live: a gone one refuses the watch.
        """
        self._pid = pid
        self._queue: Any = None
        self._pidfd: int | None = None
        if hasattr(select, "kqueue"):
            self._queue = select.kqueue()
            self._queue.control(
                [
                    select.kevent(
                        pid, filter=select.KQ_FILTER_PROC, flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT, fflags=select.KQ_NOTE_EXIT
                    )
                ],
                0,
            )
        else:
            self._pidfd = os.pidfd_open(pid)

    def ended(self, start: str) -> bool:
        """
        :param start: the process's start time, as :func:`supervise.start_time` gives it.
        :return: whether the kernel reports the process ended by either of its two reports, which come in no set order:
            its exit event delivered, or a read finding it gone or a zombie. A process still running has neither.
        """
        return self.exited(0) or not supervise.alive(self._pid, start)

    def exited(self, timeout: float) -> bool:
        """
        :param timeout: the longest to wait for the exit, in seconds; 0 asks whether it has happened already.
        :return: whether the process has exited.
        """
        if self._queue is not None:
            return bool(self._queue.control(None, 1, timeout))
        return bool(select.select([self._pidfd], [], [], timeout)[0])

    def close(self) -> None:
        if self._queue is not None:
            self._queue.close()
        if self._pidfd is not None:
            os.close(self._pidfd)


def _kill_and_await_exit(pid: int) -> None:
    """
    Kills a process and returns once it has exited: it is then a zombie its stopped parent has not reaped.

    :param pid: the process.
    """
    watch = _ExitWatch(pid)
    try:
        os.kill(pid, signal.SIGKILL)
        assert watch.exited(10), f"process {pid} did not exit"
    finally:
        watch.close()


def _end_with_one_refused_read(inside_wait: bool, end: Callable[[supervise.Popen, Any, supervise.Processes], object]) -> _Ending:
    """
    Ends a supervised process whose supervisor outlives it, held stopped until the end either returns or waits, while
    one read of the supervisor is refused (decision://serena/supervise_reader_wakeup/failed_liveness_read_is_never_an_end).

    :param inside_wait: whether the read refused is one made inside the end's wait, or one made outside every wait.
    :param end: ends the process, given it, the wakeup factory its waits are to use and the reader of processes.
    :return: how the end went.
    """
    return _OneRefusedRead(inside_wait, end).run()


class _OneRefusedRead:
    """The end of a supervised process whose supervisor outlives it, while one read of the supervisor is refused."""

    def __init__(self, inside_wait: bool, end: Callable[[supervise.Popen, Any, supervise.Processes], object]) -> None:
        """
        Starts the process, its waits made through this end's wakeup factory and its processes read by the refusing reader.

        :param inside_wait: whether the read refused is one made inside the end's wait, or one made outside every wait.
        :param end: ends the process, given it, the wakeup factory its waits are to use and the reader of processes.
        """
        self.refused = _RefusedRead(inside_wait)
        self._end = end
        self._waits: list[_Signalling] = []
        self._returned: list[bool] = []
        self._raised: list[BaseException] = []
        self._exited_at_return: list[bool] = []
        # the hand-off from the ending thread: a byte for each wait made, and one once the end returns
        self._changed, self._change = os.pipe()
        self._process = supervise.Popen(
            ["/bin/sleep", "300"], keep=True, seams=supervise.Seams(watching=self.watching, processes=self.refused)
        )
        self._fields = SERVICE.show(self._process.record)
        self._made = len(self._waits)
        # the bytes of the waits the start made are read, so the next byte is the end's own
        os.read(self._changed, self._made)

    def watching(self, descriptor: int | None, record: Path, processes: supervise.Processes) -> Any:
        """The wakeup factory of the process's waits: each wakeup marks its waits on the refusing reader and signals them."""
        wakeup = _Signalling(_MarkingWaits(supervise.Wakeup.watching(descriptor, record, processes), self.refused))
        self._waits.append(wakeup)
        os.write(self._change, b"w")
        return wakeup

    def run(self) -> _Ending:
        """:return: how the end went."""
        supervisor = self._fields["supervisor_pid"]
        # the supervisor's exit, watched by the test while the supervisor lives, so that at the end's return either of the
        # kernel's reports of its end shows exactly when it ended before then
        exits = _ExitWatch(supervisor)
        ender, returned_while_the_supervisor_ran = self._end_while_held(supervisor, exits)
        ender.join(10)
        exits.close()
        self._close_hand_off_once_returned(ender)
        supervisor_exited_at_return = self._exited_at_return == [True]
        if not supervisor_exited_at_return:
            with contextlib.suppress(ProcessLookupError):
                os.kill(supervisor, signal.SIGKILL)
        return _Ending(
            self.refused.spent,
            returned_while_the_supervisor_ran,
            not ender.is_alive(),
            supervisor_exited_at_return,
            self._process.record,
            self._raised,
        )

    def _end_while_held(self, supervisor: int, exits: _ExitWatch) -> tuple[threading.Thread, bool]:
        """
        :return: the thread ending the process, started once the process exited while its supervisor is held stopped,
            and whether the end returned before the supervisor was let on, once the end returned or waits.
        """
        # the supervisor held stopped, so it outlives the process it supervises, which has exited, until the test lets it on
        os.kill(supervisor, signal.SIGSTOP)
        try:
            _kill_and_await_exit(self._fields["pid"])
            self.refused.pid = supervisor
            ender = threading.Thread(target=self._ending, args=(exits,), daemon=True)
            ender.start()
            assert _readable(self._changed, 60)
            waiting = self._waits[self._made] if len(self._waits) > self._made else None
            if waiting is not None:
                waiting.await_blocked()
            return ender, bool(self._returned)
        finally:
            os.kill(supervisor, signal.SIGCONT)

    def _ending(self, exits: _ExitWatch) -> None:
        """Ends the process, keeping what the end raised or whether the supervisor had ended at its return, then signals the return."""
        try:
            self._end(self._process, self.watching, self.refused)
            self._exited_at_return.append(exits.ended(self._fields["supervisor_start"]))
        except BaseException as error:
            self._raised.append(error)
        finally:
            self._returned.append(True)
            for wakeup in self._waits[self._made :]:
                wakeup.finish()
            os.write(self._change, b"r")

    def _close_hand_off_once_returned(self, ender: threading.Thread) -> None:
        """Closes the hand-off pipe when the ending thread has returned."""
        # an ending thread still running may yet write its byte, so the pipe is closed only once it has returned
        if not ender.is_alive():
            os.close(self._changed)
            os.close(self._change)


@pytest.mark.skipif(not (hasattr(select, "kqueue") or hasattr(os, "pidfd_open")), reason="the test watches the exit on kqueue or a pidfd")
def test_a_release_whose_first_read_of_the_live_supervisor_is_refused_waits_for_the_supervisor_before_removing_its_record() -> None:
    # the release's wait reads no liveness, so the read refused is the one made as the record is first read, which leaves
    # the supervisor unknown and so live (decision://serena/supervise_reader_wakeup/deadline_wait_reads_no_liveness)
    ending = _end_with_one_refused_read(False, lambda process, watching, processes: process.release())

    assert ending.raised == []
    assert not ending.returned_while_the_supervisor_ran
    assert ending.returned and ending.supervisor_exited_at_return
    assert not has_row(ending.record)
    assert ending.refused


@pytest.mark.skipif(not (hasattr(select, "kqueue") or hasattr(os, "pidfd_open")), reason="the test watches the exit on kqueue or a pidfd")
def test_a_stop_whose_check_of_its_end_has_a_read_of_the_live_supervisor_refused_returns_once_the_supervisor_has_ended() -> None:
    ending = _end_with_one_refused_read(
        False,
        lambda process, watching, processes: _closing(supervise.Record.load(process.record, watching, processes), supervise.Record.stop),
    )

    assert ending.raised == []
    assert not ending.returned_while_the_supervisor_ran
    assert ending.returned and ending.supervisor_exited_at_return
    assert ending.refused


def test_a_recorder_of_this_instance_whose_read_of_its_start_time_is_refused_raises_and_records_nothing(tmp_path: Path) -> None:
    # a start time recorded as none would name no process, so this live instance would pass for one that ended
    # (decision://serena/supervise_reader_wakeup/liveness_unknown_corner_and_recorders)
    refused = _RefusedRead(False)
    refused.pid = os.getpid()
    with pytest.raises(OSError):
        supervise.Waiting.of("test", processes=refused)
    waiting_refused = refused.spent

    refused.spent = False
    state = KeptState(record=str(tmp_path / "test" / "process" / "process.json"), instance_pid=0)
    with pytest.raises(OSError):
        state.hold(refused)

    assert waiting_refused and refused.spent
    assert (state.instance_pid, state.instance_start) == (0, "")


def test_a_release_of_an_ended_process_removes_its_record() -> None:
    process = supervise.Popen(["/bin/sh", "-c", "exit 3"], keep=True)
    assert process.wait() == 3

    process.release()

    assert not has_row(process.record)


def test_a_release_whose_record_is_already_gone_removes_its_streams() -> None:
    process = supervise.Popen(["/bin/sh", "-c", "exit 0"], stdout=subprocess.PIPE, keep=True)
    assert process.wait() == 0
    stdout = process.record.with_suffix(".out")
    SERVICE.forget(process.record)

    process.release()
    process.close_streams()

    assert not stdout.exists()


def test_a_wait_on_a_process_whose_release_removed_its_record_returns_the_end_the_release_read() -> None:
    # the release stops the process through a record of its own and keeps the end it read before it removes the record
    process = supervise.Popen(["/bin/sleep", "300"], keep=True)
    process.release()

    took, outcome = _waited(process.wait, 5)

    assert took is not None and outcome == [-signal.SIGTERM]


def test_a_signal_to_a_process_that_has_ended_is_not_sent() -> None:
    process = supervise.Popen(["/bin/sh", "-c", "exit 5"], keep=True)
    assert process.wait() == 5

    process.terminate()

    assert process.poll() == 5
    process.release()


def test_a_reclaim_of_less_than_a_block_frees_nothing_and_one_a_device_refuses_leaves_it(tmp_path: Path) -> None:
    stream = tmp_path / "stream"
    stream.write_bytes(b"x" * 100)

    supervise.reclaim(stream, 99)
    supervise.reclaim(os.devnull, 1 << 22)

    assert stream.read_bytes() == b"x" * 100


def test_on_linux_a_reclaim_punches_out_the_whole_blocks_and_a_refusal_leaves_the_file(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # the kernel's call stands in, since this host has no fallocate: what is asserted is the call serena makes of it
    stream = tmp_path / "stream"
    stream.write_bytes(b"x" * 100)
    block = os.statvfs(stream).f_frsize
    calls: list[tuple[int, int, int]] = []
    answers = [0, -1]

    class Libc:
        def fallocate(self, _fd: int, mode: int, offset: ctypes.c_int64, length: ctypes.c_int64) -> int:
            calls.append((mode, offset.value, length.value))
            return answers.pop(0)

    with caplog.at_level(logging.DEBUG, logger=supervise.__name__):
        supervise.reclaim(stream, block * 2 + 5, "linux", Libc)
        assert "Could not free" not in caplog.text
        supervise.reclaim(stream, block, "linux", Libc)

    assert calls == [(_PUNCH_HOLE_KEEPING_SIZE, 0, block * 2), (_PUNCH_HOLE_KEEPING_SIZE, 0, block)]
    assert "Could not free the consumed prefix" in caplog.text
    assert stream.read_bytes() == b"x" * 100


def _freed(stream: Path, length: int, platform: str, libc: Callable[[], Any]) -> bytes:
    """:return: the stream's bytes once _free_prefix has freed its first length bytes as the platform does."""
    fd = os.open(stream, os.O_WRONLY)
    try:
        record_module._free_prefix(fd, length, platform, libc)
    finally:
        os.close(fd)
    return stream.read_bytes()


@pytest.mark.skipif(sys.platform != "darwin", reason="the hole is punched by macOS's fcntl")
def test_on_macos_freeing_a_prefix_punches_out_its_blocks_and_keeps_the_rest(tmp_path: Path) -> None:
    stream = tmp_path / "stream"
    block = os.statvfs(tmp_path).f_frsize
    stream.write_bytes(b"x" * (block * 3))

    assert _freed(stream, block * 2, "darwin", record_module._load_libc) == b"\0" * (block * 2) + b"x" * block


def test_on_linux_freeing_a_prefix_has_fallocate_punch_it_out(tmp_path: Path) -> None:
    # the kernel's call stands in, since this host need have no fallocate: what is asserted is the call serena makes of it
    stream = tmp_path / "stream"
    stream.write_bytes(b"x" * 8192)
    calls: list[tuple[int, int, int]] = []

    class Libc:
        def fallocate(self, _fd: int, mode: int, offset: ctypes.c_int64, length: ctypes.c_int64) -> int:
            calls.append((mode, offset.value, length.value))
            return 0

    _freed(stream, 4096, "linux", Libc)

    assert calls == [(_PUNCH_HOLE_KEEPING_SIZE, 0, 4096)]


def test_on_a_platform_with_no_call_that_frees_blocks_freeing_a_prefix_leaves_the_file(tmp_path: Path) -> None:
    stream = tmp_path / "stream"
    stream.write_bytes(b"x" * 8192)

    def no_libc() -> Any:
        raise AssertionError("a platform with no call that frees blocks loads no C library")

    assert _freed(stream, 4096, "win32", no_libc) == b"x" * 8192


def test_a_group_kill_signals_the_group_it_names() -> None:
    leader = subprocess.Popen(["/bin/sleep", "300"], start_new_session=True)
    try:
        record_module._killpg(leader.pid, signal.SIGTERM)

        assert leader.wait(timeout=10) == -signal.SIGTERM
    finally:
        if leader.poll() is None:
            leader.kill()
            leader.wait()


def test_the_records_leave_out_one_whose_outcome_is_consumed() -> None:
    process = supervise.Popen(["/bin/sleep", "300"], waiting=supervise.Waiting.of("test"), keep=True)
    consumed = process.record.parent / "consumed.json"
    write_record(consumed, {**SERVICE.show(process.record), "consumed": True})

    listed = supervise.records()
    for record in listed:
        record.close()
    found = [record.path for record in listed]

    SERVICE.forget(consumed)
    assert found == [process.record]


def test_a_stream_that_is_gone_or_no_file_reads_as_nothing_and_a_record_that_is_gone_holds_an_end(tmp_path: Path) -> None:
    record = supervise.Record(tmp_path / "gone.json", "", supervise.Waiting(), "", str(tmp_path / "gone.err"))

    assert record.read(record.stdout) == b""
    assert record.read(record.stderr) == b""
    assert record.outcome() == supervise.Outcome(True, -1)
    assert record.wait() == supervise.Outcome(True, -1)


def test_waiting_fields_that_describe_nothing_are_nothing_waiting() -> None:
    assert supervise.Waiting.from_fields(None) == supervise.Waiting()


def test_a_stop_ends_a_process_by_its_terminate_signal() -> None:
    process = supervise.Popen(["/bin/sleep", "300"], keep=True)

    with supervise.Record.load(process.record) as record:
        outcome = record.stop()

    assert outcome.ended and outcome.returncode == -signal.SIGTERM


def test_a_stop_kills_a_process_deaf_to_its_terminate_signal() -> None:
    process = supervise.Popen(["/bin/sh", "-c", "trap '' TERM; echo ready; exec sleep 300"], stdout=subprocess.PIPE, keep=True)
    assert process.stdout is not None
    assert process.stdout.readline() == b"ready\n"

    # a short grace period on the terminate signal, so the kill comes within the test's second
    with process, supervise.Record.load(process.record) as record:
        outcome = record.stop(stop_seconds=0.2)

    assert outcome.ended and outcome.returncode == -signal.SIGKILL


def _traced_stop(record: supervise.Record, trace: _Trace, stop_seconds: float) -> Callable[[], supervise.Outcome]:
    """:return: a stop of the record with the grace given, marking on the trace its call and its return."""

    def stop() -> supervise.Outcome:
        trace.mark(f"stop called, grace {stop_seconds} s")
        outcome = record.stop(stop_seconds=stop_seconds)
        trace.mark(f"stop returned {outcome}")
        return outcome

    return stop


def test_a_stop_whose_start_time_reads_block_kills_a_process_deaf_to_its_terminate_signal_once_its_grace_passes() -> None:
    process = supervise.Popen(["/bin/sh", "-c", "trap '' TERM; echo ready; exec sleep 300"], stdout=subprocess.PIPE, keep=True)
    assert process.stdout is not None
    assert process.stdout.readline() == b"ready\n"
    starts = _BlockingStarts()
    trace = _Trace()
    record = supervise.Record.load(
        process.record, watching=trace.watching(supervise.Wakeup.watching), processes=_TracedStarts(starts, trace), kill=trace.kill
    )
    # every start-time read from here on blocks: the grace ends on the kernel's events and its deadline alone
    # (decision://serena/supervise_reader_wakeup/deadline_wait_reads_no_liveness)
    starts.armed = True

    try:
        outcome = _bounded_stop(process, _traced_stop(record, trace, 0.2), trace)
    finally:
        starts.release()
        process.close_streams()
        record.close()

    assert outcome.ended and outcome.returncode == -signal.SIGKILL


class _BlockingStops:
    """Stops through the record service that block until the held pipe is readable, marking on the trace each ask and return."""

    def __init__(self, trace: _Trace, held: int) -> None:
        self._trace, self._held = trace, held

    def stop(self, record: Path | str, signal_number: int) -> None:
        self._trace.mark(f"program stop asked: {signal.Signals(signal_number).name}")
        # a stop through the program blocks until the test releases it, as a slow answer of it does
        os.read(self._held, 1)
        SERVICE.stop(record, signal_number)
        self._trace.mark("program stop returned")


def _traced_record(process: supervise.Popen, trace: _Trace, stopping: RecordStops) -> supervise.Record:
    """:return: the process's record, its wakeups and signals marked on the trace and its stops through the program made by stopping."""
    return supervise.Record(
        process.record,
        "",
        supervise.Waiting(),
        "",
        "",
        watching=trace.watching(supervise.Wakeup.watching),
        stopping=stopping,
        kill=trace.kill,
    )


@pytest.mark.parametrize("deaf", [False, True], ids=["ended by SIGTERM", "killed by SIGKILL"])
def test_a_stop_whose_signalling_program_blocks_meets_its_grace_bound(deaf: bool) -> None:
    # the signal reaches the process however slow a stop through the brain-supervise program is
    # (decision://serena/supervise_reader_wakeup/stop_signal_in_process_and_exit_bound_observer); the grace bound is of
    # a record whose pid was known at its first read, here the stop's own
    # (decision://serena/supervise_reader_wakeup/stop_signal_first_read_exit_handle)
    script = "trap '' TERM; echo ready; exec sleep 300" if deaf else "echo ready; exec sleep 300"
    process = supervise.Popen(["/bin/sh", "-c", script], stdout=subprocess.PIPE, keep=True)
    assert process.stdout is not None
    assert process.stdout.readline() == b"ready\n"
    trace = _Trace()
    held, releaser = os.pipe()
    record = _traced_record(process, trace, _BlockingStops(trace, held))
    try:
        outcome = _graced_stop(process, lambda: record.stop(stop_seconds=_grace(deaf, 5.0)), trace)
    finally:
        os.close(releaser)
        process.close_streams()
        record.close()

    assert outcome.ended and outcome.returncode == (-signal.SIGKILL if deaf else -signal.SIGTERM), f"{outcome}: {trace}"


class _Signals:
    """The signals a stop sends: each call recorded, then sent to the process group as :func:`os.killpg` sends it."""

    def __init__(self, send: bool = True) -> None:
        """:param send: whether each signal recorded is also sent."""
        self.sent: list[tuple[int, int]] = []
        self._send = send

    def kill(self, pid: int, signal_number: int) -> None:
        self.sent.append((pid, signal_number))
        if self._send:
            os.killpg(pid, signal_number)


class _Stops:
    """The stops through the program a stop asks for, each recorded, then made through the record service."""

    def __init__(self) -> None:
        self.asked: list[tuple[Path | str, int]] = []

    def stop(self, record: Path | str, signal_number: int) -> None:
        self.asked.append((record, signal_number))
        SERVICE.stop(record, signal_number)


# Record.stop follows brain-supervise's Stop case by case (shared-core/supervise/supervise.go:448-480;
# decision://serena/supervise_reader_wakeup/stop_signal_pid_zero_keeps_program); the gate before its group signal reads
# the exit registered at the record's first read (decision://serena/supervise_reader_wakeup/stop_signal_first_read_exit_handle)


def _leading_a_group(deaf: bool) -> tuple[supervise.Popen, int]:
    """:return: a process leading its group, which ignores SIGTERM when deaf, and a child of it in that group, once both run."""
    trap = "trap '' TERM; " if deaf else ""
    process = supervise.Popen(["/bin/sh", "-c", f"{trap}/bin/sleep 300 & echo $!; echo ready; wait"], stdout=subprocess.PIPE, keep=True)
    assert process.stdout is not None
    grandchild = int(process.stdout.readline())
    assert process.stdout.readline() == b"ready\n"
    return process, grandchild


@pytest.mark.parametrize("deaf", [False, True], ids=["ended by SIGTERM", "killed by SIGKILL"])
def test_a_stop_of_a_live_process_signals_its_whole_group_within_the_grace_bound(deaf: bool) -> None:
    # the process leads its group, and a child of it in that group is ended by the same signal; the grace bound is of a
    # record whose pid was known at its first read (decision://serena/supervise_reader_wakeup/stop_signal_first_read_exit_handle)
    process, grandchild = _leading_a_group(deaf)
    pid = SERVICE.show(process.record)["pid"]
    signals, stops, trace = _Signals(), _Stops(), _Trace()
    record = supervise.Record.load(process.record, *_traced_reads(trace), kill=signals.kill, stopping=stops)
    grandchild_exit = _ExitWatch(grandchild)
    try:
        outcome = _bounded_stop(process, lambda: record.stop(stop_seconds=_grace(deaf, 1.0)), trace)

        assert signals.sent == ([(pid, signal.SIGTERM), (pid, signal.SIGKILL)] if deaf else [(pid, signal.SIGTERM)]), str(trace)
        assert stops.asked == []
        assert outcome.ended and outcome.returncode == (-signal.SIGKILL if deaf else -signal.SIGTERM)
        # the child in the group had the same signal, and its exit follows
        assert grandchild_exit.exited(1.0)
    finally:
        grandchild_exit.close()
        process.close_streams()
        record.close()


def test_a_stop_of_a_record_holding_its_end_sends_nothing(tmp_path: Path) -> None:
    record_path = tmp_path / "test" / "process" / "ended.json"
    # its process and supervisor are gone, so the stop has nothing to wait on once it sends nothing
    write_record(record_path, {"ended_at": "2026-11-24T00:00:00Z", "exit_code": 0})
    signals, stops = _Signals(), _Stops()

    with supervise.Record(record_path, "", supervise.Waiting(), "", "", kill=signals.kill, stopping=stops) as record:
        outcome = record.stop(stop_seconds=0.2)

    assert (signals.sent, stops.asked) == ([], [])
    assert outcome.ended


def test_a_stop_of_a_process_whose_start_time_at_first_read_is_not_the_records_sends_nothing(silent_child: "_SilentChild") -> None:
    write_record(silent_child.record, _naming(silent_child.pid, "not-its-start-time"))
    signals, stops = _Signals(), _Stops()

    with supervise.Record(silent_child.record, "", supervise.Waiting(), "", "", kill=signals.kill, stopping=stops) as record:
        record.stop(stop_seconds=0.2)

    assert (signals.sent, stops.asked) == ([], [])
    assert supervise.Processes().start_time(silent_child.pid) not in (None, "")


def test_a_stop_of_a_process_that_exited_after_its_record_was_loaded_sends_no_signal(silent_child: "_SilentChild") -> None:
    # the record is loaded while the child lives, its exit registered before its start time was read
    signals, stops = _Signals(send=False), _Stops()
    record = supervise.Record.load(silent_child.record, kill=signals.kill, stopping=stops)
    try:
        # the child exits and is reaped, so its pid is free for reuse; its exit is held on the registration unread, and
        # the start time read at load still matches the record, so only that registration tells the stop it is gone
        silent_child.end(signal.SIGKILL)

        outcome = record.stop(stop_seconds=0.2)
    finally:
        record.close()

    assert (signals.sent, stops.asked) == ([], [])
    assert outcome == supervise.Outcome(True, -1)


def _kill_once_a_zombie(child: int, refused: list[OSError]) -> Callable[[int, int], None]:
    """:return: a group signal that first kills the child and waits until it is a zombie, keeping and raising what refuses it."""

    def kill(pid: int, signal_number: int) -> None:
        os.kill(child, signal.SIGKILL)
        _await_zombie(child)
        try:
            os.killpg(pid, signal_number)
        except OSError as error:
            refused.append(error)
            raise

    return kill


def test_a_stop_whose_process_becomes_a_zombie_after_its_exit_is_read_returns_without_raising(tmp_path: Path) -> None:
    # macOS refuses a signal to a group whose only member is a zombie with EPERM, where the process exits between the read
    # of its registered exit and the signal (decision://serena/supervise_reader_wakeup/stop_eperm_and_grace_bound)
    child = os.posix_spawn("/bin/sleep", ["/bin/sleep", "300"], os.environ, setpgroup=0)
    record_path = tmp_path / "test" / "process" / "zombie.json"
    write_record(record_path, _naming(child))
    refused: list[OSError] = []
    record = supervise.Record.load(record_path, kill=_kill_once_a_zombie(child, refused))
    try:
        outcome = record.stop(stop_seconds=0.2)
    finally:
        record.close()
        os.waitpid(child, 0)

    assert outcome == supervise.Outcome(True, -1)
    if sys.platform == "darwin":
        assert [e.errno for e in refused] == [errno.EPERM]


class _RefusedRegistrations(supervise._FirstReadExits):
    """
    Registrations of exits a test scripts: those before the given number are the kernel's, and each from then on is
    refused as the kernel refuses one of an exiting process, or raises the error given.
    """

    def __init__(self, asked: list[int], kernels: int, error: OSError | None = None) -> None:
        super().__init__()
        self._asked, self._kernels, self._error = asked, kernels, error

    def register(self, pid: int) -> None:
        self._asked.append(pid)
        if len(self._asked) <= self._kernels:
            super().register(pid)
        elif self._error is not None:
            raise self._error


class _LaggingReport(supervise._FirstReadExits):
    """The kernel's registrations of exits, whose first read answers no exit reported, as when the report lags."""

    def __init__(self) -> None:
        super().__init__()
        self.reads: list[bool] = []
        """what each read of a registered exit answered, in order."""

    def exited(self, pid: int) -> bool:
        reported = super().exited(pid)
        self.reads.append(reported and bool(self.reads))
        return self.reads[-1]


def test_a_stop_of_an_exiting_process_signals_it_no_more_and_returns_once_its_exit_is_reported(silent_child: "_SilentChild") -> None:
    # an exiting process, whose new registration the kernel refuses with ESRCH and whose exit is not yet reported, is
    # held only inside the kernel's exit, which no test can hold: the child has exited, and the first read of its exit
    # registered at the record's first read lags the report once
    # (decision://serena/supervise_reader_wakeup/b2_single_lagging_report_stand_in)
    made: list[_LaggingReport] = []
    signals = _Signals()

    def registering() -> _LaggingReport:
        made.append(_LaggingReport())
        return made[-1]

    with supervise.Record.load(silent_child.record, kill=signals.kill, registering=registering) as record:
        silent_child.end(signal.SIGKILL)
        outcome = record.stop(stop_seconds=0.1)

    assert signals.sent == []
    # the lagging read was read again, and found the report, before the stop returned
    assert made[0].reads == [False, True]
    assert outcome == supervise.Outcome(True, -1)


def test_a_stop_whose_new_registration_of_the_exit_fails_otherwise_raises(silent_child: "_SilentChild") -> None:
    failure = OSError(errno.EACCES, os.strerror(errno.EACCES))
    asked: list[int] = []
    # the registration at the record's first read is the kernel's, and the stop's new one fails
    record = supervise.Record.load(silent_child.record, registering=lambda: _RefusedRegistrations(asked, 1, failure))
    with record, pytest.raises(OSError) as raised:
        record.stop(stop_seconds=0.1)

    assert raised.value is failure


def test_a_stop_whose_signal_to_a_live_process_is_refused_raises(silent_child: "_SilentChild") -> None:
    def refuse(pid: int, signal_number: int) -> None:
        raise PermissionError(errno.EPERM, os.strerror(errno.EPERM))

    with supervise.Record.load(silent_child.record, kill=refuse) as record, pytest.raises(PermissionError):
        record.stop(stop_seconds=0.2)

    assert supervise.start_time(silent_child.pid) not in (None, "")


@pytest.mark.parametrize("copy_closed_first", [True, False], ids=["the copy closed first", "the loaded record closed first"])
def test_a_loaded_record_and_a_copy_of_it_each_release_what_they_hold_and_neither_closes_the_others(copy_closed_first: bool) -> None:
    # each record instance owns the registrations it makes at its first read; a copy makes its own at its first use
    # (decision://serena/supervise_reader_wakeup/b8_kqueue_owner_and_red_test)
    process = supervise.Popen(["/bin/sleep", "300"], keep=True)
    baseline = _open_descriptors()
    loaded = supervise.Record.load(process.record)
    copy = dataclasses.replace(loaded, kill=_Signals().kill)
    first, other = (copy, loaded) if copy_closed_first else (loaded, copy)
    try:
        first.close()
        # the loaded record still holds its registrations once its unused copy is closed; the copy holds none yet
        assert (_open_descriptors() > baseline) == copy_closed_first
        outcome = other.stop(stop_seconds=0.2)
    finally:
        other.close()

    assert outcome.ended and outcome.returncode == -signal.SIGTERM
    assert _open_descriptors() == baseline


def test_loads_stops_and_closes_of_many_records_leave_no_descriptor_open() -> None:
    processes = [supervise.Popen(["/bin/sleep", "300"], keep=True) for _ in range(2)]
    baseline = _open_descriptors()

    loaded = [supervise.Record.load(process.record) for process in processes]
    listed = supervise.records()
    try:
        # each record holds the registrations of its processes' exits until it is closed
        assert _open_descriptors() > baseline
        assert sorted(record.path for record in listed) == sorted(process.record for process in processes)
        for record in loaded:
            assert record.stop().ended
    finally:
        for record in loaded + listed:
            record.close()

    assert _open_descriptors() == baseline


def test_a_listing_makes_each_record_from_its_listed_fields_with_no_read_of_its_row(monkeypatch: pytest.MonkeyPatch) -> None:
    process = supervise.Popen(["/bin/sleep", "300"], keep=True)
    shown: list[object] = []
    monkeypatch.setattr(RecordService, "show", lambda self, record: shown.append(record))
    try:
        listed = supervise.records()
        for record in listed:
            record.close()
    finally:
        monkeypatch.undo()
        process.kill()
        process.wait()

    assert [record.path for record in listed] == [process.record]
    assert shown == []


def test_a_listing_of_records_whose_load_fails_closes_the_records_it_loaded() -> None:
    processes = [supervise.Popen(["/bin/sleep", "300"], keep=True) for _ in range(2)]
    baseline = _open_descriptors()
    loads: list[supervise.Record] = []

    def failing_second(path: Path, fields: dict[str, Any]) -> supervise.Record:
        if loads:
            raise OSError(errno.EMFILE, "no descriptor left")
        loads.append(supervise.Record.of_fields(path, fields))
        return loads[-1]

    try:
        with pytest.raises(OSError):
            supervise.records(failing_second)
        assert len(loads) == 1
        assert _open_descriptors() == baseline
    finally:
        for process in processes:
            os.killpg(process.pid, signal.SIGKILL)
        for process in processes:
            process.wait()


def test_a_record_never_read_closes_holding_nothing(tmp_path: Path) -> None:
    baseline = _open_descriptors()
    record = supervise.Record(tmp_path / "test" / "process" / "unread.json", "", supervise.Waiting(), "", "")

    record.close()
    record.close()

    assert _open_descriptors() == baseline


class _GivenStarts(supervise.Processes):
    """Start times read as given, a pid not given having none."""

    def __init__(self, starts: dict[int, str]) -> None:
        super().__init__()
        self._starts = starts

    def start_time(self, pid: int) -> str | None:
        return self._starts.get(pid)


class _GivenExits(supervise._FirstReadExits):
    """Registrations of exits on no kernel queue: each registered or not, and its exit reported or not, as given."""

    def __init__(self, registers: bool, exits: bool) -> None:
        super().__init__(event_queues=())
        self._registers, self._exits = registers, exits

    def register(self, pid: int) -> None:
        if self._registers:
            self._registered.add(pid)

    def exited(self, pid: int) -> bool:
        return self._exits


class _EndedExits:
    """A wakeup standing in for the kernel's, whose processes have ended."""

    processes_ended = True

    def exit_seen(self, pid: int) -> None:
        pass

    def close(self) -> None:
        pass


class _Answered:
    """Stops through the program, each recorded and answered as done with nothing sent."""

    def __init__(self) -> None:
        self.asked: list[tuple[Path | str, int]] = []

    def stop(self, record: Path | str, signal_number: int) -> None:
        self.asked.append((record, signal_number))


def _scripted(path: Path, content: Any, starts: dict[int, str], registered: bool, exited: bool, **seams: Any) -> supervise.Record:
    """
    :param path: the path naming the record, whose row holds the content: none for None.
    :param starts, registered, exited: the start times its first read finds, and whether each exit registered then and
        anew is held and reported.
    :param seams: the record's other fields.
    :return: the record, not yet read.
    """
    if content is not None:
        write_record(path, content)
    registering = lambda: _GivenExits(registered, exited)
    return supervise.Record(path, "", supervise.Waiting(), "", "", processes=_GivenStarts(starts), registering=registering, **seams)


def _gone(pid: int, signal_number: int) -> None:
    raise ProcessLookupError(errno.ESRCH, "no such process group")


@pytest.mark.parametrize(
    ("content", "first_read", "registered", "exited", "kill", "sent", "asked"),
    [
        pytest.param(None, {}, True, False, None, [], [], id="unreadable: the record is gone"),
        pytest.param(
            {"pid": 7, "start": "s", "ended_at": "2026-12-07T00:00:00Z", "exit_code": 0}, {7: "s"}, True, False, None, [], [], id="ended"
        ),
        pytest.param({"pid": 0, "start": ""}, {}, False, False, None, [], ["SIGTERM"], id="starting: no pid"),
        pytest.param({"start": ""}, {}, False, False, None, [], ["SIGTERM"], id="starting: no pid field"),
        pytest.param({"pid": 7, "start": "s"}, {}, False, False, None, [], ["SIGTERM"], id="unchecked: pid 0 at first read"),
        pytest.param({"pid": 7, "start": ""}, {7: "s"}, True, False, None, [], [], id="unnamed: no start recorded"),
        pytest.param({"pid": 7, "start": "s"}, {7: "other"}, True, False, None, [], [], id="mismatch"),
        pytest.param({"pid": 7, "start": "s"}, {7: "s"}, False, False, None, [], ["SIGTERM"], id="unregistered: no exit registered"),
        pytest.param({"pid": 7, "start": "s"}, {7: "s"}, True, True, None, [], [], id="exited: the registration holds the exit"),
        pytest.param({"pid": 7, "start": "s"}, {7: "s"}, True, False, None, [(7, signal.SIGTERM)], [], id="signalled"),
        pytest.param({"pid": 7, "start": "s"}, {7: "s"}, True, False, _gone, [], [], id="gone: no group has the pid"),
    ],
)
def test_a_stop_signal_follows_brain_supervise_stop_case_by_case(
    tmp_path: Path, content: Any, first_read: dict[int, str], registered: bool, exited: bool, kill: Any, sent: list, asked: list
) -> None:
    # shared-core/supervise/supervise.go:448-480; decision://serena/supervise_reader_wakeup/stop_signal_pid_zero_keeps_program;
    # decision://serena/supervise_reader_wakeup/stop_signal_first_read_exit_handle
    # the signal is recorded and not sent: pid 7 is no process of the test's; the wakeup's processes have ended, so the
    # stop sends its terminate signal alone
    signals, stops = _Signals(send=False), _Answered()
    seams = {"watching": lambda *_: _EndedExits(), "kill": kill or signals.kill, "stopping": stops}
    with _scripted(tmp_path / "test" / "process" / "record.json", content, first_read, registered, exited, **seams) as record:
        record.stop(stop_seconds=0)

    assert signals.sent == sent
    assert [signal.Signals(signal_number).name for _, signal_number in stops.asked] == asked


class _ScriptedExits(supervise._FirstReadExits):
    """
    Registrations of exits on no kernel queue, each held or refused, and each read of an exit reported or not, in the
    order given across every instance made from the same answers.
    """

    def __init__(self, holds: Iterator[bool], reports: Iterator[bool]) -> None:
        super().__init__(event_queues=())
        self._holds, self._reports = holds, reports

    def register(self, pid: int) -> None:
        if next(self._holds):
            self._registered.add(pid)

    def exited(self, pid: int) -> bool:
        return next(self._reports)


def test_a_stop_whose_signal_is_refused_as_its_process_starts_exiting_returns_once_its_exit_is_reported(tmp_path: Path) -> None:
    # the first read's registration and the stop's first new one are held, the signal is refused with EPERM, and the
    # registration made then is refused as an exiting process's is; the exit is reported at the third read
    holds, reports = iter([True, True, False]), iter([False, False, True])
    attempts: list[tuple[int, int]] = []

    def refuse(pid: int, signal_number: int) -> None:
        attempts.append((pid, signal_number))
        raise PermissionError(errno.EPERM, os.strerror(errno.EPERM))

    write_record(tmp_path / "test" / "process" / "record.json", {"pid": 7, "start": "s"})
    seams = {"watching": lambda *_: _EndedExits(), "kill": refuse, "registering": lambda: _ScriptedExits(holds, reports)}
    with supervise.Record(
        tmp_path / "test" / "process" / "record.json", "", supervise.Waiting(), "", "", processes=_GivenStarts({7: "s"}), **seams
    ) as record:
        outcome = record.stop(stop_seconds=0)

    assert attempts == [(7, signal.SIGTERM)]
    assert outcome == supervise.Outcome(True, -1)
    assert next(reports, None) is None


class _EndingRead(supervise.Processes):
    """The kernel's reports of processes, where the child ends, and is reaped, as soon as its start time is read."""

    def __init__(self, child: "_SilentChild") -> None:
        super().__init__()
        self._child = child

    def start_time(self, pid: int) -> str | None:
        start = supervise.start_time(pid)
        self._child.end(signal.SIGKILL)
        return start


class _FailingReads(supervise.Processes):
    """The kernel's reports of processes, every read of a start time failing with the error given."""

    def __init__(self, error: OSError) -> None:
        super().__init__()
        self._error = error

    def start_time(self, pid: int) -> str | None:
        raise self._error


def test_first_read_starts_register_each_exit_before_reading_its_start_and_release_it_on_close(silent_child: "_SilentChild") -> None:
    signals, stops = _Signals(send=False), _Answered()
    baseline = _open_descriptors()
    seams = {"processes": _EndingRead(silent_child), "kill": signals.kill, "stopping": stops}
    # the child, the record's process and its stand-in supervisor, ends and is reaped as the record's first read reads
    # its start time
    with supervise.Record(silent_child.record, "", supervise.Waiting(), "", "", **seams) as record:
        record.stop(stop_seconds=0)

    # its exit, registered before that read, is found: the stop signals nothing and asks nothing of the program
    assert signals.sent == []
    assert stops.asked == []
    assert _open_descriptors() == baseline


def test_a_first_read_whose_start_read_fails_releases_its_registrations_and_raises(silent_child: "_SilentChild") -> None:
    baseline = _open_descriptors()
    reads = _FailingReads(OSError(errno.EMFILE, "no descriptor left"))

    with pytest.raises(OSError):
        supervise._FirstRead().starts(reads, silent_child.record, supervise._FirstReadExits)

    assert _open_descriptors() == baseline


DEAF = "import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('deaf', flush=True); signal.pause()"
"""A program that ignores its terminate signal, says so, and runs until it is killed."""


@pytest.mark.parametrize(
    ("ended_first", "stop_seconds"),
    [
        pytest.param(True, 60, id="ended: the record's end ends the stop before any grace"),
        pytest.param(False, 0, id="timeout: a grace already passed kills at once"),
        pytest.param(False, 0.5, id="wait: the grace is waited out, then the kill"),
    ],
)
def test_a_stop_waits_out_its_grace_then_kills_a_process_deaf_to_its_terminate_signal(ended_first: bool, stop_seconds: float) -> None:
    process = supervise.Popen([sys.executable, "-c", DEAF], stdout=subprocess.PIPE, keep=True)
    assert process.stdout is not None and process.stdout.readline() == b"deaf\n"
    if ended_first:
        process.kill()
        process.wait(5)
    trace = _Trace()
    with supervise.Record.load(process.record, *_traced_reads(trace), kill=trace.kill) as record:
        began = time.monotonic()
        record.stop(stop_seconds=stop_seconds)
        took = time.monotonic() - began
    returncode = process.wait(5)
    process.close_streams()

    assert returncode == -signal.SIGKILL
    if ended_first:
        assert took < 0.3 and trace.sent == [], f"{took} s, {trace}"
        return
    # the grace is the time between the stop's own two signals, with none of the kernel's teardown or the supervisor's
    # writing of the end after the kill; a second grace would pass the margin
    terminated, killed = trace.sent
    assert stop_seconds <= killed - terminated <= stop_seconds + 0.3, str(trace)


def test_a_stop_of_a_record_naming_no_pid_leaves_its_signal_through_the_program(tmp_path: Path) -> None:
    # a record whose supervisor is still starting the process names no pid yet: it goes through the program, and no grace
    # bound is of it (decision://serena/supervise_reader_wakeup/stop_signal_first_read_exit_handle)
    record_path = tmp_path / "test" / "process" / "starting.json"
    write_record(record_path, {"pid": 0, "start": ""})
    signals, stops = _Signals(), _Answered()

    with supervise.Record(record_path, "", supervise.Waiting(), "", "", kill=signals.kill, stopping=stops) as record:
        record.stop(stop_seconds=0.2)

    assert signals.sent == []
    assert stops.asked == [(record_path, signal.SIGTERM)]


class _StandInSupervisor:
    """
    A supervisor the test plays, as brain-supervise is while it starts a process: a child of this process named as the
    supervisor of a record that names no pid yet, and a second child it records as the process once the test says so.
    """

    def __init__(self, record: Path) -> None:
        self.pid, self.child = (os.posix_spawn("/bin/sleep", ["/bin/sleep", "3600"], os.environ) for _ in range(2))
        self.record, self.ended = record, False
        self._unreaped = {self.pid, self.child}
        self._fields: dict[str, Any] = {}
        self._write(pid=0, start="", supervisor_pid=self.pid, supervisor_start=supervise.start_time(self.pid))

    def _write(self, **fields: Any) -> None:
        self._fields.update(fields)
        write_record(self.record, self._fields)

    def _reap(self, pid: int) -> int:
        """:return: the wait status of a child of the stand-in's not yet reaped, reaped now."""
        self._unreaped.discard(pid)
        return os.waitpid(pid, 0)[1]

    def start(self) -> int:
        """
        Records the child as the process, sends it the signal a stop left for the supervisor in the live record, as
        brain-supervise sends it once it knows the pid, and reaps it.

        :return: the child's wait status.
        """
        # read before the pid is written, since a write replaces the whole row and the stop with it
        left = self._left_stop()
        self._write(pid=self.child, start=supervise.start_time(self.child))
        os.kill(self.child, left)
        return self._reap(self.child)

    def _left_stop(self) -> int:
        """:return: the signal a stop left in the record's row for its supervisor, read as brain-supervise reads it."""
        state = ROW_STATES.of(self.record)
        assert state is not None, f"no row has {self.record}"
        return int(state["stop"])

    def end(self) -> None:
        """Writes the process's end by its terminate signal, then exits, as a supervisor does once its process has ended."""
        self._write(ended_at="2026-11-27T00:00:00Z", signal="terminated")
        self.ended = True
        self.close()

    def close(self) -> None:
        """Kills and reaps each child not yet reaped, so no pid of another process is signalled."""
        for pid in list(self._unreaped):
            os.kill(pid, signal.SIGKILL)
            self._reap(pid)


class _ReturnsSignalled:
    """Stops through the record service, each made, then its return written to a pipe."""

    def __init__(self) -> None:
        self._returned, self._returning = os.pipe()

    def stop(self, record: Path | str, signal_number: int) -> None:
        SERVICE.stop(record, signal_number)
        os.write(self._returning, b".")

    def returned(self, timeout: float) -> bool:
        """:return: whether a stop has returned, waited on for the timeout at most."""
        return bool(select.select([self._returned], [], [], timeout)[0])

    def close(self) -> None:
        os.close(self._returned)
        os.close(self._returning)


def test_a_stop_left_while_the_supervisor_starts_the_process_ends_it_once_its_pid_is_recorded(tmp_path: Path) -> None:
    # the real program leaves the stop of a record naming no pid for the supervisor, a stand-in here, which sends it once it
    # records the pid (decision://serena/supervise_reader_wakeup/stop_signal_pid_zero_keeps_program,
    # decision://serena/supervise_reader_wakeup/b3_stand_in_supervisor_and_reaped_kill_line)
    stand_in, stops = _StandInSupervisor(tmp_path / "test" / "process" / "starting.json"), _ReturnsSignalled()
    record = supervise.Record.load(stand_in.record, stopping=stops)
    outcomes: list[tuple[supervise.Outcome, bool]] = []
    stopper = threading.Thread(target=lambda: outcomes.append((record.stop(stop_seconds=60), stand_in.ended)), daemon=True)
    try:
        stopper.start()
        assert stops.returned(10), "the program's stop did not return"
        status = stand_in.start()
        stand_in.end()
        stopper.join(10)
    finally:
        stand_in.close()
        record.close()
        stops.close()

    assert os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGTERM
    # the stop returned only once the supervisor had written the end and exited
    assert outcomes == [(supervise.Outcome(True, -signal.SIGTERM), True)]


class _Reused(supervise.Processes):
    """A reader of one pid's start time that finds the record's process at the first read and another process after."""

    def __init__(self, pid: int, start: str) -> None:
        super().__init__()
        self._answers = {pid: [start]}

    def start_time(self, pid: int) -> str | None:
        answers = self._answers[pid]
        return answers.pop() if answers else "1.000000"


def _unsupervised(silent_child: _SilentChild, tmp_path: Path) -> Path:
    """:return: a record naming the silent child as its process, with its start time, and naming no supervisor."""
    path = tmp_path / "test" / "process" / "unsupervised.json"
    write_record(path, {"pid": silent_child.pid, "start": supervise.start_time(silent_child.pid)})
    return path


def _stopped_within(record: supervise.Record, seconds: float) -> supervise.Outcome | None:
    """:return: the outcome of the record's stop, or None when the stop has not returned within the time given."""
    outcomes: list[supervise.Outcome] = []
    stopper = threading.Thread(target=lambda: outcomes.append(record.stop(stop_seconds=0.1)), daemon=True)
    stopper.start()
    stopper.join(seconds)
    return outcomes[0] if outcomes else None


def test_a_stop_of_a_record_naming_no_supervisor_ends_once_its_process_is_gone(silent_child: _SilentChild, tmp_path: Path) -> None:
    record = supervise.Record.load(_unsupervised(silent_child, tmp_path))
    # the process exits and is reaped after the record's first read, and no supervisor will write its end
    silent_child.end(signal.SIGKILL)

    outcome = _stopped_within(record, 10)

    assert outcome is not None and outcome.ended
    record.close()


def test_a_stop_of_a_record_naming_no_supervisor_ends_once_its_pid_names_another_process(
    silent_child: _SilentChild, tmp_path: Path
) -> None:
    path = _unsupervised(silent_child, tmp_path)
    record = supervise.Record.load(path, processes=_Reused(silent_child.pid, SERVICE.show(path)["start"]))

    outcome = _stopped_within(record, 10)

    assert outcome is not None and outcome.ended
    record.close()


def test_the_silent_child_is_a_program_spawned_afresh_and_not_a_fork_of_the_test_process(silent_child: _SilentChild) -> None:
    assert psutil.Process(silent_child.pid).exe() == os.path.realpath(_SilentChild.PROGRAM)


def test_a_record_loaded_holding_its_end_returns_its_end_while_every_start_time_read_blocks(tmp_path: Path) -> None:
    # a record that holds its end names no process whose liveness a wait reads, so its load and wait return however long
    # a start-time read would take (symptom://serena/supervise/test/deadline/bound/overrun: a load's start-time read spent
    # 0.65 s of a 0.5 s bound)
    path = tmp_path / "test" / "process" / "ended.json"
    write_record(path, {**_naming(os.getpid()), "ended_at": "2026-12-07T00:00:00Z", "exit_code": 3})
    starts = _BlockingStarts()
    starts.armed = True

    def load_and_wait() -> supervise.Outcome:
        with supervise.Record.load(path, processes=starts) as record:
            return record.wait()

    try:
        took, outcome = _waited(load_and_wait, 5)
    finally:
        starts.release()

    assert took is not None and outcome == [supervise.Outcome(True, 3)]


def test_a_record_made_from_its_fields_reads_the_start_times_it_names_at_its_first_stop_and_at_no_later_wait() -> None:
    process = supervise.Popen(["/bin/sleep", "300"], keep=True)
    named = SERVICE.show(process.record)
    starts = _CountedStarts()
    # a record made from its fields, not loaded, has read no process yet: its stop reads them while the process lives,
    # and the wait after it reads none
    with supervise.Record(process.record, "", supervise.Waiting(), "", "", processes=starts) as record:
        outcomes = [record.stop(stop_seconds=0.2), record.wait()]

    assert outcomes[0] == outcomes[1] and outcomes[0].ended
    assert {pid: starts.reads.get(pid, 0) for pid in (named["pid"], named["supervisor_pid"])} == {
        named["pid"]: 1,
        named["supervisor_pid"]: 1,
    }


def test_a_wait_on_a_record_that_holds_its_end_returns_that_end_at_once(tmp_path: Path) -> None:
    path = tmp_path / "test" / "process" / "ended.json"
    write_record(path, {**_naming(os.getpid()), "ended_at": "2026-12-07T00:00:00Z", "exit_code": 3})
    trace = _Trace()

    started = time.monotonic()
    trace.mark("load called")
    record = supervise.Record.load(
        path, watching=trace.watching(supervise.Wakeup.watching), processes=_TracedStarts(supervise.PROCESSES, trace)
    )
    trace.mark("load returned, wait called")
    with record:
        outcome = record.wait()
    trace.mark(f"wait returned {outcome}")

    assert outcome == supervise.Outcome(True, 3)
    assert time.monotonic() - started <= 0.5, f"the wait did not return within 0.5 s: {trace}"


class _RefusedStops:
    """Stops through the program, each recorded and refused."""

    def __init__(self) -> None:
        self.asked: list[tuple[Path | str, int]] = []

    def stop(self, record: Path | str, signal_number: int) -> None:
        self.asked.append((record, signal_number))
        raise OSError(errno.EIO, "the program refused the stop")


def test_a_stop_the_program_refuses_is_left_as_best_effort(tmp_path: Path) -> None:
    stops = _RefusedStops()
    record = tmp_path / "test" / "process" / "refused.json"

    record_module._signal(record, signal.SIGTERM, stops)

    assert stops.asked == [(record, signal.SIGTERM)]


def test_a_discard_of_a_record_no_row_has_removes_its_streams_and_raises_nothing(tmp_path: Path) -> None:
    directory = tmp_path / "test" / "process"
    directory.mkdir(parents=True)
    for suffix in (".in", ".out", ".err"):
        (directory / f"gone{suffix}").write_text("")

    record_module._discard(directory, "gone")

    assert list(directory.iterdir()) == []


def test_a_discard_removes_the_count_of_failed_row_reads_its_supervisor_kept(tmp_path: Path) -> None:
    directory = tmp_path / "test" / "process"
    directory.mkdir(parents=True)
    (directory / "parked.unread").write_text('{"attempts": 6, "parked": true}')

    record_module._discard(directory, "parked")

    assert list(directory.iterdir()) == []

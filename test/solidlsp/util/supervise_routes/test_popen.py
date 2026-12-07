"""
The routes of :mod:`solidlsp.util.supervise.popen` no other test takes, each against the real brain-supervise program named
by BRAIN_SUPERVISE: a stdin and an output given as descriptors, a start the supervisor refuses, and the waits on a process whose
record or supervisor ends.
"""

import os
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from solidlsp.util import supervise
from solidlsp.util.supervise.service import SERVICE
from test.solidlsp.util.supervise_routes.support import (
    _BlockingStarts,
    _closing,
    _CountedStarts,
    _counting,
    _ExitObserver,
    _naming,
    _record_gone_while_it_runs,
    _SilentChild,
    _started_daemons,
    _supervised_by,
    _Trace,
    _TracedStarts,
    _waited,
    _Wakeups,
    has_row,
    write_record,
)

pytestmark = pytest.mark.skipif(not os.environ.get(supervise.PROGRAM_ENV), reason="BRAIN_SUPERVISE names no program")


def test_a_process_reads_the_file_given_as_its_stdin(tmp_path: Path) -> None:
    given = tmp_path / "given"
    given.write_bytes(b"from the file\n")
    with given.open("rb") as stdin:
        done = supervise.run(["/bin/cat"], stdin=stdin, capture_output=True)
    assert done.stdout == b"from the file\n"


def test_stderr_given_as_stdout_follows_stdout_into_the_file_given(tmp_path: Path) -> None:
    output = tmp_path / "output"
    with output.open("wb") as stdout:
        supervise.run(["/bin/sh", "-c", "echo a; echo b >&2"], stdout=stdout, stderr=subprocess.STDOUT)
    assert output.read_bytes() == b"a\nb\n"


def test_output_given_as_devnull_is_discarded_and_kept_in_no_file_or_stream(capfd: pytest.CaptureFixture[str]) -> None:
    completed = supervise.run(["/bin/sh", "-c", "echo a; echo b >&2"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    assert (completed.returncode, completed.stdout, completed.stderr) == (0, None, None)
    captured = capfd.readouterr()
    assert (captured.out, captured.err) == ("", "")


def test_a_start_the_supervisor_cannot_make_raises_the_error_it_reports(tmp_path: Path) -> None:
    # a directory that is there and cannot be entered: the supervisor's start of the process fails, and it says why
    closed = tmp_path / "closed"
    closed.mkdir(mode=0)
    try:
        with pytest.raises(OSError, match="permission denied"):
            supervise.Popen(["/bin/echo"], cwd=closed)
    finally:
        closed.chmod(0o700)


def test_a_supervisor_that_reports_nothing_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    # a program named as the supervisor that ends without the report brain-supervise gives
    monkeypatch.setenv(supervise.PROGRAM_ENV, "/usr/bin/true")
    with pytest.raises(OSError, match="reported nothing"):
        supervise.Popen(["/bin/echo"])


def test_a_supervisor_that_ended_before_it_read_what_to_start_breaks_no_pipe_into_the_caller() -> None:
    read_end, write_end = os.pipe()
    os.close(read_end)
    with os.fdopen(write_end, "wb") as stdin:
        supervise._give_spec(stdin, {"argv": ["/bin/echo"]})
        assert stdin.closed


def test_communicate_writes_its_input_to_the_fifo_and_keeps_a_kept_record() -> None:
    process = supervise.Popen(["/usr/bin/head", "-n", "1"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, keep=True)

    assert process.communicate(b"line\nrest\n") == (b"line\n", None)
    assert has_row(process.record)
    process.close_streams()
    process.release()


def _adopted(
    wakeups: _Wakeups,
    directory: Path,
    child: _SilentChild,
    processes: supervise.Processes = supervise.PROCESSES,
    trace: "_Trace | None" = None,
) -> supervise.Popen:
    """
    :param processes: the reader of the child's start time the process is adopted with.
    :param trace: the trace the process's wakeups mark their waits on, or None.
    :return: the child as an adopted supervised process whose record names it as the process and its supervisor.
    """
    record = directory / "test" / "process" / "adopted.json"
    write_record(record, {"id": "adopted", "args": ["silent"], **_naming(child.pid)})
    watching = wakeups.watching if trace is None else trace.watching(wakeups.watching)
    return supervise.Popen.adopt(record, seams=supervise.Seams(watching=watching, processes=processes))


def _marked_kill(child: _SilentChild, trace: _Trace, killed: list[float]) -> Callable[[], None]:
    """:return: a kill of the child that appends its time to the list, marking on the trace its sending and the child's reaping."""

    def kill() -> None:
        killed.append(time.monotonic())
        trace.mark("kill sent")
        child.end(signal.SIGKILL)
        trace.mark("child reaped")

    return kill


def test_a_wait_on_a_process_returns_its_end_soon_after_its_supervisor_exits_without_asking_in_between(
    silent_child: _SilentChild, tmp_path: Path, wakeups: _Wakeups
) -> None:
    trace = _Trace()
    process = _adopted(wakeups, tmp_path, silent_child, _TracedStarts(supervise.PROCESSES, trace), trace)
    # what the wait asks is the record's end, each a read of the record
    process._recorded, asked = _counting(process._recorded)  # type: ignore[method-assign]
    killed: list[float] = []
    observer = _ExitObserver(silent_child.pid)
    threading.Timer(0.2, _marked_kill(silent_child, trace, killed)).start()
    trace.mark("wait called")
    returncode = process.wait(timeout=5)
    returned = time.monotonic()
    trace.mark(f"wait returned {returncode}")
    exited = observer.exited_at()

    assert returncode is not None
    assert killed and returned - killed[0] <= 0.5, (
        f"the wait did not return within 0.5 s of the kill; the observer outside this process saw the exit "
        f"{exited - killed[0]:.3f} s after the kill and {returned - exited:.3f} s before the wait returned: {trace}"
    )
    assert asked[0] <= 4


def test_a_wait_on_a_process_that_outlives_its_timeout_raises_once_the_timeout_passes(
    silent_child: _SilentChild, tmp_path: Path, wakeups: _Wakeups
) -> None:
    process = _adopted(wakeups, tmp_path, silent_child)

    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        process.wait(timeout=0.2)

    assert 0.2 <= time.monotonic() - started <= 0.5


def test_a_wait_whose_start_time_reads_block_raises_once_its_timeout_passes(
    silent_child: _SilentChild, tmp_path: Path, wakeups: _Wakeups
) -> None:
    starts = _BlockingStarts()
    process = _adopted(wakeups, tmp_path, silent_child, starts)
    # every start-time read from here on blocks: the wait's end comes from the kernel's events and its deadline alone
    # (decision://serena/supervise_reader_wakeup/deadline_wait_reads_no_liveness)
    starts.armed = True
    try:
        took, outcome = _waited(lambda: process.wait(timeout=0.2), 0.5)
    finally:
        starts.release()

    assert took is not None and 0.2 <= took <= 0.5
    assert isinstance(outcome[0], subprocess.TimeoutExpired)


def test_a_wait_whose_start_time_reads_block_returns_its_end_soon_after_its_supervisor_exits(
    silent_child: _SilentChild, tmp_path: Path, wakeups: _Wakeups
) -> None:
    starts, trace = _BlockingStarts(), _Trace()
    process = _adopted(wakeups, tmp_path, silent_child, _TracedStarts(starts, trace), trace)
    starts.armed = True
    observer = _ExitObserver(silent_child.pid)
    killed: list[float] = []
    threading.Timer(0.2, _marked_kill(silent_child, trace, killed)).start()
    began = time.monotonic()
    try:
        took, outcome = _waited(lambda: process.wait(timeout=5), 5)
        trace.mark(f"the test's wait ended, took {took}")
    finally:
        starts.release()
    exited = observer.exited_at()

    # bounded from the exit the observer outside this process sees: the kernel's ending of the killed child is no step of it
    assert took is not None and began + took - exited <= 0.5, (
        f"the wait had not returned within 0.5 s of the exit; {starts.blocked} start-time reads blocked; the observer outside "
        f"this process saw the exit {exited - killed[0]:.3f} s after the kill: {trace}"
    )
    assert outcome[0] is not None and not isinstance(outcome[0], BaseException)


def test_a_started_process_reads_the_start_times_its_record_names_as_it_is_made_and_at_no_wait() -> None:
    starts = _CountedStarts()
    process = supervise.Popen(["/bin/sleep", "300"], keep=True, seams=supervise.Seams(processes=starts))
    named = SERVICE.show(process.record)
    try:
        for _ in range(3):
            # the reads of the processes the record names, made as the process was made alone
            made = {pid: starts.reads.get(pid, 0) for pid in (named["pid"], named["supervisor_pid"])}
            assert made == {named["pid"]: 1, named["supervisor_pid"]: 1}
            with pytest.raises(subprocess.TimeoutExpired):
                process.wait(timeout=0.05)
    finally:
        process.kill()
        process.wait()


def test_a_wait_returns_the_end_a_supervisor_writes_while_it_stays_alive(
    silent_child: _SilentChild, tmp_path: Path, wakeups: _Wakeups
) -> None:
    # this test process stands in for a supervisor that writes the end once the process exits and runs on after
    record = tmp_path / "test" / "process" / "kept.json"
    fields = {"id": "kept", "args": ["silent"], **_supervised_by(silent_child.pid, os.getpid())}
    write_record(record, fields)
    process = supervise.Popen.adopt(record, seams=supervise.Seams(watching=wakeups.watching))
    outcomes: list[Any] = []
    waiters = _started_daemons(
        lambda: outcomes.append(_closing(supervise.Record.load(record, wakeups.watching), supervise.Record.wait)),
        lambda: outcomes.append(process.wait(timeout=5)),
    )
    for _ in waiters:
        wakeups.next().await_blocked()

    silent_child.end(signal.SIGKILL)
    write_record(record, {**fields, "ended_at": "2026-12-07T00:00:00Z", "exit_code": 3})
    written = time.monotonic()
    for waiter in waiters:
        waiter.join(5)

    assert supervise.Outcome(True, 3) in outcomes and 3 in outcomes
    assert time.monotonic() - written <= 0.5


def test_a_wait_on_a_process_whose_record_is_removed_returns_minus_one_once_its_supervisor_exits(
    silent_child: _SilentChild, tmp_path: Path, wakeups: _Wakeups
) -> None:
    process = _adopted(wakeups, tmp_path, silent_child)
    returned: list[int] = []
    thread = threading.Thread(target=lambda: returned.append(process.wait(timeout=5)), daemon=True)
    thread.start()
    wakeups.next().await_blocked()

    SERVICE.forget(process.record)
    silent_child.end(signal.SIGKILL)
    killed = time.monotonic()
    thread.join(5)

    assert returned == [-1]
    assert time.monotonic() - killed <= 0.5


def test_a_wait_on_a_process_whose_record_is_removed_while_it_runs_reads_no_end_and_waits_out_its_timeout(
    silent_child: _SilentChild, tmp_path: Path, wakeups: _Wakeups
) -> None:
    process = _adopted(wakeups, tmp_path, silent_child)
    # the process and its supervisor still run, so the record's removal by another is no end
    SERVICE.forget(process.record)

    with pytest.raises(subprocess.TimeoutExpired):
        process.wait(timeout=0.2)
    assert process.poll() is None


class _OthersUnread(supervise.Processes):
    """The kernel's reports of processes, where the start time of every process but this one fails to read."""

    def start_time(self, pid: int) -> str | None:
        return supervise.PROCESSES.start_time(pid) if pid == os.getpid() else None


def test_a_process_whose_start_was_unknown_when_first_read_has_no_end_once_its_record_is_removed() -> None:
    process = supervise.Popen(["/bin/sleep", "300"], stdout=subprocess.PIPE, keep=True, seams=supervise.Seams(processes=_OthersUnread()))
    fields = supervise._fields(process.record)
    # the processes run on, unknown to every read: an unknown start is never an end
    SERVICE.forget(process.record)

    polled = process.poll()
    os.kill(fields["pid"], signal.SIGKILL)
    os.kill(fields["supervisor_pid"], signal.SIGKILL)
    process.close_streams()
    assert polled is None


def test_a_wait_begun_after_the_record_is_removed_returns_minus_one_once_the_process_exits(wakeups: _Wakeups) -> None:
    process, fields = _record_gone_while_it_runs(wakeups.watching)
    returned: list[int] = []
    [waiter] = _started_daemons(lambda: returned.append(process.wait(timeout=10)))
    # the reader's wakeup is made with the process, and the wait's when it begins
    wakeups.next()
    wakeups.next().await_blocked()

    os.kill(fields["pid"], signal.SIGKILL)
    waiter.join(5)
    process.close_streams()

    assert returned == [-1]


def test_a_wait_on_a_process_with_no_pipes_whose_record_was_removed_before_it_returns_minus_one_once_it_exits(
    wakeups: _Wakeups,
) -> None:
    process = supervise.Popen(["/bin/sleep", "300"], keep=True, seams=supervise.Seams(watching=wakeups.watching))
    fields = supervise._fields(process.record)
    os.kill(fields["supervisor_pid"], signal.SIGKILL)
    SERVICE.forget(process.record)
    returned: list[int] = []
    [waiter] = _started_daemons(lambda: returned.append(process.wait(timeout=10)))
    wakeups.next().await_blocked()

    os.kill(fields["pid"], signal.SIGKILL)
    waiter.join(5)

    # the processes were read as the process was made, so its first wait, begun after the record was removed, knows them
    assert returned == [-1]


def test_a_poll_of_a_record_read_torn_answers_running_until_the_record_is_whole(silent_child: _SilentChild, tmp_path: Path) -> None:
    process = _adopted(_Wakeups(), tmp_path, silent_child)

    process.record.write_text("{")
    torn = process.poll()
    write_record(process.record, {**_naming(silent_child.pid), "ended_at": "2026-12-07T00:00:00Z", "exit_code": 6})

    assert (torn, process.poll()) == (None, 6)


def test_a_wait_on_the_record_of_a_supervised_process_returns_the_exit_code_its_supervisor_recorded() -> None:
    process = supervise.Popen(["/bin/sh", "-c", "exit 3"], keep=True)
    try:
        with supervise.Record.load(process.record) as record:
            outcome = record.wait()
    finally:
        process.release()

    assert outcome == supervise.Outcome(True, 3)

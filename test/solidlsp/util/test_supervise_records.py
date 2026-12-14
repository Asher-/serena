"""
What serena reads of a process record and does with it, against the real brain-supervise program named by
BRAIN_SUPERVISE: the outcome, the liveness of the process a pid and start time name, the call and waiting kind a record
names, a timed-out run's record, and the freeing of a stream file's consumed prefix.
"""

import os
import shutil
import subprocess
import sys
import textwrap
from collections.abc import Iterator
from pathlib import Path
from secrets import token_hex

import psutil
import pytest

from solidlsp.util import supervise
from solidlsp.util.supervise.service import SERVICE
from test.conftest import SCRATCH_ROOT
from test.solidlsp.util.supervise_routes.support import ended_with_test, has_row, write_record

pytestmark = pytest.mark.skipif(not os.environ.get(supervise.PROGRAM_ENV), reason="BRAIN_SUPERVISE names no program")

SCRATCH = SCRATCH_ROOT
"""The directory under which each test here keeps its files, never a system temp directory."""


@pytest.fixture
def scratch(request: pytest.FixtureRequest) -> Iterator[Path]:
    directory = SCRATCH / f"{request.node.name[:48]}-{token_hex(4)}"
    directory.mkdir(parents=True)
    yield directory
    shutil.rmtree(directory, ignore_errors=True)


@pytest.fixture
def root(scratch: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """The records' root; each test ends what it starts there."""
    directory = scratch / "restart"
    monkeypatch.setenv(supervise.ROOT_ENV, str(directory))
    yield directory


def _listed(records: list[supervise.Record]) -> list[Path]:
    """:return: the paths of the records listed, each closed."""
    for record in records:
        record.close()
    return [record.path for record in records]


def _write_record(path: Path, **fields: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_record(path, {"owner": supervise.OWNER, "id": path.stem, **fields})
    return path


class _SupervisorEndsNow(supervise.Processes):
    """
    The kernel's reports of a record's process and supervisor, both gone, where the supervisor writes the end into the
    record as its start time is read: after the record was read and before it is checked.
    """

    def __init__(self, record: Path, supervisor: int) -> None:
        super().__init__()
        self._record = record
        self._supervisor = supervisor

    def start_time(self, pid: int) -> str | None:
        if pid == self._supervisor:
            fields = SERVICE.show(self._record)
            write_record(self._record, {**fields, "ended_at": "2026-10-31T00:00:00Z", "exit_code": 0})
        return ""


def test_the_outcome_is_read_again_when_the_supervisor_records_it_and_exits_between_the_read_and_the_checks(root: Path) -> None:
    record = _write_record(root / "test" / "process" / "r.json", pid=11, start="1.000000", supervisor_pid=12, supervisor_start="2.000000")

    assert supervise.read_outcome(record, _SupervisorEndsNow(record, 12)) == supervise.Outcome(True, 0)


def test_a_loaded_record_reads_its_outcome_through_the_process_reader_it_was_loaded_with(root: Path) -> None:
    path = _write_record(root / "test" / "process" / "r.json", pid=11, start="1.000000", supervisor_pid=12, supervisor_start="2.000000")
    with supervise.Record.load(path, processes=_SupervisorEndsNow(path, 12)) as record:
        assert record.outcome() == supervise.Outcome(True, 0)


def test_a_record_that_holds_its_end_is_read_as_that_end_whatever_its_processes_are(root: Path) -> None:
    record = _write_record(
        root / "test" / "process" / "r.json",
        pid=11,
        start="1.000000",
        supervisor_pid=12,
        supervisor_start="2.000000",
        ended_at="2026-10-31T00:00:00Z",
        exit_code=3,
    )

    assert supervise.read_outcome(record) == supervise.Outcome(True, 3)


def test_a_wait_on_a_record_that_is_gone_returns_an_end_no_one_recorded(root: Path) -> None:
    with supervise.Record(root / "gone.json", "", supervise.Waiting(), "", "") as record:
        assert record.wait() == supervise.Outcome(True, -1)


class _RecordedStops:
    """Stops through the program, each recorded and none made."""

    def __init__(self, sent: list[object]) -> None:
        self._sent = sent

    def stop(self, record: Path | str, signal_number: int) -> None:
        self._sent.append((record, signal_number))


def test_a_stop_of_a_record_that_is_gone_signals_nothing_and_returns_an_end_no_one_recorded(scratch: Path) -> None:
    sent: list[object] = []
    record = supervise.Record(
        scratch / "gone.json",
        "",
        supervise.Waiting(),
        "",
        "",
        stopping=_RecordedStops(sent),
        kill=lambda *args: sent.append(args),
    )

    with record:
        outcome = record.stop()

    assert (outcome, sent) == (supervise.Outcome(True, -1), [])


def test_a_record_whose_process_runs_is_read_as_not_ended(root: Path, request: pytest.FixtureRequest) -> None:
    process = ended_with_test(request, supervise.Popen(["/bin/sleep", "300"], keep=True))

    outcome = supervise.read_outcome(process.record)
    process.kill()
    process.wait()

    assert outcome == supervise.Outcome(False, None)


def test_a_waiting_whose_starting_instance_has_another_start_time_names_no_live_instance() -> None:
    # this process's pid, with a start time it never had: the instance it named has ended and the pid is another's
    waiting = supervise.Waiting(kind="k", instance_pid=os.getpid(), instance_start="1.000000")

    assert not waiting.started_by_a_live_instance()


def test_a_reused_pid_is_not_taken_for_the_process_or_its_supervisor(root: Path) -> None:
    # this test's own pid, which a process with another start time once had
    record = _write_record(
        root / "test" / "process" / "r.json", pid=os.getpid(), start="1.000000", supervisor_pid=os.getpid(), supervisor_start="2.000000"
    )

    assert supervise.read_outcome(record) == supervise.Outcome(True, -1)


def test_the_start_time_is_the_one_the_supervisor_records(root: Path, request: pytest.FixtureRequest) -> None:
    process = ended_with_test(request, supervise.Popen(["/bin/sleep", "300"], keep=True))
    fields = SERVICE.show(process.record)

    assert supervise.start_time(fields["pid"]) == fields["start"]
    assert supervise.start_time(fields["supervisor_pid"]) == fields["supervisor_start"]
    assert supervise.alive(fields["pid"], fields["start"])
    process.kill()
    process.wait()
    assert not supervise.alive(fields["pid"], fields["start"])
    process.release()


class _Created:
    """psutil's view of a live process that is not a zombie, created at the time given."""

    def __init__(self, created: float) -> None:
        self._created = created

    def status(self) -> str:
        return psutil.STATUS_RUNNING

    def create_time(self) -> float:
        return self._created


def test_the_start_time_keeps_six_digits_of_microseconds_as_the_supervisor_writes_them() -> None:
    # a start time whose microseconds end in a zero, which a float's shortest form drops, read through psutil's create
    # time on any host
    processes = supervise.Processes(process=lambda pid: _Created(1793499747.06825), linux=False)

    assert supervise.start_time(os.getpid(), processes) == "1793499747.068250"


def test_a_timed_out_run_leaves_no_record_or_stream(root: Path) -> None:
    with pytest.raises(subprocess.TimeoutExpired):
        supervise.run(["/bin/sleep", "300"], timeout=0.2, capture_output=True)

    assert list((root / supervise.OWNER / "process").iterdir()) == []


def test_a_process_started_while_a_call_is_served_names_the_call_and_the_inline_kind(root: Path, request: pytest.FixtureRequest) -> None:
    token = supervise.CALL_ID.set("call-1")
    try:
        process = ended_with_test(request, supervise.Popen(["/bin/sleep", "300"], keep=True))
        unnamed = ended_with_test(request, supervise.Popen(["/bin/sleep", "300"], keep=True, call_id=""))
    finally:
        supervise.CALL_ID.reset(token)

    with supervise.Record.load(process.record) as record:
        assert (record.call_id, record.waiting.kind) == ("call-1", supervise.INLINE_KIND)
        assert (record.waiting.instance_pid, record.waiting.instance_start) == (os.getpid(), supervise.start_time(os.getpid()))
        assert record.waiting.started_by_a_live_instance()
    with supervise.Record.load(unnamed.record) as other:
        assert (other.call_id, other.waiting.kind) == ("", "")
    for started in (process, unnamed):
        started.kill()
        started.wait()
        started.release()


# three megabytes and a little more of a known pattern, written by a supervised process to its stdout file
PATTERNED_STDOUT = textwrap.dedent(
    """
    import sys
    sys.stdout.buffer.write(bytes(range(256)) * (3 * 4096 + 1))
    """
)
"""A script that writes three megabytes and a little more of a known byte pattern to its stdout."""


def test_the_consumed_prefix_of_a_stream_file_is_freed_and_every_offset_keeps_its_byte(
    root: Path, scratch: Path, request: pytest.FixtureRequest
) -> None:
    process = ended_with_test(request, supervise.Popen([sys.executable, "-c", PATTERNED_STDOUT], stdout=subprocess.PIPE, keep=True))
    assert process.wait() == 0
    with supervise.Record.load(process.record) as record:
        stdout = Path(record.stdout)
    written = stdout.read_bytes()
    consumed = 2 * (1 << 20) + 5

    process.reclaim_stdout(consumed)

    status = os.stat(stdout)
    assert status.st_size == len(written)
    assert status.st_blocks * 512 <= len(written) - 2 * (1 << 20) + status.st_blksize
    with stdout.open("rb") as reader:
        reader.seek(consumed)
        assert reader.read() == written[consumed:]
    process.close_streams()
    process.release()


def test_a_record_whose_waiting_holds_fields_serena_does_not_write_is_still_read(root: Path) -> None:
    path = _write_record(root / supervise.OWNER / "process" / "r.json", call_id="c", waiting={"kind": "k", "since": "then"})

    [record] = supervise.records()
    record.close()

    assert (record.path, record.call_id, record.waiting) == (path, "c", supervise.Waiting("k"))


def test_the_records_are_the_unconsumed_rows_serena_owns_under_its_root(root: Path) -> None:
    unconsumed = _write_record(root / supervise.OWNER / "process" / "unconsumed.json")
    _write_record(root / supervise.OWNER / "process" / "consumed.json", consumed=True)
    _write_record(root / "another" / "process" / "another.json")

    assert _listed(supervise.records()) == [unconsumed]


def test_a_discarded_record_leaves_the_records_and_the_others_stay(root: Path) -> None:
    for identifier in ("kept", "discarded"):
        _write_record(root / supervise.OWNER / "process" / f"{identifier}.json")

    with supervise.Record.load(root / supervise.OWNER / "process" / "discarded.json") as loaded:
        loaded.discard()

    assert [record.path.stem for record in supervise.records()] == ["kept"]
    assert not has_row(root / supervise.OWNER / "process" / "discarded.json")


def test_a_discarded_record_whose_fifo_a_crashed_fresh_start_left_a_second_name_of_leaves_no_name_of_it(root: Path) -> None:
    record = _write_record(root / supervise.OWNER / "process" / "crashed.json")
    fifo = record.with_suffix(".in")
    os.mkfifo(fifo)
    # the name an instance holds a fresh start's FIFO by while its open waits, left when that instance ended mid-open
    os.link(fifo, record.with_suffix(".in.held"))

    with supervise.Record.load(record) as loaded:
        loaded.discard()

    assert sorted(path.name for path in record.parent.iterdir()) == []


def test_an_open_of_a_fifo_that_is_gone_raises_its_error_leaving_no_descriptor_or_second_name(scratch: Path) -> None:
    fifo, held = scratch / "gone.in", scratch / "gone.in.held"
    descriptors = psutil.Process().num_fds()

    with pytest.raises(FileNotFoundError):
        supervise._FifoOpen(str(fifo), str(held), os.open, "fifo-open-gone")

    assert psutil.Process().num_fds() == descriptors
    assert not held.exists()


def test_a_reader_whose_wakeup_cannot_be_made_raises_leaving_no_descriptor_of_its_file_open(scratch: Path) -> None:
    output = scratch / "test" / "process" / "named.out"
    output.parent.mkdir(parents=True)
    output.write_bytes(b"")
    record = _write_record(scratch / "test" / "process" / "named.json", pid=os.getpid(), start=supervise.start_time(os.getpid()))
    descriptors = psutil.Process().num_fds()

    # a kernel with neither kqueue nor epoll with pidfds
    def watching(descriptor: int | None, path: Path, processes: supervise.Processes) -> supervise.Wakeup:
        return supervise.Wakeup.watching(descriptor, path, processes, event_queues=())

    with pytest.raises(OSError, match=sys.platform):
        supervise._Follow(output, record, lambda: True, watching=watching)

    assert psutil.Process().num_fds() == descriptors


class _Interruption(BaseException):
    """What interrupts a take-up past every handler of an Exception, as a KeyboardInterrupt does."""


class _InterruptedClaims:
    """A journal whose claim of a call is interrupted, and which is asked nothing else."""

    def claim(self, call_id: str) -> None:
        raise _Interruption(call_id)

    def finish(self, call_id: str, result: object) -> None:
        raise AssertionError(f"the call {call_id} is finished")

    def resume(self, call_id: str) -> object:
        raise AssertionError(f"the call {call_id} is resumed")


class _Unanswering(supervise.Continuation):
    """A continuation no adoption here reaches the answer of."""

    def result(self, state: object, record: supervise.Record) -> object:
        raise AssertionError(f"the continuation of {record.path} answers")

    def failure(self, error: Exception) -> object:
        raise AssertionError(f"the continuation fails with {error}")


def test_an_adoption_interrupted_while_it_takes_up_a_record_closes_every_record_it_listed(
    root: Path, request: pytest.FixtureRequest
) -> None:
    continuations = supervise.Continuations()
    continuations.register("answering", _Unanswering())
    # each started by an instance that is gone, so each is taken up and its call claimed
    waiting = supervise.Waiting("answering", None, 1, "1.000000")
    left = [
        ended_with_test(request, supervise.Popen(["/bin/sleep", "300"], call_id=call_id, waiting=waiting, keep=True))
        for call_id in ("first", "second")
    ]
    descriptors = psutil.Process().num_fds()

    with pytest.raises(_Interruption):
        supervise.Adoption(_InterruptedClaims(), (), (), continuations).claim_calls()
    held = psutil.Process().num_fds()
    for process in left:
        process.kill()
        process.wait()

    assert held == descriptors


_RUNS = 6


def test_runs_that_each_end_and_are_discarded_leave_no_record(root: Path) -> None:
    for _ in range(_RUNS):
        supervise.Popen(["/usr/bin/true"]).communicate(timeout=5)

    assert SERVICE.list(root, supervise.OWNER) == []

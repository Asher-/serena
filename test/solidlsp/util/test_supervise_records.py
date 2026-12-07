"""
What serena reads of a process record and does with it, against the real brain-supervise program named by
BRAIN_SUPERVISE: the outcome, the liveness of the process a pid and start time name, the call and waiting kind a record
names, a timed-out run's record, and the freeing of a stream file's consumed prefix.
"""

import json
import os
import shutil
import subprocess
import sys
import textwrap
import threading
from collections.abc import Iterator
from pathlib import Path
from secrets import token_hex

import psutil
import pytest

from solidlsp.util import supervise
from test.conftest import SCRATCH_ROOT
from test.solidlsp.util.supervise_routes.support import write_record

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
    """The records' root, whose processes are killed after the test whatever it left running."""
    directory = scratch / "restart"
    monkeypatch.setenv(supervise.ROOT_ENV, str(directory))
    yield directory
    for path in (directory / supervise.OWNER / "process").glob("*.json"):
        if "ended_at" not in json.loads(path.read_text()):
            subprocess.run([supervise.program(), "stop", "-signal", "SIGKILL", str(path)], check=False, stderr=subprocess.DEVNULL)


def _enter_live(root: Path, *identifiers: str) -> None:
    """Enters each id into the index of serena's live records, as brain-supervise does before it writes a record."""
    index = root / supervise.OWNER / "live" / "process.json"
    index.parent.mkdir(parents=True, exist_ok=True)
    ids = json.loads(index.read_text()) if index.exists() else []
    index.write_text(json.dumps(ids + list(identifiers)))


def _live(root: Path) -> list[str]:
    """:return: the ids the index of serena's live records holds."""
    return json.loads((root / supervise.OWNER / "live" / "process.json").read_text())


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
            fields = json.loads(self._record.read_text())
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


@pytest.mark.parametrize("reader", [supervise.read_outcome, supervise.Record.load, supervise.Popen.adopt])
def test_a_record_that_is_not_an_object_is_refused_as_one_that_cannot_be_read_whole(root: Path, reader: object) -> None:
    record = root / "test" / "process" / "r.json"
    record.parent.mkdir(parents=True)
    record.write_text("[1]")

    with pytest.raises(ValueError):
        reader(record)  # type: ignore[operator]


def test_the_records_leave_out_one_that_is_not_an_object(root: Path) -> None:
    _enter_live(root, "listed")
    (root / supervise.OWNER / "process").mkdir(parents=True)
    (root / supervise.OWNER / "process" / "listed.json").write_text("[1]")

    assert _listed(supervise.records()) == []


def test_a_wait_on_a_record_that_is_gone_returns_an_end_no_one_recorded(root: Path) -> None:
    with supervise.Record(root / "gone.json", "", supervise.Waiting(), "", "") as record:
        assert record.wait() == supervise.Outcome(True, -1)


def test_a_wait_on_a_record_read_as_no_object_returns_the_end_the_write_replacing_it_holds(root: Path) -> None:
    path = root / "test" / "process" / "r.json"
    path.parent.mkdir(parents=True)
    path.write_text("[1]")
    outcomes: list[supervise.Outcome] = []
    with supervise.Record(path, "", supervise.Waiting(), "", "") as record:
        waiter = threading.Thread(target=lambda: outcomes.append(record.wait()), daemon=True)
        waiter.start()
        waiter.join(0.2)
        waited = waiter.is_alive()
        _write_record(path, ended_at="2026-11-28T00:00:00Z", exit_code=4)
        waiter.join(5)

    # a record that is no object holds no end, so the wait goes on until the write that replaces it
    assert waited
    assert outcomes == [supervise.Outcome(True, 4)]


def test_a_poll_of_a_live_process_whose_record_reads_as_no_object_reads_it_as_running(root: Path) -> None:
    process = supervise.Popen(["/bin/sleep", "300"], keep=True)
    fields = process.record.read_text()
    process.record.write_text("[1]")
    try:
        running = process.poll() is None
    finally:
        process.record.write_text(fields)
    process.kill()
    process.wait()

    assert running


def test_a_wait_on_a_live_process_whose_record_reads_as_no_object_reads_no_end_and_times_out(root: Path) -> None:
    process = supervise.Popen(["/bin/sleep", "300"], keep=True)
    fields = process.record.read_text()
    process.record.write_text("[1]")
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            process.wait(timeout=0)
    finally:
        process.record.write_text(fields)
    process.kill()
    process.wait()


def test_a_stop_of_a_record_that_is_gone_signals_nothing_and_returns_an_end_no_one_recorded(scratch: Path) -> None:
    sent: list[object] = []
    record = supervise.Record(
        scratch / "gone.json",
        "",
        supervise.Waiting(),
        "",
        "",
        run=lambda *args, **kwargs: sent.append(args),
        kill=lambda *args: sent.append(args),
    )

    with record:
        outcome = record.stop()

    assert (outcome, sent) == (supervise.Outcome(True, -1), [])


def test_a_record_whose_process_runs_is_read_as_not_ended(root: Path) -> None:
    process = supervise.Popen(["/bin/sleep", "300"], keep=True)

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


def test_the_start_time_is_the_one_the_supervisor_records(root: Path) -> None:
    process = supervise.Popen(["/bin/sleep", "300"], keep=True)
    fields = json.loads(process.record.read_text())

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


def test_a_process_started_while_a_call_is_served_names_the_call_and_the_inline_kind(root: Path) -> None:
    token = supervise.CALL_ID.set("call-1")
    try:
        process = supervise.Popen(["/bin/sleep", "300"], keep=True)
        unnamed = supervise.Popen(["/bin/sleep", "300"], keep=True, call_id="")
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


def test_the_consumed_prefix_of_a_stream_file_is_freed_and_every_offset_keeps_its_byte(root: Path, scratch: Path) -> None:
    process = supervise.Popen([sys.executable, "-c", PATTERNED_STDOUT], stdout=subprocess.PIPE, keep=True)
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
    _enter_live(root, "r")

    [record] = supervise.records()
    record.close()

    assert (record.path, record.call_id, record.waiting) == (path, "c", supervise.Waiting("k"))


def test_the_records_are_those_the_live_index_names_and_none_the_record_directory_holds_beside_them(root: Path) -> None:
    named = _write_record(root / supervise.OWNER / "process" / "named.json")
    _write_record(root / supervise.OWNER / "process" / "unnamed.json")
    _enter_live(root, "named", "unwritten")

    assert _listed(supervise.records()) == [named]


def test_a_discarded_record_leaves_the_live_index_and_the_others_stay(root: Path) -> None:
    for identifier in ("kept", "discarded"):
        _write_record(root / supervise.OWNER / "process" / f"{identifier}.json")
    _enter_live(root, "kept", "discarded")

    with supervise.Record.load(root / supervise.OWNER / "process" / "discarded.json") as loaded:
        loaded.discard()

    assert [record.path.stem for record in supervise.records()] == ["kept"]
    assert not (root / supervise.OWNER / "process" / "discarded.json").exists()


def test_a_record_the_live_index_does_not_name_is_discarded_leaving_the_index_as_it_was(root: Path) -> None:
    _write_record(root / supervise.OWNER / "process" / "kept.json")
    _write_record(root / supervise.OWNER / "process" / "stray.json")
    _enter_live(root, "kept")

    with supervise.Record.load(root / supervise.OWNER / "process" / "stray.json") as loaded:
        loaded.discard()

    assert _live(root) == ["kept"]


def test_a_discarded_record_whose_fifo_a_crashed_fresh_start_left_a_second_name_of_leaves_no_name_of_it(root: Path) -> None:
    record = _write_record(root / supervise.OWNER / "process" / "crashed.json")
    fifo = record.with_suffix(".in")
    os.mkfifo(fifo)
    # the name an instance holds a fresh start's FIFO by while its open waits, left when that instance ended mid-open
    os.link(fifo, record.with_suffix(".in.held"))

    with supervise.Record.load(record) as loaded:
        loaded.discard()

    assert sorted(path.name for path in record.parent.iterdir()) == []


def test_a_record_discarded_where_no_live_index_is_kept_writes_none(root: Path) -> None:
    _write_record(root / supervise.OWNER / "process" / "alone.json")

    with supervise.Record.load(root / supervise.OWNER / "process" / "alone.json") as loaded:
        loaded.discard()

    assert not (root / supervise.OWNER / "live" / "process.json").exists()
    assert _listed(supervise.records()) == []


def test_an_open_of_a_fifo_that_is_gone_raises_its_error_leaving_no_descriptor_or_second_name(scratch: Path) -> None:
    fifo, held = scratch / "gone.in", scratch / "gone.in.held"
    descriptors = psutil.Process().num_fds()

    with pytest.raises(FileNotFoundError):
        supervise._FifoOpen(str(fifo), str(held), os.open, "fifo-open-gone")

    assert psutil.Process().num_fds() == descriptors
    assert not held.exists()


def test_a_reader_whose_wakeup_cannot_be_made_raises_leaving_no_descriptor_of_its_file_open(scratch: Path) -> None:
    output = scratch / "named.out"
    output.write_bytes(b"")
    record = _write_record(scratch / "named.json", pid=os.getpid(), start=supervise.start_time(os.getpid()))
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


def test_an_adoption_interrupted_while_it_takes_up_a_record_closes_every_record_it_listed(root: Path) -> None:
    continuations = supervise.Continuations()
    continuations.register("answering", _Unanswering())
    # each started by an instance that is gone, so each is taken up and its call claimed
    left = [
        supervise.Popen(["/bin/sleep", "300"], call_id=call_id, waiting=supervise.Waiting("answering", None, 1, "1.000000"), keep=True)
        for call_id in ("first", "second")
    ]
    descriptors = psutil.Process().num_fds()

    with pytest.raises(_Interruption):
        supervise.Adoption(_InterruptedClaims(), (), (), continuations).adopt()
    held = psutil.Process().num_fds()
    for process in left:
        process.kill()
        process.wait()

    assert held == descriptors


_RUNS = 6


def test_runs_that_each_end_and_are_discarded_leave_the_index_of_live_records_as_it_was(root: Path) -> None:
    owner = root / supervise.OWNER
    before = supervise.LiveIndex(owner).ids()

    for _ in range(_RUNS):
        supervise.Popen(["/usr/bin/true"]).communicate(timeout=5)

    # neither serena's index nor the legacy index brain-supervise enters each run's id into holds an id of a discarded run
    legacy = owner / "live" / "process.json"
    assert supervise.LiveIndex(owner).ids() == before
    assert (json.loads(legacy.read_text()) if legacy.exists() else []) == before

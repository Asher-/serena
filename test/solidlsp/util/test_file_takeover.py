"""
The file takeover under concurrent claimers, driven through deterministic interleavings: one claimer at a time performs
one file operation, in an order a seeded schedule picks, so each interleaving is reproducible. Every write of the holder
file raises its generation by exactly one, and every retry of a claimer follows a write another claimer completed, so
the retries of a take never outnumber the other claimers' writes.
"""

import os
import random
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

from solidlsp.util.claim_file import ClaimFile
from solidlsp.util.file_takeover import FileTakeover, Outcome, TakeoverError, TakeoverFiles

_CLAIMERS = 3
_ROUNDS = 2
"""the takes each claimer makes, releasing what it took after each"""
_SCHEDULES = 6
_TURN_TIMEOUT = 5.0
"""the seconds a claimer waits for its turn before the test fails; a bound on a hang, never the ordering under test"""

_ENDED = "ended"
"""the owner that held the resource and ended before releasing it; a name beginning so is of an ended owner too"""


@dataclass(frozen=True)
class _Owner:
    """an owner whose aliveness the test decides: every claimer is alive, the owner that held the resource first is not"""

    name: str

    @property
    def tag(self) -> str:
        return self.name

    def is_alive(self) -> bool:
        return not self.name.startswith(_ENDED)

    def format(self) -> str:
        return self.name


def _parse(text: str) -> _Owner:
    return _Owner(text.strip())


class _Schedule:
    """
    Turns of the claimers at the file operations: only the claimer whose turn it is performs one, and the claimer that
    performed it picks who goes next, by a seeded choice among the claimers not yet finished.
    """

    def __init__(self, names: list[str], seed: int) -> None:
        self._random = random.Random(seed)
        self._unfinished = sorted(names)
        self._turns = {name: threading.Event() for name in names}
        self.step = 0
        """the number of file operations performed"""

    def begin(self) -> None:
        self._pass_turn()

    def take_turn(self, name: str) -> None:
        assert self._turns[name].wait(_TURN_TIMEOUT), f"{name} never got its turn"
        self._turns[name].clear()

    def end_turn(self) -> None:
        self.step += 1
        self._pass_turn()

    def finish(self, name: str) -> None:
        self.take_turn(name)
        self._unfinished.remove(name)
        self._pass_turn()

    def _pass_turn(self) -> None:
        if self._unfinished:
            self._turns[self._random.choice(self._unfinished)].set()


class _MemoryFiles(TakeoverFiles):
    """
    Files held in memory, shared by the claimers of a test, with the semantics the takeover relies on: a file is created
    whole and never changed, a link fails when its name exists, and a replace moves a file onto a name in one step.
    """

    def __init__(self, files: dict[Path, str]) -> None:
        self.files = files

    def create(self, path: Path, text: str) -> None:
        if path in self.files:
            raise FileExistsError(path)
        self.files[path] = text

    def link(self, source: Path, target: Path) -> None:
        if target in self.files:
            raise FileExistsError(target)
        self.files[target] = self.files[source]

    def read(self, path: Path) -> str | None:
        return self.files.get(path)

    def replace(self, source: Path, target: Path) -> None:
        self.files[target] = self.files.pop(source)

    def unlink(self, path: Path) -> None:
        self.files.pop(path, None)


class _ScheduledFiles(_MemoryFiles):
    """The file operations of one claimer, each performed in its turn, recording every write of the holder file."""

    def __init__(self, files: dict[Path, str], name: str, schedule: _Schedule, holder: Path, writes: list[tuple[str, int]]) -> None:
        super().__init__(files)
        self._name = name
        self._schedule = schedule
        self._holder = holder
        self._writes = writes

    def _in_turn(self, operation: Callable[[], object]) -> object:
        self._schedule.take_turn(self._name)
        try:
            return operation()
        finally:
            self._schedule.end_turn()

    def _record(self, source: Path, target: Path) -> None:
        if target == self._holder:
            self._writes.append((self._name, int(self.files[source].split()[0])))

    def create(self, path: Path, text: str) -> None:
        self._in_turn(lambda: super(_ScheduledFiles, self).create(path, text))

    def link(self, source: Path, target: Path) -> None:
        def link() -> None:
            super(_ScheduledFiles, self).link(source, target)
            self._record(source, target)

        self._in_turn(link)

    def read(self, path: Path) -> str | None:
        return self._in_turn(lambda: super(_ScheduledFiles, self).read(path))

    def replace(self, source: Path, target: Path) -> None:
        def replace() -> None:
            self._record(source, target)
            super(_ScheduledFiles, self).replace(source, target)

        self._in_turn(replace)

    def unlink(self, path: Path) -> None:
        self._in_turn(lambda: super(_ScheduledFiles, self).unlink(path))


@dataclass
class _Run:
    outcomes: dict[str, list[Outcome[_Owner]]]
    writes: list[tuple[str, int]]
    """each write of the holder file, in order: the claimer that wrote it and the generation written"""


_DIRECTORY = Path("/claims")
_HOLDER = _DIRECTORY / "resource.holder"


class _Claimer(threading.Thread):
    """A claimer that takes the resource ``_ROUNDS`` times in its turns, releasing what it took after each."""

    def __init__(self, name: str, files: dict[Path, str], schedule: _Schedule, writes: list[tuple[str, int]]) -> None:
        super().__init__(name=name, daemon=True)
        self._takeover = FileTakeover(_HOLDER, _Owner(name), _parse, _ScheduledFiles(files, name, schedule, _HOLDER, writes))
        self._schedule = schedule
        self.outcomes: list[Outcome[_Owner]] = []
        self.failure: BaseException | None = None

    def run(self) -> None:
        try:
            for _ in range(_ROUNDS):
                outcome = self._takeover.take()
                self.outcomes.append(outcome)
                if outcome.took:
                    self._takeover.release()
        except BaseException as e:
            self.failure = e
        finally:
            self._schedule.finish(self.name)


def _run_schedule(seed: int) -> _Run:
    files = {_HOLDER: f"0 held\n{_ENDED}"}
    names = [f"claimer-{i}" for i in range(_CLAIMERS)]
    schedule = _Schedule(names, seed)
    writes: list[tuple[str, int]] = []
    claimers = [_Claimer(name, files, schedule, writes) for name in names]
    for claimer in claimers:
        claimer.start()
    schedule.begin()
    for claimer in claimers:
        claimer.join(_TURN_TIMEOUT * 10)
        assert not claimer.is_alive(), f"a claimer did not finish under schedule {seed}"
    failures = [claimer.failure for claimer in claimers if claimer.failure is not None]
    if failures:
        raise failures[0]
    return _Run({claimer.name: claimer.outcomes for claimer in claimers}, writes)


@pytest.fixture(scope="module")
def runs() -> list[_Run]:
    """:return: the run under each of the seeded schedules, the seed being its index"""
    return [_run_schedule(seed) for seed in range(_SCHEDULES)]


def test_every_write_of_the_holder_file_raises_its_generation_by_one_and_every_retry_follows_another_claimers_write(
    runs: list[_Run],
) -> None:
    retries = 0
    for seed, run in enumerate(runs):
        # no write undoes or skips another: the generations written are 1, 2, 3, ... in the order written
        assert [generation for _, generation in run.writes] == list(range(1, len(run.writes) + 1)), f"schedule {seed}"
        writer_of = {generation: writer for writer, generation in run.writes}
        for name, outcomes in run.outcomes.items():
            for outcome in outcomes:
                # each retry consumed a distinct write that another claimer completed, observed in the order written
                observed = [change.after for change in outcome.changes]
                assert observed == sorted(set(observed)), f"schedule {seed}: {name} observed {observed}"
                assert all(writer_of[generation] != name for generation in observed), f"schedule {seed}: {name}"
                assert all(change.before < change.after for change in outcome.changes)
                retries += len(outcome.changes)

    assert retries > 0, "no schedule overtook an attempt, so none exercised a retry"


def test_the_retries_of_a_claimer_never_outnumber_the_writes_the_other_claimers_completed(runs: list[_Run]) -> None:
    for seed, run in enumerate(runs):
        for name, outcomes in run.outcomes.items():
            others_writes = sum(1 for writer, _ in run.writes if writer != name)
            assert sum(len(outcome.changes) for outcome in outcomes) <= others_writes, f"schedule {seed}: {name}"


def test_a_take_that_failed_under_a_schedule_names_the_live_owner_holding_or_taking_over_the_resource(runs: list[_Run]) -> None:
    for run in runs:
        for outcome in (outcome for outcomes in run.outcomes.values() for outcome in outcomes):
            assert outcome.took or (outcome.holder is not None and outcome.holder.is_alive())


def test_an_attempt_overtaken_by_no_new_write_raises() -> None:
    class _TokenTakenThenGone(_MemoryFiles):
        """another party creates the takeover token and removes it without ever writing the holder file"""

        def link(self, source: Path, target: Path) -> None:
            if target.name.endswith(".next"):
                raise FileExistsError(target)
            super().link(source, target)

        def read(self, path: Path) -> str | None:
            return None if path.name.endswith(".next") else super().read(path)

    files = _TokenTakenThenGone({_HOLDER: f"0 held\n{_ENDED}"})

    with pytest.raises(TakeoverError):
        FileTakeover(_HOLDER, _Owner("claimer"), _parse, files).take()


def test_a_released_resource_is_taken_and_a_held_one_is_refused_naming_its_holder() -> None:
    files = _MemoryFiles({})
    first = FileTakeover(_HOLDER, _Owner("first"), _parse, files)
    second = FileTakeover(_HOLDER, _Owner("second"), _parse, files)

    assert first.take().took
    refused = second.take()
    assert not refused.took and refused.holder == _Owner("first")

    first.release()
    assert second.take().took
    assert files.files == {_HOLDER: "2 held\nsecond"}


def test_a_refused_take_says_whether_the_owner_it_names_holds_the_resource_or_is_taking_it_over() -> None:
    holding = _MemoryFiles({_HOLDER: "0 held\nother"})
    taking = _MemoryFiles({_HOLDER: f"0 held\n{_ENDED}", _HOLDER.with_name(f"{_HOLDER.name}.0.next"): "1 held\nother"})

    refused = [FileTakeover(_HOLDER, _Owner("claimer"), _parse, files).take() for files in (holding, taking)]

    assert [(outcome.took, outcome.holder, outcome.taking_over) for outcome in refused] == [
        (False, _Owner("other"), False),
        (False, _Owner("other"), True),
    ]


def test_a_take_names_the_owners_it_displaced_that_ended_and_none_that_released() -> None:
    other = f"{_ENDED}-taking-over"
    held = _MemoryFiles({_HOLDER: f"0 held\n{_ENDED}"})
    taken_over = _MemoryFiles({_HOLDER: f"0 held\n{_ENDED}", _HOLDER.with_name(f"{_HOLDER.name}.0.next"): f"1 held\n{other}"})
    released = _MemoryFiles({_HOLDER: f"1 released\n{_ENDED}"})

    taken = [FileTakeover(_HOLDER, _Owner("claimer"), _parse, files).take() for files in (held, taken_over, released, _MemoryFiles({}))]

    assert [(outcome.took, outcome.ended) for outcome in taken] == [
        (True, (_Owner(_ENDED),)),
        (True, (_Owner(_ENDED), _Owner(other))),
        (True, ()),
        (True, ()),
    ]


def _contend_in_processes(holder: Path, count: int) -> list[bool]:
    """:return: whether each of ``count`` forked processes, let go at once, took the claim on ``holder``; none releases it"""
    go_read, go_write = os.pipe()
    report_read, report_write = os.pipe()
    children = []
    for _ in range(count):
        pid = os.fork()
        if pid == 0:
            os.close(go_write)
            os.close(report_read)
            os.read(go_read, 1)
            took = ClaimFile(holder).try_claim()
            os.write(report_write, b"1" if took else b"0")
            os._exit(0)
        children.append(pid)
    os.close(go_read)
    os.close(report_write)
    os.write(go_write, b"g" * count)  # the event every process waits on, written once for each, so they take the claim at once
    os.close(go_write)
    with os.fdopen(report_read, "rb") as reports:
        outcomes = reports.read()
    for pid in children:
        assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 0
    return [outcome == ord("1") for outcome in outcomes]


def test_of_processes_contending_on_the_filesystem_exactly_one_takes_and_after_it_ends_exactly_one_takes_over(
    tmp_path: Path,
) -> None:
    holder = tmp_path / "resource.claim"

    first = _contend_in_processes(holder, _CLAIMERS)
    assert len(first) == _CLAIMERS and first.count(True) == 1

    # the process that took the claim has ended without releasing it, so of the next contenders one takes it over
    second = _contend_in_processes(holder, _CLAIMERS)
    assert len(second) == _CLAIMERS and second.count(True) == 1
    assert holder.read_text().startswith("1 held\n")
    assert sorted(path.name for path in tmp_path.iterdir()) == ["resource.claim"]


def test_a_holder_file_written_before_generations_is_taken_over_from_its_ended_owner() -> None:
    files = _MemoryFiles({_HOLDER: _ENDED})

    assert FileTakeover(_HOLDER, _Owner("claimer"), _parse, files).take().took
    assert files.files == {_HOLDER: "1 held\nclaimer"}

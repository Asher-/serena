"""
Supervised processes stay tracked while many threads start and end them at once: the records serena holds are those of
exactly the processes still unconsumed, and each kept process this instance holds is taken by exactly one first use.
"""

import os
import threading
from collections.abc import Callable
from pathlib import Path

import pytest

from solidlsp.ls_survival import Holdings, LanguageServerState, LanguageServerStates
from solidlsp.util import supervise
from test.solidlsp.util.supervise_routes.support import write_record

_THREADS = 4


def _all_at_once(work: Callable[[int], None]) -> None:
    """Runs the work for each of :data:`_THREADS` indices, every thread released at the same moment."""
    start = threading.Barrier(_THREADS)
    failures: list[BaseException] = []

    def run(index: int) -> None:
        start.wait()
        try:
            work(index)
        except BaseException as failure:
            failures.append(failure)

    threads = [threading.Thread(target=run, args=(index,)) for index in range(_THREADS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)
    assert not failures, failures


@pytest.mark.skipif(not os.environ.get(supervise.PROGRAM_ENV), reason="BRAIN_SUPERVISE names no program")
def test_the_records_held_after_concurrent_starts_and_ends_are_exactly_those_of_the_unconsumed_processes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(supervise.ROOT_ENV, str(tmp_path))
    kept: list[supervise.Popen] = []

    # half the threads start a kept process, the other half run processes whose records are discarded as they end
    def start_or_run(index: int) -> None:
        if index % 2:
            kept.append(supervise.Popen(["/usr/bin/true"], call_id="", keep=True))
        else:
            supervise.run(["/usr/bin/true"])

    try:
        _all_at_once(start_or_run)

        assert sorted(record.path for record in supervise.records()) == sorted(process.record for process in kept)
    finally:
        for process in kept:
            process.release()

    assert supervise.records() == []


def _live_record(directory: Path, index: int, start: str) -> Path:
    """:return: a record of a live process, which is this test's own, whose kernel start time is the one given."""
    path = directory / "test" / "process" / f"20261120T000000-{index:04d}.json"
    # held, as every kept process serena starts is: its spec names this instance holder
    write_record(path, {"pid": os.getpid(), "start": start, "holder_pid": os.getpid(), "holder_start": start})
    return path


def _held_states(tmp_path: Path, states: LanguageServerStates) -> list[LanguageServerState]:
    """:return: a state of a live process for each thread, each held by this instance and saved, as a hold's caller leaves it"""
    records = tmp_path / "records"
    records.mkdir()
    start = supervise.start_time(os.getpid())
    held = [LanguageServerState(record=str(_live_record(records, index, start)), instance_pid=0) for index in range(_THREADS)]
    for state in held:
        state.hold()
        states.save(state)
    return held


def test_each_kept_process_held_while_first_uses_take_them_is_taken_exactly_once(tmp_path: Path) -> None:
    states = LanguageServerStates(["concurrent"], str(tmp_path / "states"))
    held = _held_states(tmp_path, states)
    holdings = Holdings()
    taken: list[LanguageServerState] = []

    # half the threads hold processes while the other half take them as first uses do
    def hold_or_take(index: int) -> None:
        if index % 2:
            for state in held[index // 2 :: _THREADS // 2]:
                holdings.hold(states, state)
        for _ in range(8):
            state = holdings.take(states)
            if state is not None:
                taken.append(state)

    _all_at_once(hold_or_take)
    while (state := holdings.take(states)) is not None:
        taken.append(state)

    assert sorted(state.record for state in taken) == sorted(state.record for state in held)

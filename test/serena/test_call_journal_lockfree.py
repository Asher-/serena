"""
The call journal under concurrency: calls received and answered on many threads at once all land in the journal whole,
a call id received on many threads at once is recorded once, every ``resume`` waiting on a call is released when the
call is finished, and of instances opening one journal at once exactly one opens it.
"""

import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from serena.call_journal import CallJournal, CallResult, JournalHeldError, NoCallError, _Owner
from solidlsp.util import supervise
from solidlsp.util.serial_executor import SerialExecutor
from test.serena.call_journal_waits import observed_waits

_THREADS = 8
_CALLS_PER_THREAD = 4

_HANG_FAULT_SECONDS = 10.0
"""
the seconds after which a thread of ``_at_once`` still running is taken to hang: a fault threshold, not a duration
estimate. What a thread's calls cost is the open, close and rename of their entries, which vary widely from run to run,
so these tests bound no duration of that work; they assert what the journal holds once every thread is done
"""


@pytest.fixture(autouse=True)
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv(supervise.ROOT_ENV, str(tmp_path))
    return tmp_path


def _at_once(count: int, work: Callable[[int], None]) -> None:
    """Runs ``work(i)`` for each i below ``count``, each on a thread of its own, all released together."""
    start = threading.Barrier(count)

    def run(i: int) -> None:
        start.wait()
        work(i)

    threads = [threading.Thread(target=run, args=(i,), daemon=True) for i in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=_HANG_FAULT_SECONDS)
        assert not thread.is_alive(), "a thread hung"


def test_calls_received_and_answered_on_many_threads_at_once_are_all_journaled_with_their_answers() -> None:
    journal = CallJournal()

    def write(i: int) -> None:
        for j in range(_CALLS_PER_THREAD):
            call_id = f"call-{i}-{j}"
            assert journal.receive(call_id, "the_tool", {"i": i, "j": j})
            journal.finish(call_id, CallResult(f"answer {i} {j}"))

    _at_once(_THREADS, write)

    for i in range(_THREADS):
        for j in range(_CALLS_PER_THREAD):
            assert journal.resume(f"call-{i}-{j}") == CallResult(f"answer {i} {j}")
    journal.close()


def test_a_call_id_received_on_many_threads_at_once_is_recorded_once() -> None:
    journal = CallJournal()
    recorded: list[bool] = []

    _at_once(_THREADS, lambda i: recorded.append(journal.receive("call-1", "the_tool", {"i": i})))

    assert recorded.count(True) == 1
    # the call is answered, so the owner it is keyed to ends with the close
    journal.finish("call-1", CallResult("answered"))
    journal.close()


def test_every_resume_waiting_on_a_call_is_released_with_its_answer_when_it_finishes(monkeypatch: pytest.MonkeyPatch) -> None:
    journal = CallJournal()
    waits = observed_waits(monkeypatch)
    journal.receive("call-1", "the_tool", {})
    answers: list[CallResult] = []
    resumes = [threading.Thread(target=lambda: answers.append(journal.resume("call-1")), daemon=True) for _ in range(_THREADS)]
    for resume in resumes:
        resume.start()
    waiting = {waits.get(timeout=1) for _ in resumes}
    assert waiting == set(resumes), "a resume did not wait for the call to finish"
    assert answers == [], "a resume answered before the call finished"

    journal.finish("call-1", CallResult("found"))
    for resume in resumes:
        resume.join(timeout=1)
        assert not resume.is_alive(), "a resume was not released when the call finished"

    assert answers == [CallResult("found")] * _THREADS
    journal.close()


class TestNoOwnerOutlivesTheCallsItHolds:
    """
    An owner thread lives only while this instance holds a call of it open: every change that leaves the call with none
    ends its owner, so the threads of the journal do not grow with the calls it has served.
    """

    @pytest.fixture
    def journal(self) -> Iterator[CallJournal]:
        journal = CallJournal()
        yield journal
        journal.close()

    @staticmethod
    def _answered(journal: CallJournal, call_id: str) -> None:
        journal.receive(call_id, "the_tool", {})
        journal.finish(call_id, CallResult("answered"))

    def test_the_retire_of_an_answered_call_leaves_no_owner(self, journal: CallJournal) -> None:
        self._answered(journal, "call-1")
        before = SerialExecutor.unretired()

        journal.retire("call-1")

        assert SerialExecutor.unretired() - before == set()

    def test_the_resume_of_an_answered_call_leaves_no_owner(self, journal: CallJournal) -> None:
        self._answered(journal, "call-1")
        before = SerialExecutor.unretired()

        assert journal.resume("call-1") == CallResult("answered")

        assert SerialExecutor.unretired() - before == set()

    def test_the_resume_of_an_unknown_call_leaves_no_owner(self, journal: CallJournal) -> None:
        before = SerialExecutor.unretired()

        with pytest.raises(NoCallError):
            journal.resume("call-unknown")

        assert SerialExecutor.unretired() - before == set()

    def test_a_second_receive_of_an_answered_call_leaves_no_owner(self, journal: CallJournal) -> None:
        self._answered(journal, "call-1")
        before = SerialExecutor.unretired()

        assert not journal.receive("call-1", "the_tool", {})

        assert SerialExecutor.unretired() - before == set()

    def test_a_call_received_after_the_close_is_refused_and_starts_no_owner(self, journal: CallJournal) -> None:
        journal.close()
        before = SerialExecutor.unretired()

        with pytest.raises(SerialExecutor.Ended):
            journal.receive("call-1", "the_tool", {})

        assert SerialExecutor.unretired() - before == set()

    def test_a_call_received_and_unanswered_keeps_its_owner_until_it_is_answered(self, journal: CallJournal) -> None:
        before = SerialExecutor.unretired()
        journal.receive("call-1", "the_tool", {})
        assert len(SerialExecutor.unretired() - before) == 1

        journal.finish("call-1", CallResult("answered"))

        assert SerialExecutor.unretired() - before == set()


class _StaleOnce(dict[str, _Owner]):
    """The journal's owners, whose first lookup finds an owner that another change retired once the lookup found it."""

    def __init__(self, stale: _Owner) -> None:
        super().__init__()
        self._stale: _Owner | None = stale

    def get(self, key: str, default: _Owner | None = None) -> _Owner | None:  # type: ignore[override]
        stale, self._stale = self._stale, None
        return stale if stale is not None else super().get(key, default)


class TestAChangeOvertakenOnItsCall:
    """
    A change to a call that another change overtakes, between finding the call's owner and running on it, runs on the
    owner that holds the call and leaves the call as that owner holds it.
    """

    @pytest.fixture
    def journal(self) -> Iterator[CallJournal]:
        journal = CallJournal()
        yield journal
        journal.close()

    @staticmethod
    def _claim_after_the_lookup(monkeypatch: pytest.MonkeyPatch, journal: CallJournal) -> tuple[list[CallResult | None], threading.Event]:
        """
        Makes a claim of the call land after a resume found it unclaimed and before it journals the restart.
        :return: what the resume's loss of the call returned, and the event set once it returned
        """
        entry, lose = journal._entry, journal._lose
        claimed: list[str] = []
        lost: list[CallResult | None] = []
        resumed = threading.Event()

        def entry_claimed_meanwhile(call_id: str) -> dict[str, Any]:
            if not claimed:
                journal.claim(call_id)
                claimed.append(call_id)
            return entry(call_id)

        def lose_observed(owner: _Owner, call_id: str) -> CallResult | None:
            lost.append(lose(owner, call_id))
            resumed.set()
            return lost[-1]

        monkeypatch.setattr(journal, "_entry", entry_claimed_meanwhile)
        monkeypatch.setattr(journal, "_lose", lose_observed)
        return lost, resumed

    def test_a_resume_overtaken_by_a_claim_of_a_call_an_ended_instance_received_answers_with_the_claimer_s_answer(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ended = CallJournal()
        ended.receive("call-1", "the_tool", {})
        ended.close()
        journal = CallJournal()
        lost, resumed = self._claim_after_the_lookup(monkeypatch, journal)
        answers: list[CallResult] = []
        resume = threading.Thread(target=lambda: answers.append(journal.resume("call-1")), daemon=True)
        resume.start()
        assert resumed.wait(timeout=1)
        assert lost == [None], "the resume journaled the restart of a call this instance claimed"

        journal.finish("call-1", CallResult("answered by the claimer"))
        resume.join(timeout=1)
        assert not resume.is_alive(), "the resume was not released when the claimer answered"

        assert answers == [CallResult("answered by the claimer")]
        assert journal.resume("call-1") == CallResult("answered by the claimer")
        journal.close()

    def test_an_owner_dropped_once_a_successor_holds_its_call_leaves_the_call_to_the_successor(self, journal: CallJournal) -> None:
        journal.receive("call-1", "the_tool", {})
        successor = journal._owners["call-1"]
        replaced = _Owner("call-journal[replaced]")

        journal._drop("call-1", replaced)

        assert journal._owners["call-1"] is successor
        with pytest.raises(SerialExecutor.Ended):
            replaced.submit(lambda: None)
        journal.finish("call-1", CallResult("answered"))
        assert journal.resume("call-1") == CallResult("answered")

    def test_a_change_finding_an_owner_retired_meanwhile_runs_on_a_fresh_owner(self, journal: CallJournal) -> None:
        stale = _Owner("call-journal[stale]")
        stale.retire()
        journal._owners = _StaleOnce(stale)

        assert journal.receive("call-1", "the_tool", {})

        assert journal._owners["call-1"] is not stale
        journal.finish("call-1", CallResult("answered"))
        assert journal.resume("call-1") == CallResult("answered")


class _ClosedWhileElecting(dict[str, _Owner]):
    """The journal's owners, whose first election lands after the journal's close has listed the owners it ends."""

    def __init__(self, journal: CallJournal) -> None:
        super().__init__()
        self._journal: CallJournal | None = journal

    def setdefault(self, key: str, default: _Owner) -> _Owner:  # type: ignore[override]
        journal, self._journal = self._journal, None
        if journal is not None:
            journal.close()
        return super().setdefault(key, default)


class TestACloseRacingTheCallsItEnds:
    """The journal's close ends every owner and the tenancy, whatever change to a call races it."""

    def test_a_close_meeting_an_owner_a_finish_retired_ends_the_other_calls_and_the_tenancy(self) -> None:
        journal = CallJournal()
        retired = _Owner("call-journal[retired]")
        retired.retire()
        journal._owners["call-retired"] = retired
        journal.receive("call-1", "the_tool", {})

        journal.close()

        assert journal.resume("call-1").is_error
        CallJournal().close()

    def test_an_owner_elected_as_the_close_lists_the_owners_runs_no_change_and_is_ended(self) -> None:
        journal = CallJournal()
        before = SerialExecutor.unretired()
        journal._owners = _ClosedWhileElecting(journal)

        with pytest.raises(SerialExecutor.Ended):
            journal.receive("call-1", "the_tool", {})

        assert SerialExecutor.unretired() - before == set()
        with pytest.raises(NoCallError):
            journal._entry("call-1")
        CallJournal().close()


def test_of_instances_opening_one_journal_at_once_exactly_one_opens_it() -> None:
    opened: list[CallJournal] = []
    refused: list[JournalHeldError] = []

    def open_journal(_: int) -> None:
        try:
            opened.append(CallJournal())
        except JournalHeldError as e:
            refused.append(e)

    _at_once(_THREADS, open_journal)

    assert len(opened) == 1
    assert len(refused) == _THREADS - 1
    opened[0].close()
    CallJournal().close()

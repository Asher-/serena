"""
The call journal under concurrency: calls received and answered on many threads at once all land in the journal whole,
a call id received on many threads at once is recorded once, every ``resume`` waiting on a call is released when the
call is finished, and of instances opening one journal at once exactly one opens it.
"""

import threading
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from serena.call_journal import CallJournal, CallResult, JournalHeldError, NoCallError
from solidlsp.util import supervise
from solidlsp.util.serial_executor import SerialExecutor
from test.serena.call_journal_waits import observed_waits

_THREADS = 8
_CALLS_PER_THREAD = 4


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
        thread.join(timeout=1)
        assert not thread.is_alive()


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

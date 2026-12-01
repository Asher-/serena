"""
A serial executor runs the work submitted to it one piece at a time, in submission order, on an owner thread of its own.
A piece whose end lies on another thread holds back the work submitted after it until that end has run; work is run in
the context variables of its submitter, and a failure of work nobody waits on is logged.
"""

import contextvars
import errno
import logging
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor

import pytest

from solidlsp.util.descriptor_exhaustion import DescriptorExhaustion
from solidlsp.util.serial_executor import SerialExecutor
from test.owner_leak_guard import fail_on_owners_left_alive

_WAIT = 1.0
"""the seconds a test waits on an event or a future before failing; a bound on a hang, never the ordering under test"""

_submitter: contextvars.ContextVar[str] = contextvars.ContextVar("submitter", default="unset")


class _CountingResponder(DescriptorExhaustion.Responder):
    """A responder that counts its calls instead of ending the process."""

    def __init__(self) -> None:
        self.calls = 0

    def respond(self) -> None:
        self.calls += 1


@pytest.fixture
def responder() -> Iterator[_CountingResponder]:
    """A counting responder, installed for the test and removed after it."""
    installed = _CountingResponder()
    DescriptorExhaustion.install(installed)
    yield installed
    DescriptorExhaustion.uninstall(installed)


_executors: list[SerialExecutor] = []
"""the executors the running test made, each retired with it"""


@pytest.fixture(autouse=True)
def _retire_executors() -> Iterator[None]:
    yield
    while _executors:
        _executors.pop().retire()


def _executor(name: str) -> SerialExecutor:
    """:return: a new executor, retired with the test"""
    executor = SerialExecutor(name)
    _executors.append(executor)
    return executor


class TestRun:
    def test_work_submitted_from_another_thread_returns_its_value_in_the_submitters_context(self) -> None:
        executor = _executor("test-run")
        _submitter.set("caller")

        assert executor.run(lambda: (_submitter.get(), threading.current_thread().name)) == ("caller", "test-run")


class TestPost:
    def test_posted_work_runs_on_the_owner_thread_in_the_posters_context(self) -> None:
        executor = _executor("test-post")
        _submitter.set("poster")
        ran: Future[tuple[str, str]] = Future()

        executor.post(lambda: ran.set_result((_submitter.get(), threading.current_thread().name)))

        assert ran.result(_WAIT) == ("poster", "test-post")

    def test_a_failure_of_posted_work_is_logged_and_reported_as_descriptor_exhaustion_and_later_work_still_runs(
        self, responder: _CountingResponder, caplog: pytest.LogCaptureFixture
    ) -> None:
        executor = _executor("test-post-failure")

        def exhausted() -> None:
            raise OSError(errno.EMFILE, "Too many open files")

        with caplog.at_level(logging.ERROR):
            executor.post(exhausted)
            after: Future[str] = Future()
            executor.post(lambda: after.set_result("after"))

            assert after.result(_WAIT) == "after"
        assert responder.calls == 1
        assert any("Error in work posted to test-post-failure" in record.getMessage() for record in caplog.records)


class TestRetire:
    def test_retiring_ends_the_owner_thread_once_the_work_submitted_before_has_run(self) -> None:
        executor = SerialExecutor("test-retire")
        owner: Future[threading.Thread] = Future()
        executor.post(lambda: owner.set_result(threading.current_thread()))

        executor.retire()

        thread = owner.result(_WAIT)
        thread.join(_WAIT)
        assert not thread.is_alive()

    def test_work_held_back_when_retired_runs_after_the_end_of_the_hold_and_then_the_owner_thread_ends(self) -> None:
        # bug://serena/executor/serial/end/backlog/loss, point 1
        executor = SerialExecutor("test-retire-held")
        release = threading.Event()
        order: list[str] = []
        owner: Future[threading.Thread] = Future()

        def then(result: None, error: BaseException | None) -> None:
            order.append("then")
            owner.set_result(threading.current_thread())

        executor.run(lambda: executor.hold_while("test-phase", lambda: release.wait(_WAIT), then))
        held: Future[None] = Future()
        executor.post(lambda: (order.append("held"), held.set_result(None)))
        executor.retire()
        release.set()

        held.result(_WAIT)
        assert order == ["then", "held"]
        thread = owner.result(_WAIT)
        thread.join(_WAIT)
        assert not thread.is_alive()

    def test_work_submitted_after_the_owner_thread_ended_fails_at_once(self) -> None:
        # bug://serena/executor/serial/end/backlog/loss, point 2
        executor = SerialExecutor("test-retire-after")
        owner = executor.run(threading.current_thread)
        executor.retire()
        owner.join(_WAIT)
        assert not owner.is_alive()

        assert _outcome_of(lambda: executor.run(lambda: "ran")).result(_WAIT) == SerialExecutor.Ended
        ran: list[str] = []
        executor.post(lambda: ran.append("ran"))
        assert ran == []

    def test_a_retirement_queued_after_the_owner_thread_ended_is_thrown_away_as_later_work_fails(self) -> None:
        executor = SerialExecutor("test-retire-twice")
        owner = executor.run(threading.current_thread)
        executor.retire()
        owner.join(_WAIT)
        assert not owner.is_alive()
        # a second retire queues its retirement to a thread that has ended, so the next submission takes it from the queue
        executor.retire()

        assert _outcome_of(lambda: executor.run(lambda: "ran")).result(_WAIT) == SerialExecutor.Ended
        assert _outcome_of(lambda: executor.run(lambda: "ran again")).result(_WAIT) == SerialExecutor.Ended

    def test_only_the_owner_thread_is_the_owner_thread(self) -> None:
        executor = SerialExecutor("test-is-owner")
        try:
            assert executor.run(executor.is_owner_thread)
            assert not executor.is_owner_thread()
        finally:
            executor.retire()

    def test_work_submitted_while_a_retired_owner_still_holds_fails_at_once_and_the_held_work_still_runs(self) -> None:
        # a submission racing the retirement: queued behind it while the owner thread has yet to end
        executor = SerialExecutor("test-retire-race")
        release = threading.Event()
        held: Future[None] = Future()
        executor.run(lambda: executor.hold_while("test-phase", lambda: release.wait(_WAIT), lambda result, error: None))
        executor.post(lambda: held.set_result(None))
        executor.retire()

        assert _outcome_of(lambda: executor.run(lambda: "ran")).result(_WAIT) == SerialExecutor.Ended
        assert not held.done()
        release.set()
        held.result(_WAIT)

    def test_work_queued_behind_the_piece_that_ends_the_owner_fails_and_is_not_run(self) -> None:
        executor = SerialExecutor("ending")
        begun, go, failed = threading.Event(), threading.Event(), threading.Event()
        ran: list[str] = []

        def ending() -> None:
            begun.set()
            assert go.wait(5)
            executor.end()
            ran.append("ending")

        executor.post(ending)
        assert begun.wait(5)
        executor.post(lambda: ran.append("queued"), on_ended=lambda _: failed.set())
        go.set()

        assert failed.wait(5)
        with pytest.raises(SerialExecutor.Ended):
            executor.run(lambda: ran.append("later"))
        assert ran == ["ending"]

    def test_work_held_back_behind_the_piece_that_ends_the_owner_fails_and_is_not_run(self) -> None:
        executor = SerialExecutor("ending")
        resume = threading.Event()
        failed = threading.Event()
        ran: list[str] = []
        executor.run(lambda: executor.hold_while("phase", lambda: resume.wait(5), lambda result, error: None))
        executor.post(executor.end)
        executor.post(lambda: ran.append("held back"), on_ended=lambda _: failed.set())
        resume.set()

        assert failed.wait(5)
        assert ran == []

    def test_an_end_off_the_owner_thread_is_refused(self) -> None:
        executor = SerialExecutor("refusing")
        try:
            with pytest.raises(RuntimeError, match="refusing"):
                executor.end()
            assert executor.run(lambda: "running") == "running"
        finally:
            executor.retire()


def _outcome_of(submission: Callable[[], object]) -> "Future[object]":
    """
    :param submission: a submission to an executor, made on a thread of its own so that a submission that never ends
        fails the test instead of hanging it
    :return: what the submission returned, or the type of what it raised
    """
    outcome: Future[object] = Future()

    def submit() -> None:
        try:
            outcome.set_result(submission())
        except BaseException as e:
            outcome.set_result(type(e))

    threading.Thread(target=submit, daemon=True).start()
    return outcome


class TestHoldWhile:
    def test_work_submitted_during_a_phase_runs_after_the_phase_hands_its_result_on(self) -> None:
        executor = _executor("test-hold")
        release = threading.Event()
        order: list[str] = []
        later_ran: Future[None] = Future()

        def phase() -> str:
            release.wait(_WAIT)
            return "started"

        def then(result: str | None, error: BaseException | None) -> None:
            order.append(f"then:{result}:{error}")

        executor.run(lambda: executor.hold_while("test-phase", phase, then))
        executor.post(lambda: (order.append("later"), later_ran.set_result(None)))
        release.set()

        later_ran.result(_WAIT)
        assert order == ["then:started:None", "later"]

    def test_a_phase_that_raises_hands_its_failure_on(self) -> None:
        executor = _executor("test-hold-failure")
        failure = RuntimeError("phase failed")
        outcome: Future[tuple[object, BaseException | None]] = Future()

        def phase() -> str:
            raise failure

        executor.run(lambda: executor.hold_while("test-phase", phase, lambda result, error: outcome.set_result((result, error))))

        assert outcome.result(_WAIT) == (None, failure)

    def test_a_hold_begun_off_the_owner_thread_is_refused(self) -> None:
        executor = _executor("test-hold-refused")

        with pytest.raises(RuntimeError, match="Only work running on test-hold-refused may hold it"):
            executor.hold_while("test-phase", lambda: None, lambda result, error: None)

    def test_a_failure_of_the_work_ending_a_hold_is_logged_and_the_held_work_still_runs(self, caplog: pytest.LogCaptureFixture) -> None:
        executor = _executor("test-hold-then-failure")
        release = threading.Event()
        later_ran: Future[str] = Future()

        def then(result: None, error: BaseException | None) -> None:
            raise RuntimeError("then failed")

        with caplog.at_level(logging.ERROR):
            executor.run(lambda: executor.hold_while("test-phase", lambda: release.wait(_WAIT), then))
            executor.post(lambda: later_ran.set_result("later"))
            release.set()

            assert later_ran.result(_WAIT) == "later"
        assert any("Error in work resuming test-hold-then-failure" in record.getMessage() for record in caplog.records)

    def test_work_ending_a_hold_may_hold_again_and_the_held_work_waits_for_the_second_phase(self) -> None:
        executor = _executor("test-hold-again")
        release = threading.Event()
        order: list[str] = []
        later_ran: Future[None] = Future()

        def second(result: str | None, error: BaseException | None) -> None:
            order.append(f"second:{result}")

        def first(result: str | None, error: BaseException | None) -> None:
            order.append(f"first:{result}")
            executor.hold_while("test-second-phase", lambda: "stopped", second)

        def first_phase() -> str:
            release.wait(_WAIT)
            return "started"

        executor.run(lambda: executor.hold_while("test-first-phase", first_phase, first))
        executor.post(lambda: (order.append("later"), later_ran.set_result(None)))
        release.set()

        later_ran.result(_WAIT)
        assert order == ["first:started", "second:stopped", "later"]


def _await_changes(executor: SerialExecutor, callers: int) -> tuple[dict[int, str], list[str]]:
    """:return: what each of ``callers`` threads got awaiting a change whose start and stop run on phase threads, and the trace"""
    trace: list[str] = []
    start = threading.Barrier(callers)

    def change(caller: int) -> str:
        start.wait(_WAIT)
        done: Future[str] = Future()

        def stopped(result: None, error: BaseException | None) -> None:
            trace.append(f"stopped:{caller}")
            done.set_result(f"changed:{caller}")

        def started(result: int | None, error: BaseException | None) -> None:
            trace.append(f"started:{caller}")
            executor.hold_while(f"stop:{caller}", lambda: None, stopped)

        executor.run(lambda: executor.hold_while(f"start:{caller}", lambda: caller, started))
        return done.result(_WAIT)

    with ThreadPoolExecutor(max_workers=callers) as submitters:
        return dict(enumerate(submitters.map(change, range(callers)))), trace


class TestSlotChanges:
    """
    The executor as its users drive it: submitters on threads of their own each await a change whose start and stop run
    on phase threads, while posted work and the retirement queue behind the changes.
    """

    def test_changes_awaited_from_many_threads_run_whole_one_after_another(self) -> None:
        executor = SerialExecutor("test-slot-changes")
        callers = 4
        try:
            results, trace = _await_changes(executor, callers)
        finally:
            executor.retire()

        assert results == {caller: f"changed:{caller}" for caller in range(callers)}
        # each change's start and stop are adjacent: no other change began between them
        pairs = [trace[index : index + 2] for index in range(0, len(trace), 2)]
        assert all(pair[0].split(":")[1] == pair[1].split(":")[1] and pair[0].startswith("started") for pair in pairs)
        assert len(trace) == 2 * callers

    def test_the_retirement_queued_behind_changes_awaited_from_many_threads_ends_the_owner(self) -> None:
        executor = SerialExecutor("test-slot-changes")
        _await_changes(executor, 4)

        owner: Future[threading.Thread] = Future()
        executor.post(lambda: owner.set_result(threading.current_thread()))
        executor.retire()
        owner.result(_WAIT).join(_WAIT)

        assert not owner.result(_WAIT).is_alive()


def test_an_executor_nothing_references_ends_only_at_its_retire() -> None:
    # owner_end_events: collection is no end event (considered-harmful://global/maintenance/collection)
    import gc

    executor = SerialExecutor("unreferenced")
    owner = executor.run(threading.current_thread)
    work_queue = executor._queue  # the retire's own channel, kept to end the thread after the check

    del executor
    gc.collect()

    assert owner.is_alive()
    # Garbage collection is no end event, so no public handle outlives the executor's collection: the assertion above,
    # owner.is_alive(), is public, and the private calls below only clean up the unreferenced owner thread after it.
    # The end of the owner as its retire ends it: its record as unretired goes, then the queue ends the thread.
    SerialExecutor._unretired.discard(owner)
    work_queue.put(None)
    owner.join(1.0)
    assert not owner.is_alive()


def test_an_executor_is_unretired_from_its_start_until_its_retire() -> None:
    before = SerialExecutor.unretired()
    executor = SerialExecutor("unretired")
    owner = executor.run(threading.current_thread)
    assert SerialExecutor.unretired() - before == {owner}

    executor.retire()

    assert owner not in SerialExecutor.unretired()


def test_a_process_lived_executor_is_never_counted_unretired() -> None:
    executor = SerialExecutor("process-lived", process_lived=True)
    try:
        owner = executor.run(threading.current_thread)
        assert owner not in SerialExecutor.unretired()
    finally:
        executor.retire()


def test_the_owner_leak_guard_fails_on_an_owner_a_test_left_alive_and_passes_on_one_it_ended() -> None:
    before = SerialExecutor.unretired()
    leaked = SerialExecutor("leaked-owner")
    try:
        with pytest.raises(pytest.fail.Exception, match=r"leaked-owner"):
            fail_on_owners_left_alive(before)
    finally:
        leaked.retire()

    fail_on_owners_left_alive(before)


def test_an_executor_started_on_first_work_has_no_thread_until_work_is_submitted() -> None:
    before = SerialExecutor.unretired()
    executor = SerialExecutor("first-work-idle", starts_on_first_work=True)

    assert SerialExecutor.unretired() == before

    executor.retire()


def test_an_executor_started_before_its_first_work_runs_that_work_on_the_thread_it_started() -> None:
    before = SerialExecutor.unretired()
    executor = SerialExecutor("first-work-started", starts_on_first_work=True)
    try:
        executor.start()
        [started] = SerialExecutor.unretired() - before

        assert executor.run(threading.current_thread) is started
        assert SerialExecutor.unretired() - before == {started}
    finally:
        executor.retire()


def test_concurrent_first_submits_to_an_executor_started_on_first_work_start_exactly_one_thread() -> None:
    before = SerialExecutor.unretired()
    executor = SerialExecutor("first-work-raced", starts_on_first_work=True)
    submitters = 8
    barrier = threading.Barrier(submitters)
    owners: list[threading.Thread] = []

    def submit() -> None:
        barrier.wait(_WAIT)
        owners.append(executor.run(threading.current_thread))

    threads = [threading.Thread(target=submit) for _ in range(submitters)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(_WAIT)
    try:
        assert len(owners) == submitters
        assert SerialExecutor.unretired() - before == set(owners)
        assert len(set(owners)) == 1
    finally:
        executor.retire()


def test_retiring_an_executor_whose_first_work_never_came_starts_nothing_and_fails_later_work() -> None:
    before = SerialExecutor.unretired()
    executor = SerialExecutor("first-work-never", starts_on_first_work=True)

    executor.retire()

    assert SerialExecutor.unretired() == before
    with pytest.raises(SerialExecutor.Ended):
        executor.run(lambda: None)
    assert SerialExecutor.unretired() == before


def _no_thread_named(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """Makes the start of every thread of the given name raise, as it does when the process can start no more threads."""
    start = threading.Thread.start

    def failing(thread: threading.Thread) -> None:
        if thread.name == name:
            raise RuntimeError("can't start new thread")
        start(thread)

    monkeypatch.setattr(threading.Thread, "start", failing)


def test_work_submitted_to_an_owner_whose_thread_cannot_start_fails_and_later_work_fails_too(monkeypatch: pytest.MonkeyPatch) -> None:
    _no_thread_named(monkeypatch, "unstartable-owner")
    executor = SerialExecutor("unstartable-owner", starts_on_first_work=True)

    with pytest.raises(SerialExecutor.Ended):
        executor.run(lambda: None)
    with pytest.raises(SerialExecutor.Ended):
        executor.run(lambda: None)
    assert all(thread.name != "unstartable-owner" for thread in SerialExecutor.unretired())


def test_a_phase_whose_thread_cannot_start_hands_its_failure_on_and_the_held_work_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    executor = _executor("held-owner")
    _no_thread_named(monkeypatch, "unstartable-phase")
    handed_on: Future[BaseException | None] = Future()
    later: Future[str] = Future()

    executor.post(lambda: executor.hold_while("unstartable-phase", lambda: None, lambda result, error: handed_on.set_result(error)))
    executor.post(lambda: later.set_result("later"))

    assert isinstance(handed_on.result(timeout=5), RuntimeError)
    assert later.result(timeout=5) == "later"

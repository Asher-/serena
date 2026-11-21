"""
A serial executor runs the work submitted to it one piece at a time, in submission order, on an owner thread of its own.
A piece whose end lies on another thread holds back the work submitted after it until that end has run; work is run in
the context variables of its submitter, and a failure of work nobody waits on is logged.
"""

import contextvars
import errno
import logging
import threading
from collections.abc import Iterator
from concurrent.futures import Future

import pytest

from solidlsp.util.descriptor_exhaustion import DescriptorExhaustion
from solidlsp.util.serial_executor import SerialExecutor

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


class TestRun:
    def test_work_submitted_from_another_thread_returns_its_value_in_the_submitters_context(self) -> None:
        executor = SerialExecutor("test-run")
        _submitter.set("caller")

        assert executor.run(lambda: (_submitter.get(), threading.current_thread().name)) == ("caller", "test-run")


class TestPost:
    def test_posted_work_runs_on_the_owner_thread_in_the_posters_context(self) -> None:
        executor = SerialExecutor("test-post")
        _submitter.set("poster")
        ran: Future[tuple[str, str]] = Future()

        executor.post(lambda: ran.set_result((_submitter.get(), threading.current_thread().name)))

        assert ran.result(_WAIT) == ("poster", "test-post")

    def test_a_failure_of_posted_work_is_logged_and_reported_as_descriptor_exhaustion_and_later_work_still_runs(
        self, responder: _CountingResponder, caplog: pytest.LogCaptureFixture
    ) -> None:
        executor = SerialExecutor("test-post-failure")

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


class TestHoldWhile:
    def test_work_submitted_during_a_phase_runs_after_the_phase_hands_its_result_on(self) -> None:
        executor = SerialExecutor("test-hold")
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
        executor = SerialExecutor("test-hold-failure")
        failure = RuntimeError("phase failed")
        outcome: Future[tuple[object, BaseException | None]] = Future()

        def phase() -> str:
            raise failure

        executor.run(lambda: executor.hold_while("test-phase", phase, lambda result, error: outcome.set_result((result, error))))

        assert outcome.result(_WAIT) == (None, failure)

    def test_a_hold_begun_off_the_owner_thread_is_refused(self) -> None:
        executor = SerialExecutor("test-hold-refused")

        with pytest.raises(RuntimeError, match="Only work running on test-hold-refused may hold it"):
            executor.hold_while("test-phase", lambda: None, lambda result, error: None)

    def test_a_failure_of_the_work_ending_a_hold_is_logged_and_the_held_work_still_runs(self, caplog: pytest.LogCaptureFixture) -> None:
        executor = SerialExecutor("test-hold-then-failure")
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
        executor = SerialExecutor("test-hold-again")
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


class TestSlotChanges:
    """
    The executor as its users drive it: submitters on threads of their own each await a change whose start and stop run
    on phase threads, while posted work and the retirement queue behind the changes.
    """

    def test_changes_awaited_from_many_threads_run_whole_one_after_another(self) -> None:
        executor = SerialExecutor("test-slot-changes")
        callers = 4
        trace: list[str] = []
        start = threading.Barrier(callers)

        def change(caller: int) -> str:
            done: Future[str] = Future()

            def stopped(result: None, error: BaseException | None) -> None:
                trace.append(f"stopped:{caller}")
                done.set_result(f"changed:{caller}")

            def started(result: int | None, error: BaseException | None) -> None:
                trace.append(f"started:{caller}")
                executor.hold_while(f"stop:{caller}", lambda: None, stopped)

            executor.run(lambda: executor.hold_while(f"start:{caller}", lambda: caller, started))
            return done.result(_WAIT)

        results: dict[int, str] = {}

        def caller_thread(caller: int) -> None:
            start.wait(_WAIT)
            results[caller] = change(caller)

        threads = [threading.Thread(target=caller_thread, args=(caller,)) for caller in range(callers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(_WAIT)

        owner: Future[threading.Thread] = Future()
        executor.post(lambda: owner.set_result(threading.current_thread()))
        executor.retire()
        owner.result(_WAIT).join(_WAIT)

        assert results == {caller: f"changed:{caller}" for caller in range(callers)}
        # each change's start and stop are adjacent: no other change began between them
        pairs = [trace[index : index + 2] for index in range(0, len(trace), 2)]
        assert all(pair[0].split(":")[1] == pair[1].split(":")[1] and pair[0].startswith("started") for pair in pairs)
        assert len(trace) == 2 * callers
        assert not owner.result(_WAIT).is_alive()

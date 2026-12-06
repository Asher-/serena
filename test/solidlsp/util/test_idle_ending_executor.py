"""
An executor whose owner thread ends once no submitted work remains runs each piece of work once, in order and beside no
other, whenever the work meets an owner that is ending.
"""

import functools
import logging
import threading
import weakref
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from typing import Any

import pytest

from solidlsp.util.serial_executor import IdleEndingExecutor, SerialExecutor

_BOUND = 5.0
"""the seconds a wait lasts before its test fails; a bound on a hang, never the ordering under test"""


@pytest.fixture
def executor() -> Iterator[IdleEndingExecutor]:
    made = IdleEndingExecutor("test-owner")
    yield made
    made.retire()


def _submit(fn: Callable[..., Any], *args: Any) -> "Future[Any]":
    """
    Calls ``fn`` on a daemon thread of its own. A call that never returns leaves only its thread behind, which neither the
    test nor the process waits for, so a wait on the call's result with a bound fails the test within that bound.

    :return: the call's result, or what it raised
    """
    future: Future[Any] = Future()

    def call() -> None:
        try:
            future.set_result(fn(*args))
        except BaseException as e:
            future.set_exception(e)

    threading.Thread(target=call, daemon=True).start()
    return future


def _owners() -> list[threading.Thread]:
    """:return: the unretired owner threads of the executors under test"""
    return [thread for thread in SerialExecutor.unretired() if thread.name == "test-owner"]


class _GatedEnd:
    """Holds an owner at the step by which it ends: before it takes the step, or after it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, before: bool) -> None:
        self.reached = threading.Event()
        self.go = threading.Event()
        follow = IdleEndingExecutor._Node.follow

        def gated(node: IdleEndingExecutor._Node, successor: IdleEndingExecutor._Node) -> IdleEndingExecutor._Node:
            if not isinstance(successor, IdleEndingExecutor._End) or self.reached.is_set():
                return follow(node, successor)
            followed = None if before else follow(node, successor)
            self.reached.set()
            assert self.go.wait(_BOUND)
            return follow(node, successor) if followed is None else followed

        monkeypatch.setattr(IdleEndingExecutor._Node, "follow", gated)


def test_executors_that_have_run_their_work_have_no_owner() -> None:
    executors = [IdleEndingExecutor("test-owner") for _ in range(50)]

    assert [executor.run(lambda: 1) for executor in executors] == [1] * 50

    assert _owners() == []
    for executor in executors:
        executor.retire()


def test_work_submitted_from_many_threads_runs_once_each_in_its_threads_order_and_beside_no_other(executor: IdleEndingExecutor) -> None:
    threads, pieces = 8, 40
    ran: list[tuple[int, int]] = []
    running: list[object] = []

    def work(submitter: int, piece: int) -> None:
        running.append(object())
        assert len(running) == 1
        ran.append((submitter, piece))
        running.pop()

    def submit(submitter: int) -> None:
        for piece in range(pieces):
            executor.run(functools.partial(work, submitter, piece))

    for submitted in [_submit(submit, submitter) for submitter in range(threads)]:
        submitted.result(_BOUND)

    for submitter in range(threads):
        assert [piece for by, piece in ran if by == submitter] == list(range(pieces))
    assert len(ran) == threads * pieces
    assert _owners() == []


@pytest.mark.parametrize("before", [True, False], ids=["before-the-end", "after-the-end"])
def test_work_that_meets_an_ending_owner_runs_once_after_the_work_before_it(
    executor: IdleEndingExecutor, monkeypatch: pytest.MonkeyPatch, before: bool
) -> None:
    gate = _GatedEnd(monkeypatch, before)
    ran: list[tuple[str, threading.Thread]] = []
    first = _submit(executor.run, lambda: ran.append(("first", threading.current_thread())))
    assert gate.reached.wait(_BOUND)

    second = _submit(executor.run, lambda: ran.append(("second", threading.current_thread())))
    if not before:
        # the owner has ended, so the next one runs the work while that one has not yet returned
        second.result(_BOUND)
    gate.go.set()
    first.result(_BOUND)
    second.result(_BOUND)

    assert [name for name, _ in ran] == ["first", "second"]
    assert (ran[0][1] is not ran[1][1]) or before


def test_work_linked_before_the_owner_takes_the_step_to_end_is_run_by_that_owner(
    executor: IdleEndingExecutor, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = _GatedEnd(monkeypatch, before=True)
    owners: list[threading.Thread] = []
    linked = threading.Event()
    follow = IdleEndingExecutor._Node.follow

    def observed(node: IdleEndingExecutor._Node, successor: IdleEndingExecutor._Node) -> IdleEndingExecutor._Node:
        followed = follow(node, successor)
        if isinstance(successor, IdleEndingExecutor._Work) and followed is successor and gate.reached.is_set():
            linked.set()
        return followed

    monkeypatch.setattr(IdleEndingExecutor._Node, "follow", observed)
    first = _submit(executor.run, lambda: owners.append(threading.current_thread()))
    assert gate.reached.wait(_BOUND)
    second = _submit(executor.run, lambda: owners.append(threading.current_thread()))
    assert linked.wait(_BOUND)
    gate.go.set()
    first.result(_BOUND)
    second.result(_BOUND)

    assert owners[0] is owners[1]


def test_work_submitted_by_the_work_running_runs_at_once(executor: IdleEndingExecutor) -> None:
    assert executor.run(lambda: executor.run(lambda: "inner")) == "inner"


def test_the_work_raising_fails_its_caller_and_the_work_after_it_runs(executor: IdleEndingExecutor) -> None:
    def fail() -> None:
        raise LookupError("failed")

    with pytest.raises(LookupError):
        executor.run(fail)
    assert executor.run(lambda: 2) == 2


def test_work_submitted_before_the_retire_runs_and_work_after_it_fails(executor: IdleEndingExecutor) -> None:
    running, release = threading.Event(), threading.Event()
    first = _submit(executor.run, lambda: (running.set(), release.wait(_BOUND))[1])
    assert running.wait(_BOUND)

    executor.retire()

    with pytest.raises(SerialExecutor.Ended):
        executor.run(lambda: None)
    release.set()
    assert first.result(_BOUND)
    executor.retire()
    assert _owners() == []


def test_an_executor_retired_while_it_has_no_owner_runs_no_work_after_it(executor: IdleEndingExecutor) -> None:
    executor.run(lambda: None)
    executor.retire()

    with pytest.raises(SerialExecutor.Ended):
        executor.run(lambda: None)
    assert _owners() == []


def test_work_whose_owner_thread_cannot_start_is_run_by_its_caller_and_so_is_later_work(
    executor: IdleEndingExecutor, monkeypatch: pytest.MonkeyPatch
) -> None:
    start = threading.Thread.start
    callers: list[threading.Thread] = []

    def failing(thread: threading.Thread) -> None:
        # the process can start no more threads for an owner
        if thread.name == "test-owner":
            raise RuntimeError("can't start new thread")
        start(thread)

    monkeypatch.setattr(threading.Thread, "start", failing)

    assert executor.run(lambda: callers.append(threading.current_thread()) or 1) == 1
    assert executor.run(lambda: callers.append(threading.current_thread()) or 2) == 2
    assert callers == [threading.current_thread()] * 2
    assert _owners() == []


def test_work_posted_to_an_executor_with_no_owner_starts_one_that_runs_it_and_ends(executor: IdleEndingExecutor) -> None:
    ran: list[threading.Thread] = []
    done = threading.Event()

    executor.post(lambda: (ran.append(threading.current_thread()), done.set()))

    assert done.wait(_BOUND)
    assert ran[0] is not threading.current_thread()
    assert ran[0].name == "test-owner"
    ran[0].join(_BOUND)
    assert _owners() == []


def test_work_posted_while_the_owner_is_busy_returns_at_once_and_runs_after_the_work_before_it(executor: IdleEndingExecutor) -> None:
    running, release, done = threading.Event(), threading.Event(), threading.Event()
    ran: list[str] = []
    first = _submit(executor.run, lambda: (running.set(), release.wait(_BOUND), ran.append("first")))
    assert running.wait(_BOUND)

    executor.post(lambda: (ran.append("posted"), done.set()))

    assert ran == []
    release.set()
    first.result(_BOUND)
    assert done.wait(_BOUND)
    assert ran == ["first", "posted"]


def test_work_posted_to_a_retired_executor_is_not_run_and_is_logged(executor: IdleEndingExecutor, caplog: pytest.LogCaptureFixture) -> None:
    ran: list[str] = []
    executor.retire()

    with caplog.at_level(logging.WARNING, logger="solidlsp.util.serial_executor"):
        executor.post(lambda: ran.append("posted"))

    assert ran == []
    assert _owners() == []
    assert [record.getMessage() for record in caplog.records] == ["Work posted to test-owner is not run: it has ended"]


class _Captured:
    """An object a piece of work refers to, whose reachability the test observes through a weak reference."""


def test_an_executor_whose_work_has_returned_keeps_nothing_the_work_referred_to(executor: IdleEndingExecutor) -> None:
    captured = _Captured()
    reference = weakref.ref(captured)

    executor.run(functools.partial(lambda _: None, captured))
    del captured

    assert reference() is None


def test_an_executor_whose_posted_work_has_run_keeps_nothing_the_work_referred_to(executor: IdleEndingExecutor) -> None:
    captured = _Captured()
    reference = weakref.ref(captured)
    owner: Future[threading.Thread] = Future()

    executor.post(functools.partial(lambda _: owner.set_result(threading.current_thread()), captured))
    del captured
    # the owner thread ends once the posted work has run and nothing follows it
    owner.result(timeout=_BOUND).join(_BOUND)

    assert reference() is None

"""
Behaviour of a :class:`TaskExecutor` whose tasks are issued from many threads at once.
"""

import concurrent.futures
import queue
import threading
from collections.abc import Callable
from types import SimpleNamespace

import pytest

from serena.task_executor import TaskExecutor

_ISSUER_COUNT = 4
_TASKS_PER_ISSUER = 5
_GATE_TIMEOUT = 5.0
"""the seconds a test waits on a gate or a thread before failing; a bound on a hang, never the ordering under test"""
_IDLE_WINDOW = 0.05
"""the idle window of the executors whose idle worker a test acts on"""


def _use_task_queue_type(monkeypatch: pytest.MonkeyPatch, task_queue_type: type) -> None:
    """Makes the executors created from now on queue their tasks in a queue of the given type."""
    monkeypatch.setattr("serena.task_executor.queue", SimpleNamespace(SimpleQueue=task_queue_type, Empty=queue.Empty))


def _issue_from_many_threads(executor: TaskExecutor, body_of: Callable[[int], Callable[[], object]]) -> list[TaskExecutor.Task]:
    """
    :param executor: the executor to issue to
    :param body_of: maps an issue number to the body of the task issued under it
    :return: every issued task
    """
    start = threading.Barrier(_ISSUER_COUNT)

    def issue(issuer: int) -> list[TaskExecutor.Task]:
        start.wait()
        return [
            executor.issue_task(body_of(issuer * _TASKS_PER_ISSUER + i), name=f"t{issuer}-{i}", logged=False)
            for i in range(_TASKS_PER_ISSUER)
        ]

    with concurrent.futures.ThreadPoolExecutor(max_workers=_ISSUER_COUNT) as pool:
        batches = list(pool.map(issue, range(_ISSUER_COUNT)))
    return [task for batch in batches for task in batch]


def test_tasks_issued_concurrently_each_run_once_and_never_overlap() -> None:
    executor = TaskExecutor("ConcurrentIssue")
    runs: list[int] = []
    running = threading.Event()
    overlaps: list[int] = []

    def body_of(number: int):
        def body() -> int:
            if running.is_set():
                overlaps.append(number)
            running.set()
            runs.append(number)
            running.clear()
            return number

        return body

    tasks = _issue_from_many_threads(executor, body_of)

    assert sorted(task.result(timeout=5) for task in tasks) == list(range(_ISSUER_COUNT * _TASKS_PER_ISSUER))
    assert sorted(runs) == list(range(_ISSUER_COUNT * _TASKS_PER_ISSUER))
    assert overlaps == []
    executor.shutdown()


def test_each_issuer_sees_its_tasks_run_in_issue_order() -> None:
    executor = TaskExecutor("ConcurrentOrder")
    runs: list[int] = []

    tasks = _issue_from_many_threads(executor, lambda number: (lambda: runs.append(number)))
    for task in tasks:
        task.result(timeout=5)

    for issuer in range(_ISSUER_COUNT):
        own = [number for number in runs if number // _TASKS_PER_ISSUER == issuer]
        assert own == sorted(own)
    executor.shutdown()


def test_tasks_issued_while_the_worker_goes_idle_all_run() -> None:
    """
    With an idle window far shorter than the gaps between issues, the worker relinquishes itself again and again
    while tasks keep arriving; every task still runs.
    """
    executor = TaskExecutor("IdleRace", idle_keepalive_seconds=0.0005)
    gate = threading.Event()

    def body_of(number: int):
        def body() -> int:
            gate.wait(0.0002)
            return number

        return body

    tasks = _issue_from_many_threads(executor, body_of)

    assert sorted(task.result(timeout=5) for task in tasks) == list(range(_ISSUER_COUNT * _TASKS_PER_ISSUER))
    executor.shutdown()


def test_a_task_issued_after_shutdown_is_cancelled() -> None:
    executor = TaskExecutor("AfterShutdown")
    executor.shutdown()

    task = executor.issue_task(lambda: 1, name="late")

    with pytest.raises(concurrent.futures.CancelledError):
        task.result(timeout=5)


def test_tasks_queued_at_shutdown_are_cancelled_and_the_running_one_finishes() -> None:
    executor = TaskExecutor("QueuedAtShutdown")
    started = threading.Event()
    release = threading.Event()

    def hold() -> str:
        started.set()
        release.wait(1)
        return "done"

    running = executor.issue_task(hold, name="running")
    queued = [executor.issue_task(lambda: 1, name=f"queued{i}") for i in range(5)]
    assert started.wait(1)
    executor.shutdown()
    release.set()

    assert running.result(timeout=1) == "done"
    for task in queued:
        with pytest.raises(concurrent.futures.CancelledError):
            task.result(timeout=5)


def test_a_task_issued_as_the_worker_goes_idle_and_before_it_withdraws_is_run_by_that_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    A task issued once the worker's idle window has passed, while the worker is still the queue's worker, starts no
    worker of its own; the idle worker finds it queued and runs it.

    The queue type is patched rather than passed to the executor: the instant between the idle wait timing out and the
    worker withdrawing is reached only from inside the queue, and a constructor parameter for the queue would be
    production surface that nothing but this test uses.
    """
    constructed = threading.Event()
    idle_issue_made = threading.Event()
    executors: list[TaskExecutor] = []
    issued: list[TaskExecutor.Task] = []
    idle_workers: list[threading.Thread] = []
    taken_by: list[threading.Thread] = []

    class _IssueOnFirstIdle(queue.SimpleQueue):
        """
        a task queue whose first wait to time out issues a task before it reports the queue empty, and which records the
        thread that takes each task
        """

        def get(self, block: bool = True, timeout: float | None = None):  # type: ignore[no-untyped-def]
            try:
                item = super().get(block, timeout)
                if item is not None:
                    taken_by.append(threading.current_thread())
                return item
            except queue.Empty:
                if not issued:
                    assert constructed.wait(_GATE_TIMEOUT)
                    idle_workers.append(threading.current_thread())
                    issued.append(executors[0].issue_task(lambda: "ran", name="at-idle"))
                    idle_issue_made.set()
                raise

    _use_task_queue_type(monkeypatch, _IssueOnFirstIdle)
    executor = TaskExecutor("IdleReclaim", idle_keepalive_seconds=_IDLE_WINDOW)
    executors.append(executor)
    constructed.set()
    try:
        # the task issued as the worker went idle is taken up and run by the worker that went idle
        assert idle_issue_made.wait(_GATE_TIMEOUT)
        (task,) = issued
        assert task.result(timeout=_GATE_TIMEOUT) == "ran"
        assert taken_by == idle_workers
    finally:
        executor.shutdown()


def test_a_task_issued_after_the_idle_worker_withdrew_is_run_by_the_worker_its_issue_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    A task issued once the idle worker has withdrawn as the queue's worker starts a worker of its own, which runs it;
    the idle worker, finding the queue claimed by that worker, exits.

    The queue type is patched rather than passed to the executor: the instant after the worker withdraws and before it
    checks the queue again is reached only from inside the queue, and a constructor parameter for the queue would be
    production surface that nothing but this test uses.
    """
    constructed = threading.Event()
    withdrawn_issue_made = threading.Event()
    release = threading.Event()
    executors: list[TaskExecutor] = []
    issued: list[TaskExecutor.Task] = []
    first_workers: list[threading.Thread] = []
    taken_by: list[threading.Thread] = []

    class _IssueOnWithdrawal(queue.SimpleQueue):
        """
        a task queue whose first worker, on checking the queue after its withdrawal, issues a task; any later worker waits
        for the test's release before it takes a task. It records the thread that takes each task.
        """

        def get(self, block: bool = True, timeout: float | None = None):  # type: ignore[no-untyped-def]
            if not first_workers:
                first_workers.append(threading.current_thread())
            elif threading.current_thread() is not first_workers[0]:
                assert release.wait(_GATE_TIMEOUT)
            item = super().get(block, timeout)
            if item is not None:
                taken_by.append(threading.current_thread())
            return item

        def empty(self) -> bool:
            if threading.current_thread() is first_workers[0] and not issued:
                assert constructed.wait(_GATE_TIMEOUT)
                issued.append(executors[0].issue_task(lambda: "ran", name="after-withdrawal"))
                withdrawn_issue_made.set()
            return super().empty()

    _use_task_queue_type(monkeypatch, _IssueOnWithdrawal)
    executor = TaskExecutor("IdleHandOver", idle_keepalive_seconds=_IDLE_WINDOW)
    executors.append(executor)
    constructed.set()
    try:
        # the idle worker issues the task after its withdrawal and exits
        assert withdrawn_issue_made.wait(_GATE_TIMEOUT)
        first_workers[0].join(_GATE_TIMEOUT)
        assert not first_workers[0].is_alive()

        # the worker the issue started takes the task up and runs it
        release.set()
        (task,) = issued
        assert task.result(timeout=_GATE_TIMEOUT) == "ran"
        assert len(taken_by) == 1 and taken_by[0] is not first_workers[0] and taken_by[0].name == "IdleHandOver"
    finally:
        release.set()
        executor.shutdown()

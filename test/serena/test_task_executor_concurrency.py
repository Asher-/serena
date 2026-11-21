"""
Behaviour of a :class:`TaskExecutor` whose tasks are issued from many threads at once.
"""

import concurrent.futures
import threading
from collections.abc import Callable

import pytest

from serena.task_executor import TaskExecutor

_ISSUER_COUNT = 4
_TASKS_PER_ISSUER = 5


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

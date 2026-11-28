"""
Behaviour of a :class:`TaskExecutor` whose tasks are issued from many threads at once.
"""

import concurrent.futures
import queue
import threading
from collections.abc import Callable, Iterator
from types import SimpleNamespace

import pytest

from serena.task_executor import TaskExecutor

_ISSUER_COUNT = 4
_TASKS_PER_ISSUER = 5
_GATE_TIMEOUT = 5.0
"""the seconds a test waits on a gate or a thread before failing; a bound on a hang, never the ordering under test"""
_IDLE_WINDOW = 0.05
"""the idle window of the executors whose idle worker a test acts on"""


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


class _Probe:
    """
    what a test shares with the task queue of the executor it starts: the executor, the one task the queue issues to it
    from a worker, that worker's thread, the thread that takes each task, and the release a later worker waits on
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._monkeypatch = monkeypatch
        self.constructed = threading.Event()
        self.issue_made = threading.Event()
        self.release = threading.Event()
        self.executor: TaskExecutor | None = None
        self.issued: list[TaskExecutor.Task] = []
        self.issuers: list[threading.Thread] = []
        self.taken_by: list[threading.Thread] = []

    def start_executor(self, task_queue_type: "type[_ProbedQueue]", name: str) -> None:
        """
        Starts the executor of the given name, with the idle window :data:`_IDLE_WINDOW`, queuing its tasks in a queue of
        the given type that shares this probe.

        The queue type is patched rather than passed to the executor: the instants the tests act at are reached only from
        inside the queue, and a constructor parameter for the queue would be production surface that nothing but tests use.
        """

        def task_queue() -> _ProbedQueue:
            made = task_queue_type()
            made.probe = self
            return made

        self._monkeypatch.setattr("serena.task_executor.queue", SimpleNamespace(SimpleQueue=task_queue, Empty=queue.Empty))
        self.executor = TaskExecutor(name, idle_keepalive_seconds=_IDLE_WINDOW)
        self.constructed.set()

    def issue(self, name: str) -> None:
        """Issues the probe's one task, from the calling worker, once the executor is built."""
        assert self.constructed.wait(_GATE_TIMEOUT)
        assert self.executor is not None
        self.issuers.append(threading.current_thread())
        self.issued.append(self.executor.issue_task(lambda: "ran", name=name))
        self.issue_made.set()


class _ProbedQueue(queue.SimpleQueue):
    """a task queue that records, in its probe, the thread that takes each task"""

    probe: _Probe

    def get(self, block: bool = True, timeout: float | None = None):  # type: ignore[no-untyped-def]
        item = super().get(block, timeout)
        if item is not None:
            self.probe.taken_by.append(threading.current_thread())
        return item


class _IssueOnFirstIdle(_ProbedQueue):
    """a task queue whose first wait to time out issues the probe's task before it reports the queue empty"""

    def get(self, block: bool = True, timeout: float | None = None):  # type: ignore[no-untyped-def]
        try:
            return super().get(block, timeout)
        except queue.Empty:
            if not self.probe.issued:
                self.probe.issue("at-idle")
            raise


class _IssueOnWithdrawal(_ProbedQueue):
    """
    a task queue whose first worker, on checking the queue after its withdrawal, issues the probe's task; any later
    worker waits for the probe's release before it takes a task
    """

    first_worker: threading.Thread | None = None

    def get(self, block: bool = True, timeout: float | None = None):  # type: ignore[no-untyped-def]
        if self.first_worker is None:
            self.first_worker = threading.current_thread()
        elif threading.current_thread() is not self.first_worker:
            assert self.probe.release.wait(_GATE_TIMEOUT)
        return super().get(block, timeout)

    def empty(self) -> bool:
        if threading.current_thread() is self.first_worker and not self.probe.issued:
            self.probe.issue("after-withdrawal")
        return super().empty()


@pytest.fixture
def probe(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Probe]:
    """:return: a probe whose executor, once started, is shut down after the test, with any waiting worker released"""
    made = _Probe(monkeypatch)
    yield made
    made.release.set()
    if made.executor is not None:
        made.executor.shutdown()


def test_a_task_issued_as_the_worker_goes_idle_and_before_it_withdraws_is_run_by_that_worker(probe: _Probe) -> None:
    """
    A task issued once the worker's idle window has passed, while the worker is still the queue's worker, starts no
    worker of its own; the idle worker finds it queued and runs it.
    """
    probe.start_executor(_IssueOnFirstIdle, "IdleReclaim")

    # the task issued as the worker went idle is taken up and run by the worker that went idle
    assert probe.issue_made.wait(_GATE_TIMEOUT)
    (task,) = probe.issued
    assert task.result(timeout=_GATE_TIMEOUT) == "ran"
    assert probe.taken_by == probe.issuers


def test_a_task_issued_after_the_idle_worker_withdrew_is_run_by_the_worker_its_issue_starts(probe: _Probe) -> None:
    """
    A task issued once the idle worker has withdrawn as the queue's worker starts a worker of its own, which runs it;
    the idle worker, finding the queue claimed by that worker, exits.
    """
    probe.start_executor(_IssueOnWithdrawal, "IdleHandOver")

    # the idle worker issues the task after its withdrawal and exits
    assert probe.issue_made.wait(_GATE_TIMEOUT)
    (idle_worker,) = probe.issuers
    idle_worker.join(_GATE_TIMEOUT)
    assert not idle_worker.is_alive()

    # the worker the issue started takes the task up and runs it
    probe.release.set()
    (task,) = probe.issued
    assert task.result(timeout=_GATE_TIMEOUT) == "ran"
    assert len(probe.taken_by) == 1 and probe.taken_by[0] is not idle_worker and probe.taken_by[0].name == "IdleHandOver"

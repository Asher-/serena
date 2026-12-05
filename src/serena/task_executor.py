# SPDX-License-Identifier: GPL-3.0-or-later

import concurrent.futures
import contextvars
import itertools
import queue
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from dataclasses import dataclass
from queue import SimpleQueue
from threading import Thread
from typing import Generic, TypeVar

from sensai.util import logging
from sensai.util.logging import LogTime
from sensai.util.string import ToStringMixin

from solidlsp.util.elected_slot import ElectedSlot

log = logging.getLogger(__name__)
T = TypeVar("T")
R = TypeVar("R")


class TaskExecutor:
    # idle window after which a per-session worker thread relinquishes itself; the next
    # issue_task revives it. This bounds a per-session worker to its active life instead of
    # the daemon's lifetime, without any separate sweeper. Overridable per instance for tests.
    IDLE_KEEPALIVE_SECONDS: float = 300.0

    # completion indices shared by every executor, so that among the tasks several executors recorded as executed,
    # the one recorded last carries the highest index
    _completion_indices: Iterator[int] = itertools.count(1)

    def __init__(self, name: str, task_completion_callback: Callable[[], None] | None = None, idle_keepalive_seconds: float | None = None):
        """
        :param name: the name of the task executor, used for logging purposes
        :param task_completion_callback: an optional callback function that will be called after each task completion
            (regardless of success, failure, or cancellation)
        :param idle_keepalive_seconds: the idle window after which the worker thread relinquishes itself; None for the default
        """
        self._name = name
        self._idle_keepalive_seconds = self.IDLE_KEEPALIVE_SECONDS if idle_keepalive_seconds is None else idle_keepalive_seconds
        # the tasks in issue order, followed by ``None`` once shutdown was requested
        self._task_queue: queue.SimpleQueue[TaskExecutor.Task | None] = queue.SimpleQueue()
        # the tasks issued and not yet taken up by the worker, by task identifier, in issue order
        self._queued_tasks_by_id: dict[int, TaskExecutor.Task] = {}
        # set by :meth:`shutdown` to stop the worker permanently (distinct from idle relinquishment).
        self._shutdown_requested = threading.Event()
        # the thread servicing the queue, while there is one. A worker idle past _idle_keepalive_seconds
        # withdraws itself and exits, so per-session threads do not accumulate one-per-ever-connected-session;
        # issue_task starts a new one when none is present.
        self._worker: ElectedSlot[Thread] = ElectedSlot()
        self._task_indices: Iterator[int] = itertools.count(1)
        self._task_executor_current_task: TaskExecutor.Task | None = None
        self._task_executor_last_executed_task_info: TaskExecutor.TaskInfo | None = None
        self._task_completion_callback = task_completion_callback
        self._start_worker()

    def _start_worker(self) -> None:
        """
        Starts a worker for the queue unless a worker is servicing it already.
        """
        worker = Thread(target=self._process_task_queue, name=self._name, daemon=True)
        if self._claim_queue(worker):
            try:
                worker.start()
            except RuntimeError as e:
                # the claim is withdrawn, so the next task issued starts a worker that takes the tasks queued meanwhile
                log.error(f"No worker of {self._name} could start: {e}")
                self._worker.vacate()

    def _claim_queue(self, worker: Thread) -> bool:
        """
        :param worker: the thread to service the queue
        :return: whether the thread is now the queue's worker; False if another thread is
        """
        return self._worker.claim(worker) is worker

    class Task(ToStringMixin, Generic[T]):
        def __init__(self, function: Callable[[], T], name: str, logged: bool = True, timeout: float | None = None):
            """
            :param function: the function representing the task to execute
            :param name: the name of the task
            :param logged: whether to log management of the task; if False, only errors will be logged
            :param timeout: the maximum time to wait for task completion in seconds, or None to wait indefinitely
            """
            self.name = name
            self.future: concurrent.futures.Future = concurrent.futures.Future()
            self.logged = logged
            self.timeout = timeout
            self._function = function
            # capture the caller's ContextVar context at task-issue time; the worker thread
            # spawned by ``start`` does not inherit ContextVars by default, so without an
            # explicit copy any per-session state set by the caller (e.g. ``_SESSION_KEY_VAR`` /
            # ``_ACTIVE_PROJECT_VAR`` bindings established by ``Tool.apply_ex`` or by
            # ``SerenaAgent.active_project_context``) would be invisible to the task body and
            # every reader of the active project would silently fall through to the legacy
            # single slot, breaking the per-session activation contract for any task that
            # ultimately resolves the active project (the language-server-manager init task
            # scheduled from ``_activate_project`` is the case that surfaces this).
            self._context: contextvars.Context = contextvars.copy_context()
            # set once the task's body has ended, which may be after its future was cancelled
            self._body_ended = threading.Event()

        def _tostring_includes(self) -> list[str]:
            return ["name"]

        def run_in_context(self, function: Callable[[], R]) -> R:
            """
            Calls a function in a copy of the task's context, which holds what the task's body has bound so far. The context
            itself cannot be entered from another thread while the body runs in it.

            :param function: the function to call
            :return: the function's result
            """
            return self._context.copy().run(function)

        def start(self) -> None:
            """
            Executes the task in a thread of its own, setting the result or exception on the future.
            """
            Thread(target=self.run, name=self.name).start()

        def run(self) -> None:
            """
            Executes the task on the calling thread, in the issuer's context, setting the result or exception on the future.
            """
            # the issuing context, so that per-session ContextVars and any other context bindings established by the
            # caller are visible to the task
            try:
                self._context.run(self._run_body)
            finally:
                self._body_ended.set()

        def _run_body(self) -> None:
            """
            Runs the task's function unless its future is done already, and completes the future with its outcome.
            """
            try:
                if self.future.done():
                    if self.logged:
                        log.info(f"Task {self.name} was already completed/cancelled; skipping execution")
                    return
                with LogTime(self.name, logger=log, enabled=self.logged):
                    result = self._function()
                self._body_ended.set()
                if not self.future.done():
                    self.future.set_result(result)
            except BaseException as e:
                # BaseException, not Exception: a body that ends on anything (e.g. pyo3's PanicException) without
                # completing its future would hold the queue worker, which waits on that future
                self._body_ended.set()
                if not self.future.done():
                    log.error(f"Error during execution of {self.name}: {e}", exc_info=e)
                    self.future.set_exception(e)

        def has_body_ended(self) -> bool:
            """
            :return: whether the task's body has ended (or was skipped); a cancelled task's body may still be running
            """
            return self._body_ended.is_set()

        def is_done(self) -> bool:
            """
            :return: whether the task has completed (either successfully, with failure, or via cancellation)
            """
            return self.future.done()

        def result(self, timeout: float | None = None, cancel_on_timeout: bool = True) -> T:
            """
            Blocks until the task is done or the timeout is reached, and returns the result.
            If an exception occurred during task execution, it is raised here.
            If the timeout is reached, a TimeoutError is raised.
            If the task is cancelled, a CancelledError is raised.

            :param timeout: the maximum time to wait in seconds; if None, wait indefinitely
            :param cancel_on_timeout: whether to cancel the task if the timeout is reached.
                If the task has not yet started, cancellation prevents its execution entirely;
                if it is already running, the underlying thread continues to run, but its result
                is discarded and any waiter will receive a CancelledError.
            :return: the result of the task
            """
            try:
                return self.future.result(timeout=timeout)
            except concurrent.futures.TimeoutError:
                if cancel_on_timeout:
                    self.cancel()
                raise

        def cancel(self) -> None:
            """
            Cancels the task. If it has not yet started, it will not be executed.
            If it has already started, its future will be marked as cancelled and will raise a CancelledError
            when its result is requested.
            """
            self.future.cancel()

        def wait_until_done(self) -> bool:
            """
            Waits until the task is done or its timeout is reached.
            The task is done if it either completed successfully, failed with an exception, or was cancelled.

            :return: True if the task is done (successfully, with failure, or via cancellation), False if the timeout was reached
            """
            try:
                self.future.result(timeout=self.timeout)
            except concurrent.futures.TimeoutError:
                return False
            except:
                pass
            return True

    class _TaskRunner:
        """
        A thread running the tasks handed to it, one after another, so that consecutive tasks start no thread of their own.
        A runner left with a task whose body still runs (past its timeout, or after its cancellation) is retired: it ends
        once that body ends.
        """

        def __init__(self, name: str) -> None:
            """
            :param name: the name of the runner's thread while it runs no task
            """
            self._name = name
            self._tasks: SimpleQueue[TaskExecutor.Task | None] = SimpleQueue()
            self._thread = Thread(target=self._serve, name=name, daemon=True)
            self._thread.start()

        def run(self, task: "TaskExecutor.Task") -> None:
            """
            Hands a task to the runner, returning at once.

            :param task: the task
            """
            self._tasks.put(task)

        def retire(self) -> None:
            """
            Ends the runner once the tasks handed to it so far have run.
            """
            self._tasks.put(None)

        def _serve(self) -> None:
            thread = threading.current_thread()
            while (task := self._tasks.get()) is not None:
                # the task's name, as the thread's, identifies the task in the log records it emits
                thread.name = task.name
                task.run()
                thread.name = self._name

    def _process_task_queue(self) -> None:
        runner: TaskExecutor._TaskRunner | None = None
        try:
            while True:
                # obtain task from the queue
                task = self._take_task()
                if task is None:
                    return
                if self._shutdown_requested.is_set():
                    self._queued_tasks_by_id.pop(id(task), None)
                    task.cancel()
                    continue

                if runner is None:
                    runner = self._TaskRunner(f"{self._name}:runner")
                if not self._run_task(task, runner):
                    runner.retire()
                    runner = None
        finally:
            if runner is not None:
                runner.retire()

    def _run_task(self, task: "TaskExecutor.Task", runner: "TaskExecutor._TaskRunner") -> bool:
        """
        Runs a taken task, current before it leaves the queued tasks, on the runner to its end or timeout, then finishes it
        (see :meth:`_finish_task`).

        :param task: the task
        :param runner: the runner to run it on
        :return: whether the task's body has ended, leaving the runner free for the next task
        """
        self._task_executor_current_task = task
        self._queued_tasks_by_id.pop(id(task), None)
        if task.logged:
            log.info("Starting execution of %s", task.name)
        runner.run(task)

        # wait for task completion
        if not task.wait_until_done():
            log.warning("Task %s did not complete within the timeout of %s seconds; continuing ...", task.name, task.timeout)
        self._finish_task(task)
        return task.has_body_ended()

    def _finish_task(self, task: "TaskExecutor.Task") -> None:
        """
        Records a task the worker no longer waits on as the last executed, if it is logged, and calls the completion
        callback.

        :param task: the task
        """
        if task.logged:
            self._task_executor_last_executed_task_info = self.TaskInfo.from_task(
                task, is_running=False, completion_index=next(TaskExecutor._completion_indices)
            )
        self._task_executor_current_task = None

        # call the task completion callback if provided
        if self._task_completion_callback is not None:
            try:
                self._task_completion_callback()
            except Exception as e:
                log.error(f"Error in task completion callback after executing {task.name}: {e}", exc_info=e)

    def _take_task(self) -> "TaskExecutor.Task | None":
        """
        Waits for the next task on the worker's thread.

        A worker idle past the keepalive window withdraws itself as the queue's worker. A task issued meanwhile is
        then taken up either by this worker, which reclaims the queue on finding it non-empty, or by a worker the
        issuer starts; the claim decides which.

        :return: the next task; None once the worker is to exit
        """
        while True:
            try:
                return self._task_queue.get(timeout=self._idle_keepalive_seconds)
            except queue.Empty:
                self._worker.vacate()
                if self._task_queue.empty() or not self._claim_queue(threading.current_thread()):
                    return None

    @dataclass
    class TaskInfo:
        name: str
        is_running: bool
        future: Future
        """
        future for accessing the task's result
        """
        task_id: int
        """
        unique identifier of the task
        """
        logged: bool
        completion_index: int | None = None
        """
        position of the task in the order in which the queues of all executors recorded their tasks as executed;
        None for a task that no queue has recorded as executed
        """

        def finished_successfully(self) -> bool:
            return self.future.done() and not self.future.cancelled() and self.future.exception() is None

        @staticmethod
        def from_task(task: "TaskExecutor.Task", is_running: bool, completion_index: int | None = None) -> "TaskExecutor.TaskInfo":
            return TaskExecutor.TaskInfo(
                name=task.name,
                is_running=is_running,
                future=task.future,
                task_id=id(task),
                logged=task.logged,
                completion_index=completion_index,
            )

        def cancel(self) -> None:
            self.future.cancel()

    def get_current_tasks(self) -> list[TaskInfo]:
        """
        Gets the list of tasks currently running or queued for execution.
        The function returns a list of thread-safe TaskInfo objects (specifically created for the caller).

        :return: the list of tasks in the execution order (running task first)
        """
        # the queued tasks are read before the current task: a task becomes current before it leaves the queued tasks
        queued_tasks = tuple(self._queued_tasks_by_id.values())
        current_task = self._task_executor_current_task

        tasks = []
        if current_task is not None:
            tasks.append(self.TaskInfo.from_task(current_task, True))
        for task in queued_tasks:
            if task is not current_task and not task.is_done():
                tasks.append(self.TaskInfo.from_task(task, False))
        return tasks

    def issue_task(self, task: Callable[[], T], name: str | None = None, logged: bool = True, timeout: float | None = None) -> Task[T]:
        """
        Issues a task for asynchronous execution, run in the order of issue, one after another; a task issued after
        :meth:`shutdown` is cancelled.

        :param task: the task to execute
        :param name: the name of the task for logging purposes; if None, use the task function's name
        :param logged: whether to log management of the task; if False, only errors will be logged
        :param timeout: the maximum time to wait for task completion in seconds, or None to wait indefinitely
        :return: the task object, through which the task's future result can be accessed
        """
        task_obj = self.Task(function=task, name=name or getattr(task, "__name__", "task"), logged=logged, timeout=timeout)
        self.submit(task_obj)
        return task_obj

    def submit(self, task: "TaskExecutor.Task") -> None:
        """
        Names a task built by the caller, logging a logged one's scheduling, and queues it to run after every task queued
        before it; a task submitted after :meth:`shutdown` is cancelled.

        :param task: the task, not yet submitted to any executor, named for what it runs; this executor prefixes the name
            with ``Task-<index>`` if the task is logged and with ``BackgroundTask`` otherwise
        """
        task.name = f"{f'Task-{next(self._task_indices)}' if task.logged else 'BackgroundTask'}:{task.name}"
        if task.logged:
            log.info(f"Scheduling {task.name}")

        # enqueue it, making sure a worker services the queue
        self._queued_tasks_by_id[id(task)] = task
        self._task_queue.put(task)
        if not self._shutdown_requested.is_set():
            self._start_worker()

        # a task enqueued behind the shutdown marker is never taken up
        if self._shutdown_requested.is_set():
            self._cancel_queued(task)

    def _cancel_queued(self, task: "TaskExecutor.Task") -> None:
        """
        :param task: a queued task that no worker takes up, cancelled and forgotten
        """
        self._queued_tasks_by_id.pop(id(task), None)
        task.cancel()

    def execute_task(self, task: Callable[[], T], name: str | None = None, logged: bool = True, timeout: float | None = None) -> T:
        """
        Executes the given task synchronously via the agent's task executor.
        This is useful for tasks that need to be executed immediately and whose results are needed right away.

        :param task: the task to execute
        :param name: the name of the task for logging purposes; if None, use the task function's name
        :param logged: whether to log management of the task; if False, only errors will be logged
        :param timeout: the maximum time to wait for task completion in seconds, or None to wait indefinitely
        :return: the result of the task execution
        """
        task_obj = self.issue_task(task, name=name, logged=logged, timeout=timeout)
        return task_obj.result(timeout=timeout)

    def get_last_executed_task(self) -> TaskInfo | None:
        """
        Gets information about the last executed task.

        :return: TaskInfo of the last executed task, or None if no task has been executed yet.
        """
        return self._task_executor_last_executed_task_info

    def shutdown(self) -> None:
        """
        Signals the dispatcher loop to exit and cancels the tasks still queued; idempotent. The task running is allowed to
        finish; the futures of pending tasks are cancelled, so that callers blocked on :meth:`Task.result` raise
        :class:`concurrent.futures.CancelledError` instead of hanging.
        """
        self._shutdown_requested.set()

        # cancel the queued tasks, then mark the end of the queue for the worker
        while True:
            try:
                task = self._task_queue.get_nowait()
            except queue.Empty:
                break
            if task is not None:
                self._cancel_queued(task)
        self._task_queue.put(None)

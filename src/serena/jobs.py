"""
The in-process job service through which a tool runs work expected to outlast a tool call detached
(convention://global/tool/long_running): a job's URI is returned at once, a fixed pool of worker threads runs the jobs in
the order they were submitted, and the job tools report, list and cancel them.
"""

import contextvars
import secrets
import threading
from abc import ABC, abstractmethod
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC, datetime

JOB_WORKERS = 2
"""the number of jobs that run at once; a job submitted while that many run waits, first in, first out"""

JOBS_MAX = 64
"""the most jobs a :class:`JobService` keeps; a job submitted past it is refused"""


class Job(ABC):
    """
    Work run detached by a :class:`JobService`: its phase, its progress, the unit it works on, its error and its result,
    which its status reports.
    """

    def __init__(self, family: str) -> None:
        """
        :param family: the kind of work, which names the job's URI
        """
        self.uri = f"job://serena/{family}/{datetime.now(UTC):%Y-%m-%dT%H:%M:%SZ}-{secrets.token_hex(4)}"
        self.phase = "queued"
        """queued, running, ended, failed or cancelled"""
        self.percent = 0
        self.current_unit = ""
        self.error = ""
        self.result = ""
        self.ended = threading.Event()
        """set by the service once the job has ended, in any phase, and the release given with it at its submission has returned"""
        self.delivered = False
        """whether the job's status was sent to its session by message as it ended"""

    @abstractmethod
    def run(self) -> None:
        """
        Does the job's work, setting its phase, progress, error and result.
        """

    @abstractmethod
    def cancel(self) -> None:
        """
        Has the job's running work stop at its next unit; the work then ends in phase cancelled.
        """

    def cancelled_before_start(self) -> None:
        """
        Marks a job cancelled while queued, before its work started.
        """
        self.phase = "cancelled"

    def status(self) -> str:
        """:return: the job's phase, progress and error, and its result once it has ended"""
        return (
            f"job {self.uri}: {self.phase}; {self.percent}% done"
            + (f"; working on {self.current_unit}" if self.current_unit else "")
            + (f"\nerror: {self.error}" if self.error else "")
            + (f"\n\n{self.result}" if self.result else "")
        )


class JobService:
    """
    Runs jobs on a fixed pool of worker threads, keeping at most :data:`JOBS_MAX` of them for the job tools. A job is kept
    until its end is delivered: as it ends when its status was sent to its session by message, and otherwise when job_status
    reports its end. The threads of all sessions' executors change the jobs it keeps with no lock: a job is kept only once
    it has taken one of the :data:`JOBS_MAX` tokens of room, and a job stops being kept by a removal from the map of kept
    jobs, whose winner alone gives back its token; a token taken from the list of free ones and a removal from the map are
    each a single call no other thread's call interleaves, so no two threads hold the same token and no more than
    :data:`JOBS_MAX` jobs are ever kept. Its jobs are read from a copy. Shutting it down cancels every job and joins the
    workers, so no worker outlives the service.
    """

    def __init__(self, workers: int = JOB_WORKERS) -> None:
        """
        :param workers: the number of jobs that run at once
        """
        self._executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="job")
        self._jobs: OrderedDict[str, Job] = OrderedDict()
        self._futures: dict[str, Future[None]] = {}
        self._room: list[None] = [None] * JOBS_MAX
        """the free tokens of room, one for each job the service may keep besides those it keeps"""

    def submit(self, job: Job, release: Callable[[], None]) -> None:
        """
        Queues a job, run in a copy of the caller's context once a worker is free.

        :param job: the job
        :param release: called once the job has ended, or was cancelled before it started, before :attr:`Job.ended` is set
        :raises RuntimeError: if :data:`JOBS_MAX` jobs are kept, or the service was shut down; the job is then not kept
        """
        self._make_room()
        self._jobs[job.uri] = job
        try:
            future = self._executor.submit(contextvars.copy_context().run, job.run)
        except RuntimeError:
            self.drop(job.uri)
            raise
        self._futures[job.uri] = future
        future.add_done_callback(lambda done: self._end(job, done, release))

    def get(self, uri: str) -> Job | None:
        """:return: the job of the URI; None if the service keeps none"""
        return self._jobs.get(uri)

    def jobs(self) -> list[Job]:
        """:return: the jobs the service keeps, in the order they were submitted"""
        return list(self._jobs.values())

    def drop(self, uri: str) -> bool:
        """
        Stops keeping the job of the URI, giving its token of room back.

        :return: whether this call stopped keeping it; False if the service kept no job of the URI
        """
        self._futures.pop(uri, None)
        if self._jobs.pop(uri, None) is None:
            return False
        self._room.append(None)
        return True

    def cancel(self, uri: str) -> Job | None:
        """
        Cancels a job: a queued job ends before it starts, a running one stops at its next unit.

        :return: the job; None if the service keeps none of the URI
        """
        job = self._jobs.get(uri)
        future = self._futures.get(uri)
        if job is not None and (future is None or not future.cancel()):
            job.cancel()
        return job

    def shutdown(self) -> None:
        """
        Cancels every job and waits for the workers to end.
        """
        for job in self.jobs():
            self.cancel(job.uri)
        self._executor.shutdown(wait=True, cancel_futures=True)

    def _end(self, job: Job, done: "Future[None]", release: Callable[[], None]) -> None:
        """
        Ends a job whose work has run or was cancelled before it started: releases what its work held, marks it cancelled if
        it never started, stops keeping it if its status was delivered, then sets its end.
        """
        try:
            release()
            if done.cancelled():
                job.cancelled_before_start()
        finally:
            if job.delivered:
                self.drop(job.uri)
            job.ended.set()

    def _make_room(self) -> None:
        """
        Takes a free token of room for a job.

        :raises RuntimeError: if :data:`JOBS_MAX` jobs are kept
        """
        try:
            self._room.pop()
        except IndexError:
            raise RuntimeError(
                f"{JOBS_MAX} jobs are kept; report one that has ended with job_status, or cancel one with job_cancel and report it"
            ) from None

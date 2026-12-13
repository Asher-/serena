"""Tests the in-process job service through which tools run work detached."""

import threading

import pytest

from serena import jobs
from serena.jobs import Job, JobService


class _GatedJob(Job):
    """A job that runs until its gate opens or it is cancelled."""

    def __init__(self) -> None:
        super().__init__("test")
        self.started = threading.Event()
        self.gate = threading.Event()

    def run(self) -> None:
        self.phase = "running"
        self.started.set()
        self.gate.wait(60)
        self.phase = "ended" if self.phase == "running" else self.phase

    def cancel(self) -> None:
        self.phase = "cancelled"
        self.gate.set()


def test_a_job_beyond_the_workers_waits_for_one_to_end() -> None:
    service = JobService(workers=1)
    first, second = _GatedJob(), _GatedJob()
    released: list[str] = []

    service.submit(first, lambda: released.append(first.uri))
    service.submit(second, lambda: released.append(second.uri))
    assert first.started.wait(10)
    assert (first.phase, second.phase) == ("running", "queued")
    first.gate.set()
    second.gate.set()

    assert second.ended.wait(10)
    assert (first.phase, second.phase) == ("ended", "ended")
    assert released == [first.uri, second.uri]
    service.shutdown()


def test_a_queued_job_cancelled_ends_before_it_starts() -> None:
    service = JobService(workers=1)
    first, second = _GatedJob(), _GatedJob()
    released: list[str] = []
    service.submit(first, lambda: None)
    service.submit(second, lambda: released.append(second.uri))
    assert first.started.wait(10)

    assert service.cancel(second.uri) is second

    assert second.ended.wait(10)
    assert (second.phase, second.started.is_set(), released) == ("cancelled", False, [second.uri])
    service.shutdown()


def test_a_running_job_cancelled_stops() -> None:
    service = JobService(workers=1)
    job = _GatedJob()
    service.submit(job, lambda: None)
    assert job.started.wait(10)

    service.cancel(job.uri)

    assert job.ended.wait(10)
    assert job.phase == "cancelled"
    service.shutdown()


def test_shutdown_cancels_every_job_and_ends_the_workers() -> None:
    service = JobService(workers=1)
    running, queued = _GatedJob(), _GatedJob()
    service.submit(running, lambda: None)
    service.submit(queued, lambda: None)
    assert running.started.wait(10)

    service.shutdown()

    # shutdown returns once the workers have ended
    assert (running.phase, queued.phase) == ("cancelled", "cancelled")
    assert running.ended.is_set() and queued.ended.is_set()


def test_a_job_past_the_bound_drops_the_oldest_ended_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jobs, "JOBS_MAX", 2)
    service = JobService(workers=2)
    ended, running, third = _GatedJob(), _GatedJob(), _GatedJob()
    service.submit(ended, lambda: None)
    ended.gate.set()
    assert ended.ended.wait(10)
    service.submit(running, lambda: None)

    service.submit(third, lambda: None)

    assert [job.uri for job in service.jobs()] == [running.uri, third.uri]
    service.shutdown()


def test_a_job_past_the_bound_is_refused_while_none_has_ended(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jobs, "JOBS_MAX", 1)
    service = JobService(workers=1)
    service.submit(_GatedJob(), lambda: None)

    with pytest.raises(RuntimeError, match="1 jobs are queued or running"):
        service.submit(_GatedJob(), lambda: None)
    service.shutdown()

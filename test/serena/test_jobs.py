"""Tests the in-process job service through which tools run work detached."""

import threading
from collections.abc import Iterator
from unittest.mock import MagicMock

import pytest

from serena import jobs
from serena.agent import SerenaAgent
from serena.config.serena_config import SerenaConfig
from serena.jobs import Job, JobService
from serena.tools.cursor_tools import CursorFindJob
from serena.tools.job_tools import JobCancelTool, JobListTool, JobStatusTool
from serena.tools.tools_base import ToolCallError
from test.serena.ends import config_closed_with_test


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
    search, notify = MagicMock(), MagicMock(return_value="the-message")
    first, second = _GatedJob(), CursorFindJob(search, lambda: 1, lambda symbols: "", notify)
    released: list[str] = []
    service.submit(first, lambda: None)
    service.submit(second, lambda: released.append(second.uri))
    assert first.started.wait(10)

    assert service.cancel(second.uri) is second

    assert second.ended.wait(10)
    assert (second.phase, second.percent, released) == ("cancelled", 0, [second.uri])
    search.assert_not_called()
    # its end delivered by message, the job is no longer kept
    notify.assert_called_once_with(second.status(), second.uri)
    assert service.get(second.uri) is None
    service.shutdown()

    # one no session started has no message to send
    second = CursorFindJob(search, lambda: 1, lambda symbols: "", None)
    second.cancelled_before_start()
    assert (second.phase, second.delivered) == ("cancelled", False)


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
    with pytest.raises(RuntimeError):
        service.submit(_GatedJob(), lambda: None)
    assert service.jobs() == [running, queued]


def test_a_job_whose_status_was_delivered_stops_being_kept_as_it_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jobs, "JOBS_MAX", 1)
    service = JobService(workers=1)
    delivered, next_job = _GatedJob(), _GatedJob()
    service.submit(delivered, lambda: None)
    delivered.delivered = True
    delivered.gate.set()
    assert delivered.ended.wait(10)

    service.submit(next_job, lambda: None)

    assert service.jobs() == [next_job]
    next_job.gate.set()
    service.shutdown()


def test_a_job_past_the_bound_is_refused_while_an_ended_one_is_unreported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jobs, "JOBS_MAX", 1)
    service = JobService(workers=1)
    ended = _GatedJob()
    service.submit(ended, lambda: None)
    ended.gate.set()
    assert ended.ended.wait(10)

    with pytest.raises(RuntimeError, match="1 jobs are kept; report one that has ended with job_status"):
        service.submit(_GatedJob(), lambda: None)
    assert service.jobs() == [ended]
    service.shutdown()


def test_a_dropped_job_gives_its_room_back(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jobs, "JOBS_MAX", 1)
    service = JobService(workers=1)
    first, second = _GatedJob(), _GatedJob()
    service.submit(first, lambda: None)

    service.drop(first.uri)
    service.submit(second, lambda: None)

    assert service.jobs() == [second]
    first.gate.set()
    service.shutdown()


def test_a_job_dropped_twice_gives_its_room_back_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jobs, "JOBS_MAX", 2)
    service = JobService(workers=1)
    first = _GatedJob()
    service.submit(first, lambda: None)

    service.drop(first.uri)
    service.drop(first.uri)
    service.submit(_GatedJob(), lambda: None)
    service.submit(_GatedJob(), lambda: None)

    with pytest.raises(RuntimeError, match="2 jobs are kept"):
        service.submit(_GatedJob(), lambda: None)
    first.gate.set()
    service.shutdown()


@pytest.fixture
def agent() -> Iterator[SerenaAgent]:
    """A minimal agent with no active project."""
    a = SerenaAgent(serena_config=config_closed_with_test(SerenaConfig(gui_log_window=False, web_dashboard=False)))
    yield a
    a.on_shutdown(timeout=0.5)


def test_the_status_of_a_running_job_reports_it_and_keeps_it(agent: SerenaAgent) -> None:
    job = _GatedJob()
    agent.job_service.submit(job, lambda: None)
    assert job.started.wait(10)

    status = agent.get_tool(JobStatusTool).apply(job_uri=job.uri)
    job.gate.set()

    assert status == f"job {job.uri}: running; 0% done"
    assert agent.job_service.get(job.uri) is job


def test_the_job_list_names_each_job_or_says_there_is_none(agent: SerenaAgent) -> None:
    tool = agent.get_tool(JobListTool)
    assert tool.apply() == "No jobs."

    job = _GatedJob()
    agent.job_service.submit(job, lambda: None)
    assert job.started.wait(10)
    listed = tool.apply()
    job.gate.set()

    assert listed == f"job {job.uri}: running; 0% done"


def test_a_job_cancelled_by_the_tool_stops_and_an_unknown_one_is_refused(agent: SerenaAgent) -> None:
    tool = agent.get_tool(JobCancelTool)
    job = _GatedJob()
    agent.job_service.submit(job, lambda: None)
    assert job.started.wait(10)

    assert tool.apply(job_uri=job.uri).startswith(f"job {job.uri}: cancelled")
    assert job.ended.wait(10)
    with pytest.raises(ToolCallError, match="no job job://serena/test/none"):
        tool.apply(job_uri="job://serena/test/none")

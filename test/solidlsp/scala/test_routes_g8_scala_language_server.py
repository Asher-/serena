"""
Route tests for the state transitions of MetalsProgressTracker, driven directly with the
`window/workDoneProgress/create` and `$/progress` payloads Metals sends; no server is started.
"""

from solidlsp.language_servers.scala_language_server import MetalsProgressTracker


def test_on_create_marks_work_outstanding_and_answers_empty() -> None:
    tracker = MetalsProgressTracker()
    tracker.expect_work()
    assert tracker.on_create({"token": "t1"}) == {}
    assert tracker._work_announced.is_set()
    assert not tracker._idle.is_set()
    assert tracker._busy.is_set()
    assert tracker.describe() == "idle=False, active=<none>"


def test_report_changes_nothing() -> None:
    tracker = MetalsProgressTracker()
    tracker.on_progress({"token": "t1", "value": {"kind": "report", "message": "1s"}})
    assert tracker._idle.is_set()
    assert tracker.describe() == "idle=True, active=<none>"


def test_end_with_other_tokens_outstanding_stays_busy() -> None:
    tracker = MetalsProgressTracker()
    tracker.on_progress({"token": "a", "value": {"kind": "begin", "title": "Indexing"}})
    tracker.on_progress({"token": "b", "value": {"kind": "begin", "title": "Compiling core"}})
    tracker.on_progress({"token": "a", "value": {"kind": "end"}})
    assert tracker._busy.is_set()
    assert tracker.describe() == "idle=False, active=Compiling core"


def test_end_of_last_token_turns_idle() -> None:
    tracker = MetalsProgressTracker()
    tracker.on_progress({"token": "a", "value": {"kind": "begin", "title": "Indexing"}})
    tracker.on_progress({"token": "a", "value": {"kind": "end"}})
    assert not tracker._busy.is_set()
    assert tracker.describe() == "idle=True, active=<none>"


def test_stays_idle_reports_quiet_and_broken_quiet() -> None:
    tracker = MetalsProgressTracker()
    assert tracker._stays_idle(0.01, deadline=0.0)
    tracker.on_create({"token": "t1"})
    assert not tracker._stays_idle(0.01, deadline=float("inf"))

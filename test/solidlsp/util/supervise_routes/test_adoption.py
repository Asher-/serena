"""
The routes of :mod:`solidlsp.util.supervise.adoption` no other test takes, each against the real brain-supervise program named
by BRAIN_SUPERVISE: the records startup adoption cannot take up or whose call it cannot answer.
"""

import json
import os
from pathlib import Path
from typing import Any

import pytest

from serena.call_journal import CallJournal, CallResult
from solidlsp.util import supervise
from test.solidlsp.util.supervise_routes.support import _enter_live, _Go

pytestmark = pytest.mark.skipif(not os.environ.get(supervise.PROGRAM_ENV), reason="BRAIN_SUPERVISE names no program")


class _Echo(supervise.Continuation):
    """The call's result is the process's exit code, or the error that computing it raised."""

    def __init__(self, fail: bool = False) -> None:
        self._fail = fail

    def result(self, state: Any, record: supervise.Record) -> Any:
        if self._fail:
            raise ValueError("no result")
        return CallResult(str(record.outcome().returncode), False)

    def failure(self, error: Exception) -> Any:
        return CallResult(str(error), True)


def _left(root: Path, call_id: str, kind: str, command: str) -> supervise.Popen:
    """:return: a process started for the call as an ended instance would have left it, its starter named as no live instance."""
    process = supervise.Popen(["/bin/sh", "-c", command], call_id=call_id, waiting=supervise.Waiting(kind, None, 1, "1.000000"), keep=True)
    return process


def _journal_of(*call_ids: str) -> CallJournal:
    """:return: a journal that has received a call of a_tool under each id given."""
    journal = CallJournal()
    for call_id in call_ids:
        journal.receive(call_id, "a_tool", {})
    return journal


def _echo_continuations() -> supervise.Continuations:
    """:return: the continuations of the kind echo, which answers, and of the kind failing, whose answer raises."""
    continuations = supervise.Continuations()
    continuations.register("echo", _Echo())
    continuations.register("failing", _Echo(fail=True))
    return continuations


def test_startup_adoption_answers_a_call_by_its_continuation_or_its_failure_and_skips_what_it_cannot_take_up(
    root: Path, go: _Go, request: pytest.FixtureRequest
) -> None:
    wait = go.wait
    journal = _journal_of("answered", "failing", "removed")
    request.addfinalizer(journal.close)  # the journal's owners end with the test
    continuations = _echo_continuations()
    answered = _left(root, "answered", "echo", f"{wait}; exit 4")
    failing = _left(root, "failing", "failing", wait)
    removed = _left(root, "removed", "echo", wait)
    callless = _left(root, "", "", wait)
    malformed = root / supervise.OWNER / "process" / "malformed.json"
    malformed.write_text(json.dumps({"owner": supervise.OWNER, "id": "malformed", "pid": "not a pid", "start": "1.000000"}))
    _enter_live(root, "malformed")

    watchers = supervise.Adoption(journal, (), (), continuations).adopt()
    (root / supervise.OWNER / "entry" / "removed.json").unlink()
    go.fire(4)
    for watcher in watchers:
        watcher.join(60)

    assert journal.resume("answered") == CallResult("4", False)
    assert journal.resume("failing") == CallResult("no result", True)
    assert [path.name for path in (root / supervise.OWNER / "process").glob("*.json")] == ["malformed.json"]
    assert all(not process.record.exists() for process in (answered, failing, removed, callless))

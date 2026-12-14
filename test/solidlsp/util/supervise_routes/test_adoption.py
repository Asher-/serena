"""
The routes of :mod:`solidlsp.util.supervise.adoption` no other test takes, each against the real brain-supervise program named
by BRAIN_SUPERVISE: the records startup adoption cannot take up or whose call it cannot answer.
"""

import errno
import logging
import os
import threading
from pathlib import Path
from typing import Any

import pytest

from serena.call_journal import CallJournal, CallResult
from solidlsp.util import supervise
from solidlsp.util.supervise.service import SERVICE, RecordService
from test.solidlsp.util.supervise_routes.support import ROW_STATES, _Go, ended_with_test, has_row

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


def _left(root: Path, call_id: str, kind: str, command: str, held: bool = True) -> supervise.Popen:
    """
    :param held: whether the process's spec names a holder, as every process serena starts but the dashboard tray
        manager's does.
    :return: a process started for the call as an ended instance would have left it, its starter named as no live instance.
    """
    waiting = supervise.Waiting(kind, None, 1, "1.000000")
    return supervise.Popen(["/bin/sh", "-c", command], call_id=call_id, waiting=waiting, keep=True, held=held)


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
    answered = _left(root, "answered", "echo", f"{wait}; exit 4")
    failing = _left(root, "failing", "failing", wait)
    removed = _left(root, "removed", "echo", wait)
    callless = _left(root, "", "", wait)

    watchers = supervise.Adoption(journal, (), (), _echo_continuations()).adopt()
    (root / supervise.OWNER / "entry" / "removed.json").unlink()
    go.fire(4)
    for watcher in watchers:
        watcher.join(60)

    assert journal.resume("answered") == CallResult("4", False)
    assert journal.resume("failing") == CallResult("no result", True)
    assert SERVICE.list(root, supervise.OWNER) == []
    assert all(not has_row(process.record) for process in (answered, failing, removed, callless))


def test_startup_adoption_names_this_instance_the_holder_of_a_process_it_takes_up(
    root: Path, go: _Go, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    # the holder the ended instance left named, which would let the supervisor end the process once the grace passes
    journal = _journal_of("held")
    request.addfinalizer(journal.close)  # the journal's owners end with the test
    left = ended_with_test(request, _left(root, "held", "echo", go.wait))
    SERVICE.hold(left.record, 1, "1.000000")
    # the holder is named on the thread that takes the process up
    hold, named = RecordService.hold, threading.Event()

    def held(self: RecordService, record: Path | str, pid: int, start: str) -> None:
        hold(self, record, pid, start)
        named.set()

    monkeypatch.setattr(RecordService, "hold", held)

    watchers = supervise.Adoption(journal, (), (), _echo_continuations()).adopt()
    assert named.wait(60)
    holder = ROW_STATES.of(left.record)
    go.fire()
    for watcher in watchers:
        watcher.join(60)

    assert holder is not None and (holder["holder_pid"], holder["holder_start"]) == (os.getpid(), supervise.own_start_time())
    assert journal.resume("held") == CallResult("0", False)


def _refusing_holds(monkeypatch: pytest.MonkeyPatch, refusal: OSError) -> None:
    """Makes every naming of a holder the record service is asked for raise the refusal."""

    def refused(self: RecordService, record: Path | str, pid: int, start: str) -> None:
        raise refusal

    monkeypatch.setattr(RecordService, "hold", refused)


def test_startup_adoption_waits_on_a_process_whose_spec_names_no_holder_and_discards_it(
    root: Path, go: _Go, request: pytest.FixtureRequest
) -> None:
    # the dashboard tray manager's spec names no holder: it serves every instance and outlives the one that started it
    journal = _journal_of()
    request.addfinalizer(journal.close)  # the journal's owners end with the test
    left = ended_with_test(request, _left(root, "", "", go.wait, held=False))

    watchers = supervise.Adoption(journal, (), (), _echo_continuations()).adopt()
    go.fire()
    for watcher in watchers:
        watcher.join(60)

    assert len(watchers) == 1
    assert not has_row(left.record)


def test_startup_adoption_forgets_an_ended_process_whose_spec_names_no_holder(root: Path, go: _Go, request: pytest.FixtureRequest) -> None:
    journal = _journal_of()
    request.addfinalizer(journal.close)  # the journal's owners end with the test
    left = ended_with_test(request, _left(root, "", "", "exit 3", held=False))
    left.wait()

    watchers = supervise.Adoption(journal, (), (), _echo_continuations()).adopt()
    for watcher in watchers:
        watcher.join(60)

    assert not has_row(left.record)


def test_startup_adoption_does_not_take_up_a_process_whose_holder_cannot_be_recorded(
    root: Path, go: _Go, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    journal = _journal_of("unrecorded")
    request.addfinalizer(journal.close)  # the journal's owners end with the test
    left = ended_with_test(request, _left(root, "unrecorded", "echo", go.wait))
    _refusing_holds(monkeypatch, OSError(errno.EIO, "the program could not record the holder"))

    with caplog.at_level(logging.ERROR):
        watchers = supervise.Adoption(journal, (), (), _echo_continuations()).adopt()
        for watcher in watchers:
            watcher.join(60)
    go.fire()

    assert any("Could not take up the process of" in message for message in caplog.messages)
    assert has_row(left.record)

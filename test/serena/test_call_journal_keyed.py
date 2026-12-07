"""
The call journal keeps each entry at <owner>/entry/<id>.json and reads it only by its id, removes the journal of the
layout before it whole by its known path, and retires an answered entry (task://retention_keyed_stores.8).
"""

import ast
import json
import threading
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock

import pytest
from starlette.testclient import TestClient

from serena import call_journal
from serena.call_journal import CallJournal, CallJournalLayer, CallResult, NoCallError
from solidlsp.util import supervise

_BOUND = 1.0
"""the seconds within which every wait in these tests ends"""

_HOLD_FAULT_SECONDS = 10.0
"""
the seconds a held owner stays busy at most: a fault threshold, not a duration estimate. A passing test releases the
owner as soon as the step it holds against has returned, so it never waits this long; a step that did wait on the held
owner returns only once the hold ends at this bound, which the test then reads as the hold having ended first
"""


@pytest.fixture(autouse=True)
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv(supervise.ROOT_ENV, str(tmp_path))
    return tmp_path


def _owner() -> Path:
    return supervise.restart_root() / supervise.OWNER


def test_every_call_is_read_by_its_id_in_an_entry_directory_that_cannot_be_listed() -> None:
    journal = CallJournal()
    for call in ("a", "b"):
        assert journal.receive(call, "t", {})
        journal.finish(call, CallResult(f"answer {call}", False))
    entries = _owner() / "entry"
    (entries / "b.json").chmod(0o000)
    entries.chmod(0o300)
    try:
        assert journal.receive("c", "t", {})
        journal.finish("c", CallResult("answer c", False))
        assert journal.resume("c").text == "answer c"
        journal.retire("c")
        with pytest.raises(NoCallError):
            journal.resume("c")
    finally:
        entries.chmod(0o755)
        (entries / "b.json").chmod(0o644)
        journal.close()


def test_the_journal_of_the_layout_before_is_removed_whole_without_reading_an_entry() -> None:
    legacy = _owner() / "call"
    legacy.mkdir(parents=True)
    for i in range(3):
        entry = legacy / f"c{i}.json"
        entry.write_text(json.dumps({"id": f"c{i}", "tool": "t"}))
        entry.chmod(0o000)
    journal = CallJournal()
    try:
        assert not legacy.exists()
        assert not (_owner() / "call.legacy").exists()
        with pytest.raises(NoCallError):
            journal.resume("c1")
    finally:
        journal.close()


def test_retire_removes_an_answered_entry_and_leaves_an_unanswered_one() -> None:
    journal = CallJournal()
    try:
        assert journal.receive("open", "t", {})
        with pytest.raises(call_journal.UnansweredError):
            journal.retire("open")
        assert (_owner() / "entry" / "open.json").exists()
        journal.finish("open", CallResult("done", False))
        journal.retire("open")
        assert not (_owner() / "entry" / "open.json").exists()
        with pytest.raises(NoCallError):
            journal.retire("open")
    finally:
        journal.close()


def _owner_thread(journal: CallJournal, call_id: str) -> threading.Thread:
    """:return: the thread of the owner the call is keyed to, whose end is under test"""
    return journal._owner(call_id)._executor.run(threading.current_thread)


class _Resume(threading.Thread):
    """A ``resume`` of a call, run on a thread of its own and waiting once this is made."""

    def __init__(self, journal: CallJournal, call_id: str) -> None:
        super().__init__(daemon=True)
        self._journal = journal
        self._call_id = call_id
        self.answer: CallResult | None = None
        self.start()

    def run(self) -> None:
        self.answer = self._journal.resume(self._call_id)

    def answered(self) -> CallResult:
        """:return: the answer, once the resume has it"""
        self.join(_BOUND)
        assert self.answer is not None, "the resume was never answered"
        return self.answer


def test_a_change_to_one_call_waits_on_no_change_to_any_other_call() -> None:
    # decision://serena/lock_removal/audit_bed0b499_rulings, R2: one owner per call id
    journal = CallJournal()
    release, entered, held_ended = threading.Event(), threading.Event(), threading.Event()

    def hold() -> None:
        entered.set()
        release.wait(_HOLD_FAULT_SECONDS)
        held_ended.set()

    holding = threading.Thread(target=lambda: journal._owner("held")._executor.run(hold), daemon=True)
    holding.start()
    try:
        assert entered.wait(_BOUND)
        # the other call's receive returns while the held call's owner is still busy with the held change
        assert journal.receive("other", "t", {})
        assert not held_ended.is_set(), "a call's receive waited on another call's owner"
    finally:
        release.set()
        holding.join(_BOUND)
        journal.close()


def test_a_call_outstanding_at_the_close_is_answered_with_the_end_of_the_instance_and_every_owner_ends() -> None:
    # decision://serena/lock_removal/call_journal_unanswered_call_end, (B)
    journal = CallJournal()
    assert journal.receive("late", "t", {})
    owners = [owner._executor.run(threading.current_thread) for owner in journal._owners.values()]
    waiting = _Resume(journal, "late")

    journal.close()

    for resume in (waiting, _Resume(journal, "late")):
        assert resume.answered().is_error
        assert "ended before call late was answered" in resume.answered().text
        assert "not known" in resume.answered().text
    for owner in owners:
        owner.join(_BOUND)
        assert not owner.is_alive(), "an owner outlived the close"

    # the work's own end, after the call's
    journal.finish("late", CallResult("late answer", False))
    assert "late answer" not in _Resume(journal, "late").answered().text


def test_a_call_outstanding_at_the_close_is_answered_by_the_next_instance_that_claims_it() -> None:
    journal = CallJournal()
    assert journal.receive("kept", "t", {})
    journal.close()

    following = CallJournal()
    try:
        following.claim("kept")
        following.finish("kept", CallResult("the kept process's outcome", False))

        assert following.resume("kept") == CallResult("the kept process's outcome", False)
    finally:
        following.close()


def test_a_call_whose_answer_fails_ends_with_that_failure_and_its_owner_ends_with_the_close() -> None:
    # decision://serena/lock_removal/call_journal_unanswered_call_end, (A)
    journal = CallJournal()
    assert journal.receive("removed", "t", {})
    owner = _owner_thread(journal, "removed")
    waiting = _Resume(journal, "removed")
    (_owner() / "entry" / "removed.json").unlink()

    with pytest.raises(FileNotFoundError):
        journal.finish("removed", CallResult("answer", False))

    assert waiting.answered().is_error
    assert "FileNotFoundError" in waiting.answered().text
    journal.close()
    owner.join(_BOUND)
    assert not owner.is_alive()


def test_the_daemons_exit_closes_its_call_journal() -> None:
    from serena.mcp import SerenaMCPFactory

    factory = object.__new__(SerenaMCPFactory)
    factory.agent = None
    journal = MagicMock(spec=CallJournal)
    factory._call_journal = journal
    factory._tool_time_file = MagicMock()

    factory._on_process_exit()

    journal.close.assert_called_once_with()


def test_the_journal_lists_no_directory() -> None:
    source = Path(call_journal.__file__).read_text()
    listing = {"listdir", "scandir", "iterdir", "glob", "rglob", "walk"}
    called = {
        node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call)
    }
    assert not called & listing, f"call_journal.py calls {sorted(called & listing)}"


class _Unreached:
    """The listener behind the layer, which a request the layer answers itself never reaches."""

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        raise AssertionError(f"the listener was reached by {scope['method']} {scope['path']}")


def _retire(client: TestClient, call_id: str) -> dict[str, Any]:
    response = client.post("/mcp", json={"jsonrpc": "2.0", "id": 4, "method": call_journal.RETIRE_METHOD, "params": {"call_id": call_id}})
    assert response.status_code == 200
    return response.json()


def test_brain_retire_over_the_listener_retires_an_answered_call_and_refuses_an_unanswered_one() -> None:
    journal = CallJournal()
    try:
        client = TestClient(cast(Any, CallJournalLayer(_Unreached(), journal, "/mcp")))
        assert journal.receive("done", "t", {})
        journal.finish("done", CallResult("answer", False))
        assert journal.receive("open", "t", {})

        assert _retire(client, "done") == {"jsonrpc": "2.0", "id": 4, "result": {}}
        assert not (_owner() / "entry" / "done.json").exists()
        with pytest.raises(NoCallError):
            journal.resume("done")
        assert _retire(client, "done") == {"jsonrpc": "2.0", "id": 4, "result": {}}

        refused = _retire(client, "open")
        assert refused["error"]["code"] == -32000
        assert (_owner() / "entry" / "open.json").exists()
        # the open call is answered, so the owner it is keyed to ends with the close
        journal.finish("open", CallResult("answer", False))
    finally:
        journal.close()


def test_brain_retire_naming_no_call_is_refused_and_retires_nothing() -> None:
    journal = CallJournal()
    try:
        client = TestClient(cast(Any, CallJournalLayer(_Unreached(), journal, "/mcp")))
        assert journal.receive("done", "t", {})
        journal.finish("done", CallResult("answer", False))

        for params in ({}, {"call_id": ""}, {"call_id": 7}):
            response = client.post("/mcp", json={"jsonrpc": "2.0", "id": 5, "method": call_journal.RETIRE_METHOD, "params": params})
            assert response.status_code == 200
            assert response.json()["error"]["code"] == -32602
        assert (_owner() / "entry" / "done.json").exists()
    finally:
        journal.close()


def test_a_legacy_removal_an_earlier_open_began_is_finished() -> None:
    removing = _owner() / "call.legacy"
    removing.mkdir(parents=True)
    (removing / "c1.json").write_text(json.dumps({"id": "c1", "tool": "t"}))
    journal = CallJournal()
    try:
        assert not removing.exists()
    finally:
        journal.close()


def test_a_legacy_journal_beside_an_unfinished_removal_is_removed_with_it() -> None:
    legacy, removing = _owner() / "call", _owner() / "call.legacy"
    for directory in (legacy, removing):
        directory.mkdir(parents=True)
        (directory / "c1.json").write_text(json.dumps({"id": "c1", "tool": "t"}))
    journal = CallJournal()
    try:
        assert not legacy.exists()
        assert not removing.exists()
    finally:
        journal.close()

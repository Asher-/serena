"""
Routes of the call journal that the journal tests do not take: an instance's tag and text that names none, a record
whose write fails, an answer no resume awaits or one already given, a tenancy taken over from an instance that ended
while taking it over, and the loss of a call that holds an answer.
"""

from collections.abc import Iterator
from concurrent.futures import Future
from pathlib import Path

import pytest

from serena.call_journal import CallJournal, CallResult, _Instance, _Owner, _Tenancy
from solidlsp.util import supervise


@pytest.fixture
def journal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[CallJournal]:
    monkeypatch.setenv(supervise.ROOT_ENV, str(tmp_path))
    journal = CallJournal()
    yield journal
    journal.close()


@pytest.fixture
def owner() -> Iterator[_Owner]:
    owner = _Owner("test")
    yield owner
    owner.retire()


def test_an_instance_is_tagged_by_its_pid_and_start_and_text_naming_none_parses_to_no_instance() -> None:
    assert _Instance(12, "3.5").tag == "12-3.5"
    assert _Instance.parse("not an instance") == _Instance(0, "")


def test_a_record_whose_write_fails_leaves_the_call_unrecorded(
    journal: CallJournal, owner: _Owner, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(entry: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(journal, "_write", fail)
    with pytest.raises(OSError, match="disk full"):
        journal._record(owner, journal._path("a"), {"id": "a"})
    assert "a" not in owner.open


def test_an_answer_no_resume_awaits_is_recorded(journal: CallJournal, owner: _Owner) -> None:
    journal._write({"id": "a"})
    journal._answer(owner, "a", CallResult("answer", False))
    assert journal._entry("a")["result"] == {"text": "answer", "is_error": False}


def test_an_answer_with_structured_content_is_recorded_with_it(journal: CallJournal, owner: _Owner) -> None:
    journal._write({"id": "a"})
    journal._answer(owner, "a", CallResult("answer", False, {"root": "/the/root"}))
    assert journal._entry("a")["result"] == {"text": "answer", "is_error": False, "structured": {"root": "/the/root"}}
    assert journal.resume("a") == CallResult("answer", False, {"root": "/the/root"})


def test_an_answer_settles_the_resume_awaiting_it_with_its_structured_content(journal: CallJournal, owner: _Owner) -> None:
    journal._write({"id": "a"})
    ending: Future[CallResult] = Future()
    owner.open["a"] = ending
    journal._answer(owner, "a", CallResult("answer", False, {"root": "/the/root"}))
    assert "a" not in owner.open
    assert ending.result() == CallResult("answer", False, {"root": "/the/root"})


def test_an_answer_to_a_resume_already_answered_leaves_that_answer(journal: CallJournal, owner: _Owner) -> None:
    journal._write({"id": "a"})
    ending: Future[CallResult] = Future()
    ending.set_result(CallResult("earlier", True))
    owner.open["a"] = ending
    journal._answer(owner, "a", CallResult("answer", False))
    assert "a" not in owner.open
    assert ending.result() == CallResult("earlier", True)


def test_an_answer_that_cannot_be_recorded_and_that_no_resume_awaits_raises(journal: CallJournal, owner: _Owner) -> None:
    with pytest.raises(FileNotFoundError):
        journal._answer(owner, "a", CallResult("answer", False))


def test_a_tenancy_is_taken_over_from_an_instance_that_ended_while_taking_it_over(tmp_path: Path) -> None:
    ended = _Instance(0, "")
    (tmp_path / "instance.json").write_text(f"0 held\n{ended.format()}")
    (tmp_path / "instance.json.0.next").write_text(f"0 held\n{ended.format()}")
    tenancy = _Tenancy(tmp_path, _Instance.this())
    tenancy.take()
    assert (tmp_path / "instance.json").read_text() == f"1 held\n{_Instance.this().format()}"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["instance.json"]
    tenancy.release()


def test_the_loss_of_a_call_that_holds_an_answer_is_that_answer(journal: CallJournal, owner: _Owner) -> None:
    journal._write({"id": "a", "result": {"text": "answer", "is_error": True}})
    assert journal._lose(owner, "a") == CallResult("answer", True)


def test_the_loss_of_a_call_that_holds_a_structured_answer_is_that_answer(journal: CallJournal, owner: _Owner) -> None:
    journal._write({"id": "a", "result": {"text": "answer", "is_error": False, "structured": {"root": "/the/root"}}})
    assert journal._lose(owner, "a") == CallResult("answer", False, {"root": "/the/root"})

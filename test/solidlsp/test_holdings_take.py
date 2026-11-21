"""
A first use of a command takes the live process this instance has held for that command longest: a held process found
ended, one whose record is gone and one its watcher has already claimed are passed over, and a command holding none
leaves the first use nothing to take.
"""

import json
import os
import threading
from pathlib import Path

import pytest

from solidlsp.ls_survival import Holdings, LanguageServerState, LanguageServerStates
from solidlsp.util import supervise

_WAIT = 1.0
"""the seconds a test waits on a thread before failing; a bound on a hang, never the ordering under test"""


@pytest.fixture
def states(tmp_path: Path) -> LanguageServerStates:
    return LanguageServerStates(["take"], str(tmp_path / "project"))


@pytest.fixture(autouse=True)
def unhurried_watchers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Watchers that take their first look only after the test, so that every claim seen here is the take's."""
    monkeypatch.setattr(supervise, "WATCH_SECONDS", 60.0)


def _held(tmp_path: Path, states: LanguageServerStates, name: str, fields: dict | None) -> LanguageServerState:
    """
    :param fields: the fields of the process's record, or None for a process whose record is gone.
    :return: the saved state of a process of the command, whose record holds the fields given.
    """
    records = tmp_path / "records"
    records.mkdir(exist_ok=True)
    record = records / f"{name}.json"
    if fields is not None:
        record.write_text(json.dumps(fields))
    state = LanguageServerState(record=str(record), instance_pid=0)
    states.save(state)
    return state


def _live(tmp_path: Path, states: LanguageServerStates, name: str) -> LanguageServerState:
    """:return: the state of a live process, which is this test's own."""
    return _held(tmp_path, states, name, {"pid": os.getpid(), "start": supervise.start_time(os.getpid())})


def test_a_command_holding_no_process_gives_its_first_use_none(states: LanguageServerStates) -> None:
    assert Holdings().take(states) is None


def test_the_live_processes_held_for_a_command_are_taken_oldest_first(tmp_path: Path, states: LanguageServerStates) -> None:
    holdings = Holdings()
    first, second = _live(tmp_path, states, "first"), _live(tmp_path, states, "second")
    holdings.hold(states, first)
    holdings.hold(states, second)

    assert [holdings.take(states), holdings.take(states)] == [first, second]


def test_a_held_process_found_ended_is_passed_over_for_the_next_live_one(tmp_path: Path, states: LanguageServerStates) -> None:
    holdings = Holdings()
    ended = _held(tmp_path, states, "ended", {"pid": 0, "ended_at": "2026-11-21T00:00:00Z", "exit_code": 0})
    live = _live(tmp_path, states, "live")
    holdings.hold(states, ended)
    holdings.hold(states, live)

    assert holdings.take(states) is live


def test_a_held_process_whose_record_is_gone_is_passed_over_for_the_next_live_one(tmp_path: Path, states: LanguageServerStates) -> None:
    holdings = Holdings()
    gone = _held(tmp_path, states, "gone", None)
    live = _live(tmp_path, states, "live")
    holdings.hold(states, gone)
    holdings.hold(states, live)

    assert holdings.take(states) is live


class _RemovalSignallingStates(LanguageServerStates):
    """The state files of a command, which signal each removal of a state once it is done."""

    def __init__(self, command: list[str], directory: str) -> None:
        super().__init__(command, directory)
        self.removed = threading.Event()

    def remove(self, state: LanguageServerState) -> None:
        super().remove(state)
        self.removed.set()


def test_a_held_process_its_watcher_claimed_is_passed_over_for_the_next_live_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    states = _RemovalSignallingStates(["take"], str(tmp_path / "project"))
    holdings = Holdings()
    claimed = _held(tmp_path, states, "claimed", None)

    # a watcher that looks at once, finds the record gone, claims the process and removes its state
    monkeypatch.setattr(supervise, "WATCH_SECONDS", 0.0)
    holdings.hold(states, claimed)
    assert states.removed.wait(_WAIT)
    monkeypatch.setattr(supervise, "WATCH_SECONDS", 60.0)
    live = _live(tmp_path, states, "live")
    holdings.hold(states, live)

    assert holdings.take(states) is live

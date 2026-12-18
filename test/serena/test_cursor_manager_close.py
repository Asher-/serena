"""
A cursor manager the agent drops closes its structural backends, now if no tool call holds it and otherwise as the last
call holding it ends: a request is never cut off mid-call, and the backends never end by collection
(decision://serena/lock_removal/backend_close_and_store_read_your_writes).
"""

from __future__ import annotations

import contextvars
import logging
import queue
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any
from unittest.mock import MagicMock

import pytest

from serena.agent import _CALL_HOLD_VAR, _SESSION_KEY_VAR, SerenaAgent, _CallHold
from serena.config.serena_config import ProjectHolds, SerenaConfig
from serena.project import Project, UnregisteredProjectInstanceError
from solidlsp.util.serial_executor import SerialExecutor

_BOUND = 2.0
"""the seconds within which every wait in these tests ends"""


class _FakeCursorManager:
    """a cursor manager over a project double, which records its close"""

    def __init__(self, project: Any, structural_registry: Any = None) -> None:
        self.project = project
        self.closed = threading.Event()

    def close(self) -> None:
        self.closed.set()


@pytest.fixture
def project() -> Iterator[Any]:
    """:return: a project double that may be held, whose holders owner ends with the test"""
    double = MagicMock(spec=Project)
    double.project_name = "p"
    double.project_root = "/nonexistent/p"
    double.holders_owner = SerialExecutor("Holders[p]")
    double.holds = ProjectHolds()
    yield double
    double.holders_owner.retire()


@pytest.fixture
def agent(project: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[SerenaAgent]:
    # the version is a double, so that the construction does not read it from git by several subprocesses
    monkeypatch.setattr("serena.agent.serena_version", lambda: "test")
    a = SerenaAgent(serena_config=SerenaConfig(gui_log_window=False, web_dashboard=False, log_level=logging.ERROR))
    yield a
    a.on_shutdown(timeout=0.1)


@pytest.fixture
def fake_cursor_managers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Makes each cursor manager the agent builds a :class:`_FakeCursorManager`."""
    monkeypatch.setattr("serena.cursor.CursorManager", _FakeCursorManager)


def _on_owner(agent: SerenaAgent, session_key: str, work: Any) -> Any:
    return agent._session_owner(session_key).run(work)


def _store_cursor_manager(agent: SerenaAgent, project: Any) -> None:
    """Gets the cursor manager of the project as a cursor tool's call does, storing the manager it builds."""
    with agent.active_project_context(project):
        agent.get_cursor_manager()


def _in_call(call: Any, work: Callable[[], Any]) -> Any:
    """:return: what the work returned in the context of a tool call of the session ``s``"""

    def run() -> Any:
        _SESSION_KEY_VAR.set("s")
        _CALL_HOLD_VAR.set(call)
        return work()

    return contextvars.copy_context().run(run)


def test_a_dropped_manager_no_call_holds_closes_at_once(agent: SerenaAgent, project: Any) -> None:
    manager = _FakeCursorManager(project)
    _on_owner(agent, "s", lambda: agent._set_session_cursor_manager("s", manager))  # type: ignore[arg-type]

    _on_owner(agent, "s", lambda: agent._set_session_cursor_manager("s", None))

    assert manager.closed.wait(_BOUND)


def test_a_manager_dropped_while_a_call_holds_it_closes_only_as_the_call_ends(agent: SerenaAgent, project: Any) -> None:
    manager = _FakeCursorManager(project)
    _on_owner(agent, "s", lambda: agent._set_session_cursor_manager("s", manager))  # type: ignore[arg-type]
    call = agent._pin_session_project_for_call("s")
    assert agent._hold_cursor_manager_for_call(call, manager)  # type: ignore[arg-type]

    # the session drops it while the call runs
    _on_owner(agent, "s", lambda: agent._set_session_cursor_manager("s", None))
    assert not manager.closed.is_set()

    agent._unpin_project_for_call(call)

    assert manager.closed.wait(_BOUND)


def test_a_manager_two_calls_hold_closes_after_the_second_ends(agent: SerenaAgent, project: Any) -> None:
    manager = _FakeCursorManager(project)
    _on_owner(agent, "s", lambda: agent._set_session_cursor_manager("s", manager))  # type: ignore[arg-type]
    first, second = agent._pin_session_project_for_call("s"), agent._pin_session_project_for_call("s")
    for call in (first, second):
        assert agent._hold_cursor_manager_for_call(call, manager)  # type: ignore[arg-type]
    _on_owner(agent, "s", lambda: agent._set_session_cursor_manager("s", None))

    agent._unpin_project_for_call(first)
    project.holders_owner.run(lambda: None)
    assert not manager.closed.is_set()
    agent._unpin_project_for_call(second)

    assert manager.closed.wait(_BOUND)


def test_a_manager_whose_session_ends_while_a_call_holds_it_closes_as_the_call_ends(agent: SerenaAgent, project: Any) -> None:
    manager = _FakeCursorManager(project)
    _on_owner(agent, "s", lambda: agent._set_session_cursor_manager("s", manager))  # type: ignore[arg-type]
    call = agent._pin_session_project_for_call("s")
    assert agent._hold_cursor_manager_for_call(call, manager)  # type: ignore[arg-type]

    agent.evict_pipe_session("s")
    assert not manager.closed.is_set()
    assert project.holds.holds(project)
    agent._unpin_project_for_call(call)

    assert manager.closed.wait(_BOUND)
    project.holders_owner.run(lambda: None)
    assert not project.holds.holds(project)
    assert "s" not in agent._session_owners


def test_a_manager_whose_last_call_ends_before_its_session_closes_as_the_session_ends(agent: SerenaAgent, project: Any) -> None:
    manager = _FakeCursorManager(project)
    _on_owner(agent, "s", lambda: agent._set_session_cursor_manager("s", manager))  # type: ignore[arg-type]
    call = agent._pin_session_project_for_call("s")
    assert agent._hold_cursor_manager_for_call(call, manager)  # type: ignore[arg-type]

    agent._unpin_project_for_call(call)
    project.holders_owner.run(lambda: None)
    assert not manager.closed.is_set()
    agent.evict_pipe_session("s")

    assert manager.closed.wait(_BOUND)
    project.holders_owner.run(lambda: None)
    assert not project.holds.holds(project)


def test_a_call_may_not_take_a_manager_that_was_dropped(agent: SerenaAgent, project: Any) -> None:
    manager = _FakeCursorManager(project)
    _on_owner(agent, "s", lambda: agent._set_session_cursor_manager("s", manager))  # type: ignore[arg-type]
    call = agent._pin_session_project_for_call("s")
    _on_owner(agent, "s", lambda: agent._set_session_cursor_manager("s", None))
    # the drop, posted to the manager's owner, has been taken there
    project.holders_owner.run(lambda: None)

    assert not agent._hold_cursor_manager_for_call(call, manager)  # type: ignore[arg-type]

    agent._unpin_project_for_call(call)


def _drop_as_taken_up(agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch, dropped: Any) -> None:
    """Makes session "s" drop ``dropped`` once a call has found it in place and before the call takes it up."""
    take_up = agent._hold_cursor_manager_for_call

    def dropped_as_taken_up(holding_call: Any, manager: Any) -> bool:
        if manager is dropped:
            _on_owner(agent, "s", lambda: agent._set_session_cursor_manager("s", None))
            # the drop, posted to the manager's owner, has been taken there
            dropped.project.holders_owner.run(lambda: None)
        return take_up(holding_call, manager)

    monkeypatch.setattr(agent, "_hold_cursor_manager_for_call", dropped_as_taken_up)


def test_a_call_whose_manager_is_dropped_as_it_takes_it_up_gets_a_new_one(
    agent: SerenaAgent, project: Any, monkeypatch: pytest.MonkeyPatch, fake_cursor_managers: None
) -> None:
    """
    Wraps the private _hold_cursor_manager_for_call because no public call reaches the state: a manager the session's
    map holds is never dropped, since _set_session_cursor_manager removes it from the map and drops it in one piece of
    the owner's work. The drop can only fall between get_cursor_manager's read of the map and its hold, and no public call
    runs there. A session end racing the call would also end the session, so the store would raise
    SerialExecutor.Ended instead of returning a new manager.
    """
    dropped = _FakeCursorManager(project)
    _on_owner(agent, "s", lambda: agent._set_session_slot("s", project))
    _on_owner(agent, "s", lambda: agent._set_session_cursor_manager("s", dropped))  # type: ignore[arg-type]
    call = agent._pin_session_project_for_call("s")
    _drop_as_taken_up(agent, monkeypatch, dropped)
    try:
        taken = _in_call(call, agent.get_cursor_manager)

        assert taken is not dropped
        assert taken.project is project
    finally:
        agent._unpin_project_for_call(call)
        agent.evict_pipe_session("s")


def test_a_manager_stays_counted_on_the_owner_its_project_had_when_it_was_taken_up(agent: SerenaAgent, project: Any) -> None:
    manager = _FakeCursorManager(project)
    _on_owner(agent, "s", lambda: agent._set_session_cursor_manager("s", manager))  # type: ignore[arg-type]
    call = agent._pin_session_project_for_call("s")
    first_owner = project.holders_owner
    # the later owner has ended, so a count taken there would not be taken
    project.holders_owner = SerialExecutor("Holders[p] anew")
    project.holders_owner.retire()
    try:
        assert agent._hold_cursor_manager_for_call(call, manager)  # type: ignore[arg-type]
    finally:
        project.holders_owner = first_owner
        agent._unpin_project_for_call(call)


def test_a_manager_for_an_instance_of_no_registration_is_refused(
    agent: SerenaAgent, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    unregistered = MagicMock(spec=Project)
    type(unregistered).holders_owner = property(Project.holders_owner.fget)  # type: ignore[attr-defined]
    type(unregistered).ownership = property(Project.ownership.fget)  # type: ignore[attr-defined]
    unregistered._registration = None
    unregistered._kept_ownership = None
    unregistered.project_root = str(tmp_path)

    constructor = MagicMock()
    monkeypatch.setattr("serena.cursor.CursorManager", constructor)

    with pytest.raises(UnregisteredProjectInstanceError):
        contextvars.copy_context().run(_store_cursor_manager, agent, unregistered)

    constructor.assert_not_called()


def test_a_late_unpin_starts_no_owner_and_releases_its_project(agent: SerenaAgent, project: Any) -> None:
    _on_owner(agent, "s", lambda: agent._set_session_slot("s", project))
    call = agent._pin_session_project_for_call("s")
    agent.evict_pipe_session("s")
    assert project.holds.holds(project)

    agent._unpin_project_for_call(call)
    project.holders_owner.run(lambda: None)

    assert not project.holds.holds(project)
    assert "s" not in agent._session_owners


def test_a_late_bind_gets_ended_and_starts_no_owner(agent: SerenaAgent, project: Any) -> None:
    call = agent._pin_session_project_for_call("s")
    agent.evict_pipe_session("s")

    with pytest.raises(SerialExecutor.Ended):
        _in_call(call, lambda: setattr(agent, "_active_project", project))

    assert "s" not in agent._session_owners
    assert "s" not in agent._active_projects_by_session
    assert not project.holds.holds(project)
    agent._unpin_project_for_call(call)


def test_a_late_store_in_a_call_leaves_the_call_a_manager_it_alone_uses_which_closes_as_the_call_ends(
    agent: SerenaAgent, project: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    constructed: list[_FakeCursorManager] = []

    def construct(of_project: Any, structural_registry: Any = None) -> _FakeCursorManager:
        constructed.append(_FakeCursorManager(of_project))
        return constructed[-1]

    monkeypatch.setattr("serena.cursor.CursorManager", construct)
    call = agent._pin_session_project_for_call("s")
    agent.evict_pipe_session("s")

    _in_call(call, lambda: _store_cursor_manager(agent, project))

    assert not constructed[0].closed.is_set()
    assert "s" not in agent._session_owners
    assert "s" not in agent._cursor_managers_by_session
    # the hold, posted to the project's holders owner, has been taken there
    project.holders_owner.run(lambda: None)
    assert project.holds.holds(project)
    agent._unpin_project_for_call(call)
    assert constructed[0].closed.wait(_BOUND)
    # the release, posted to the project's holders owner, has been taken there
    project.holders_owner.run(lambda: None)
    assert not project.holds.holds(project)


def _take_cursor_manager(agent: SerenaAgent, project: Any) -> Any:
    """:return: the cursor manager a cursor tool's call of the project gets"""
    with agent.active_project_context(project):
        return agent.get_cursor_manager()


def test_a_manager_built_outside_any_session_for_the_legacy_slots_project_is_kept_there(
    agent: SerenaAgent, project: Any, fake_cursor_managers: None
) -> None:
    agent._session_owner(None).run(lambda: agent._set_legacy_slot(project))

    taken = contextvars.copy_context().run(_take_cursor_manager, agent, project)

    assert agent._legacy_cursor_manager is taken
    assert not taken.closed.is_set()


def test_a_manager_built_outside_any_session_for_another_project_than_the_slots_is_left_to_its_caller(
    agent: SerenaAgent, project: Any, fake_cursor_managers: None
) -> None:
    taken = contextvars.copy_context().run(_take_cursor_manager, agent, project)
    # the release, posted to the project's holders owner, has been taken there
    project.holders_owner.run(lambda: None)

    assert agent._legacy_cursor_manager is None
    assert not taken.closed.is_set()
    assert not project.holds.holds(project)


def test_a_manager_a_call_builds_for_another_project_than_its_sessions_closes_as_the_call_ends(
    agent: SerenaAgent, project: Any, fake_cursor_managers: None
) -> None:
    call = agent._pin_session_project_for_call("s")

    taken = _in_call(call, lambda: _take_cursor_manager(agent, project))

    assert "s" not in agent._cursor_managers_by_session
    assert not taken.closed.is_set()
    agent._unpin_project_for_call(call)
    assert taken.closed.wait(_BOUND)


def test_a_store_that_began_and_was_ended_leaves_its_manager_in_use(
    agent: SerenaAgent, project: Any, monkeypatch: pytest.MonkeyPatch, fake_cursor_managers: None
) -> None:
    manager = agent._construct_cursor_manager(None, project)

    def ended(*_: Any) -> None:
        raise SerialExecutor.Ended("ended as the store ran")

    monkeypatch.setattr(agent, "_keep_cursor_manager", ended)
    with pytest.raises(SerialExecutor.Ended):
        contextvars.copy_context().run(agent._store_cursor_manager, None, project, None, manager)

    assert id(manager) in agent._cursor_manager_uses
    assert not manager.closed.is_set()
    agent._drop_cursor_manager(manager)
    assert manager.closed.wait(_BOUND)


class _ReportingOwner:
    """A double of a session's owner, which reports each piece of work submitted to it once that piece is queued."""

    def __init__(self, owner: SerialExecutor) -> None:
        self._owner = owner
        self.queued: queue.SimpleQueue[None] = queue.SimpleQueue()

    def run(self, work: Callable[[], Any]) -> Any:
        result: Future[Any] = Future()
        self._owner.post(lambda: result.set_result(work()), on_ended=result.set_exception)
        self.queued.put(None)
        return result.result(_BOUND)


@pytest.fixture
def bind_and_store_behind_the_end(agent: SerenaAgent, project: Any, fake_cursor_managers: None) -> Iterator[list[Future[Any]]]:
    """:return: the outcomes of a bind and a store of a call of the session ``s``, queued in turn behind its end, which waits for both"""
    call = agent._pin_session_project_for_call("s")
    owner = agent._session_owner("s")
    call.session_owner = reporting = _ReportingOwner(owner)  # type: ignore[assignment]
    ending, go_on = threading.Event(), threading.Event()

    def end() -> None:
        ending.set()
        assert go_on.wait(_BOUND)
        agent._end_session("s")

    owner.post(end)
    assert ending.wait(_BOUND)
    with ThreadPoolExecutor(max_workers=2) as pool:
        lates = []
        for late in (lambda: setattr(agent, "_active_project", project), lambda: _store_cursor_manager(agent, project)):
            lates.append(pool.submit(_in_call, call, late))
            reporting.queued.get(timeout=_BOUND)
        go_on.set()
        yield lates
    agent._unpin_project_for_call(call)


def test_a_bind_queued_behind_a_sessions_end_gets_ended_and_a_store_goes_on(
    bind_and_store_behind_the_end: list[Future[Any]],
) -> None:
    assert [type(late.exception(timeout=_BOUND)) for late in bind_and_store_behind_the_end] == [SerialExecutor.Ended, type(None)]


def test_a_bind_and_a_store_queued_behind_a_sessions_end_leave_the_session_no_state(
    agent: SerenaAgent, project: Any, bind_and_store_behind_the_end: list[Future[Any]]
) -> None:
    for late in bind_and_store_behind_the_end:
        late.exception(timeout=_BOUND)

    assert "s" not in agent._active_projects_by_session
    assert "s" not in agent._cursor_managers_by_session
    assert "s" not in agent._session_owners
    # the store's manager, which the call alone uses, holds the project until the call ends; the hold, posted to the
    # project's holders owner, has been taken there
    project.holders_owner.run(lambda: None)
    assert project.holds.holds(project)


def _other_project() -> Any:
    """:return: a stand-in for a second project, with a real holders owner and holds"""
    other = MagicMock(spec=Project)
    other.project_name = "other"
    other.project_root = "/nonexistent/other"
    other.holders_owner = SerialExecutor("Holders[other]")
    other.holds = ProjectHolds()
    return other


def test_a_rebind_moves_the_slots_and_the_calls_holds_onto_the_new_project(agent: SerenaAgent, project: Any) -> None:
    other = _other_project()
    _on_owner(agent, "s", lambda: agent._set_session_slot("s", project))
    call = agent._pin_session_project_for_call("s")
    changes: list[str] = []
    hold, unhold = other.holds.hold, project.holds.unhold
    other.holds.hold = lambda instance: (changes.append("hold new"), hold(instance))[1]
    project.holds.unhold = lambda instance: (changes.append("drop old"), unhold(instance))[1]
    try:
        _in_call(call, lambda: setattr(agent, "_active_project", other))
        other.holders_owner.run(lambda: None)
        project.holders_owner.run(lambda: None)

        # the slot's hold and the call's each move, counted on each project's owner
        assert sorted(changes) == ["drop old", "drop old", "hold new", "hold new"]
        assert not project.holds.holds(project)
        assert call.project is other
    finally:
        agent._unpin_project_for_call(call)
        agent.evict_pipe_session("s")
        other.holders_owner.run(lambda: None)
        other.holders_owner.retire()


def test_a_task_running_on_as_its_session_ends_starts_no_owner_when_its_call_takes_its_project(agent: SerenaAgent) -> None:
    running, go_on = threading.Event(), threading.Event()

    def task() -> None:
        running.set()
        assert go_on.wait(_BOUND)
        agent._pin_session_project_for_call("s")

    def issue() -> Any:
        _SESSION_KEY_VAR.set("s")
        return agent.issue_task(task)

    issued = contextvars.copy_context().run(issue)
    assert running.wait(_BOUND)
    agent.evict_pipe_session("s")
    go_on.set()

    with pytest.raises(SerialExecutor.Ended):
        issued.result(timeout=_BOUND)
    assert "s" not in agent._session_owners


class _GatedOwners(dict):
    """
    The owners of an agent's sessions, where the thread ``evict`` that has found no owner goes on only once released. The
    eviction is gated at this dictionary because no public operation ends there.
    """

    def __init__(self, owners: dict[Any, Any]) -> None:
        super().__init__(owners)
        self.reached = threading.Event()
        self.released = threading.Event()

    def get(self, key: Any, default: Any = None) -> Any:
        value = super().get(key, default)
        if threading.current_thread().name == "evict" and value is None:
            self.reached.set()
            assert self.released.wait(_BOUND)
        return value


def _connect(agent: SerenaAgent, project: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A new session of the key ``s`` binds a project and sets its modes."""
    monkeypatch.setattr(agent, "_derive_active_modes", lambda *_: MagicMock(get_mode_names=list))
    monkeypatch.setattr(agent, "_derive_active_tools", lambda *_: MagicMock(tool_names=[]))

    def bind() -> None:
        _SESSION_KEY_VAR.set("s")
        agent._active_project = project
        agent.set_modes([])

    contextvars.copy_context().run(bind)


def _state_maps(agent: SerenaAgent) -> list[Any]:
    return [
        agent._active_projects_by_session,
        agent._cursor_managers_by_session,
        agent._active_modes_by_session,
        agent._active_tools_by_session,
        agent._mode_overrides_by_session,
        agent._explicit_project_roots_by_session,
        agent._task_executors_by_session,
        agent._session_close_registrations,
        agent._warned_missing_forwarded_session_keys,
        agent._session_owners,
    ]


@pytest.mark.parametrize("first", ["connection", "eviction"])
def test_a_new_session_that_meets_an_eviction_of_its_key_without_an_owner_keeps_its_state(
    agent: SerenaAgent, project: Any, monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    agent._session_owners = owners = _GatedOwners(agent._session_owners)
    eviction = threading.Thread(name="evict", target=lambda: agent.evict_pipe_session("s"))

    # the eviction has found no owner, and goes on after the new session has one, or before
    eviction.start()
    assert owners.reached.wait(_BOUND)
    if first == "connection":
        _connect(agent, project, monkeypatch)
    owners.released.set()
    eviction.join(_BOUND)
    assert not eviction.is_alive()
    if first == "eviction":
        assert not any("s" in state for state in _state_maps(agent))
        _connect(agent, project, monkeypatch)

    assert agent._active_projects_by_session.get("s") is project
    assert "s" in agent._active_modes_by_session
    assert "s" in agent._active_tools_by_session
    assert "s" in agent._mode_overrides_by_session
    # read on the holders owner, after the hold posted to it
    assert project.holders_owner.run(lambda: project.holds.holds(project))


def test_an_eviction_of_a_key_without_an_owner_leaves_no_owner_and_no_state(agent: SerenaAgent) -> None:
    unretired = SerialExecutor.unretired()

    agent.evict_pipe_session("s")

    assert not any("s" in state for state in _state_maps(agent))
    assert SerialExecutor.unretired() == unretired


def test_after_a_sessions_owner_has_ended_no_map_holds_its_key(agent: SerenaAgent, project: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _FakeCursorManager(project)
    _connect(agent, project, monkeypatch)
    _on_owner(agent, "s", lambda: agent._set_session_cursor_manager("s", manager))  # type: ignore[arg-type]
    agent._warn_missing_forwarded_session_id_once("s")
    agent._register_session_close(MagicMock(), "s")

    def issue() -> None:
        _SESSION_KEY_VAR.set("s")
        agent.issue_task(lambda: None).result(timeout=_BOUND)

    contextvars.copy_context().run(issue)

    agent.evict_pipe_session("s")

    assert not any("s" in state for state in _state_maps(agent))
    # read on the holders owner, after the holds and releases posted to it
    assert not project.holders_owner.run(lambda: project.holds.holds(project))


def test_a_late_change_of_a_sessions_modes_gets_ended_and_leaves_no_state(
    agent: SerenaAgent, project: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _connect(agent, project, monkeypatch)
    call = agent._pin_session_project_for_call("s")
    agent.evict_pipe_session("s")

    with pytest.raises(SerialExecutor.Ended):
        _in_call(call, lambda: agent.set_modes([]))

    assert not any("s" in state for state in _state_maps(agent))
    agent._unpin_project_for_call(call)


def test_a_pipe_eviction_drops_its_keys_close_registration_and_header_warning_and_no_others(agent: SerenaAgent) -> None:
    for key in ("s", "other"):
        # the session's owner, which its first call starts
        agent._session_owner(key)
        agent._register_session_close(MagicMock(), key)
        agent._warn_missing_forwarded_session_id_once(key)

    agent.evict_pipe_session("s")

    assert agent._session_close_registrations.keys() == {"other"}
    assert agent._warned_missing_forwarded_session_keys.keys() == {"other"}


def test_the_agents_shutdown_closes_every_manager_it_keeps(agent: SerenaAgent, project: Any) -> None:
    session_manager, legacy_manager = _FakeCursorManager(project), _FakeCursorManager(project)
    _on_owner(agent, "s", lambda: agent._set_session_cursor_manager("s", session_manager))  # type: ignore[arg-type]
    agent._session_owner(None).run(lambda: agent._set_legacy_cursor_manager(legacy_manager))  # type: ignore[arg-type]

    agent.on_shutdown(timeout=0.1)

    assert session_manager.closed.wait(_BOUND)
    assert legacy_manager.closed.wait(_BOUND)


class _FailingCursorManager(_FakeCursorManager):
    """a cursor manager whose close fails once it is released"""

    def __init__(self, project: Any, failure: str) -> None:
        super().__init__(project)
        self.closing = threading.Event()
        self.released = threading.Event()
        self._failure = failure

    def close(self) -> None:
        self.closing.set()
        assert self.released.wait(_BOUND)
        raise ValueError(self._failure)


def _reports(caplog: pytest.LogCaptureFixture, failure: str) -> list[logging.LogRecord]:
    """:return: the log records that state the failure, in their message or their traceback"""
    return [r for r in caplog.records if failure in r.getMessage() or (r.exc_info is not None and failure in str(r.exc_info[1]))]


def _assert_reported_once(caplog: pytest.LogCaptureFixture, failure: str, session_key: str) -> None:
    (report,) = _reports(caplog, failure)
    assert report.levelno == logging.ERROR
    assert session_key in report.getMessage()
    assert report.exc_info is not None
    assert isinstance(report.exc_info[1], ValueError)
    assert report.exc_info[2] is not None


def test_a_close_that_fails_is_reported_once_when_it_fails_and_not_again_at_shutdown(
    agent: SerenaAgent, project: Any, caplog: pytest.LogCaptureFixture
) -> None:
    manager = _FailingCursorManager(project, "bridge-failure")
    _on_owner(agent, "session-one", lambda: agent._set_session_cursor_manager("session-one", manager))  # type: ignore[arg-type]
    agent.evict_pipe_session("session-one")
    close = agent.cursor_manager_close("session-one")
    assert close is not None

    manager.released.set()
    with pytest.raises(ValueError, match="bridge-failure"):
        close.result(timeout=_BOUND)

    _assert_reported_once(caplog, "bridge-failure", "session-one")
    agent.on_shutdown(timeout=0.1)
    _assert_reported_once(caplog, "bridge-failure", "session-one")


def test_the_shutdown_waits_for_two_closes_of_one_session_whose_failures_are_each_reported_once(
    agent: SerenaAgent, project: Any, caplog: pytest.LogCaptureFixture
) -> None:
    managers = [_FailingCursorManager(project, f"failure-{name}") for name in ("first", "second")]
    for manager in managers:
        _on_owner(agent, "session-one", lambda manager=manager: agent._set_session_cursor_manager("session-one", manager))  # type: ignore[arg-type,misc]
    agent.evict_pipe_session("session-one")
    shutdown = threading.Thread(target=lambda: agent.on_shutdown(timeout=0.1))
    first_close, second_close = agent._cursor_manager_closes

    # the shutdown waits first for one close and then for the other: each is let go on only while it still runs
    shutdown.start()
    for manager, close in zip(reversed(managers), (second_close, first_close), strict=True):
        assert manager.closing.wait(_BOUND)
        shutdown.join(0.2)  # a shutdown that does not wait for this close ends within the join
        assert shutdown.is_alive()
        manager.released.set()
        assert isinstance(close.exception(timeout=_BOUND), ValueError)
    shutdown.join(_BOUND)

    assert not shutdown.is_alive()
    assert not agent._cursor_manager_closes
    for name in ("first", "second"):
        _assert_reported_once(caplog, f"failure-{name}", "session-one")


def _occupy(owner: SerialExecutor) -> threading.Event:
    """:return: the gate whose setting frees ``owner``, which until then runs a task held on it"""
    gate = threading.Event()
    owner.post(lambda: gate.wait(_BOUND))
    return gate


def _returns_while_occupied(owner: SerialExecutor, work: Callable[[], Any]) -> Any:
    """:return: what ``work`` returned, run on a thread of its own while ``owner`` is occupied; fails if it waited"""
    gate, answer = _occupy(owner), queue.Queue()  # type: ignore[var-annotated]
    try:
        threading.Thread(target=lambda: answer.put(work()), daemon=True).start()
        return answer.get(timeout=_BOUND / 2)
    finally:
        gate.set()


@pytest.mark.usefixtures("fake_cursor_managers")
def test_a_cursor_manager_is_taken_up_while_its_projects_holders_owner_is_occupied(agent: SerenaAgent, project: Any) -> None:
    cursor_manager = _returns_while_occupied(project.holders_owner, lambda: agent._construct_cursor_manager("s", project))

    assert project.holders_owner.run(lambda: project.holds._counts.get(id(project))) == 1
    assert cursor_manager.project is project


@pytest.mark.usefixtures("fake_cursor_managers")
def test_a_call_holds_a_cursor_manager_while_its_projects_holders_owner_is_occupied(agent: SerenaAgent, project: Any) -> None:
    cursor_manager = agent._construct_cursor_manager("s", project)
    call_hold = _CallHold(project, "s")

    assert _returns_while_occupied(project.holders_owner, lambda: agent._hold_cursor_manager_for_call(call_hold, cursor_manager))
    assert project.holders_owner.run(lambda: agent._cursor_manager_uses[id(cursor_manager)].calls) == 1


@pytest.mark.usefixtures("fake_cursor_managers")
def test_a_cursor_manager_dropped_before_a_calls_count_lands_closes_only_after_the_call(agent: SerenaAgent, project: Any) -> None:
    cursor_manager = agent._construct_cursor_manager("s", project)
    call_hold = _CallHold(project, "s")
    gate = _occupy(project.holders_owner)
    project.holders_owner.post(lambda: agent._drop_cursor_manager(cursor_manager))  # queued ahead of the call's count
    assert agent._hold_cursor_manager_for_call(call_hold, cursor_manager)
    gate.set()
    project.holders_owner.run(lambda: None)  # the drop and the count have run

    assert not cursor_manager.closed.is_set()
    for use in call_hold.cursor_manager_uses:
        use.owner.post(lambda use=use: agent._release_cursor_manager(use))
    assert cursor_manager.closed.wait(_BOUND)


@pytest.mark.usefixtures("fake_cursor_managers")
def test_a_call_may_not_hold_a_cursor_manager_whose_use_has_ended(agent: SerenaAgent, project: Any) -> None:
    cursor_manager = agent._construct_cursor_manager("s", project)
    use = project.holders_owner.run(lambda: agent._cursor_manager_uses[id(cursor_manager)])
    agent._drop_cursor_manager(cursor_manager)

    assert cursor_manager.closed.wait(_BOUND)
    assert not agent._hold_cursor_manager_for_call(_CallHold(project, "s"), cursor_manager)
    assert not use.taken_up


@pytest.mark.usefixtures("fake_cursor_managers")
def test_a_cursor_manager_whose_projects_registration_refused_its_hold_releases_nothing(agent: SerenaAgent, project: Any) -> None:
    project.holds.removed = True
    cursor_manager = agent._construct_cursor_manager("s", project)
    use = project.holders_owner.run(lambda: agent._cursor_manager_uses[id(cursor_manager)])

    agent._drop_cursor_manager(cursor_manager)

    assert use.uncounted
    assert cursor_manager.closed.wait(_BOUND)
    assert project.holds._counts == {}


@pytest.mark.usefixtures("fake_cursor_managers")
def test_a_cursor_manager_taken_up_on_a_removed_registration_whose_instance_is_held_keeps_it_held(agent: SerenaAgent, project: Any) -> None:
    project.holders_owner.run(lambda: project.holds.hold(project))
    project.holds.removed = True
    cursor_manager = agent._construct_cursor_manager("s", project)
    use = project.holders_owner.run(lambda: agent._cursor_manager_uses[id(cursor_manager)])

    project.holders_owner.run(lambda: project.holds.unhold(project))

    assert not use.uncounted
    assert project.holders_owner.run(lambda: project.holds.holds(project))
    agent._drop_cursor_manager(cursor_manager)
    assert cursor_manager.closed.wait(_BOUND)
    # the close completes on a thread of its own, before the owner's release of the hold may have run: read once the owner
    # took what was posted after that release, which it runs, or fails once the release ended the removed pair's owner
    released = threading.Event()
    project.holders_owner.post(released.set, on_ended=lambda _: released.set())
    assert released.wait(_BOUND)
    assert project.holds._counts == {}


@pytest.mark.usefixtures("fake_cursor_managers")
def test_a_call_holding_a_cursor_manager_again_is_counted_once(agent: SerenaAgent, project: Any) -> None:
    cursor_manager = agent._construct_cursor_manager("s", project)
    call_hold = _CallHold(project, "s")

    assert agent._hold_cursor_manager_for_call(call_hold, cursor_manager)
    assert agent._hold_cursor_manager_for_call(call_hold, cursor_manager)
    assert project.holders_owner.run(lambda: agent._cursor_manager_uses[id(cursor_manager)].calls) == 1


class _MarkedAfterFirstRead(dict):  # type: ignore[type-arg]
    """the marks of a use, empty on their first read and holding a call's mark from then on, as when a call marks itself
    in flight between the owner's check that the use is over and its setting of the close's flag
    """

    def __bool__(self) -> bool:
        empty = len(self) == 0
        self[0] = None
        return not empty


@pytest.mark.usefixtures("fake_cursor_managers")
def test_a_call_marked_in_flight_as_the_owner_starts_closing_keeps_the_manager_open(agent: SerenaAgent, project: Any) -> None:
    cursor_manager = agent._construct_cursor_manager("s", project)
    use = project.holders_owner.run(lambda: agent._cursor_manager_uses[id(cursor_manager)])
    use.taken_up = _MarkedAfterFirstRead()
    use.dropped = True

    project.holders_owner.run(lambda: agent._end_cursor_manager_use_if_over(use))

    assert not cursor_manager.closed.is_set()
    assert not use.closing


@pytest.mark.usefixtures("fake_cursor_managers")
def test_a_cursor_manager_is_dropped_while_its_projects_holders_owner_is_occupied(agent: SerenaAgent, project: Any) -> None:
    cursor_manager = agent._construct_cursor_manager("s", project)

    _returns_while_occupied(project.holders_owner, lambda: agent._drop_cursor_manager(cursor_manager))

    assert cursor_manager.closed.wait(_BOUND)


@pytest.mark.usefixtures("fake_cursor_managers")
def test_a_cursor_manager_is_forgone_while_its_projects_holders_owner_is_occupied(agent: SerenaAgent, project: Any) -> None:
    cursor_manager = agent._construct_cursor_manager("s", project)

    _returns_while_occupied(project.holders_owner, lambda: agent._forgo_cursor_manager(cursor_manager))

    assert project.holders_owner.run(lambda: project.holds._counts.get(id(project))) is None
    assert id(cursor_manager) not in agent._cursor_manager_uses


def test_closing_the_cursor_managers_leaves_the_close_of_one_a_call_holds_to_the_calls_end(agent: SerenaAgent, project: Any) -> None:
    manager = _FakeCursorManager(project)
    _on_owner(agent, "s", lambda: agent._set_session_cursor_manager("s", manager))  # type: ignore[arg-type]
    call = agent._pin_session_project_for_call("s")
    assert agent._hold_cursor_manager_for_call(call, manager)  # type: ignore[arg-type]
    closing = threading.Thread(target=agent._close_cursor_managers, daemon=True)

    closing.start()
    closing.join(_BOUND)

    assert not closing.is_alive()
    assert not manager.closed.is_set()
    agent._unpin_project_for_call(call)
    assert manager.closed.wait(_BOUND)


def _refused_with_owner_ended(project: Any) -> None:
    """Retires the project's holders owner, as the last slot release of a project whose registration was removed does."""
    project.holders_owner.run(lambda: None)
    project.holders_owner.retire()


@pytest.mark.usefixtures("fake_cursor_managers")
def test_a_cursor_manager_whose_hold_was_refused_closes_when_dropped_after_its_owner_ended(agent: SerenaAgent, project: Any) -> None:
    project.holds.removed = True
    cursor_manager = agent._construct_cursor_manager("s", project)
    _refused_with_owner_ended(project)

    agent._drop_cursor_manager(cursor_manager)

    assert cursor_manager.closed.wait(_BOUND)


def test_closing_the_cursor_managers_closes_one_whose_hold_was_refused_and_whose_owner_ended(agent: SerenaAgent, project: Any) -> None:
    project.holds.removed = True
    manager = _FakeCursorManager(project)
    _on_owner(agent, "s", lambda: agent._set_session_cursor_manager("s", manager))  # type: ignore[arg-type]
    _refused_with_owner_ended(project)

    agent._close_cursor_managers()

    assert manager.closed.wait(_BOUND)
    assert "s" not in agent._cursor_managers_by_session

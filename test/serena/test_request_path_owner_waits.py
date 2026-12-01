"""
The agent's steps on a call's request path, which Tool.apply_ex_async takes on the event loop's default executor, wait on no
owner thread: each returns while the session's owner is held busy, and what it hands that owner runs once the owner is free.
"""

import contextlib
import functools
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import CancelledError
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from serena.agent import DashboardManager, SerenaAgent
from solidlsp.util.serial_executor import SerialExecutor


@pytest.fixture
def busy_owner() -> Iterator[tuple[SerialExecutor, threading.Event]]:
    """:return: a session owner held busy until the returned event is set"""
    owner = SerialExecutor("Session[k]")
    free = threading.Event()
    owner.post(free.wait)
    yield owner, free
    free.set()
    owner.retire()


def _returns_while_owner_busy(step: Callable[[], object]) -> object:
    """:return: what ``step`` returned, which it must do within 1s"""
    outcome: list[object] = []
    thread = threading.Thread(target=lambda: outcome.append(step()), daemon=True)
    thread.start()
    thread.join(timeout=1.0)
    assert outcome, "the step waited on the busy session owner"
    return outcome[0]


def _closing_agent(session_owners: dict[str, SerialExecutor]) -> SimpleNamespace:
    """:return: a stand-in agent whose sessions are owned as ``session_owners`` holds them, and which starts no owner"""

    def no_owner_started(key: str) -> SerialExecutor:
        raise AssertionError(f"an owner of the session {key} was started")

    return SimpleNamespace(
        _session_close_registrations={},
        _warned_missing_forwarded_session_keys={},
        _session_owners=session_owners,
        _session_owner=no_owner_started,
        _evict_session_state=MagicMock(),
    )


def test_registering_a_sessions_close_returns_while_its_owner_is_busy(busy_owner: tuple[SerialExecutor, threading.Event]) -> None:
    owner, free = busy_owner
    agent = _closing_agent({"k": owner})
    connection = SimpleNamespace(exit_stack=contextlib.ExitStack())
    _returns_while_owner_busy(lambda: SerenaAgent._register_session_close(agent, connection, "k"))
    _returns_while_owner_busy(lambda: SerenaAgent._register_session_close(agent, connection, "k"))
    connection.exit_stack.close()
    free.set()
    owner.run(lambda: None)
    agent._evict_session_state.assert_called_once_with("k")


def test_registering_a_sessions_close_starts_no_owner_and_its_close_ends_the_owner_found_then() -> None:
    session_owners: dict[str, SerialExecutor] = {}
    agent = _closing_agent(session_owners)
    connection = SimpleNamespace(exit_stack=contextlib.ExitStack())
    SerenaAgent._register_session_close(agent, connection, "k")

    owner = SerialExecutor("Session[k]")
    session_owners["k"] = owner
    connection.exit_stack.close()
    owner.run(lambda: None)
    agent._evict_session_state.assert_called_once_with("k")
    owner.retire()


def test_a_close_that_finds_no_owner_ends_nothing_and_a_later_connection_of_the_key_registers_its_own() -> None:
    session_owners: dict[str, SerialExecutor] = {}
    agent = _closing_agent(session_owners)
    first = SimpleNamespace(exit_stack=contextlib.ExitStack())
    SerenaAgent._register_session_close(agent, first, "k")
    assert SerenaAgent._enters_missing_forwarded_session_warning(agent, "k")
    first.exit_stack.close()
    agent._evict_session_state.assert_not_called()
    # the later connection is warned of again
    assert SerenaAgent._enters_missing_forwarded_session_warning(agent, "k")

    # a later connection reusing the key (an id() reused) has its own close registered
    owner = SerialExecutor("Session[k]")
    session_owners["k"] = owner
    second = SimpleNamespace(exit_stack=contextlib.ExitStack())
    SerenaAgent._register_session_close(agent, second, "k")
    second.exit_stack.close()
    owner.run(lambda: None)
    agent._evict_session_state.assert_called_once_with("k")
    owner.retire()


def test_entering_the_missing_header_warning_returns_while_the_owner_is_busy(
    busy_owner: tuple[SerialExecutor, threading.Event],
) -> None:
    owner, _ = busy_owner
    agent = SimpleNamespace(_warned_missing_forwarded_session_keys={}, _session_owner=lambda key: owner)
    entered = [_returns_while_owner_busy(lambda: SerenaAgent._enters_missing_forwarded_session_warning(agent, "k")) for _ in range(2)]
    assert entered == [True, False]


def test_an_activations_tray_update_returns_while_the_tray_owner_is_busy(busy_owner: tuple[SerialExecutor, threading.Event]) -> None:
    owner, free = busy_owner
    manager = SimpleNamespace(_tray_manager_work=owner, _active_project=None, _port=None, _stopped=threading.Event())
    project = MagicMock()
    _returns_while_owner_busy(lambda: DashboardManager.update_active_project(manager, project))
    free.set()
    owner.run(lambda: None)
    assert manager._active_project is project


def _session_agent(owner: SerialExecutor) -> SimpleNamespace:
    """:return: a stand-in agent whose session "k" is owned by ``owner``"""
    agent = SimpleNamespace(_session_owners={"k": owner}, _task_executors_by_session={}, _executor_label=str)
    agent._session_owner_in_context = lambda key: owner
    agent._task_executor_of_session = functools.partial(SerenaAgent._task_executor_of_session, agent)
    return agent


def test_issuing_a_sessions_first_task_returns_while_its_owner_is_busy(busy_owner: tuple[SerialExecutor, threading.Event]) -> None:
    owner, free = busy_owner
    agent = _session_agent(owner)
    issue = functools.partial(SerenaAgent._issue_session_task, agent, "k", name="t", logged=False, timeout=None)
    tasks = [_returns_while_owner_busy(lambda value=value: issue(lambda: value)) for value in (1, 2)]
    free.set()
    assert [task.result(timeout=1.0) for task in tasks] == [1, 2]
    agent._task_executors_by_session["k"].shutdown()


def test_a_sessions_logged_task_is_named_and_its_scheduling_logged_by_the_sessions_executor(
    caplog: pytest.LogCaptureFixture,
) -> None:
    owner = SerialExecutor("Session[k]")
    agent = _session_agent(owner)
    with caplog.at_level("INFO", logger="serena.task_executor"):
        task = SerenaAgent._issue_session_task(agent, "k", lambda: 1, name="t", logged=True, timeout=None)
        assert task.result(timeout=1.0) == 1
    agent._task_executors_by_session["k"].shutdown()
    owner.retire()

    assert task.name == "Task-1:t"
    assert "Scheduling Task-1:t" in caplog.text


def test_a_task_whose_session_is_evicted_before_its_owner_queues_it_is_cancelled(
    busy_owner: tuple[SerialExecutor, threading.Event],
) -> None:
    owner, free = busy_owner
    agent = _session_agent(owner)
    task = _returns_while_owner_busy(lambda: SerenaAgent._issue_session_task(agent, "k", lambda: 1, name="t", logged=False, timeout=None))
    # the session is evicted while the task waits for its owner to queue it
    del agent._session_owners["k"]
    free.set()
    with pytest.raises(CancelledError):
        task.result(timeout=1.0)
    assert agent._task_executors_by_session == {}


def test_a_task_issued_to_a_session_whose_owner_has_ended_is_cancelled() -> None:
    owner = SerialExecutor("Session[k]")
    owner.retire()
    task = SerenaAgent._issue_session_task(_session_agent(owner), "k", lambda: 1, name="t", logged=False, timeout=None)
    with pytest.raises(CancelledError):
        task.result(timeout=1.0)

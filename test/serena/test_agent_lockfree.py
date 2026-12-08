"""
Tests of the per-session state :class:`SerenaAgent` keeps for concurrent sessions: the projects the sessions hold, the
evictions registered on a session's connection close, and the task executors that run each session's tasks.

Each test starts its sessions together behind a barrier, so their calls into the agent interleave; gates and joins carry
a timeout that only bounds how long a broken implementation can hang a test.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import logging
import os
import queue
import shutil
import sys
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import CancelledError, Future
from pathlib import Path
from secrets import token_hex
from typing import Any, ClassVar, TypeVar
from unittest.mock import MagicMock

import pytest

import serena.agent
from serena.agent import _SESSION_KEY_VAR, SerenaAgent, _CallHold, _CursorManagerUse, _MovesJoin
from serena.config.serena_config import AgentInterface, ProjectConfig, ProjectHolds, ProjectRegistry, RegisteredProject, SerenaConfig
from serena.language_backend import BuiltinLanguageBackend
from serena.ls_manager import LanguageServerManager
from serena.memories.memory_manager import MemoryManager
from serena.project import Project
from serena.task_executor import TaskExecutor
from serena.util.session_project_roots import ExplicitProjectRootStore
from solidlsp.ls_config import LanguageServerId
from solidlsp.structural.bridge_process import BridgeStates, StructuralBridge
from solidlsp.util import supervise
from solidlsp.util.serial_executor import SerialExecutor
from solidlsp.util.supervise.service import SERVICE
from test.conftest import SCRATCH_ROOT
from test.serena.ends import end_with_test
from test.serena.session_owners import await_release_decisions, run_on_session_owners
from test.serena.test_restart_survival import _running, _Started

T = TypeVar("T")
_SESSION_COUNT = 12
_PROJECT_COUNT = 4
"""the number of projects the sessions of a test share, each built on disk"""
_GATE_TIMEOUT = 5.0
"""the seconds a test waits on a gate or a thread before failing; a bound on a hang, never the ordering under test"""


@pytest.fixture
def agent(monkeypatch: pytest.MonkeyPatch) -> Iterator[SerenaAgent]:
    """
    :return: an agent whose durable activation store is a double, so no activation or eviction writes to disk, and whose
        version is one too, so that its construction does not read it from git by several subprocesses
    """
    monkeypatch.setattr(serena.agent, "serena_version", lambda: "test")
    a = SerenaAgent(serena_config=SerenaConfig(gui_log_window=False, web_dashboard=False, log_level=logging.ERROR))
    store = MagicMock(spec=ExplicitProjectRootStore)
    store.get.return_value = None
    a._explicit_project_root_store = store
    yield a
    a.on_shutdown(timeout=0.1)


def _await_posted_work(agent: SerenaAgent) -> None:
    """Waits until every session's owner has run every piece of work posted to it before this call."""
    run_on_session_owners(agent, lambda: None)


def _bind_all(agent: SerenaAgent, projects_by_session: dict[str, Project]) -> None:
    """
    Binds each session's slot to its project at once, as the sessions' activations do before they start any server.
    The slots are bound through the agent's own session-state owner rather than through activations: no public
    operation binds a slot without also building and starting the project's language servers, which these tests do
    not exercise.
    """
    run_on_session_owners(agent, lambda: [agent._set_session_slot(key, project) for key, project in projects_by_session.items()])


_test_ends: list[Callable[[], None]] = []
"""the ends of the owners the running test's projects and registries started, run with the test in reverse order"""


@pytest.fixture(autouse=True)
def _end_test_owners() -> Iterator[None]:
    yield
    while _test_ends:
        _test_ends.pop()()


def _bare_project(name: str) -> Project:
    """
    :param name: the project's name
    :return: a project double, built without touching the disk, for a project a test binds but never releases; its
        holders owner ends with the test
    """
    project = MagicMock(spec=Project)
    project.project_name = name
    project.project_root = f"/nonexistent/{name}"
    project.language_server_manager = None
    project.holders_owner = SerialExecutor(f"Holders[{name}]")
    _test_ends.append(project.holders_owner.retire)
    project.holds = ProjectHolds()
    return project


def _project(agent: SerenaAgent, root: Path) -> Project:
    """
    :param agent: the agent whose configuration the project shares
    :param root: the project root, created here
    :return: a project over ``root`` holding a language-server manager double, whose ``stopped`` event is set when it is
        stopped, so the project never starts a language server; the project and its registry end with the test
    """
    root.mkdir()
    project_config = ProjectConfig(
        project_name=root.name, language_servers=[LanguageServerId.PYTHON], language_backend=BuiltinLanguageBackend.LSP.get_instance()
    )
    project = Project(project_root=str(root), project_config=project_config, serena_config=agent.serena_config)
    # registered in a registry of its own, which persists nothing: an instance of no registration may not be held
    registry = ProjectRegistry()
    registry.register(RegisteredProject.from_project_instance(project))
    _test_ends.append(lambda: registry.close().result(timeout=5))
    _test_ends.append(lambda: project.shutdown(timeout=0.1))
    manager = MagicMock(spec=LanguageServerManager)
    manager.stopped = threading.Event()
    manager.close.side_effect = lambda *args, **kwargs: manager.stopped.set()
    project.language_server_manager = manager
    return project


def _in_session(session_key: str, function: Callable[[], object]) -> object:
    """Runs ``function`` in a context bound to the session ``session_key``, as a tool call of that session does."""

    def run() -> object:
        _SESSION_KEY_VAR.set(session_key)
        return function()

    return contextvars.copy_context().run(run)


def _activate(agent: SerenaAgent, session_key: str, project: Project) -> None:
    _in_session(session_key, lambda project=project: agent._activate_project(project, update_active_modes=False, update_active_tools=False))


def _bind(agent: SerenaAgent, session_key: str, project: Project | None) -> None:
    """Binds the session's slot to the project, as an activation from that session does before it starts any server."""
    _in_session(session_key, lambda: setattr(agent, "_active_project", project))


class _QueuedRuns:
    """
    The agent's owner of the session state, reporting each piece of work another thread runs on it once that piece is
    queued, through the event named after the thread, so a test can queue pieces in an order of its choosing.
    """

    def __init__(self, owner: SerialExecutor, queued: dict[str, threading.Event]) -> None:
        self._owner = owner
        self._queued = queued

    def run(self, work: Callable[[], T]) -> T:
        if self._owner.is_owner_thread():
            return work()
        result: Future[T] = Future()
        self._owner.post(lambda: _settle(result, work), on_ended=result.set_exception)
        queued = self._queued.get(threading.current_thread().name)
        if queued is not None:
            queued.set()
        return result.result()

    def post(self, work: Callable[[], None], on_ended: Callable[[SerialExecutor.Ended], None] | None = None) -> None:
        self._owner.post(work, on_ended)
        queued = self._queued.get(threading.current_thread().name)
        if queued is not None:
            queued.set()

    def __getattr__(self, name: str) -> object:
        return getattr(self._owner, name)


def _settle(future: Future[T], work: Callable[[], T]) -> None:
    """Settles ``future`` with what ``work`` returns or raises."""
    try:
        future.set_result(work())
    except BaseException as e:
        future.set_exception(e)


class _QueuedOrder:
    """
    Actions queuing their work on a session's owners in an order of a test's choosing: each runs on a thread named after
    it, starting only once the one before it has queued its work, while the owner of the first key is held behind a gate.
    """

    def __init__(self, agent: SerenaAgent, keys: list[str | None], names: list[str]) -> None:
        self.queued = {name: threading.Event() for name in names}
        self.outcomes: dict[str, Future[Any]] = {name: Future() for name in names}
        """what each action returned or raised, settled as it returns"""
        # the owners of every key the actions run on report each piece of work queued on them
        for key in dict.fromkeys(keys):
            agent._session_owners[key] = _QueuedRuns(agent._session_owner(key), self.queued)  # type: ignore[assignment]
        self._held = agent._session_owner(keys[0])

    def run(self, **actions: Callable[[], object]) -> None:
        """Starts the actions in the order given, then lets the held owner run what they queued; each must end."""
        gate = threading.Event()
        self._held.post(lambda: gate.wait(_GATE_TIMEOUT))
        threads = [threading.Thread(name=name, target=self._run, args=(name, action)) for name, action in actions.items()]
        for thread in threads:
            thread.start()
            assert self.queued[thread.name].wait(_GATE_TIMEOUT)
        gate.set()
        for thread in threads:
            thread.join(_GATE_TIMEOUT)
            assert not thread.is_alive()

    def _run(self, name: str, action: Callable[[], object]) -> None:
        _settle(self.outcomes[name], action)
        # an action that posts its work rather than waiting for it has queued that work once it returns
        self.queued[name].set()


def _run_concurrently(actions: list[Callable[[], object]]) -> list[Any]:
    """Runs each action on a thread of its own, all released together, re-raises the first failure, else returns results."""
    barrier = threading.Barrier(len(actions))
    failures: list[BaseException] = []
    results: list[Any] = [None] * len(actions)

    def run(index: int, action: Callable[[], object]) -> None:
        try:
            barrier.wait(_GATE_TIMEOUT)
            results[index] = action()
        except BaseException as failure:
            failures.append(failure)

    threads = [threading.Thread(target=run, args=(index, action)) for index, action in enumerate(actions)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(_GATE_TIMEOUT)
        assert not thread.is_alive(), "a concurrent action did not finish"
    if failures:
        raise failures[0]
    return results


_MOVERS = pytest.mark.parametrize("mover", [None, "session-moving"], ids=["moved_outside_any_session", "moved_by_another_session"])
"""the session a move of a replaced project's holders onto its replacement is made from, or none"""


def _pin_and_replace(
    agent: SerenaAgent, work_dir: Path, mover: str | None, pin_first: bool
) -> tuple[Project, MagicMock, Project, _CallHold]:
    """
    Activates a project for a session, then has a call of the session pin its project and the project's holders moved
    onto a replacement, from the session ``mover``: the pin queues its work on the session's owner before the move starts
    if ``pin_first``, else the move has ended before the pin starts.

    :return: the replaced project, its manager as it was before the move, its replacement and the call's hold
    """
    replaced = _project(agent, work_dir / "replaced")
    replaced_manager = replaced.language_server_manager
    assert isinstance(replaced_manager, MagicMock)
    replacement = _project(agent, work_dir / "replacement")
    _activate(agent, "session-calling", replaced)
    move = lambda: _in_session(mover, lambda: agent._move_holders_onto_replacement(replaced, replacement))  # type: ignore[arg-type]
    if not pin_first:
        move().result(_GATE_TIMEOUT)  # type: ignore[attr-defined]
        return replaced, replaced_manager, replacement, agent._pin_session_project_for_call("session-calling")
    order = _QueuedOrder(agent, ["session-calling", mover, None], ["pin", "move"])
    order.run(pin=lambda: agent._pin_session_project_for_call("session-calling"), move=move)
    order.outcomes["move"].result().result(_GATE_TIMEOUT)
    return replaced, replaced_manager, replacement, order.outcomes["pin"].result()


class TestConcurrentSessionsHoldTheirProjects:
    def test_each_of_many_sessions_activating_at_once_holds_its_own_project(self, agent: SerenaAgent, work_dir: Path) -> None:
        projects = [_project(agent, work_dir / f"project_{index}") for index in range(_PROJECT_COUNT)]

        # many sessions, several on each project, activate at once
        _run_concurrently(
            [lambda index=index: _activate(agent, f"session-{index}", projects[index % _PROJECT_COUNT]) for index in range(_SESSION_COUNT)]
        )

        for index in range(_SESSION_COUNT):
            assert _in_session(f"session-{index}", agent.get_active_project) is projects[index % _PROJECT_COUNT]
        assert all(project.language_server_manager is not None for project in projects)

    def test_a_shared_project_is_stopped_once_when_its_last_session_leaves_and_never_before(
        self, agent: SerenaAgent, work_dir: Path
    ) -> None:
        shared = _project(agent, work_dir / "shared")
        shared_manager = shared.language_server_manager
        other = _project(agent, work_dir / "other")
        other_manager = other.language_server_manager
        _run_concurrently([lambda index=index: _activate(agent, f"session-{index}", shared) for index in range(_SESSION_COUNT)])

        # every session but the last leaves the shared project at once: it is still held
        _run_concurrently([lambda index=index: _activate(agent, f"session-{index}", other) for index in range(_SESSION_COUNT - 1)])
        assert isinstance(shared_manager, MagicMock)
        await_release_decisions(agent, shared)
        shared_manager.close.assert_not_called()

        # the last session leaves it: it is stopped, once, and the project the sessions moved to is not
        _activate(agent, f"session-{_SESSION_COUNT - 1}", other)
        assert shared_manager.stopped.wait(_GATE_TIMEOUT)
        shared_manager.close.assert_called_once()
        assert isinstance(other_manager, MagicMock)
        other_manager.close.assert_not_called()

    def test_a_project_a_tool_call_holds_is_not_stopped_when_its_session_leaves_it(self, agent: SerenaAgent, work_dir: Path) -> None:
        held = _project(agent, work_dir / "held")
        held_manager = held.language_server_manager
        assert isinstance(held_manager, MagicMock)
        other = _project(agent, work_dir / "other")
        _activate(agent, "session-calling", held)
        call_holds = [agent._pin_session_project_for_call("session-calling") for _ in range(_SESSION_COUNT)]

        # the session moves away while its calls run on the held project, and the calls end at once
        _activate(agent, "session-calling", other)
        await_release_decisions(agent, held)
        held_manager.close.assert_not_called()
        _run_concurrently([lambda call_hold=call_hold: agent._unpin_project_for_call(call_hold) for call_hold in call_holds])

        assert held_manager.stopped.wait(_GATE_TIMEOUT)
        held_manager.close.assert_called_once()

    def test_a_call_that_takes_a_project_up_keeps_it_running_through_a_release_decided_right_after(
        self, agent: SerenaAgent, work_dir: Path
    ) -> None:
        held = _project(agent, work_dir / "held")
        held_manager = held.language_server_manager
        assert isinstance(held_manager, MagicMock)
        other = _project(agent, work_dir / "other")
        _activate(agent, "session-calling", held)

        # a call takes the project up, and its session leaves the project at once, which decides on its release
        call_hold = agent._pin_session_project_for_call("session-calling")
        _activate(agent, "session-calling", other)
        await_release_decisions(agent, held)
        held_manager.close.assert_not_called()

        agent._unpin_project_for_call(call_hold)
        assert held_manager.stopped.wait(_GATE_TIMEOUT)
        held_manager.close.assert_called_once()

    @_MOVERS
    def test_a_call_pinned_just_before_its_project_is_replaced_keeps_the_project_it_took_up_running_until_it_ends(
        self, agent: SerenaAgent, work_dir: Path, mover: str | None
    ) -> None:
        replaced, replaced_manager, replacement, call_hold = _pin_and_replace(agent, work_dir, mover, pin_first=True)

        # the call holds the project its session held when it was pinned, which runs for as long as the call holds it
        assert _in_session("session-calling", agent.get_active_project) is replacement
        assert call_hold.project is replaced
        await_release_decisions(agent, replaced)
        replaced_manager.close.assert_not_called()
        agent._unpin_project_for_call(call_hold)
        assert replaced_manager.stopped.wait(_GATE_TIMEOUT)
        replaced_manager.close.assert_called_once()

    @_MOVERS
    def test_a_call_pinned_just_after_its_project_is_replaced_takes_up_the_replacement_while_the_replaced_one_stops(
        self, agent: SerenaAgent, work_dir: Path, mover: str | None
    ) -> None:
        _, replaced_manager, replacement, call_hold = _pin_and_replace(agent, work_dir, mover, pin_first=False)

        # the call took up the replacement, so the replaced project stops while the call runs
        assert _in_session("session-calling", agent.get_active_project) is replacement
        assert call_hold.project is replacement
        assert replaced_manager.stopped.wait(_GATE_TIMEOUT)
        agent._unpin_project_for_call(call_hold)
        replaced_manager.close.assert_called_once()

    def test_a_session_that_activates_a_project_gets_it_as_its_active_project_at_once(self, agent: SerenaAgent, work_dir: Path) -> None:
        projects = [_project(agent, work_dir / f"project_{index}") for index in range(3)]

        def activate_and_read_back() -> list[Project | None]:
            read_back: list[Project | None] = []
            for project in projects:
                agent._activate_project(project, update_active_modes=False, update_active_tools=False)
                read_back.append(agent.get_active_project())
            return read_back

        assert _in_session("session-reading", activate_and_read_back) == projects


class TestCallHolds:
    def test_a_call_outside_any_session_holds_the_legacy_slots_project_until_it_ends(self, agent: SerenaAgent, work_dir: Path) -> None:
        held = _project(agent, work_dir / "held")
        held_manager = held.language_server_manager
        assert isinstance(held_manager, MagicMock)
        agent._active_project = held

        # a call outside any session takes the legacy slot's project up, and the slot is emptied while it runs
        call_hold = agent._pin_session_project_for_call(None)
        assert call_hold.project is held
        agent._active_project = None
        _await_posted_work(agent)
        held.serialize_language_server_manager_work(lambda: None)
        held_manager.close.assert_not_called()

        # the call ends: the project nothing holds any longer is stopped
        agent._unpin_project_for_call(call_hold)
        assert held_manager.stopped.wait(_GATE_TIMEOUT)
        held_manager.close.assert_called_once()

    def test_a_call_of_a_session_holding_no_project_holds_none_and_ends_without_a_release(self, agent: SerenaAgent, work_dir: Path) -> None:
        bystander = _project(agent, work_dir / "bystander")
        bystander_manager = bystander.language_server_manager
        assert isinstance(bystander_manager, MagicMock)
        _bind(agent, "session-bystander", bystander)

        # a call of a session that holds no project starts and ends
        call_hold = agent._pin_session_project_for_call("session-without-project")
        assert call_hold.project is None
        agent._unpin_project_for_call(call_hold)
        _await_posted_work(agent)

        # the project another session holds is still that session's and still running
        assert _in_session("session-bystander", agent.get_active_project) is bystander
        bystander.serialize_language_server_manager_work(lambda: None)
        bystander_manager.close.assert_not_called()


class TestReleaseDecisionAtScale:
    _MANY_SESSIONS = 200

    def _bind_many_sessions_to_other_projects(self, agent: SerenaAgent) -> None:
        projects = [_bare_project(f"other_{index}") for index in range(_PROJECT_COUNT)]
        _bind_all(agent, {f"session-{index}": projects[index % _PROJECT_COUNT] for index in range(self._MANY_SESSIONS)})

    def test_among_hundreds_of_sessions_a_project_is_stopped_once_by_the_last_call_holding_it(
        self, agent: SerenaAgent, work_dir: Path
    ) -> None:
        self._bind_many_sessions_to_other_projects(agent)
        held = _project(agent, work_dir / "held")
        held_manager = held.language_server_manager
        assert isinstance(held_manager, MagicMock)
        _bind(agent, "session-calling", held)
        call_holds = [agent._pin_session_project_for_call("session-calling") for _ in range(3)]
        _bind(agent, "session-calling", None)

        for call_hold in call_holds[:-1]:
            agent._unpin_project_for_call(call_hold)
        _await_posted_work(agent)
        held_manager.close.assert_not_called()

        agent._unpin_project_for_call(call_holds[-1])
        assert held_manager.stopped.wait(_GATE_TIMEOUT)
        held_manager.close.assert_called_once()

    def test_among_hundreds_of_sessions_a_replacement_moves_exactly_the_holders_of_the_replaced_instance(
        self, agent: SerenaAgent, work_dir: Path
    ) -> None:
        self._bind_many_sessions_to_other_projects(agent)
        others = [_in_session(f"session-{index}", agent.get_active_project) for index in range(self._MANY_SESSIONS)]
        replaced = _project(agent, work_dir / "replaced")
        replaced_manager = replaced.language_server_manager
        assert isinstance(replaced_manager, MagicMock)
        replacement = _project(agent, work_dir / "replacement")
        _bind_all(agent, {f"session-replaced-{index}": replaced for index in range(3)})

        agent._move_holders_onto_replacement(replaced, replacement).result(_GATE_TIMEOUT)

        for index in range(3):
            assert _in_session(f"session-replaced-{index}", agent.get_active_project) is replacement
        for index, other in enumerate(others):
            assert _in_session(f"session-{index}", agent.get_active_project) is other
        assert replaced_manager.stopped.wait(_GATE_TIMEOUT)
        replaced_manager.close.assert_called_once()

    def test_a_replacement_returns_while_the_holders_owner_of_the_replaced_instance_is_occupied_and_moves_its_holders_once_free(
        self, agent: SerenaAgent, work_dir: Path
    ) -> None:
        replaced = _project(agent, work_dir / "replaced")
        replacement = _project(agent, work_dir / "replacement")
        _bind_all(agent, {"session-replaced": replaced})
        gate = threading.Event()
        replaced.holders_owner.post(lambda: gate.wait(_GATE_TIMEOUT))

        moved = _in_session("session-moving", lambda: agent._move_holders_onto_replacement(replaced, replacement))

        assert isinstance(moved, Future)
        assert not moved.done()
        gate.set()
        moved.result(_GATE_TIMEOUT)
        assert _in_session("session-replaced", agent.get_active_project) is replacement


class _Session:
    """a stand-in for an MCP client's connection, whose close ends the session's per-session state"""

    def __init__(self) -> None:
        self.exit_stack = contextlib.AsyncExitStack()

    def close(self) -> None:
        """Unwinds the connection's teardown, as the SDK's driver does when the connection closes"""
        asyncio.run(self.exit_stack.aclose())


class TestConcurrentSessionCloseRegistration:
    def test_a_session_registered_from_many_calls_at_once_is_evicted_once_it_closes(self, agent: SerenaAgent, work_dir: Path) -> None:
        project = _project(agent, work_dir / "project")
        manager = project.language_server_manager
        assert isinstance(manager, MagicMock)
        session = _Session()
        session_key = "session-closed"
        _run_concurrently(
            [lambda session=session: agent._register_session_close(session, session_key) for _ in range(_SESSION_COUNT)]  # type: ignore[misc]
        )
        _bind(agent, session_key, project)

        session.close()

        assert manager.stopped.wait(_GATE_TIMEOUT)
        assert _in_session(session_key, agent.get_active_project) is None
        manager.close.assert_called_once()

    def test_each_of_many_sessions_registered_at_once_is_evicted_alone(self, agent: SerenaAgent, work_dir: Path) -> None:
        # the first session's project, which its eviction stops, and a project of its own for every other session
        projects = [_project(agent, work_dir / "project_0"), *(_bare_project(f"project_{index}") for index in range(1, _SESSION_COUNT))]
        first_manager = projects[0].language_server_manager
        assert isinstance(first_manager, MagicMock)
        sessions = [_Session() for _ in range(_SESSION_COUNT)]
        _run_concurrently(
            [lambda index=index: agent._register_session_close(sessions[index], f"session-{index}") for index in range(_SESSION_COUNT)]  # type: ignore[misc]
        )
        _bind_all(agent, {f"session-{index}": project for index, project in enumerate(projects)})

        # the first session closes; every other session keeps its project
        sessions[0].close()

        assert first_manager.stopped.wait(_GATE_TIMEOUT)
        for index, project in enumerate(projects[1:], start=1):
            assert _in_session(f"session-{index}", agent.get_active_project) is project


def _session_to_evict(agent: SerenaAgent, evict: str) -> str:
    """
    :param evict: the kind of eviction a test makes: ``forwarded``, ``claude``, ``pipe`` or ``close``
    :return: the key of the session that kind of eviction ends, entered in a per-session map, which the forwarded and
        Claude evictions search
    """
    key = {"forwarded": "forwarded-id", "claude": "session/claude-id", "pipe": "/a/project/root", "close": "session-closed"}[evict]
    agent._active_modes_by_session[key] = []
    return key


def _evict(agent: SerenaAgent, evict: str, connection: _Session | None = None) -> None:
    """Ends the session of :func:`_session_to_evict` by the eviction ``evict`` names; ``close`` closes ``connection``."""
    {
        "forwarded": lambda: agent.evict_forwarded_session("forwarded-id"),
        "claude": lambda: agent.evict_claude_session("claude-id"),
        "pipe": lambda: agent.evict_pipe_session("/a/project/root"),
        "close": lambda: connection.close(),  # type: ignore[union-attr]
    }[evict]()


class TestConcurrentTaskExecutors:
    def test_the_tasks_a_session_issues_from_many_threads_at_once_run_one_after_another(self, agent: SerenaAgent) -> None:
        events_by_session: dict[str, list[str]] = {f"session-{index}": [] for index in range(4)}
        first_started = {session_key: threading.Event() for session_key in events_by_session}
        release = threading.Event()

        def task(session_key: str) -> None:
            events_by_session[session_key].append("start")
            first_started[session_key].set()
            assert release.wait(_GATE_TIMEOUT)
            events_by_session[session_key].append("end")

        # every task is issued while the first of its session is held, so a task that did not wait for it would start
        try:
            issued = _run_concurrently(
                [lambda key=key: _in_session(key, lambda: agent.issue_task(lambda: task(key))) for key in [*events_by_session] * 4]
            )
            for started in first_started.values():
                assert started.wait(_GATE_TIMEOUT)
            assert events_by_session == {session_key: ["start"] for session_key in events_by_session}
        finally:
            release.set()
        for task_execution in issued:
            task_execution.result(timeout=_GATE_TIMEOUT)
        assert list(events_by_session.values()) == [["start", "end"] * 4] * 4

    def test_the_tasks_of_concurrent_sessions_run_side_by_side(self, agent: SerenaAgent) -> None:
        first_started = threading.Event()
        second_ran = threading.Event()

        def first_task() -> bool:
            first_started.set()
            return second_ran.wait(_GATE_TIMEOUT)

        # the first session's task waits for the second session's task, which runs only if the sessions do not queue together
        first = _in_session("session-first", lambda: agent.issue_task(first_task))
        assert first_started.wait(_GATE_TIMEOUT)
        _in_session("session-second", lambda: agent.issue_task(second_ran.set)).result(timeout=_GATE_TIMEOUT)  # type: ignore[attr-defined]

        assert first.result(timeout=_GATE_TIMEOUT) is True  # type: ignore[attr-defined]

    @pytest.mark.parametrize("evict", ["forwarded", "claude", "pipe", "close"])
    def test_a_task_issued_between_the_steps_of_its_sessions_eviction_leaves_no_executor(
        self, agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch, evict: str
    ) -> None:
        key = _session_to_evict(agent, evict)
        connection = _Session()
        agent._register_session_close(connection, key)  # type: ignore[arg-type]
        order = _QueuedOrder(agent, [key], ["evict", "issue"])

        class ExecutorMadeOnceTheEvictionReturned(TaskExecutor):
            def __init__(self, name: str) -> None:
                order.outcomes["evict"].result(_GATE_TIMEOUT)
                super().__init__(name)

        monkeypatch.setattr("serena.agent.TaskExecutor", ExecutorMadeOnceTheEvictionReturned)

        # the task's executor is asked for after the eviction's first work on the owner and before any work after it
        order.run(evict=lambda: _evict(agent, evict, connection), issue=lambda: _in_session(key, lambda: agent.issue_task(lambda: None)))

        # the issue returns its task at once; the owner, finding the session evicted, cancels it and makes no executor
        task = order.outcomes["issue"].result(_GATE_TIMEOUT)
        with pytest.raises(CancelledError):
            task.result(timeout=_GATE_TIMEOUT)  # type: ignore[attr-defined]
        assert key not in agent._task_executors_by_session

    def test_the_last_executed_task_is_found_across_the_executors_of_concurrent_sessions(self, agent: SerenaAgent) -> None:
        def issue(session_key: str) -> None:
            task = _in_session(session_key, lambda: agent.issue_task(lambda: None, name=f"task-of-{session_key}"))
            task.result(timeout=_GATE_TIMEOUT)  # type: ignore[attr-defined]

            # a task left unrecorded, which the session's executor takes up only once it has recorded the task before it
            settled = _in_session(session_key, lambda: agent.issue_task(lambda: None, logged=False))
            settled.result(timeout=_GATE_TIMEOUT)  # type: ignore[attr-defined]

        _run_concurrently([lambda index=index: issue(f"session-{index}") for index in range(_SESSION_COUNT)])
        issue("session-last")

        last_executed_task = agent.get_last_executed_task()
        assert last_executed_task is not None
        assert last_executed_task.name.endswith("task-of-session-last")

    def test_a_task_a_session_executes_runs_on_the_calling_thread_and_returns_its_result(
        self, agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        started = _ThreadStarts(monkeypatch)

        ran_on, result = _in_session("session-executing", lambda: agent.execute_task(lambda: (threading.current_thread(), "done")))  # type: ignore[misc]

        assert (ran_on, result) == (threading.current_thread(), "done")
        assert started.names == []

    def test_the_activations_of_one_project_by_many_sessions_initialise_its_services_on_one_thread(
        self, agent: SerenaAgent, work_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project = _project(agent, work_dir / "shared")
        for index in range(3):
            _owner_thread(agent, f"session-{index}")
        started = _ThreadStarts(monkeypatch)

        for index in range(3):
            _activate(agent, f"session-{index}", project)
        project._services_work.run(lambda: None)

        assert [name for name in started.names if "ProjectServices" in name or "InitProjectServices" in name] == ["ProjectServices[shared]"]


class _ThreadStarts:
    """The names of the threads started while it is installed."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.names: list[str] = []
        start = threading.Thread.start

        def recording_start(thread: threading.Thread) -> None:
            self.names.append(thread.name)
            start(thread)

        monkeypatch.setattr(threading.Thread, "start", recording_start)


class TestActivationMessage:
    def test_a_reactivation_answers_the_first_activations_message_and_a_memory_edited_between_appears_in_the_next(
        self, agent: SerenaAgent, work_dir: Path
    ) -> None:
        project = _project(agent, work_dir / "remembering")
        project.project_config.initial_prompt = '{{ embed_memory("notes") }}'
        project.memory_manager.save_memory("notes", "the first notes", is_tool_context=False)

        def activate_and_answer() -> str:
            _activate(agent, "session-remembering", project)
            return _in_session("session-remembering", lambda: agent.get_project_activation_message("session-remembering"))  # type: ignore[return-value]

        first = activate_and_answer()
        again = activate_and_answer()
        project.memory_manager.save_memory("notes", "the edited notes", is_tool_context=False)
        edited = activate_and_answer()

        assert "the first notes" in first
        assert again == first
        assert "the edited notes" in edited
        assert "the first notes" not in edited

    @pytest.mark.parametrize("update_active_tools", [False, True])
    def test_sessions_alternating_activations_of_two_projects_render_each_projects_prompt_once(
        self, agent: SerenaAgent, work_dir: Path, monkeypatch: pytest.MonkeyPatch, update_active_tools: bool
    ) -> None:
        projects = {f"session-{name}": _project(agent, work_dir / name) for name in ("left", "right")}
        for project in projects.values():
            project.project_config.initial_prompt = '{{ embed_memory("notes") }}'
            project.memory_manager.save_memory("notes", f"notes of {project.project_name}", is_tool_context=False)
        # the memories' version held still: FSEvents may report the saves above after the watch starts, which this test,
        # about the keying of renderings, does not observe
        monkeypatch.setattr(MemoryManager, "version", lambda self: (0, 0))
        renderings: list[str] = []
        new_rendering = agent._new_rendering
        monkeypatch.setattr(agent, "_new_rendering", lambda *args: (renderings.append("rendered"), new_rendering(*args))[1])

        for session_key, project in [*projects.items(), *projects.items()]:
            _in_session(
                session_key,
                lambda project=project: agent._activate_project(
                    project, update_active_modes=False, update_active_tools=update_active_tools
                ),
            )
            _in_session(session_key, lambda key=session_key: agent.get_project_activation_message(key))

        assert len(renderings) == len(projects)


class _OwnerFoundEndedOnce(dict):  # type: ignore[type-arg]
    """A map of session owners whose first lookup of one key finds an owner that ended, which the map no longer holds."""

    def __init__(self, owners: dict, key: str, ended: SerialExecutor) -> None:  # type: ignore[type-arg]
        super().__init__(owners)
        self._found = {key: ended}

    def get(self, key, default=None):  # type: ignore[no-untyped-def]
        found = self._found.pop(key, None)
        return found if found is not None else super().get(key, default)


class TestMoveOntoReplacementRoutes:
    def test_a_move_whose_replaced_holders_owner_has_ended_moves_the_legacy_holders_and_settles(self, agent: SerenaAgent) -> None:
        replaced, replacement = _bare_project("replaced"), _bare_project("replacement")
        replaced.holders_owner.retire()

        agent._move_holders_onto_replacement(replaced, replacement).result(_GATE_TIMEOUT)

    def test_a_move_whose_legacy_owner_has_ended_fails_its_future(self, agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch) -> None:
        replaced, replacement = _bare_project("replaced"), _bare_project("replacement")
        ended = SerialExecutor("SerenaAgentSessionState[None]")
        ended_thread = ended.run(threading.current_thread)
        ended.retire()
        ended_thread.join(_GATE_TIMEOUT)
        session_owner = agent._session_owner

        with monkeypatch.context() as patched:
            patched.setattr(agent, "_session_owner", lambda session_key: ended if session_key is None else session_owner(session_key))
            moved = agent._move_holders_onto_replacement(replaced, replacement)
            with pytest.raises(SerialExecutor.Ended):
                moved.result(_GATE_TIMEOUT)

    def test_a_move_whose_legacy_owner_has_ended_still_decides_the_release(
        self, agent: SerenaAgent, work_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        replaced = _project(agent, work_dir / "replaced")
        replaced_manager = replaced.language_server_manager
        assert isinstance(replaced_manager, MagicMock)
        replacement = _project(agent, work_dir / "replacement")
        ended = SerialExecutor("SerenaAgentSessionState[None]")
        ended_thread = ended.run(threading.current_thread)
        ended.retire()
        ended_thread.join(_GATE_TIMEOUT)
        session_owner = agent._session_owner

        with monkeypatch.context() as patched:
            patched.setattr(agent, "_session_owner", lambda session_key: ended if session_key is None else session_owner(session_key))
            agent._move_holders_onto_replacement(replaced, replacement)

            assert replaced_manager.stopped.wait(_GATE_TIMEOUT)

    def test_a_move_whose_legacy_move_raises_fails_its_future_and_still_decides_the_release(
        self, agent: SerenaAgent, work_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        replaced = _project(agent, work_dir / "replaced")
        replaced_manager = replaced.language_server_manager
        assert isinstance(replaced_manager, MagicMock)
        replacement = _project(agent, work_dir / "replacement")

        def refuse(*args: object) -> None:
            raise RuntimeError("legacy slot refused")

        monkeypatch.setattr(agent, "_move_legacy_holders", refuse)
        moved = agent._move_holders_onto_replacement(replaced, replacement)

        with pytest.raises(RuntimeError, match="legacy slot refused"):
            moved.result(_GATE_TIMEOUT)
        assert replaced_manager.stopped.wait(_GATE_TIMEOUT)

    def test_a_session_whose_owner_ended_with_its_session_is_passed_over_without_an_error(
        self, agent: SerenaAgent, caplog: pytest.LogCaptureFixture
    ) -> None:
        replaced, replacement = _bare_project("replaced"), _bare_project("replacement")
        ended = SerialExecutor("SerenaAgentSessionState[session-gone]")
        ended.retire()
        agent._session_owners = _OwnerFoundEndedOnce(agent._session_owners, "session-gone", ended)  # type: ignore[assignment]
        moved: Future[None] = Future()

        agent._post_moves(None, replaced, replacement, moved, ["session-gone"])

        moved.result(_GATE_TIMEOUT)
        assert "were not moved" not in caplog.text

    def test_work_run_then_its_follow_up_runs_the_follow_up_when_the_work_raises(self) -> None:
        followed: list[str] = []

        def fail() -> None:
            raise ValueError("work failed")

        with pytest.raises(ValueError, match="work failed"):
            SerenaAgent._run_then(fail, lambda: followed.append("then"))
        assert followed == ["then"]


class TestPromptRenderingRoutes:
    def test_a_rendering_is_current_only_for_the_memory_manager_it_was_rendered_with(self, work_dir: Path) -> None:
        rendered_with = MemoryManager(work_dir / "first")
        rendering = serena.agent._PromptRendering("text", rendered_with, rendered_with.version())

        assert rendering.is_current(rendered_with)
        assert not rendering.is_current(MemoryManager(work_dir / "second"))

    def test_a_rendering_made_while_its_memories_were_not_watched_is_never_current(self, work_dir: Path) -> None:
        rendered_with = MemoryManager(work_dir / "unwatched")

        assert not serena.agent._PromptRendering("text", rendered_with, None).is_current(rendered_with)

    def test_an_untagged_prompt_is_answered_as_rendered(self, agent: SerenaAgent) -> None:
        assert agent._render_prompt("plain {{ 1 + 1 }}") == "plain 2"

    def test_a_memory_that_cannot_be_loaded_is_embedded_as_nothing(self, agent: SerenaAgent, work_dir: Path) -> None:
        project = _project(agent, work_dir / "forgetful")
        _activate(agent, "session-forgetful", project)

        rendered = _in_session("session-forgetful", lambda: agent._render_prompt('[{{ embed_memory("no_such_memory") }}]'))

        assert rendered == "[]"

    def test_prompt_parameters_for_an_unknown_agent_interface_are_refused(
        self, agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(agent, "_agent_interface", object())
        monkeypatch.setattr(agent, "_prompt_params", None)

        with pytest.raises(ValueError):
            agent._get_prompt_params()


def test_putting_down_a_call_on_a_project_no_call_took_up_records_nothing(agent: SerenaAgent) -> None:
    project = _bare_project("untaken")
    idle_stop = agent._language_server_idle_stop

    idle_stop.put_down(project, object())

    assert id(project) not in idle_stop._calls_taken_up


def test_the_services_owner_of_a_project_ends_at_its_shutdown(agent: SerenaAgent, work_dir: Path) -> None:
    project = _project(agent, work_dir / "served")
    served_on: Future[threading.Thread] = Future()
    project.post_services_work(lambda: served_on.set_result(threading.current_thread()))
    services_thread = served_on.result(_GATE_TIMEOUT)

    project.shutdown(timeout=0.1)

    services_thread.join(_GATE_TIMEOUT)
    assert not services_thread.is_alive()
    assert services_thread not in SerialExecutor.unretired()


def _owner_thread(agent: SerenaAgent, session_key: str | None) -> threading.Thread:
    """:return: the thread of the session's owner, started by this call if the session had none"""
    return agent._session_owner(session_key).run(threading.current_thread)


class TestSessionOwners:
    """
    Each session has an owner of its own, so no session waits on another's work; it ends at the session's eviction or at
    shutdown, and a later use of the key starts a new one.
    """

    def test_two_sessions_have_owners_of_their_own(self, agent: SerenaAgent) -> None:
        assert _owner_thread(agent, "session-one") is not _owner_thread(agent, "session-other")
        assert _owner_thread(agent, "session-one") is _owner_thread(agent, "session-one")

    @pytest.mark.parametrize("evict", ["forwarded", "claude", "pipe"])
    def test_a_sessions_owner_ends_at_its_eviction_and_a_later_use_starts_a_new_one(self, agent: SerenaAgent, evict: str) -> None:
        key = _session_to_evict(agent, evict)
        ended = _owner_thread(agent, key)

        _evict(agent, evict)

        ended.join(_GATE_TIMEOUT)
        assert not ended.is_alive()
        assert _owner_thread(agent, key) is not ended

    def test_every_sessions_owner_ends_at_shutdown(self, agent: SerenaAgent) -> None:
        owners = [_owner_thread(agent, key) for key in ("session-one", "session-other", None)]

        agent.on_shutdown(timeout=0.1)

        for owner in owners:
            owner.join(_GATE_TIMEOUT)
        assert not any(owner.is_alive() for owner in owners)

    def test_every_task_executor_ends_at_shutdown(self, agent: SerenaAgent) -> None:
        session_executor = agent._session_owner("session-one").run(lambda: agent._task_executor_of_session("session-one"))
        # each executor's queue worker; the tasks it takes up run on threads of their own
        workers = [executor._worker.held() for executor in (agent._task_executor, session_executor)]

        agent.on_shutdown(timeout=0.1)

        for worker in workers:
            assert worker is not None
            worker.join(_GATE_TIMEOUT)
        assert not any(worker.is_alive() for worker in workers)

    def test_a_hold_refused_to_a_project_of_no_registration_leaves_the_slot_as_it_was_and_shutdown_ends_every_owner(
        self, agent: SerenaAgent, tmp_path: Path
    ) -> None:
        root = tmp_path / "unregistered"
        root.mkdir()
        project_config = ProjectConfig(project_name=root.name, language_servers=[])
        unregistered = Project(project_root=str(root), project_config=project_config, serena_config=agent.serena_config)
        owner = _owner_thread(agent, "session-one")

        with pytest.raises(RuntimeError, match="belongs to no registration"):
            agent._session_owner("session-one").run(lambda: agent._set_session_slot("session-one", unregistered))

        assert "session-one" not in agent._active_projects_by_session
        agent.on_shutdown(timeout=0.1)
        owner.join(_GATE_TIMEOUT)
        assert not owner.is_alive()

    def test_a_shutdown_that_meets_an_ended_owner_its_session_still_maps_fails(self, agent: SerenaAgent) -> None:
        """
        Retires a mapped owner directly because no public call reaches the state: an owner ends only in its session's end,
        which forgets it in the same piece of work. The test guards the defensive path for that state.
        """
        owner = agent._session_owner("session-one")
        owner.run(lambda: None)
        owner.retire()

        try:
            with pytest.raises(SerialExecutor.Ended):
                agent.on_shutdown(timeout=0.1)
        finally:
            agent._session_owners.pop("session-one", None)

    def test_a_shutdown_forgets_the_modes_and_tools_a_session_set(self, agent: SerenaAgent) -> None:
        """decision://serena/lock_removal/uncovered_paths_tests (shutdown_keeps_session_state)"""

        def modes_and_tools() -> tuple[list[str], list[str]]:
            return list(agent.get_active_modes().get_mode_names()), agent.get_active_tool_names()

        configured = _in_session("session-other", modes_and_tools)
        _in_session("session-one", lambda: agent.set_modes(["no-memories"]))
        assert _in_session("session-one", modes_and_tools) != configured, "setting the modes changed neither modes nor tools"

        agent.on_shutdown(timeout=0.1)

        assert _in_session("session-one", modes_and_tools) == configured

    def test_a_legacy_hold_refused_to_a_project_of_no_registration_leaves_the_legacy_slot_as_it_was(
        self, agent: SerenaAgent, tmp_path: Path
    ) -> None:
        root = tmp_path / "unregistered"
        root.mkdir()
        project_config = ProjectConfig(project_name=root.name, language_servers=[])
        unregistered = Project(project_root=str(root), project_config=project_config, serena_config=agent.serena_config)

        with pytest.raises(RuntimeError, match="belongs to no registration"):
            agent._session_owner(None).run(lambda: agent._set_legacy_slot(unregistered))

        assert agent._legacy_active_project is None


class _ClosingCursorManager:
    """A cursor manager double whose close, as it stops a bridge, holds on a gate before it retires the bridge's owner."""

    def __init__(self, project: Project, bridge: SerialExecutor) -> None:
        self.project = project
        self._bridge = bridge
        self.release = threading.Event()
        """lets the close go on"""

    def close(self) -> None:
        assert self.release.wait(_GATE_TIMEOUT)
        self._bridge.retire()


class _ObservedFuture(Future):
    """A future that tells of each wait for its result, as the wait begins."""

    waits: "ClassVar[queue.SimpleQueue[threading.Thread]]" = queue.SimpleQueue()
    """the threads that began to wait for the result of such a future"""

    def result(self, timeout: float | None = None) -> Any:
        if not self.done():
            self.waits.put(threading.current_thread())
        return super().result(timeout)


def _bridge_owner(name: str) -> SerialExecutor:
    """:return: a started owner standing in for a bridge's, which only its cursor manager's close retires"""
    bridge = SerialExecutor(name)
    bridge.run(lambda: None)
    return bridge


def _unretired(name: str) -> bool:
    return any(thread.name == name for thread in SerialExecutor.unretired())


class TestCursorManagerCloses:
    """decision://serena/lock_removal/cursor_manager_close_is_awaitable"""

    def test_shutdown_waits_for_the_close_of_every_cursor_manager_it_drops(
        self, agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # observed at the future the agent waits on: the close goes on only once the shutdown is seen to wait for it
        monkeypatch.setattr("serena.agent.Future", _ObservedFuture)
        monkeypatch.setattr(_ObservedFuture, "waits", queue.SimpleQueue())
        manager = _ClosingCursorManager(_bare_project("p"), _bridge_owner("bridge-of-shutdown"))
        agent._session_owner("session-one").run(lambda: agent._set_session_cursor_manager("session-one", manager))  # type: ignore[arg-type]
        shutdown = threading.Thread(target=lambda: agent.on_shutdown(timeout=_GATE_TIMEOUT), daemon=True)

        shutdown.start()
        try:
            waiting = _ObservedFuture.waits.get(timeout=_GATE_TIMEOUT)
            assert waiting is shutdown
            assert _unretired("bridge-of-shutdown")
        finally:
            manager.release.set()
            shutdown.join(_GATE_TIMEOUT)

        assert not shutdown.is_alive()
        assert not _unretired("bridge-of-shutdown")

    def test_an_evicted_sessions_close_completes_with_its_bridge_owner_retired(self, agent: SerenaAgent) -> None:
        manager = _ClosingCursorManager(_bare_project("p"), _bridge_owner("bridge-of-eviction"))
        agent._session_owner("session-one").run(lambda: agent._set_session_cursor_manager("session-one", manager))  # type: ignore[arg-type]

        agent.evict_pipe_session("session-one")
        close = agent.cursor_manager_close("session-one")

        assert close is not None
        assert not close.done()
        manager.release.set()
        close.result(timeout=_GATE_TIMEOUT)
        assert not _unretired("bridge-of-eviction")
        assert not agent._cursor_manager_closes

    def test_two_closes_of_one_session_under_way_each_leave_the_others_entry(self, agent: SerenaAgent) -> None:
        projects = [_bare_project("p"), _bare_project("q")]
        managers = [_ClosingCursorManager(project, _bridge_owner(f"bridge-{project.project_name}")) for project in projects]
        for manager in managers:
            agent._session_owner("session-one").run(lambda manager=manager: agent._set_session_cursor_manager("session-one", manager))  # type: ignore[arg-type,misc]
        agent.evict_pipe_session("session-one")
        first, second = list(agent._cursor_manager_closes)

        managers[0].release.set()
        first.result(timeout=_GATE_TIMEOUT)
        assert agent.cursor_manager_close("session-one") is second
        managers[1].release.set()
        second.result(timeout=_GATE_TIMEOUT)

        assert not agent._cursor_manager_closes


_ECHO_BRIDGE = (
    "import struct, sys\n"
    "while header := sys.stdin.buffer.read(4):\n"
    "    body = sys.stdin.buffer.read(struct.unpack('<I', header)[0])\n"
    "    sys.stdout.buffer.write(header + body)\n"
    "    sys.stdout.buffer.flush()\n"
)
"""a stand-in bridge that answers each request with the request itself"""


class _BridgeClosingCursorManager:
    """A cursor manager double whose close closes its bridge, as a real manager's close does."""

    def __init__(self, project: Project, bridge: StructuralBridge) -> None:
        self.project = project
        self._bridge = bridge
        self.closed = threading.Event()

    def close(self) -> None:
        self._bridge.close()
        self.closed.set()


def _stopped(record: Path) -> None:
    """Stops the process of the record and waits for its end."""
    with supervise.Record.load(record) as loaded:
        loaded.stop()


@pytest.fixture
def supervised_root(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """The root of the processes a test starts through supervise; each test ends what it starts there."""
    if not os.environ.get(supervise.PROGRAM_ENV):
        pytest.skip("BRAIN_SUPERVISE names no program")
    directory = SCRATCH_ROOT / f"ending-{token_hex(4)}"
    directory.mkdir(parents=True)
    monkeypatch.setenv(supervise.ROOT_ENV, str(directory))
    yield directory
    shutil.rmtree(directory, ignore_errors=True)


class TestEvictionWhileTheProcessEnds:
    """decision://serena/lock_removal/ending_mark_in_uvicorn_handle_exit"""

    def test_an_eviction_while_the_process_ends_leaves_the_bridge_running_and_its_state_in_place(
        self, agent: SerenaAgent, supervised_root: Path
    ) -> None:
        bridge = StructuralBridge([sys.executable, "-I", "-S", "-c", _ECHO_BRIDGE], "stand-in")
        assert bridge.call("ping") == {"op": "ping"}
        (state,) = BridgeStates.kind_directory().rglob("*.json")
        record = Path(json.loads(state.read_text())["record"])
        # the eviction leaves the bridge running, so the test ends it
        end_with_test(lambda: _stopped(record))
        fields = SERVICE.show(record)
        started = _Started(record, fields["pid"], fields["start"])
        manager = _BridgeClosingCursorManager(_bare_project("p"), bridge)
        agent._session_owner("session-one").run(lambda: agent._set_session_cursor_manager("session-one", manager))  # type: ignore[arg-type]

        agent.mark_ending_process()
        agent._evict_session_state("session-one")

        assert manager.closed.wait(_GATE_TIMEOUT)
        assert state.exists(), "the eviction removed the bridge's state"
        assert _running(started), "the eviction stopped the bridge"

    @pytest.mark.parametrize("ending", [False, True], ids=["running", "ending"])
    def test_an_eviction_stops_the_language_servers_of_the_project_it_leaves_only_while_the_process_runs(
        self, agent: SerenaAgent, work_dir: Path, ending: bool
    ) -> None:
        project = _project(agent, work_dir / "p")
        manager = project.language_server_manager
        assert isinstance(manager, MagicMock)
        _activate(agent, "session-one", project)
        if ending:
            agent.mark_ending_process()

        agent._evict_session_state("session-one")
        await_release_decisions(agent, project)
        project.serialize_language_server_manager_work(lambda: None)

        if ending:
            manager.close.assert_not_called()
            assert project.language_server_manager is manager
        else:
            assert manager.stopped.wait(_GATE_TIMEOUT)
            manager.close.assert_called_once()


@pytest.mark.parametrize(
    ("evict", "keys"),
    [
        (lambda agent: agent.evict_forwarded_session("fwd"), ["fwd", "fwd/session/x"]),
        (lambda agent: agent.evict_claude_session("cc"), ["session/cc", "session/cc/agent/y"]),
    ],
    ids=["forwarded", "claude"],
)
def test_an_ended_sessions_eviction_evicts_exactly_its_keys_and_leaves_look_alike_keys(
    agent: SerenaAgent, work_dir: Path, evict: Callable[[SerenaAgent], list[str]], keys: list[str]
) -> None:
    # decision://serena/lock_removal/audit_bed0b499_rulings, R4; coordinator_rulings_371_20261203 (2)
    project = _project(agent, work_dir / "project")
    for key in [*keys, "fwdx", "session/ccx"]:
        _activate(agent, key, project)

    assert sorted(evict(agent)) == sorted(keys)
    # each evicted session's state has ended, as its next call sees; the look-alike sessions keep theirs
    assert [_in_session(key, agent.get_active_project) for key in keys] == [None] * len(keys)
    assert [_in_session(key, agent.get_active_project) for key in ("fwdx", "session/ccx")] == [project, project]
    # a second end of the same session finds nothing left to evict
    assert evict(agent) == []


class _EvictingIndex(dict[tuple[str, str], set[str]]):
    """
    The index of session keys by ended id, which runs an eviction once at the step of the indexing it is set to.
    """

    def __init__(self, agent: SerenaAgent, step: str) -> None:
        super().__init__(agent._session_keys_by_ended_id)
        self.agent = agent
        self.step = step
        self.evicted: list[str] | None = None

    def _evict_once(self, step: str) -> None:
        if step == self.step and self.evicted is None:
            self.evicted = self.agent.evict_forwarded_session("fwd")

    def setdefault(self, key: tuple[str, str], default: set[str]) -> set[str]:  # type: ignore[override]
        keys = super().setdefault(key, default)
        # the eviction runs after the key's set is found and before the key is added to it
        self._evict_once("before_add")
        return keys

    def get(self, key: tuple[str, str], default: set[str] | None = None) -> set[str] | None:  # type: ignore[override]
        # the eviction runs after the key is added and before the set it was added to is checked
        self._evict_once("after_add")
        return super().get(key, default)


def test_a_session_starting_while_its_forwarded_session_is_evicted_between_finding_its_set_and_joining_it_is_evicted_once_after(
    agent: SerenaAgent,
) -> None:
    index = _EvictingIndex(agent, "before_add")
    agent._session_keys_by_ended_id = index

    agent._session_owner("fwd/session/0")

    # the eviction that took the set before the key joined it evicted nothing; the key is in the set that replaced it
    assert index.evicted == []
    assert agent.evict_forwarded_session("fwd") == ["fwd/session/0"]
    assert agent.evict_forwarded_session("fwd") == []


def test_a_session_starting_while_its_forwarded_session_is_evicted_right_after_it_joined_its_set_is_found_by_the_next_eviction(
    agent: SerenaAgent,
) -> None:
    index = _EvictingIndex(agent, "after_add")
    agent._session_keys_by_ended_id = index

    agent._session_owner("fwd/session/0")

    # the eviction that raced the key took it; the key is indexed again, so no later eviction of its id misses it
    assert index.evicted == ["fwd/session/0"]
    assert agent.evict_forwarded_session("fwd") == ["fwd/session/0"]
    assert agent.evict_forwarded_session("fwd") == []


def test_a_cursor_manager_whose_close_can_start_no_thread_is_closed_by_its_caller(
    agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = MagicMock()
    start = threading.Thread.start

    def failing(thread: threading.Thread) -> None:
        # the process can start no more threads for a close
        if thread.name.startswith("CloseCursorManager"):
            raise RuntimeError("can't start new thread")
        start(thread)

    monkeypatch.setattr(threading.Thread, "start", failing)

    closed: Future[None] = Future()
    agent._close_cursor_manager("session/closing", manager, closed)

    assert closed.done() and closed.result() is None
    manager.close.assert_called_once()
    assert closed not in agent._cursor_manager_closes


def test_a_session_with_no_close_of_its_cursor_managers_under_way_has_none(agent: SerenaAgent) -> None:
    assert agent.cursor_manager_close("session/without/closes") is None


def test_a_drop_of_a_cursor_manager_whose_use_is_over_is_refused(agent: SerenaAgent) -> None:
    with pytest.raises(RuntimeError, match="was dropped though its use is over"):
        agent._drop_cursor_manager(MagicMock())


def test_a_call_holds_no_cursor_manager_whose_owner_has_ended(agent: SerenaAgent) -> None:
    manager = MagicMock()
    owner = SerialExecutor("EndedCursorManagerOwner", starts_on_first_work=True)
    owner.retire()
    # an owner ends only once the use, which holds the manager's project, is over and the manager closed
    use = _CursorManagerUse(manager, "session/ended", owner)
    use.dropped = use.closing = True
    use.close.set_running_or_notify_cancel()
    agent._cursor_manager_uses[id(manager)] = use
    call_hold = _CallHold(None, "session/ended")

    assert agent._hold_cursor_manager_for_call(call_hold, manager) is False
    assert call_hold.cursor_manager_uses == []


def test_a_call_holds_no_cursor_manager_whose_use_ended_before_the_hold(agent: SerenaAgent) -> None:
    manager = MagicMock()
    owner = SerialExecutor("OverCursorManagerOwner", starts_on_first_work=True)
    use = _CursorManagerUse(manager, "session/over", owner)
    use.dropped = True
    agent._cursor_manager_uses[id(manager)] = use
    call_hold = _CallHold(None, "session/over")
    try:
        assert agent._hold_cursor_manager_for_call(call_hold, manager) is False
    finally:
        owner.retire()

    assert use.calls == 0
    assert call_hold.cursor_manager_uses == []


def test_leaving_the_index_of_a_project_no_session_is_in_changes_nothing() -> None:
    session_keys_by_project: dict[int, set[str | int]] = {}

    SerenaAgent._leave_index(session_keys_by_project, "session/none", 1)

    assert session_keys_by_project == {}


class _HeldAtElection(dict):  # type: ignore[type-arg]
    """the session owners, whose election of the given key's owner holds its caller once the owner is published"""

    def __init__(self, owners: dict[str | int | None, SerialExecutor], key: str) -> None:
        super().__init__(owners)
        self._key = key
        self.published = threading.Event()
        self.release = threading.Event()

    def setdefault(self, key: Any, default: Any = None) -> Any:
        owner = super().setdefault(key, default)
        if key == self._key and owner is default:
            self.published.set()
            assert self.release.wait(_GATE_TIMEOUT)
        return owner


def test_the_end_of_a_session_whose_owner_another_caller_found_before_its_election_ended_evicts_the_session(
    agent: SerenaAgent,
) -> None:
    key = "fwd/session/held"
    owners = _HeldAtElection(agent._session_owners, key)
    agent._session_owners = owners
    electing = threading.Thread(target=agent._session_owner, args=(key,))
    electing.start()
    try:
        # the electing caller has published the session's owner and goes no further; another caller finds the owner, and
        # the session ends
        assert owners.published.wait(_GATE_TIMEOUT)
        agent._session_owner(key)
        evicted = agent.evict_forwarded_session("fwd")
    finally:
        owners.release.set()
        electing.join(_GATE_TIMEOUT)
    assert not electing.is_alive()

    assert evicted == [key]
    assert key not in agent._session_owners


class TestActivationOfAProjectWhoseOwnerEnded:
    def test_an_activation_of_a_project_shut_down_before_it_lets_the_agents_later_tasks_run(
        self, agent: SerenaAgent, work_dir: Path
    ) -> None:
        project = _project(agent, work_dir / "shut_down")
        project.shutdown(timeout=0.1)

        agent._activate_project(project, update_active_modes=False, update_active_tools=False)

        assert agent.issue_task(lambda: "later", name="later").result(timeout=_GATE_TIMEOUT) == "later"

    def test_an_activation_whose_projects_holders_end_before_its_initialisation_lets_the_agents_later_tasks_run(
        self, agent: SerenaAgent, work_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project = _project(agent, work_dir / "holders_ended")

        # the activation's initialisation is queued behind a task held until it would meet the project's holders owner
        # ended; the owner the project's holds were taken on is given back before the agent shuts down
        gate = threading.Event()
        agent.issue_task(lambda: gate.wait(_GATE_TIMEOUT), name="gate")
        agent._activate_project(project, update_active_modes=False, update_active_tools=False)
        ended = SerialExecutor("Holders[ended]", starts_on_first_work=True)
        ended.retire()
        holders_owner = Project.holders_owner
        with monkeypatch.context() as patch:
            patch.setattr(Project, "holders_owner", property(lambda p: ended if p is project else holders_owner.fget(p)))  # type: ignore[attr-defined]
            gate.set()

            assert agent.issue_task(lambda: "later", name="later").result(timeout=_GATE_TIMEOUT) == "later"


class TestActivationRoutes:
    """verifies the routes of SerenaAgent._activate_project that its language backend, callback and dashboard decide."""

    def test_a_project_requiring_another_backend_is_refused_under_the_tool_interface(self, agent: SerenaAgent, work_dir: Path) -> None:
        project = _project(agent, work_dir / "other_backend")
        project.project_config.language_backend = BuiltinLanguageBackend.JETBRAINS.get_instance()
        agent._agent_interface = AgentInterface.TOOLS

        with pytest.raises(ValueError, match="requires the"):
            agent._activate_project(project, update_active_modes=False, update_active_tools=False)

        assert agent._language_backend == BuiltinLanguageBackend.LSP.get_instance()

    def test_a_project_requiring_another_backend_switches_it_under_the_repl_interface(
        self, agent: SerenaAgent, work_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project = _project(agent, work_dir / "switched_backend")
        project.project_config.language_backend = BuiltinLanguageBackend.JETBRAINS.get_instance()
        agent._agent_interface = AgentInterface.REPL
        monkeypatch.setattr(agent, "_start_language_backend_if_held", lambda project, initialised: initialised.set())

        assert agent._activate_project(project, update_active_modes=False, update_active_tools=False)

        assert agent._language_backend == BuiltinLanguageBackend.JETBRAINS.get_instance()

    def test_an_activation_calls_the_activation_callback_and_notifies_the_dashboard(self, agent: SerenaAgent, work_dir: Path) -> None:
        project = _project(agent, work_dir / "notified")
        callback = MagicMock()
        dashboard_manager = MagicMock()
        agent._project_activation_callback = callback
        agent._dashboard_manager = dashboard_manager
        try:
            assert agent._activate_project(project, update_active_modes=False, update_active_tools=False)
        finally:
            agent._dashboard_manager = None

        callback.assert_called_once_with()
        dashboard_manager.update_active_project.assert_called_once_with(project)

    def test_activating_the_active_project_returns_false_and_changes_nothing(self, agent: SerenaAgent, work_dir: Path) -> None:
        project = _project(agent, work_dir / "held")

        def activate() -> object:
            return agent._activate_project(project, update_active_modes=False, update_active_tools=False)

        first = _in_session("session-held", activate)
        again = _in_session("session-held", activate)

        assert first is True
        assert again is False
        assert _in_session("session-held", agent.get_active_project) is project
        assert agent._explicit_project_root_store.set.call_count == 1  # type: ignore[attr-defined]


@pytest.mark.parametrize(("interface", "kept"), [(AgentInterface.TOOLS, True), (AgentInterface.REPL, False)])
def test_an_update_of_the_active_tools_keeps_the_prompt_parameters_only_under_the_tool_interface(
    agent: SerenaAgent, interface: AgentInterface, kept: bool
) -> None:
    agent._agent_interface = interface
    prompt_params = agent._prompt_params = MagicMock()

    agent._update_active_tools()

    assert (agent._prompt_params is prompt_params) is kept


def test_forgetting_a_project_drops_its_record_of_calls_taken_up(agent: SerenaAgent) -> None:
    project = _bare_project("forgotten")
    idle_stop = agent._language_server_idle_stop
    call = object()
    idle_stop.take_up(project, call)
    idle_stop.put_down(project, call)

    project.holders_owner.run(lambda: idle_stop.forget(project))

    assert id(project) not in idle_stop._calls_taken_up


@pytest.mark.parametrize("occupied", ["session-a", "session-b"])
def test_a_replacement_moves_a_session_while_another_moved_sessions_owner_is_occupied(
    agent: SerenaAgent, work_dir: Path, occupied: str
) -> None:
    replaced = _project(agent, work_dir / "replaced")
    replacement = _project(agent, work_dir / "replacement")
    _bind_all(agent, {"session-a": replaced, "session-b": replaced})
    free = "session-b" if occupied == "session-a" else "session-a"
    gate = threading.Event()
    agent._session_owners[occupied].post(lambda: gate.wait(_GATE_TIMEOUT))

    moved = agent._move_holders_onto_replacement(replaced, replacement)
    replaced.holders_owner.run(lambda: None)
    agent._session_owners[free].run(lambda: None)

    try:
        assert _in_session(free, agent.get_active_project) is replacement
        assert not moved.done()
    finally:
        gate.set()
    moved.result(_GATE_TIMEOUT)
    assert _in_session(occupied, agent.get_active_project) is replacement


def test_a_call_whose_hold_a_removal_refused_keeps_its_project_while_its_session_rebinds(agent: SerenaAgent, work_dir: Path) -> None:
    project = _project(agent, work_dir / "removed")
    manager = project.language_server_manager
    assert isinstance(manager, MagicMock)
    _bind(agent, "session-calling", project)
    registration = project._registration
    assert registration is not None
    registration._registries[0].remove(registration)

    call_hold = agent._pin_session_project_for_call("session-calling")
    _bind(agent, "session-calling", None)
    _await_posted_work(agent)

    assert project.holders_owner.run(lambda: agent._is_project_held(project)), "the removed project was released while a call ran on it"
    agent._unpin_project_for_call(call_hold)
    assert manager.stopped.wait(_GATE_TIMEOUT)


def test_a_call_on_a_removed_project_nothing_holds_is_not_counted_as_its_holder(
    agent: SerenaAgent, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="serena.agent")
    project = _bare_project("unheld")
    project.holds.removed = True

    agent._hold_for_call(project, _CallHold(project, "session-calling"))

    assert not project.holders_owner.run(lambda: agent._is_project_held(project))
    assert "Tool call not counted as a holder of project 'unheld'" in caplog.text


class _EndedOwner:
    """an owner that has ended: each piece of work posted to it fails at once, on the poster's thread"""

    def post(self, work: Callable[[], None], on_ended: Callable[[SerialExecutor.Ended], None]) -> None:
        on_ended(SerialExecutor.Ended("the joining owner has ended"))


def test_moves_whose_joining_owner_has_ended_fail_their_future_and_make_the_release_decision_once() -> None:
    moved: Future[None] = Future()
    followed: list[str] = []
    join = _MovesJoin(1, _EndedOwner(), lambda: followed.append("then"), moved, lambda: followed.append("release"))  # type: ignore[arg-type]

    join.arrive()
    join.arrive()

    with pytest.raises(SerialExecutor.Ended, match="the joining owner has ended"):
        moved.result(_GATE_TIMEOUT)
    assert followed == ["release"]


@pytest.mark.parametrize("failure", [None, SerialExecutor.Ended("the joining owner has ended")], ids=["moved", "failed"])
def test_moves_no_caller_waits_for_are_reported_only_when_they_fail(
    failure: BaseException | None, caplog: pytest.LogCaptureFixture
) -> None:
    moved: Future[None] = Future()
    if failure is None:
        moved.set_result(None)
    else:
        moved.set_exception(failure)

    with caplog.at_level(logging.ERROR):
        SerenaAgent._report_failed_moves(moved)

    assert ("were not all moved" in caplog.text) == (failure is not None)

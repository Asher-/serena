"""
Tests of the per-session state :class:`SerenaAgent` keeps for concurrent sessions: the projects the sessions hold, the
finalizers that evict a session once it is gone, and the task executors that run each session's tasks.

Each test starts its sessions together behind a barrier, so their calls into the agent interleave; gates and joins carry
a timeout that only bounds how long a broken implementation can hang a test.
"""

from __future__ import annotations

import contextvars
import logging
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from serena.agent import _SESSION_KEY_VAR, SerenaAgent
from serena.config.serena_config import ProjectConfig, SerenaConfig
from serena.language_backend import BuiltinLanguageBackend
from serena.ls_manager import LanguageServerManager
from serena.project import Project
from serena.util.session_project_roots import ExplicitProjectRootStore
from solidlsp.ls_config import LanguageServerId

_SESSION_COUNT = 12
_PROJECT_COUNT = 4
"""the number of projects the sessions of a test share, each built on disk"""
_GATE_TIMEOUT = 5.0
"""the seconds a test waits on a gate or a thread before failing; a bound on a hang, never the ordering under test"""


@pytest.fixture
def agent() -> Iterator[SerenaAgent]:
    """:return: an agent whose durable activation store is a double, so no activation or eviction writes to disk"""
    a = SerenaAgent(serena_config=SerenaConfig(gui_log_window=False, web_dashboard=False, log_level=logging.ERROR))
    store = MagicMock(spec=ExplicitProjectRootStore)
    store.get.return_value = None
    a._explicit_project_root_store = store
    yield a
    a.on_shutdown(timeout=0.1)


def _await_posted_work(agent: SerenaAgent) -> None:
    """Waits until the agent's owner thread has run every piece of work posted to it before this call."""
    agent._session_state.run(lambda: None)


def _bind_all(agent: SerenaAgent, projects_by_session: dict[str, Project]) -> None:
    """Binds each session's slot to its project at once, as the sessions' activations do before they start any server."""
    agent._session_state.run(lambda: [agent._set_session_slot(key, project) for key, project in projects_by_session.items()])


def _bare_project(name: str) -> Project:
    """
    :param name: the project's name
    :return: a project double, built without touching the disk, for a project a test binds but never releases
    """
    project = MagicMock(spec=Project)
    project.project_name = name
    project.project_root = f"/nonexistent/{name}"
    project.language_server_manager = None
    return project


def _project(agent: SerenaAgent, root: Path) -> Project:
    """
    :param agent: the agent whose configuration the project shares
    :param root: the project root, created here
    :return: a project over ``root`` holding a language-server manager double, whose ``stopped`` event is set when it is
        stopped, so the project never starts a language server
    """
    root.mkdir()
    project_config = ProjectConfig(
        project_name=root.name, language_servers=[LanguageServerId.PYTHON], language_backend=BuiltinLanguageBackend.LSP.get_instance()
    )
    project = Project(project_root=str(root), project_config=project_config, serena_config=agent.serena_config)
    manager = MagicMock(spec=LanguageServerManager)
    manager.stopped = threading.Event()
    manager.stop_all.side_effect = lambda *args, **kwargs: manager.stopped.set()
    project.language_server_manager = manager
    return project


def _in_session(session_key: str, function: Callable[[], object]) -> object:
    """Runs ``function`` in a context bound to the session ``session_key``, as a tool call of that session does."""

    def run() -> object:
        _SESSION_KEY_VAR.set(session_key)
        return function()

    return contextvars.copy_context().run(run)


def _activate(agent: SerenaAgent, session_key: str, project: Project) -> None:
    _in_session(session_key, lambda: agent._activate_project(project, update_active_modes=False, update_active_tools=False))


def _bind(agent: SerenaAgent, session_key: str, project: Project | None) -> None:
    """Binds the session's slot to the project, as an activation from that session does before it starts any server."""
    _in_session(session_key, lambda: setattr(agent, "_active_project", project))


def _run_concurrently(actions: list[Callable[[], None]]) -> None:
    """Runs each action on a thread of its own, all released together, and re-raises the first failure."""
    barrier = threading.Barrier(len(actions))
    failures: list[BaseException] = []

    def run(action: Callable[[], None]) -> None:
        try:
            barrier.wait(_GATE_TIMEOUT)
            action()
        except BaseException as failure:
            failures.append(failure)

    threads = [threading.Thread(target=run, args=(action,)) for action in actions]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(_GATE_TIMEOUT)
        assert not thread.is_alive(), "a concurrent action did not finish"
    if failures:
        raise failures[0]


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
        _await_posted_work(agent)
        shared.serialize_language_server_manager_work(lambda: None)
        shared_manager.stop_all.assert_not_called()

        # the last session leaves it: it is stopped, once, and the project the sessions moved to is not
        _activate(agent, f"session-{_SESSION_COUNT - 1}", other)
        assert shared_manager.stopped.wait(_GATE_TIMEOUT)
        shared_manager.stop_all.assert_called_once()
        assert isinstance(other_manager, MagicMock)
        other_manager.stop_all.assert_not_called()

    def test_a_project_a_tool_call_holds_is_not_stopped_when_its_session_leaves_it(self, agent: SerenaAgent, work_dir: Path) -> None:
        held = _project(agent, work_dir / "held")
        held_manager = held.language_server_manager
        assert isinstance(held_manager, MagicMock)
        other = _project(agent, work_dir / "other")
        _activate(agent, "session-calling", held)
        call_holds = [agent._pin_session_project_for_call("session-calling") for _ in range(_SESSION_COUNT)]

        # the session moves away while its calls run on the held project, and the calls end at once
        _activate(agent, "session-calling", other)
        _await_posted_work(agent)
        held_manager.stop_all.assert_not_called()
        _run_concurrently([lambda call_hold=call_hold: agent._unpin_project_for_call(call_hold) for call_hold in call_holds])

        assert held_manager.stopped.wait(_GATE_TIMEOUT)
        held_manager.stop_all.assert_called_once()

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
        _await_posted_work(agent)
        held_manager.stop_all.assert_not_called()

        agent._unpin_project_for_call(call_hold)
        assert held_manager.stopped.wait(_GATE_TIMEOUT)
        held_manager.stop_all.assert_called_once()

    def test_a_call_whose_project_is_replaced_right_after_the_call_reads_it_keeps_it_running(
        self, agent: SerenaAgent, work_dir: Path
    ) -> None:
        replaced = _project(agent, work_dir / "replaced")
        replaced_manager = replaced.language_server_manager
        assert isinstance(replaced_manager, MagicMock)
        replacement = _project(agent, work_dir / "replacement")
        _activate(agent, "session-calling", replaced)

        # the replacement moves the session's holders off the project at the moment the starting call has read it
        moved: list[bool] = []

        class _ReplacedOnceRead(dict):
            def get(self, key: object, default: object = None) -> object:
                project = super().get(key, default)
                if key == "session-calling" and project is replaced and not moved:
                    moved.append(True)
                    agent._move_holders_onto_replacement(replaced, replacement)
                return project

        agent._active_projects_by_session = _ReplacedOnceRead(agent._active_projects_by_session)
        call_hold = agent._pin_session_project_for_call("session-calling")
        assert moved and call_hold.project is replaced

        # the project the call took up runs for as long as the call holds it, and stops once the call ends
        _await_posted_work(agent)
        replaced.serialize_language_server_manager_work(lambda: None)
        replaced_manager.stop_all.assert_not_called()
        agent._unpin_project_for_call(call_hold)
        assert replaced_manager.stopped.wait(_GATE_TIMEOUT)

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
        held_manager.stop_all.assert_not_called()

        # the call ends: the project nothing holds any longer is stopped
        agent._unpin_project_for_call(call_hold)
        assert held_manager.stopped.wait(_GATE_TIMEOUT)
        held_manager.stop_all.assert_called_once()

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
        bystander_manager.stop_all.assert_not_called()


class TestReleaseDecisionAtScale:
    _MANY_SESSIONS = 200

    def _bind_many_sessions_to_other_projects(self, agent: SerenaAgent) -> None:
        _bind_all(agent, {f"session-{index}": _bare_project(f"other_{index}") for index in range(self._MANY_SESSIONS)})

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
        held_manager.stop_all.assert_not_called()

        agent._unpin_project_for_call(call_holds[-1])
        assert held_manager.stopped.wait(_GATE_TIMEOUT)
        held_manager.stop_all.assert_called_once()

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

        agent._move_holders_onto_replacement(replaced, replacement)

        for index in range(3):
            assert _in_session(f"session-replaced-{index}", agent.get_active_project) is replacement
        for index, other in enumerate(others):
            assert _in_session(f"session-{index}", agent.get_active_project) is other
        assert replaced_manager.stopped.wait(_GATE_TIMEOUT)
        replaced_manager.stop_all.assert_called_once()


class _Session:
    """a stand-in for an MCP client's connection, whose lifetime bounds the session's per-session state"""


class TestConcurrentFinalizerRegistration:
    def test_a_session_registered_from_many_calls_at_once_is_evicted_once_it_is_gone(self, agent: SerenaAgent, work_dir: Path) -> None:
        project = _project(agent, work_dir / "project")
        manager = project.language_server_manager
        assert isinstance(manager, MagicMock)
        session = _Session()
        session_key = "session-finalized"
        _run_concurrently(
            [lambda session=session: agent._register_session_finalizer(session, session_key) for _ in range(_SESSION_COUNT)]  # type: ignore[misc]
        )
        _bind(agent, session_key, project)

        # the last reference to the session goes, which runs its finalizer at once
        del session

        assert manager.stopped.wait(_GATE_TIMEOUT)
        assert _in_session(session_key, agent.get_active_project) is None
        manager.stop_all.assert_called_once()

    def test_each_of_many_sessions_registered_at_once_is_evicted_alone(self, agent: SerenaAgent, work_dir: Path) -> None:
        # the first session's project, which its eviction stops, and a project of its own for every other session
        projects = [_project(agent, work_dir / "project_0"), *(_bare_project(f"project_{index}") for index in range(1, _SESSION_COUNT))]
        first_manager = projects[0].language_server_manager
        assert isinstance(first_manager, MagicMock)
        sessions = [_Session() for _ in range(_SESSION_COUNT)]
        _run_concurrently(
            [lambda index=index: agent._register_session_finalizer(sessions[index], f"session-{index}") for index in range(_SESSION_COUNT)]
        )
        _bind_all(agent, {f"session-{index}": project for index, project in enumerate(projects)})

        # the first session goes away, which runs its finalizer at once; every other session keeps its project
        del sessions[0]

        assert first_manager.stopped.wait(_GATE_TIMEOUT)
        for index, project in enumerate(projects[1:], start=1):
            assert _in_session(f"session-{index}", agent.get_active_project) is project


class TestConcurrentTaskExecutors:
    def test_the_tasks_a_session_issues_from_many_threads_at_once_run_one_after_another(self, agent: SerenaAgent) -> None:
        events_by_session: dict[str, list[str]] = {f"session-{index}": [] for index in range(4)}

        def issue(session_key: str) -> None:
            def task() -> None:
                events_by_session[session_key].append("start")
                time.sleep(0.005)  # a span in which a second task of the session would start if tasks overlapped
                events_by_session[session_key].append("end")

            _in_session(session_key, lambda: agent.issue_task(task)).result(timeout=_GATE_TIMEOUT)  # type: ignore[attr-defined]

        _run_concurrently([lambda session_key=session_key: issue(session_key) for session_key in events_by_session for _ in range(4)])

        for events in events_by_session.values():
            assert events == ["start", "end"] * 4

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

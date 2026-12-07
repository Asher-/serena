"""Tests reloading a project whose project.yml changed while sessions hold its instance.

These pin the requirements of ``pg://serena/session/project/instance``
(bug://serena/agent/project/reload/shared/instance/shutdown):

* ``shutdown`` -- an instance stops its language servers only when no session, cursor manager or call in flight holds
  it, so a project.yml change one session picks up never leaves another session holding a shut-down instance;
* ``currency`` -- a session that activates a project is bound to an instance built from the project.yml on disk at that
  activation, whether or not it already holds an older instance of the same root;
* ``uniqueness`` -- at most one language-server manager runs over a project root at a time.

Every ordering is established on a gate (:class:`threading.Event`) or by the order of a log, never by a clock: a wait
with a timeout below only guards the suite against a hang and fails the test if the guarded event never happens.
"""

from __future__ import annotations

import contextvars
import logging
import os
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar
from unittest.mock import MagicMock

import pytest

from serena.agent import _PIPE_SESSION_ID_VAR, _SESSION_KEY_VAR, ProjectNotFoundError, SerenaAgent
from serena.config.serena_config import ProjectConfig, RegisteredProject, SerenaConfig
from serena.constants import SERENA_MANAGED_DIR_NAME
from serena.ls_manager import LanguageServerFactory, LanguageServerManager
from serena.lsp.lsp_backend import LSPLanguageBackend
from serena.project import Project
from serena.tools.tools_base import Tool
from solidlsp.ls_config import LanguageServerId
from solidlsp.util.serial_executor import SerialExecutor
from test.serena.ends import owner_taken
from test.serena.session_owners import run_on_session_owners
from test.serena.test_session_project_binding import _HANG_GUARD_SECONDS, _Gate
from test.serena.test_streamable_http_cc_session_key import _make_mcp_ctx

T = TypeVar("T")

_SESSION_1 = "cc-session-1"
_SESSION_2 = "cc-session-2"
_GATE_TIMEOUT = 5.0
"""the seconds a test waits on an event or a thread before failing; a bound on a hang, never the ordering under test"""

_EDITING_TOOL = "create_text_file"
"""a tool a read_only project excludes"""


@dataclass
class _StandInManager:
    """A language-server manager built by :class:`_ManagerFactory` in place of a real one."""

    project_root: str
    """the root of the project the manager was built for"""
    manager: MagicMock
    """the stand-in itself, handed to the project"""
    stopped: threading.Event
    """set once the manager has been stopped"""
    overlapped: bool
    """whether another manager of the same root was running when this one was built"""
    position: int
    """the position of the manager's construction in the factory's log"""


class _ManagerFactory:
    """
    A stand-in for :meth:`LanguageServerManager.from_languages` that starts no language server.

    It records every manager it builds, in order, in one log together with the moments a test marks, so a test reads
    the order of a manager's construction relative to those moments.
    """

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._log_length = 0
        self._managers: list[_StandInManager] = []

    def build(self, languages: list[LanguageServerId], factory: LanguageServerFactory, project: object = None) -> LanguageServerManager:
        """Builds a stand-in manager for the project ``factory`` serves, in place of :meth:`LanguageServerManager.from_languages`."""
        with self._condition:
            running = [m for m in self._managers if m.project_root == factory.project_root and not m.stopped.is_set()]
            stopped = threading.Event()
            manager = MagicMock(spec=LanguageServerManager)
            manager.close.side_effect = lambda *args, **kwargs: stopped.set()
            self._managers.append(
                _StandInManager(factory.project_root, manager, stopped, overlapped=bool(running), position=self._log_length)
            )
            self._log_length += 1
            self._condition.notify_all()
        return manager

    def mark(self) -> int:
        """
        :return: the position of this moment in the log, which every manager built after it follows
        """
        with self._condition:
            position = self._log_length
            self._log_length += 1
        return position

    def await_managers(self, root: Path, count: int) -> list[_StandInManager]:
        """
        :param root: a project root
        :param count: the number of managers to wait for
        :return: the first ``count`` managers built for ``root``, in order of construction
        """
        with self._condition:
            built = self._condition.wait_for(lambda: len(self._built_for(root)) >= count, timeout=_HANG_GUARD_SECONDS)
            assert built, f"fewer than {count} language-server managers were ever built for {root}"
            return self._built_for(root)[:count]

    def built_for(self, root: Path) -> list[_StandInManager]:
        """
        :param root: a project root
        :return: every manager built for ``root`` so far, in order of construction
        """
        with self._condition:
            return self._built_for(root)

    def _built_for(self, root: Path) -> list[_StandInManager]:
        return [m for m in self._managers if m.project_root == str(root)]


class _Sessions:
    """Runs agent operations as one session or another, the way a tool call of that session runs them."""

    def __init__(self, agent: SerenaAgent) -> None:
        self._agent = agent

    def run(self, session: str, operation: Callable[[], T]) -> T:
        """
        :param session: the session key the operation runs under
        :param operation: the operation
        :return: the operation's result
        """

        def bound() -> T:
            _SESSION_KEY_VAR.set(session)
            return operation()

        return contextvars.copy_context().run(bound)

    def activate(self, session: str, root: Path) -> None:
        """Activates the project at ``root`` for ``session``, as an activate_project call of that session does."""
        self.run(session, lambda: self._agent.activate_project_from_path_or_name(str(root)))

    def held(self, session: str) -> Project | None:
        """:return: the project instance ``session`` holds"""
        return self._agent._active_projects_by_session.get(session)

    def tool_is_active(self, session: str, tool_name: str) -> bool:
        """:return: whether ``tool_name`` is active for ``session``"""
        return self.run(session, lambda: self._agent.tool_is_active(tool_name))


class _WaitCountingEvent(threading.Event):
    """
    An event that counts the waits begun on it, so a test can await the moment a given number of threads are waiting on it.
    Set, cleared and waited on, it behaves as :class:`threading.Event` does.
    """

    def __init__(self) -> None:
        super().__init__()
        self._waits_changed = threading.Condition()
        self._waits_begun = 0

    def wait(self, timeout: float | None = None) -> bool:
        with self._waits_changed:
            self._waits_begun += 1
            self._waits_changed.notify_all()
        return super().wait(timeout)

    def await_waiters(self, count: int) -> bool:
        """
        :param count: the number of waits to await
        :return: whether ``count`` waits were begun on this event before the hang guard ran out
        """
        with self._waits_changed:
            return self._waits_changed.wait_for(lambda: self._waits_begun >= count, timeout=_HANG_GUARD_SECONDS)


class _GatedCallTool(Tool):
    """A tool needing an active project that holds its call in flight on a gate and reports the project it ran against."""

    def __init__(self, agent: SerenaAgent, gate: _Gate) -> None:
        super().__init__(agent)
        self._gate = gate

    def apply(self) -> str:
        self._gate.pass_through()
        project = self.agent.get_active_project()
        assert project is not None
        return project.project_root


class _GatedCursorTool(_GatedCallTool):
    """A tool needing an active project that holds its call in flight on a gate, then takes its session's cursor manager."""

    def apply(self) -> str:
        self._gate.pass_through()
        return self.agent.get_cursor_manager().project.project_root


def _write_project(root: Path) -> Path:
    """
    :param root: the project root, created here
    :return: the resolved root, holding a minimal project.yml of a Python project
    """
    serena_dir = root / SERENA_MANAGED_DIR_NAME
    serena_dir.mkdir(parents=True)
    (serena_dir / ProjectConfig.SERENA_PROJECT_FILE).write_text(f"project_name: {root.name}\nlanguages:\n  - python\n", encoding="utf-8")
    return root.resolve()


def _ended_owner(name: str) -> SerialExecutor:
    """:return: an owner that has started, been retired and whose thread has ended"""
    ended = SerialExecutor(name)
    ended_thread = ended.run(threading.current_thread)
    ended.retire()
    ended_thread.join(_HANG_GUARD_SECONDS)
    return ended


def _change_project_yml(agent: SerenaAgent, root: Path, **changes: object) -> None:
    """
    Changes the project.yml at ``root`` on disk, as a user editing it does.

    :param agent: the agent whose configuration the project uses
    :param root: the project root
    :param changes: the configuration fields to change, with their new values
    """
    config = ProjectConfig.load(root, serena_config=agent.serena_config)
    for name, value in changes.items():
        setattr(config, name, value)
    config.save(str(root / SERENA_MANAGED_DIR_NAME / ProjectConfig.SERENA_PROJECT_FILE), save_project_local_yml=False)


@pytest.fixture
def agent(managers: _ManagerFactory) -> Iterator[SerenaAgent]:
    """A minimal agent holding no project, its tool-usage recording stubbed out, whose projects build stand-in managers until it has shut down."""
    serena_agent = SerenaAgent(serena_config=SerenaConfig(gui_log_window=False, web_dashboard=False, log_level=logging.ERROR))
    serena_agent.record_tool_usage = lambda *args, **kwargs: None  # type: ignore[method-assign]
    yield serena_agent

    # release every replaced instance a failing test left held, so no language-server-manager initialisation stays blocked
    # on it in a non-daemon thread that would keep the test process from exiting
    for registered_project in serena_agent.serena_config.projects:
        instance = registered_project._project_instance
        if instance is not None and instance._replaced_project is not None:
            instance._replaced_project.mark_language_servers_stopped()
    serena_agent.on_shutdown(timeout=0.1)
    # the agent was given its configuration, so the registry its activations registered in closes after its shutdown
    serena_agent.serena_config.projects.close().result(timeout=5)


@pytest.fixture
def managers(monkeypatch: pytest.MonkeyPatch) -> _ManagerFactory:
    """The factory every project builds its language-server manager with, in place of real language servers."""
    factory = _ManagerFactory()
    monkeypatch.setattr(LanguageServerManager, "from_languages", staticmethod(factory.build))
    return factory


@pytest.fixture(autouse=True)
def _no_pipe_session() -> Iterator[None]:
    """Keeps the pipe transport's session id out of scope, so the session key alone identifies a session."""
    token = _PIPE_SESSION_ID_VAR.set(None)
    yield
    _PIPE_SESSION_ID_VAR.reset(token)


def _issue_gated_call(agent: SerenaAgent, session: str, gate: _Gate, monkeypatch: pytest.MonkeyPatch) -> Callable[[], str]:
    """
    Issues a call of ``session`` that holds its project on ``gate`` and returns once the call is in flight.

    :return: a function that waits for the call's result
    """
    tool = _GatedCallTool(agent, gate)
    monkeypatch.setattr(tool, "is_active", lambda: True)
    task = tool._issue_call(False, True, _make_mcp_ctx(forwarded_header=session))
    gate.await_entry()
    return lambda: task.result(timeout=_HANG_GUARD_SECONDS)


class TestReloadStopsAnInstanceOnlyWhenNothingHoldsIt:
    """pg://serena/session/project/instance/shutdown"""

    def test_reload_by_one_session_moves_the_other_onto_the_new_instance(
        self, agent: SerenaAgent, managers: _ManagerFactory, tmp_path: Path
    ) -> None:
        """
        Sessions 1 and 2 hold R; R's project.yml changes and session 1 activates R: session 2 holds the instance session 1
        holds, whose language servers keep running, and only the replaced instance's language servers are stopped.
        """
        root = _write_project(tmp_path / "R")
        sessions = _Sessions(agent)
        sessions.activate(_SESSION_1, root)
        sessions.activate(_SESSION_2, root)
        (old_manager,) = managers.await_managers(root, 1)

        _change_project_yml(agent, root, initial_prompt="changed")
        sessions.activate(_SESSION_1, root)

        assert sessions.held(_SESSION_2) is sessions.held(_SESSION_1), "session 2 was left holding the instance session 1's reload replaced"
        new_manager = managers.await_managers(root, 2)[1]
        assert old_manager.stopped.is_set(), "the replaced instance, which nothing holds, kept its language servers running"
        assert not new_manager.stopped.is_set(), "the language servers of the instance both sessions hold were stopped"

    def test_replaced_instance_stops_only_after_a_call_holding_it_ends(
        self, agent: SerenaAgent, managers: _ManagerFactory, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """
        Sessions 1 and 2 hold R and a call of session 2 is held in flight on a gate while R's project.yml changes and
        session 1 activates R: the replaced instance's language servers keep running until the call ends, and stop after.
        """
        root = _write_project(tmp_path / "R")
        sessions = _Sessions(agent)
        sessions.activate(_SESSION_1, root)
        sessions.activate(_SESSION_2, root)
        (old_manager,) = managers.await_managers(root, 1)
        gate = _Gate.closed()
        call_result = _issue_gated_call(agent, _SESSION_2, gate, monkeypatch)

        _change_project_yml(agent, root, initial_prompt="changed")
        sessions.activate(_SESSION_1, root)

        assert not old_manager.stopped.is_set(), "the replaced instance's language servers were stopped while a call of session 2 ran on it"
        gate.release.set()
        assert call_result() == str(root)
        assert old_manager.stopped.wait(_HANG_GUARD_SECONDS), (
            "the replaced instance's language servers were not stopped once no call held it"
        )

    def test_cursor_manager_over_the_replaced_instance_is_dropped(
        self, agent: SerenaAgent, managers: _ManagerFactory, tmp_path: Path
    ) -> None:
        """
        Session 2 has a cursor manager built over R's instance; R's project.yml changes and session 1 activates R: the
        cursor manager is dropped, so it neither serves the replaced instance nor keeps it running.
        """
        root = _write_project(tmp_path / "R")
        sessions = _Sessions(agent)
        sessions.activate(_SESSION_1, root)
        sessions.activate(_SESSION_2, root)
        (old_manager,) = managers.await_managers(root, 1)
        held = sessions.held(_SESSION_2)
        run_on_session_owners(agent, lambda: agent._set_session_cursor_manager(_SESSION_2, MagicMock(project=held)))

        _change_project_yml(agent, root, initial_prompt="changed")
        sessions.activate(_SESSION_1, root)

        assert _SESSION_2 not in agent._cursor_managers_by_session, "session 2 kept a cursor manager over the replaced instance"
        assert old_manager.stopped.wait(_HANG_GUARD_SECONDS), (
            "the replaced instance's language servers were not stopped once nothing held it"
        )

    def test_a_reload_whose_moves_meet_an_ended_legacy_owner_reports_it_and_stops_the_replaced_instance(
        self,
        agent: SerenaAgent,
        managers: _ManagerFactory,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        root = _write_project(tmp_path / "R")
        sessions = _Sessions(agent)
        sessions.activate(_SESSION_1, root)
        (old_manager,) = managers.await_managers(root, 1)
        ended = _ended_owner("SerenaAgentSessionState[None]")
        session_owner = agent._session_owner
        _change_project_yml(agent, root, initial_prompt="changed")

        with monkeypatch.context() as patched, caplog.at_level(logging.ERROR):
            patched.setattr(agent, "_session_owner", lambda session_key: ended if session_key is None else session_owner(session_key))
            sessions.activate(_SESSION_1, root)
            assert old_manager.stopped.wait(_HANG_GUARD_SECONDS), "the replaced instance's language servers were not stopped"

        assert "were not all moved" in caplog.text


class TestActivationBindsTheCurrentInstance:
    """pg://serena/session/project/instance/currency"""

    def test_session_holding_the_replaced_instance_activates_the_root_and_gets_the_current_one(
        self, agent: SerenaAgent, managers: _ManagerFactory, tmp_path: Path
    ) -> None:
        """
        Sessions 1 and 2 hold R; R's project.yml changes, session 1 activates R and then session 2 activates R: session 2
        is bound to an instance built from the changed project.yml.
        """
        root = _write_project(tmp_path / "R")
        sessions = _Sessions(agent)
        sessions.activate(_SESSION_1, root)
        sessions.activate(_SESSION_2, root)

        _change_project_yml(agent, root, initial_prompt="changed")
        sessions.activate(_SESSION_1, root)
        sessions.activate(_SESSION_2, root)

        held = sessions.held(_SESSION_2)
        assert held is not None
        assert held.project_config.initial_prompt == "changed", (
            "session 2 is bound to an instance built from the project.yml before the change"
        )


class TestReloadDerivesToolsOfEveryMovedSession:
    """pg://serena/session/tool/derivation"""

    def test_session_moved_onto_a_read_only_instance_loses_editing_tools(
        self, agent: SerenaAgent, managers: _ManagerFactory, tmp_path: Path
    ) -> None:
        """
        Sessions 1 and 2 hold a writable R; R's project.yml becomes read_only and session 1 activates R: editing tools are
        inactive for session 2 too, whose project is now the read_only instance.
        """
        root = _write_project(tmp_path / "R")
        sessions = _Sessions(agent)
        sessions.activate(_SESSION_1, root)
        sessions.activate(_SESSION_2, root)
        assert sessions.tool_is_active(_SESSION_2, _EDITING_TOOL)

        _change_project_yml(agent, root, read_only=True)
        sessions.activate(_SESSION_1, root)

        assert not sessions.tool_is_active(_SESSION_1, _EDITING_TOOL), "session 1 kept editing tools on the read_only instance"
        assert not sessions.tool_is_active(_SESSION_2, _EDITING_TOOL), "session 2 kept the editing tools of the replaced writable instance"


class TestOneLanguageServerManagerPerRoot:
    """pg://serena/session/project/instance/uniqueness"""

    def test_new_instance_starts_its_manager_only_after_the_replaced_one_stops(
        self, agent: SerenaAgent, managers: _ManagerFactory, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """
        Session 2 holds R with a call held in flight on a gate, session 1 holds P and activates R after R's project.yml
        changed: no manager of R's new instance is built while the replaced instance's manager runs, and one is built
        once the gate is released.
        """
        root_r, root_p = _write_project(tmp_path / "R"), _write_project(tmp_path / "P")
        sessions = _Sessions(agent)
        sessions.activate(_SESSION_2, root_r)
        managers.await_managers(root_r, 1)
        sessions.activate(_SESSION_1, root_p)
        managers.await_managers(root_p, 1)
        gate = _Gate.closed()
        call_result = _issue_gated_call(agent, _SESSION_2, gate, monkeypatch)

        _change_project_yml(agent, root_r, initial_prompt="changed")
        sessions.activate(_SESSION_1, root_r)
        released_at = managers.mark()
        gate.release.set()
        assert call_result() == str(root_r)

        new_manager = managers.await_managers(root_r, 2)[1]
        assert not new_manager.overlapped, "a manager of R's new instance was built while the replaced instance's manager ran"
        assert new_manager.position > released_at, "a manager of R's new instance was built while a call held the replaced instance"

    def test_instance_of_a_second_reload_starts_its_manager_only_after_the_first_replaced_one_stops(
        self, agent: SerenaAgent, managers: _ManagerFactory, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """
        Session 2 holds R with a call held in flight on a gate, session 1 holds P, and R's project.yml changes twice, session 1
        activating R after each change: the instance of the second reload waits for the first replaced instance, whose
        manager still runs, and not only for the instance of the first reload, which never built one; no manager of R is
        built while the first one runs, and one is built once the gate is released.
        """
        root_r, root_p = _write_project(tmp_path / "R"), _write_project(tmp_path / "P")
        sessions = _Sessions(agent)
        sessions.activate(_SESSION_2, root_r)
        managers.await_managers(root_r, 1)
        sessions.activate(_SESSION_1, root_p)
        managers.await_managers(root_p, 1)
        first_instance = sessions.held(_SESSION_2)
        assert first_instance is not None
        first_instance_stopped = _WaitCountingEvent()
        first_instance._language_servers_stopped = first_instance_stopped
        gate = _Gate.closed()
        call_result = _issue_gated_call(agent, _SESSION_2, gate, monkeypatch)

        _change_project_yml(agent, root_r, initial_prompt="changed")
        sessions.activate(_SESSION_1, root_r)
        _change_project_yml(agent, root_r, initial_prompt="changed again")
        sessions.activate(_SESSION_1, root_r)

        assert first_instance_stopped.await_waiters(2), (
            "the instance of the second reload did not wait for the first replaced instance, whose manager still runs"
        )
        released_at = managers.mark()
        gate.release.set()
        assert call_result() == str(root_r)

        new_manager = managers.await_managers(root_r, 2)[1]
        assert not new_manager.overlapped, "a manager of R was built while the first replaced instance's manager ran"
        assert new_manager.position > released_at, "a manager of R was built while a call held the first replaced instance"


class TestReloadThroughTheActivationTool:
    """pg://serena/session/project/instance/shutdown, pg://serena/session/project/instance/uniqueness"""

    def test_session_reactivating_its_own_changed_project_is_not_held_up_by_its_own_call(
        self, agent: SerenaAgent, managers: _ManagerFactory, tmp_path: Path
    ) -> None:
        """
        Session 1 holds R; R's project.yml changes and session 1 calls activate_project(R) through the tool-call path,
        whose call starts holding R's instance: the call returns, the replaced instance's language servers are stopped
        and the new instance's are built.
        """
        from serena.tools.config_tools import ActivateProjectTool

        root = _write_project(tmp_path / "R")
        sessions = _Sessions(agent)
        sessions.activate(_SESSION_1, root)
        (old_manager,) = managers.await_managers(root, 1)

        _change_project_yml(agent, root, initial_prompt="changed")
        tool = ActivateProjectTool(agent)
        task = tool._issue_call(False, True, _make_mcp_ctx(forwarded_header=_SESSION_1), project=str(root))

        task.result(timeout=_HANG_GUARD_SECONDS)
        assert old_manager.stopped.is_set(), "the replaced instance kept its language servers running past the activation"
        managers.await_managers(root, 2)


class TestCursorCallAcrossAReload:
    """pg://serena/session/project/instance/shutdown, pg://serena/session/project/instance/currency"""

    def test_cursor_manager_a_call_builds_over_the_replaced_instance_does_not_hold_it(
        self, agent: SerenaAgent, managers: _ManagerFactory, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """
        Sessions 1 and 2 hold R and a cursor call of session 2 is held in flight on a gate while R's project.yml changes and
        session 1 activates R; the call then takes its cursor manager: once the call ends the replaced instance's language
        servers are stopped, the new instance's are built, and session 2 keeps no cursor manager over the replaced instance.
        """
        root = _write_project(tmp_path / "R")
        sessions = _Sessions(agent)
        sessions.activate(_SESSION_1, root)
        sessions.activate(_SESSION_2, root)
        (old_manager,) = managers.await_managers(root, 1)
        gate = _Gate.closed()
        tool = _GatedCursorTool(agent, gate)
        monkeypatch.setattr(tool, "is_active", lambda: True)
        task = tool._issue_call(False, True, _make_mcp_ctx(forwarded_header=_SESSION_2))
        gate.await_entry()

        _change_project_yml(agent, root, initial_prompt="changed")
        sessions.activate(_SESSION_1, root)
        gate.release.set()
        assert task.result(timeout=_HANG_GUARD_SECONDS) == str(root)

        assert old_manager.stopped.wait(_HANG_GUARD_SECONDS), (
            "a cursor manager the call built over the replaced instance kept its language servers running"
        )
        managers.await_managers(root, 2)
        cursor_manager = agent._cursor_managers_by_session.get(_SESSION_2)
        assert cursor_manager is None or cursor_manager.project is sessions.held(_SESSION_2), (
            "session 2 kept a cursor manager over the replaced instance"
        )


class TestReloadMovesTheSingleSlot:
    """pg://serena/session/project/instance/shutdown"""

    def test_reload_by_a_session_moves_the_single_slot_onto_the_new_instance(
        self, agent: SerenaAgent, managers: _ManagerFactory, tmp_path: Path
    ) -> None:
        """
        A caller outside any session and session 1 hold R; R's project.yml changes and session 1 activates R: the single slot
        holds the instance session 1 holds, and the replaced instance's language servers are stopped.
        """
        root = _write_project(tmp_path / "R")
        sessions = _Sessions(agent)
        agent.activate_project_from_path_or_name(str(root))
        sessions.activate(_SESSION_1, root)
        (old_manager,) = managers.await_managers(root, 1)

        _change_project_yml(agent, root, initial_prompt="changed")
        sessions.activate(_SESSION_1, root)

        assert agent._legacy_active_project is sessions.held(_SESSION_1), "the single slot was left holding the replaced instance"
        assert old_manager.stopped.wait(_HANG_GUARD_SECONDS), (
            "the replaced instance's language servers were not stopped once nothing held it"
        )


class TestCreatingAnExistingManager:
    """pg://serena/session/project/instance/uniqueness"""

    def test_instance_with_a_manager_is_handed_that_manager_again(
        self, agent: SerenaAgent, managers: _ManagerFactory, tmp_path: Path
    ) -> None:
        """An instance whose language-server manager exists is handed that manager again, and no second one is built for it."""
        root = _write_project(tmp_path / "R")
        sessions = _Sessions(agent)
        sessions.activate(_SESSION_1, root)
        (built,) = managers.await_managers(root, 1)

        assert sessions.held(_SESSION_1).create_language_server_manager() is built.manager
        assert len(managers._built_for(root)) == 1, "a second language-server manager was built for an instance that had one"


class TestActivatingAnUnknownProject:
    """sg://serena/agent/fn/activate/project/from/path/or/name, route not found"""

    def test_path_that_is_neither_registered_nor_a_directory_is_refused(self, agent: SerenaAgent, tmp_path: Path) -> None:
        """A path that names no registered project and no directory is refused with ProjectNotFoundError."""
        with pytest.raises(ProjectNotFoundError):
            agent.activate_project_from_path_or_name(str(tmp_path / "absent"))


class TestTheSingleSlotsCursorManagerHoldsItsInstance:
    """sg://serena/agent/fn/is/project/held, route legacy cursor manager"""

    def test_instance_the_single_slots_cursor_manager_alone_holds_keeps_running(
        self, agent: SerenaAgent, managers: _ManagerFactory, tmp_path: Path
    ) -> None:
        """
        Session 1 holds R and the single slot's cursor manager is built over R's instance; session 1 then activates another
        project: R's instance, which that cursor manager alone holds, keeps its language servers running.
        """
        root = _write_project(tmp_path / "R")
        other = _write_project(tmp_path / "S")
        sessions = _Sessions(agent)
        sessions.activate(_SESSION_1, root)
        (manager,) = managers.await_managers(root, 1)
        held = sessions.held(_SESSION_1)
        run_on_session_owners(agent, lambda: agent._set_legacy_cursor_manager(MagicMock(project=held)))

        sessions.activate(_SESSION_1, other)

        assert not manager.stopped.is_set(), "the language servers of the instance the single slot's cursor manager holds were stopped"


@dataclass
class _RegisteredAnew:
    """A project R whose registration was removed and registered anew while session 1 held its instance."""

    sessions: _Sessions
    root: Path
    registered: RegisteredProject
    """R's registration, removed and registered anew"""
    held: Project
    """the instance of the removed registration, which session 1 holds"""
    removed_manager: _StandInManager
    removed_owner: threading.Thread
    """the owner of the removed registration's holders"""
    arrived: Project
    """the instance of the new registration, which session 2 holds"""
    new_owner: threading.Thread
    """the owner of the new registration's holders"""


class TestARemovalIsTheRegistrationsLastOperation:
    """
    decision://serena/lock_removal/owner_lifecycle_and_config_rulings_premises, premise A: a removal with no holder ends
    the registration's owner; with holders it refuses new holds, and the last unhold releases the project and then ends
    the owner. The removal and the last unhold run on that owner, in either order.
    """

    @pytest.mark.parametrize("removal_first", [True, False], ids=["removal_then_last_unhold", "last_unhold_then_removal"])
    def test_a_removed_project_is_released_and_its_owner_ends_once_its_last_holder_leaves(
        self, agent: SerenaAgent, managers: _ManagerFactory, tmp_path: Path, removal_first: bool
    ) -> None:
        root_r, root_p = _write_project(tmp_path / "R"), _write_project(tmp_path / "P")
        sessions = _Sessions(agent)
        sessions.activate(_SESSION_1, root_r)
        (manager,) = managers.await_managers(root_r, 1)
        held = sessions.held(_SESSION_1)
        assert held is not None
        owner = held.holders_owner.run(threading.current_thread)

        if removal_first:
            agent.serena_config.remove_project(held.project_name)
            assert owner.is_alive(), "the owner of a removed project ended while a session still held it"
            assert not manager.stopped.is_set(), "a removal stopped the servers of a project a session still held"
            sessions.activate(_SESSION_1, root_p)
        else:
            sessions.activate(_SESSION_1, root_p)
            agent.serena_config.remove_project(held.project_name)

        assert manager.stopped.wait(_GATE_TIMEOUT), "the removed project was not released once its last holder left"
        owner.join(_GATE_TIMEOUT)
        assert not owner.is_alive(), "the owner of a removed project outlived its last holder"

    def test_a_removed_project_still_held_takes_no_new_hold(self, agent: SerenaAgent, managers: _ManagerFactory, tmp_path: Path) -> None:
        root = _write_project(tmp_path / "R")
        sessions = _Sessions(agent)
        sessions.activate(_SESSION_1, root)
        managers.await_managers(root, 1)
        held = sessions.held(_SESSION_1)
        assert held is not None

        owner = held.holders_owner.run(threading.current_thread)
        agent.serena_config.remove_project(held.project_name)
        owner_taken(held.holders_owner)

        # a new hold of the removed instance, which every slot takes, is refused
        with pytest.raises(RuntimeError, match="removed from Serena's configuration"):
            agent._post_slot_hold(_SESSION_2, held)

        # the last holder leaves, so the removed registration's owner ends within the test rather than after its end
        sessions.activate(_SESSION_1, _write_project(tmp_path / "P"))
        owner.join(_GATE_TIMEOUT)
        assert not owner.is_alive(), "the owner of a removed project outlived its last holder"

    @pytest.fixture
    def registered_anew(self, agent: SerenaAgent, managers: _ManagerFactory, tmp_path: Path) -> _RegisteredAnew:
        """:return: R, whose instance session 1 holds, removed and registered anew, and then activated by session 2"""
        root = _write_project(tmp_path / "R")
        sessions = _Sessions(agent)
        sessions.activate(_SESSION_1, root)
        (removed_manager,) = managers.await_managers(root, 1)
        held = sessions.held(_SESSION_1)
        assert held is not None
        registered = agent.serena_config.get_registered_project(held.project_name)
        assert registered is not None
        removed_owner = held.holders_owner.run(threading.current_thread)

        agent.serena_config.remove_registered_project(registered)
        agent.serena_config.add_registered_project(registered)
        sessions.activate(_SESSION_2, root)
        arrived = sessions.held(_SESSION_2)
        assert arrived is not None, "a project registered anew was not activated for a new session"
        new_owner = arrived.holders_owner.run(threading.current_thread)
        return _RegisteredAnew(sessions, root, registered, held, removed_manager, removed_owner, arrived, new_owner)

    def test_a_project_registered_anew_while_its_removed_registration_is_held_takes_a_new_hold(
        self, registered_anew: _RegisteredAnew
    ) -> None:
        r = registered_anew

        assert r.arrived is not r.held, "a session arriving after the registration anew got the instance the removed one holds"
        assert r.sessions.held(_SESSION_1) is r.held, "the registration anew moved the session holding the removed one"
        assert not r.removed_manager.stopped.is_set(), "the servers of an instance still held stopped at the registration anew"

    def test_the_last_holder_of_a_removed_registration_ends_its_own_owner_and_not_that_of_its_new_one(
        self, managers: _ManagerFactory, tmp_path: Path, registered_anew: _RegisteredAnew
    ) -> None:
        r = registered_anew

        # the removed registration's last holder leaves: its servers stop, its owner ends, and the new instance's start
        r.sessions.activate(_SESSION_1, _write_project(tmp_path / "P"))

        assert r.removed_manager.stopped.wait(_GATE_TIMEOUT), "the held instance's servers did not stop at its last release"
        r.removed_owner.join(_GATE_TIMEOUT)
        assert not r.removed_owner.is_alive(), "the owner of a removed registration outlived its last holder"
        new_manager = managers.await_managers(r.root, 2)[1]
        assert not new_manager.overlapped, "the new instance's servers started before the held instance's had stopped"
        assert r.new_owner.is_alive(), "the last holder of a removed registration ended the owner of its new one"
        assert not new_manager.stopped.is_set(), "the servers of the new registration's held instance were stopped"

    def test_the_last_holder_of_a_registration_removed_anew_ends_its_owner(
        self, agent: SerenaAgent, managers: _ManagerFactory, tmp_path: Path, registered_anew: _RegisteredAnew
    ) -> None:
        r = registered_anew
        root_p = _write_project(tmp_path / "P")
        r.sessions.activate(_SESSION_1, root_p)
        new_manager = managers.await_managers(r.root, 2)[1]

        # the new registration's last holder leaves after its removal
        agent.serena_config.remove_registered_project(r.registered)
        assert r.registered.owner is not None
        owner_taken(r.registered.owner)
        r.sessions.activate(_SESSION_2, root_p)

        assert new_manager.stopped.wait(_GATE_TIMEOUT), "the new instance was not released once its last holder left"
        r.new_owner.join(_GATE_TIMEOUT)
        assert not r.new_owner.is_alive(), "the owner of a registration removed anew outlived its last holder"


class TestARegistrationHasOneOwnerOfItsHolders:
    """decision://serena/lock_removal/residue_rulings_207_208, the owners of a project's holders"""

    def test_a_held_replacement_does_not_block_the_stop_of_the_instance_it_replaced(
        self, agent: SerenaAgent, managers: _ManagerFactory, tmp_path: Path
    ) -> None:
        """
        decision://serena/lock_removal/e_registration_owns_per_instance_holds: the holds are counted per instance, so the
        replaced instance is released once nothing holds it, though the session holds the replacement of the same
        registration, and the replacement's manager, which waits on that release, is built.
        """
        root = _write_project(tmp_path / "R")
        sessions = _Sessions(agent)
        sessions.activate(_SESSION_1, root)
        (replaced_manager,) = managers.await_managers(root, 1)

        _change_project_yml(agent, root, initial_prompt="changed")
        sessions.activate(_SESSION_1, root)

        replacement_manager = managers.await_managers(root, 2)[1]
        assert replaced_manager.stopped.is_set(), "the replaced instance kept running while only its replacement was held"
        assert not replacement_manager.stopped.is_set()

    @pytest.fixture
    def reloaded(self, agent: SerenaAgent, managers: _ManagerFactory, tmp_path: Path) -> tuple[_Sessions, Path, Project, Project]:
        """:return: the sessions of a project R, its root, the instance session 1 held first and the one a reload replaced it with"""
        root = _write_project(tmp_path / "R")
        sessions = _Sessions(agent)
        sessions.activate(_SESSION_1, root)
        first = sessions.held(_SESSION_1)
        assert first is not None
        _change_project_yml(agent, root, initial_prompt="changed")
        sessions.activate(_SESSION_1, root)
        replacement = sessions.held(_SESSION_1)
        managers.await_managers(root, 2)
        assert replacement is not None and replacement is not first
        return sessions, root, first, replacement

    def test_a_replacement_shares_the_owner_of_the_instance_it_replaced(self, reloaded: tuple[_Sessions, Path, Project, Project]) -> None:
        """R is reloaded: the reload keeps the owner of R's holders."""
        _, _, first, replacement = reloaded

        assert replacement.holders_owner is first.holders_owner

    def test_a_root_registered_again_gets_an_owner_of_its_own(
        self, agent: SerenaAgent, managers: _ManagerFactory, reloaded: tuple[_Sessions, Path, Project, Project]
    ) -> None:
        """R is reloaded, then removed and registered again: the new registration has an owner of its own."""
        sessions, root, first, replacement = reloaded

        agent.serena_config.remove_project(replacement.project_name)
        owner_taken(replacement.holders_owner)
        sessions.activate(_SESSION_2, root)
        managers.await_managers(root, 3)

        registered_again = sessions.held(_SESSION_2)
        assert registered_again is not None
        assert registered_again.holders_owner is not first.holders_owner


class TestTheAgentsShutdownStopsWhatItsActivationsStart:
    """pg://serena/session/project/instance/shutdown"""

    @pytest.fixture
    def held_start(self, agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch) -> tuple[threading.Event, list[threading.Event]]:
        """:return: an event set once an activation, held until the backend shuts down, reaches its start; and the starts decided"""
        reached, proceed, decided, starts = threading.Event(), threading.Event(), threading.Event(), list[threading.Event]()
        wait_for_replaced_project = Project.wait_for_replaced_project

        def held_wait(project: Project) -> None:
            reached.set()
            proceed.wait(_HANG_GUARD_SECONDS)
            wait_for_replaced_project(project)

        def observed_decision(project: Project, initialised: threading.Event) -> None:
            starts.append(initialised)
            SerenaAgent._start_language_backend_if_held(agent, project, initialised)
            decided.set()

        def decide_while_shutting_down(backend: LSPLanguageBackend, project: Project, timeout: float) -> None:
            proceed.set()
            assert decided.wait(_HANG_GUARD_SECONDS), "the activation never decided on the start of R's language servers"

        monkeypatch.setattr(Project, "wait_for_replaced_project", held_wait)
        monkeypatch.setattr(agent, "_start_language_backend_if_held", observed_decision)
        monkeypatch.setattr(LSPLanguageBackend, "shutdown_active_project", decide_while_shutting_down)
        return reached, starts

    def test_a_start_decided_while_the_project_shuts_down_ends(
        self, agent: SerenaAgent, tmp_path: Path, held_start: tuple[threading.Event, list[threading.Event]]
    ) -> None:
        """
        Session 1 activates R, whose activation is held back before it decides to start R's language servers until R's
        language backend is shutting down; the start is then decided while R is shut down, and it ends.
        """
        reached, starts = held_start
        _Sessions(agent).activate(_SESSION_1, _write_project(tmp_path / "R"))
        assert reached.wait(_HANG_GUARD_SECONDS), "the activation of R never got to its start of R's language servers"

        agent.on_shutdown(timeout=1)

        (initialised,) = starts
        assert initialised.wait(_HANG_GUARD_SECONDS), "the start of R's language servers never ended"

    def test_a_start_decided_while_the_project_shuts_down_leaves_every_manager_it_builds_stopped(
        self, agent: SerenaAgent, managers: _ManagerFactory, tmp_path: Path, held_start: tuple[threading.Event, list[threading.Event]]
    ) -> None:
        """
        Session 1 activates R, whose start of R's language servers is decided while R's language backend shuts down: once
        the start has ended and the agent's shutdown has returned, every manager built for R is stopped.
        """
        reached, starts = held_start
        root = _write_project(tmp_path / "R")
        _Sessions(agent).activate(_SESSION_1, root)
        assert reached.wait(_HANG_GUARD_SECONDS), "the activation of R never got to its start of R's language servers"

        agent.on_shutdown(timeout=1)

        (initialised,) = starts
        assert initialised.wait(_HANG_GUARD_SECONDS), "the start of R's language servers never ended"
        running = [m for m in managers.built_for(root) if not m.stopped.is_set()]
        assert not running, "a manager of R whose start was decided during R's shutdown was left running"


def _end_on_a_live_owner(agent: SerenaAgent, session: str) -> None:
    """Ends the session on a live owner of its own, so that its holders drop and the registrations they hold can end."""
    agent._session_owners.pop(session, None)
    agent._session_owner(session)
    agent.evict_pipe_session(session)


class TestReloadAndShutdownAcrossSessionOwners:
    """pg://serena/session/project/instance/shutdown"""

    def test_a_reload_starts_no_owner_for_a_holding_session_that_has_none(
        self, agent: SerenaAgent, managers: _ManagerFactory, tmp_path: Path
    ) -> None:
        """
        Sessions 1 and 2 hold R, and session 2's owner is gone while its holders remain; R's project.yml changes and session 1
        activates R: the reload moves nothing onto an owner of session 2, so session 2 gets no owner.

        Pops and retires session 2's owner directly because no public call reaches the state: a session's end empties its
        slot, releases its hold and forgets its owner in one piece of that owner's work, so no session holds a project
        without an owner. The test guards the defensive path for that state.
        """
        root = _write_project(tmp_path / "R")
        sessions = _Sessions(agent)
        sessions.activate(_SESSION_1, root)
        sessions.activate(_SESSION_2, root)
        agent._session_owners.pop(_SESSION_2).retire()
        try:
            _change_project_yml(agent, root, initial_prompt="changed")
            sessions.activate(_SESSION_1, root)

            assert _SESSION_2 not in agent._session_owners, "the reload started an owner for a session that had none"
        finally:
            _end_on_a_live_owner(agent, _SESSION_2)

    def test_a_reload_that_meets_an_ended_owner_a_holding_session_still_maps_reports_it(
        self, agent: SerenaAgent, managers: _ManagerFactory, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """
        Sessions 1 and 2 hold R, and session 2's owner has ended while the agent still maps it (a state no public call
        reaches, so the owner is retired directly); R's project.yml changes and session 1 activates R: the activation
        completes, and the move of R's holders, once it reaches session 2, reports its owner as ended.
        """
        root = _write_project(tmp_path / "R")
        sessions = _Sessions(agent)
        sessions.activate(_SESSION_1, root)
        sessions.activate(_SESSION_2, root)
        agent._session_owners[_SESSION_2].retire()
        try:
            _change_project_yml(agent, root, initial_prompt="changed")
            replaced = agent._active_projects_by_session[_SESSION_1]

            sessions.activate(_SESSION_1, root)
            replaced.holders_owner.run(lambda: None)
            agent._session_owners[_SESSION_1].run(lambda: None)

            assert f"The holders of session {_SESSION_2} were not moved" in caplog.text
        finally:
            _end_on_a_live_owner(agent, _SESSION_2)

    def test_a_claude_session_ending_after_the_agents_shutdown_evicts_nothing(
        self, agent: SerenaAgent, managers: _ManagerFactory, tmp_path: Path
    ) -> None:
        """A Claude Code session activates R and the agent shuts down; that session's end then evicts no slot."""
        root = _write_project(tmp_path / "R")
        _Sessions(agent).activate("session/claude-id", root)

        agent.on_shutdown(timeout=0.1)

        assert agent.evict_claude_session("claude-id") == []


class TestTheAgentFixtureShutsDownOverStandInManagers:
    """decision://serena/lock_removal/reload_agent_fixture_depends_on_managers"""

    def test_a_project_the_agent_activates_as_its_fixture_shuts_it_down_gets_a_stand_in_manager(
        self, agent: SerenaAgent, managers: _ManagerFactory, tmp_path: Path
    ) -> None:
        """
        The agent fixture's shutdown first has session 1 activate R: R's manager is a stand-in, so the stand-ins are still
        in force when the fixture shuts the agent down. The check runs in the fixture's teardown and fails it there.
        """
        root = _write_project(tmp_path / "R")
        shut_down = agent.on_shutdown

        def activate_then_shut_down(timeout: float = 2.0, ending_process: bool = False) -> None:
            try:
                _Sessions(agent).activate(_SESSION_1, root)
                managers.await_managers(root, 1)
            finally:
                shut_down(timeout=timeout, ending_process=ending_process)

        agent.on_shutdown = activate_then_shut_down  # type: ignore[method-assign]

        assert managers.built_for(root) == [], "R's manager was built before the agent's shutdown"


def test_an_unchanged_malformed_project_yml_is_read_once_over_repeated_activations(
    agent: SerenaAgent, managers: _ManagerFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _write_project(tmp_path / "R")
    sessions = _Sessions(agent)
    sessions.activate(_SESSION_1, root)
    (root / SERENA_MANAGED_DIR_NAME / ProjectConfig.SERENA_PROJECT_FILE).write_text("project_name: [unclosed\n")
    # settled past the timestamp granularity: a file modified within it is read again, since an edit meanwhile may not show
    aged = time.time_ns() - 10 * 1_000_000_000
    for path in (root / SERENA_MANAGED_DIR_NAME).iterdir():
        os.utime(path, ns=(aged, aged))
    loads: list[Path] = []
    load = ProjectConfig.load
    monkeypatch.setattr(ProjectConfig, "load", staticmethod(lambda *args, **kwargs: (loads.append(args[0]), load(*args, **kwargs))[1]))

    sessions.activate(_SESSION_1, root)
    sessions.activate(_SESSION_1, root)

    assert len(loads) == 1


def test_a_project_yml_changed_after_unchanged_activations_is_in_effect_at_the_next_activation(
    agent: SerenaAgent, managers: _ManagerFactory, tmp_path: Path
) -> None:
    root = _write_project(tmp_path / "R")
    sessions = _Sessions(agent)
    sessions.activate(_SESSION_1, root)
    sessions.activate(_SESSION_1, root)

    _change_project_yml(agent, root, read_only=True)
    sessions.activate(_SESSION_1, root)

    project = sessions.held(_SESSION_1)
    assert project is not None
    assert project.project_config.read_only

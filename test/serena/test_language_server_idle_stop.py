"""tests of the idle stop of a project's language servers by :class:`SerenaAgent`.

a project on which no tool call has run for ``language_server_idle_timeout`` seconds, and on which no call is in flight,
has its language servers stopped while its sessions keep holding it; the next call that asks for a server gets it
restarted. The idle stop runs on a thread of the agent, so the tests wait for it with a bounded poll.
"""

from __future__ import annotations

import contextvars
import logging
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from serena.agent import _SESSION_KEY_VAR, SerenaAgent, _IdleDeadlines
from serena.config.serena_config import ProjectConfig, SerenaConfig
from serena.language_backend import BuiltinLanguageBackend
from serena.ls_manager import LanguageServerFactory, LanguageServerManager
from serena.project import Project
from serena.tools.tools_base import Tool, ToolMarkerDoesNotRequireActiveProject
from solidlsp import SolidLanguageServer
from solidlsp.ls_config import LanguageServerId
from solidlsp.util.serial_executor import SerialExecutor
from test.serena.ends import registered_with_test
from test.serena.test_tool_call_session_queue import _activated, _ForwardedMcpContext, _Gate

_IDLE_TIMEOUT = 0.2
"""the idle timeout, in seconds, of the agents whose idle stop the tests observe"""

_WAIT = 5.0
"""the seconds a test waits for the idle stop before failing; a bound on a hang, never the ordering under test"""

_QUIET = 1.0
"""the seconds a test lets pass to observe that no idle stop happens"""

_HELD = 0.2
"""the seconds a test lets pass to observe that a wait for a stop under way stays held"""


class _RunningStateLanguageServerFactory(LanguageServerFactory):
    """
    A factory double that records each server it creates; each server is a mock that runs until it is stopped. While
    :attr:`stop_gate` is set, a stop of a server holds on that gate before the server stops running.
    """

    def __init__(self) -> None:
        # the base constructor is not invoked: a factory that creates mock servers needs none of its fields
        self.created: list[MagicMock] = []
        self.stop_gate: _Gate | None = None

    def create_language_server(self, language: LanguageServerId) -> SolidLanguageServer:  # type: ignore[override]
        server = MagicMock(spec=SolidLanguageServer)
        server.ls_id = language
        server.is_running.return_value = True
        server.is_ignored_path.return_value = False

        def stop(*arguments: Any, **keyword_arguments: Any) -> None:
            if self.stop_gate is not None:
                self.stop_gate.hold()
            server.is_running.return_value = False

        server.stop.side_effect = stop
        self.created.append(server)
        return server


class _ServerProbeTool(Tool, ToolMarkerDoesNotRequireActiveProject):
    """A tool whose call asks the active project's language server manager for a server and records the server it got."""

    def __init__(self, agent: SerenaAgent) -> None:
        super().__init__(agent)
        self.obtained: list[SolidLanguageServer] = []

    def apply(self) -> str:
        """
        Asks the active project's manager for the server of a Python file.

        :return: a fixed marker
        """
        self.obtained.append(self.project.get_language_server_manager_or_raise().get_language_server("main.py"))
        return "obtained"


class _ActivatingServerProbeTool(_ServerProbeTool):
    """A tool whose call activates a given project and then asks its language server manager for a server."""

    def __init__(self, agent: SerenaAgent, project: Project) -> None:
        super().__init__(agent)
        self._project_to_activate = project

    def apply(self) -> str:
        """
        Activates the project, then asks its manager for the server of a Python file.

        :return: a fixed marker
        """
        self.agent._activate_project(self._project_to_activate, update_active_modes=False, update_active_tools=False)
        return super().apply()


class _ActivatingGatedProbeTool(Tool, ToolMarkerDoesNotRequireActiveProject):
    """A tool whose call activates a given project and then holds on a gate until the test releases it."""

    def __init__(self, agent: SerenaAgent, project: Project, gate: _Gate) -> None:
        super().__init__(agent)
        self._project_to_activate = project
        self._gate = gate

    def apply(self) -> str:
        """
        Activates the project, then holds on the gate.

        :return: a fixed marker, once released
        """
        self.agent._activate_project(self._project_to_activate, update_active_modes=False, update_active_tools=False)
        self._gate.hold()
        return "released"


def _agent(idle_timeout: float) -> SerenaAgent:
    """
    :param idle_timeout: the agent's language-server idle timeout, in seconds
    :return: a minimal agent with that idle timeout
    """
    return SerenaAgent(
        serena_config=SerenaConfig(
            gui_log_window=False, web_dashboard=False, log_level=logging.ERROR, language_server_idle_timeout=idle_timeout
        )
    )


@pytest.fixture
def idle_agent() -> Iterator[SerenaAgent]:
    agent = _agent(_IDLE_TIMEOUT)
    yield agent
    agent.on_shutdown(timeout=0.1)


@pytest.fixture
def factory() -> _RunningStateLanguageServerFactory:
    return _RunningStateLanguageServerFactory()


def _project(agent: SerenaAgent, root: Path, factory: LanguageServerFactory) -> Project:
    """
    :return: a project over ``root``, bound to no slot, with a real language-server manager over ``factory``, registered
        and shut down with the test
    """
    root.mkdir()
    project_config = ProjectConfig(
        project_name=root.name, language_servers=[LanguageServerId.PYTHON], language_backend=BuiltinLanguageBackend.LSP.get_instance()
    )
    project = Project(project_root=str(root), project_config=project_config, serena_config=agent.serena_config)
    project.language_server_manager = LanguageServerManager.from_languages([LanguageServerId.PYTHON], factory, project=None)
    # an instance of no registration may not be held: registered in a registry of its own, ended with the test
    return registered_with_test(project)


def _bind_project(agent: SerenaAgent, root: Path, factory: LanguageServerFactory, session_key: str | None = "session-1") -> Project:
    """
    Binds a project over ``root``, with a real language-server manager over ``factory``, as the active project of a
    session, as an activation by that session does.

    :param session_key: the session whose active project the project becomes; None binds it to the legacy slot, as an
        activation outside any session does
    :return: the bound project
    """
    project = _project(agent, root, factory)

    def run() -> None:
        if session_key is not None:
            _SESSION_KEY_VAR.set(session_key)
        agent._activate_project(project, update_active_modes=False, update_active_tools=False)

    contextvars.copy_context().run(run)
    return project


def _stop_and_wait(agent: SerenaAgent, project: Project) -> None:
    """
    Begins the idle stop of the project's servers and waits for it to end, as a call taking the project up waits for it.
    """
    agent._language_server_idle_stop._stop(project)
    agent._language_server_idle_stop.wait_for_stop(project)


def _eventually(condition: Callable[[], bool]) -> bool:
    """
    :param condition: the condition to wait for
    :return: whether the condition held within :data:`_WAIT` seconds
    """
    deadline = time.monotonic() + _WAIT
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return condition()


def test_the_servers_of_a_project_no_call_has_used_for_the_idle_timeout_are_stopped_and_the_project_stays_held(
    idle_agent: SerenaAgent, factory: _RunningStateLanguageServerFactory, tmp_path: Path
) -> None:
    project = _bind_project(idle_agent, tmp_path / "project", factory)
    manager = project.language_server_manager
    (server,) = factory.created

    assert _eventually(lambda: server.stop.called)
    assert project.language_server_manager is manager
    assert idle_agent._active_projects_by_session["session-1"] is project


def _assert_a_held_call_activating_a_project_keeps_its_servers_running(
    agent: SerenaAgent, factory: _RunningStateLanguageServerFactory, root: Path, monkeypatch: pytest.MonkeyPatch, mcp_ctx: Any
) -> None:
    """
    Asserts that a call which activates a project and is then held for :data:`_QUIET` seconds, past the idle timeout,
    leaves the project's server running. The call binds the project itself, so it holds the project from the instant
    the project is bound.

    :param mcp_ctx: the context the call is issued with; None issues it outside any session
    """
    project = _project(agent, root, factory)
    (server,) = factory.created
    gate = _Gate()
    held = _activated(_ActivatingGatedProbeTool(agent, project, gate), monkeypatch)
    results: list[str] = []
    call = threading.Thread(target=lambda: results.append(held.apply_ex(mcp_ctx=mcp_ctx)))
    call.start()
    try:
        assert gate.entered.wait(_WAIT)

        time.sleep(_QUIET)

        server.stop.assert_not_called()
    finally:
        gate.release.set()
        call.join(_WAIT)
    assert results == ["released"]


def test_a_call_in_flight_on_a_project_keeps_its_servers_running_past_the_idle_timeout(
    idle_agent: SerenaAgent, factory: _RunningStateLanguageServerFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _assert_a_held_call_activating_a_project_keeps_its_servers_running(
        idle_agent, factory, tmp_path / "project", monkeypatch, _ForwardedMcpContext.for_session("session-1")
    )


def test_a_call_after_an_idle_stop_gets_a_restarted_server(
    idle_agent: SerenaAgent, factory: _RunningStateLanguageServerFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _bind_project(idle_agent, tmp_path / "project", factory)
    (server,) = factory.created
    assert _eventually(lambda: server.stop.called)
    probe = _activated(_ServerProbeTool(idle_agent), monkeypatch)

    result = probe.apply_ex(mcp_ctx=_ForwardedMcpContext.for_session("session-1"))

    assert result == "obtained", result
    (restarted,) = probe.obtained
    assert restarted.is_running()
    assert factory.created == [server, restarted]


def test_a_call_taking_up_a_project_during_its_idle_stop_gets_a_running_server(
    idle_agent: SerenaAgent, factory: _RunningStateLanguageServerFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A call of the session that takes the project up while the idle stop is stopping its server gets a server that is
    still running once the stop has finished.
    """
    stop_gate = _Gate()
    factory.stop_gate = stop_gate
    _bind_project(idle_agent, tmp_path / "project", factory)
    probe = _activated(_ServerProbeTool(idle_agent), monkeypatch)
    results: list[str] = []
    call = threading.Thread(target=lambda: results.append(probe.apply_ex(mcp_ctx=_ForwardedMcpContext.for_session("session-1"))))
    try:
        assert stop_gate.entered.wait(_WAIT)
        call.start()
        time.sleep(_IDLE_TIMEOUT)
    finally:
        stop_gate.release.set()
    call.join(_WAIT)
    stopped = factory.created[0]
    assert _eventually(lambda: not stopped.is_running())

    assert results == ["obtained"]
    (obtained,) = probe.obtained
    assert obtained.is_running()


def test_a_call_activating_a_project_during_its_idle_stop_gets_a_running_server(
    idle_agent: SerenaAgent, factory: _RunningStateLanguageServerFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A call of another session that activates the project while the idle stop is stopping its server gets a server that
    is still running once the stop has finished.
    """
    stop_gate = _Gate()
    factory.stop_gate = stop_gate
    project = _bind_project(idle_agent, tmp_path / "project", factory)
    probe = _activated(_ActivatingServerProbeTool(idle_agent, project), monkeypatch)
    results: list[str] = []
    call = threading.Thread(target=lambda: results.append(probe.apply_ex(mcp_ctx=_ForwardedMcpContext.for_session("session-2"))))
    try:
        assert stop_gate.entered.wait(_WAIT)
        call.start()
        time.sleep(_IDLE_TIMEOUT)
    finally:
        stop_gate.release.set()
    call.join(_WAIT)
    stopped = factory.created[0]
    assert _eventually(lambda: not stopped.is_running())

    assert results == ["obtained"]
    (obtained,) = probe.obtained
    assert obtained.is_running()


def test_an_agent_with_no_idle_project_runs_no_idle_stop_thread() -> None:
    # decision://serena/lock_removal/audit_bed0b499_rulings, R1: a project's own deadline, no timer walking the projects
    threads_before = set(threading.enumerate())
    agent = _agent(_IDLE_TIMEOUT)
    try:
        started = [
            thread for thread in threading.enumerate() if thread not in threads_before and thread.name == "LanguageServerIdleDeadlines"
        ]
        assert started == []
    finally:
        agent.on_shutdown(timeout=0.1)


def test_a_call_outside_any_session_keeps_the_servers_of_the_legacy_slots_project_running_past_the_idle_timeout(
    idle_agent: SerenaAgent, factory: _RunningStateLanguageServerFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _assert_a_held_call_activating_a_project_keeps_its_servers_running(idle_agent, factory, tmp_path / "project", monkeypatch, None)


@pytest.fixture
def agent_idle_at_once() -> Iterator[SerenaAgent]:
    """:return: an agent with no idle-stop thread, to whose idle stop every project counts as idle since its last use"""
    agent = _agent(0)
    yield agent
    agent.on_shutdown(timeout=0.1)


@pytest.fixture
def agent_idle_after_an_hour() -> Iterator[SerenaAgent]:
    """:return: an agent whose idle stop counts a project as idle an hour after its last use"""
    agent = _agent(3600)
    yield agent
    agent.on_shutdown(timeout=0.1)


class TestIdleStopOfOneProject:
    """the stop, by an agent's idle stop, of the language servers of one project it found idle"""

    def test_the_stop_stops_the_projects_servers_and_keeps_its_manager(
        self, agent_idle_at_once: SerenaAgent, factory: _RunningStateLanguageServerFactory, tmp_path: Path
    ) -> None:
        project = _bind_project(agent_idle_at_once, tmp_path / "project", factory)
        manager = project.language_server_manager
        (server,) = factory.created

        _stop_and_wait(agent_idle_at_once, project)

        server.stop.assert_called_once()
        assert not server.is_running()
        assert project.language_server_manager is manager

    def test_a_stop_whose_servers_fail_to_stop_ends_and_logs_the_failure(
        self,
        agent_idle_at_once: SerenaAgent,
        factory: _RunningStateLanguageServerFactory,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        project = _bind_project(agent_idle_at_once, tmp_path / "project", factory)
        (server,) = factory.created
        server.stop.side_effect = OSError(24, "Too many open files")

        try:
            with caplog.at_level(logging.WARNING, logger="serena.agent"):
                _stop_and_wait(agent_idle_at_once, project)
        finally:
            # the agent's shutdown stops the server again; it then stops without failing
            server.stop.side_effect = None

        assert any("Error stopping the language servers of project" in record.getMessage() for record in caplog.records)
        # a call taking the project up afterwards is not held back by the ended stop
        call_hold = agent_idle_at_once._pin_session_project_for_call("session-1")
        assert call_hold.project is project
        agent_idle_at_once._unpin_project_for_call(call_hold)

    def test_the_stop_of_a_project_whose_manager_work_has_ended_ends_and_lets_later_waits_go_on(
        self, agent_idle_at_once: SerenaAgent, factory: _RunningStateLanguageServerFactory, tmp_path: Path
    ) -> None:
        project = _bind_project(agent_idle_at_once, tmp_path / "project", factory)
        idle_stop = agent_idle_at_once._language_server_idle_stop
        # the project's shutdown ends the work on its language server manager, which the stop is then posted to
        project.shutdown(timeout=0.1)

        stop = threading.Thread(target=idle_stop._stop, args=(project,), daemon=True)
        stop.start()
        stop.join(timeout=_WAIT)
        waiter = threading.Thread(target=idle_stop.wait_for_stop, args=(project,), daemon=True)
        waiter.start()
        waiter.join(timeout=_WAIT)

        assert not stop.is_alive(), "the stop waited for work its project's ended owner never runs"
        assert not waiter.is_alive(), "a call taking the project up waited for a stop that never ends"

    def test_the_stop_of_a_project_without_a_manager_ends_at_once(
        self, agent_idle_at_once: SerenaAgent, factory: _RunningStateLanguageServerFactory, tmp_path: Path
    ) -> None:
        # a project without a manager, bound to the session's slot without an activation, so no manager is started for it
        project = _project(agent_idle_at_once, tmp_path / "project", factory)
        project.language_server_manager = None

        def bind() -> None:
            _SESSION_KEY_VAR.set("session-1")
            agent_idle_at_once._active_project = project

        contextvars.copy_context().run(bind)

        agent_idle_at_once._language_server_idle_stop._stop(project)
        # the project's manager is back before the call, so the call takes the project up with no activation, which would
        # start a real language server in the background that nothing waits for
        project.language_server_manager = LanguageServerManager.from_languages([LanguageServerId.PYTHON], factory, project=None)

        # a call taking the project up afterwards is not held back by the ended stop
        call_hold = agent_idle_at_once._pin_session_project_for_call("session-1")
        assert call_hold.project is project
        agent_idle_at_once._unpin_project_for_call(call_hold)

    def test_a_call_in_flight_on_the_project_keeps_its_servers_running(
        self, agent_idle_at_once: SerenaAgent, factory: _RunningStateLanguageServerFactory, tmp_path: Path
    ) -> None:
        project = _bind_project(agent_idle_at_once, tmp_path / "project", factory)
        (server,) = factory.created
        call_hold = agent_idle_at_once._pin_session_project_for_call("session-1")
        try:
            agent_idle_at_once._language_server_idle_stop._stop(project)

            assert server.is_running()
            manager = project.language_server_manager
            assert manager is not None and manager.get_language_server("main.py") is server
        finally:
            agent_idle_at_once._unpin_project_for_call(call_hold)

    def test_a_project_used_within_the_idle_timeout_keeps_its_servers_running(
        self, agent_idle_after_an_hour: SerenaAgent, factory: _RunningStateLanguageServerFactory, tmp_path: Path
    ) -> None:
        project = _bind_project(agent_idle_after_an_hour, tmp_path / "project", factory)
        (server,) = factory.created

        agent_idle_after_an_hour._language_server_idle_stop._stop(project)

        assert server.is_running()
        manager = project.language_server_manager
        assert manager is not None and manager.get_language_server("main.py") is server

    @staticmethod
    def _waiter_for_the_stop(idle_stop: Any, project: Project, stop_gate: _Gate) -> tuple[threading.Thread, list[bool]]:
        """
        :return: an unstarted thread that waits for the project's stop, and the list it appends to, once its wait ends,
            whether the servers' stop had been let go
        """
        stop_released_at_wait_end: list[bool] = []

        def wait() -> None:
            idle_stop.wait_for_stop(project)
            stop_released_at_wait_end.append(stop_gate.release.is_set())

        return threading.Thread(target=wait, daemon=True), stop_released_at_wait_end

    def test_a_deadline_refused_for_a_call_in_flight_during_a_stop_keeps_later_calls_waiting_for_that_stop(
        self, agent_idle_at_once: SerenaAgent, factory: _RunningStateLanguageServerFactory, tmp_path: Path
    ) -> None:
        project = _bind_project(agent_idle_at_once, tmp_path / "project", factory)
        idle_stop = agent_idle_at_once._language_server_idle_stop
        stop_gate = _Gate()
        factory.stop_gate = stop_gate
        waiter, stop_released_at_wait_end = self._waiter_for_the_stop(idle_stop, project, stop_gate)
        try:
            idle_stop._stop(project)
            assert stop_gate.entered.wait(_WAIT)
            project.holders_owner.run(lambda: idle_stop.begin_call(project))
            # a second deadline fires while the stop is under way and the call is in flight
            idle_stop._stop(project)
            waiter.start()
            waiter.join(_HELD)
        finally:
            stop_gate.release.set()
            factory.stop_gate = None
        waiter.join(_WAIT)
        project.holders_owner.run(lambda: idle_stop.end_call(project))

        assert stop_released_at_wait_end == [True], "a wait for the stop under way ended before its servers' stop did"

    def test_a_deadline_firing_during_a_stop_starts_no_second_stop(
        self, agent_idle_at_once: SerenaAgent, factory: _RunningStateLanguageServerFactory, tmp_path: Path
    ) -> None:
        project = _bind_project(agent_idle_at_once, tmp_path / "project", factory)
        (server,) = factory.created
        idle_stop = agent_idle_at_once._language_server_idle_stop
        stop_gate = _Gate()
        factory.stop_gate = stop_gate
        try:
            idle_stop._stop(project)
            assert stop_gate.entered.wait(_WAIT)
            # a second deadline fires while the stop is under way
            idle_stop._stop(project)
        finally:
            stop_gate.release.set()
            factory.stop_gate = None
        # the manager's work runs in order, so this runs after every stop begun above
        drained = threading.Event()
        project.post_language_server_manager_work(drained.set)

        assert drained.wait(_WAIT)
        server.stop.assert_called_once()

    def test_a_stop_ending_while_another_stop_is_under_way_leaves_that_stop_under_way(
        self, agent_idle_at_once: SerenaAgent, factory: _RunningStateLanguageServerFactory, tmp_path: Path
    ) -> None:
        project = _bind_project(agent_idle_at_once, tmp_path / "project", factory)
        idle_stop = agent_idle_at_once._language_server_idle_stop
        ended, under_way = threading.Event(), threading.Event()
        project.holders_owner.run(lambda: idle_stop._stopping.__setitem__(id(project), under_way))
        try:
            idle_stop._end_stop(project, ended)

            # the holders owner runs its work in order, so this runs after the ended stop's withdrawal
            assert project.holders_owner.run(lambda: idle_stop._stopping.get(id(project))) is under_way
            assert ended.is_set() and not under_way.is_set()
        finally:
            project.holders_owner.run(lambda: idle_stop._stopping.pop(id(project), None))
            under_way.set()


class _ProjectWhoseHoldersOwnerHasEnded:
    """A project double whose holders owner has ended, so that every decision submitted to it fails."""

    project_name = "ended-project"

    class _EndedOwner:
        def run(self, work: Callable[[], object]) -> object:
            raise RuntimeError("the holders owner has ended")

        def post(self, work: Callable[[], None], on_ended: Callable[[SerialExecutor.Ended], None]) -> None:
            on_ended(SerialExecutor.Ended("the holders owner has ended"))

    holders_owner = _EndedOwner()


class TestIdleDeadlines:
    """
    The idle deadlines of the watched projects, held by one thread: arming and cancelling a deadline starts no thread, and
    each deadline in effect fires once at its due time. That a deadline did not fire is shown by the order of the firings,
    against a deadline armed after it, which falls due after it.
    """

    _TIMEOUT = 0.05
    """the seconds after its arming at which each deadline the tests watch falls due"""

    @pytest.fixture
    def fired(self) -> list[Any]:
        return []

    @pytest.fixture
    def deadlines(self, fired: list[Any]) -> Iterator[_IdleDeadlines]:
        deadlines = _IdleDeadlines(self._TIMEOUT, fired.append)
        yield deadlines
        deadlines.shutdown()
        if deadlines._thread.is_alive():
            deadlines._thread.join(_WAIT)
        assert not deadlines._thread.is_alive(), "the thread of the deadlines outlived their shutdown"

    @staticmethod
    def _threads() -> list[threading.Thread]:
        return [thread for thread in threading.enumerate() if thread.name == "LanguageServerIdleDeadlines"]

    def test_deadlines_armed_and_cancelled_many_times_run_on_one_thread(self, deadlines: _IdleDeadlines) -> None:
        projects: list[Any] = [object(), object()]
        before = self._threads()

        for _ in range(20):
            for project in projects:
                deadlines.arm(project)
                deadlines.cancel(project)

        assert [thread for thread in self._threads() if thread not in before] == [deadlines._thread]

    def test_a_cancel_before_any_deadline_is_armed_starts_no_thread(self, deadlines: _IdleDeadlines) -> None:
        deadlines.cancel(cast(Any, object()))

        assert not deadlines._thread.is_alive()
        assert deadlines._messages.empty(), "a cancel of a deadline never armed was queued for a thread that never starts"

    def test_a_deadline_armed_anew_fires_once_at_its_last_due_time(self, deadlines: _IdleDeadlines, fired: list[Any]) -> None:
        project: Any = object()
        sentinel: Any = object()
        deadlines.arm(project)
        deadlines.arm(sentinel)

        deadlines.arm(project)

        assert _eventually(lambda: len(fired) == 2)
        assert fired == [sentinel, project], "the deadline fired at the time its arming anew superseded"
        last: Any = object()
        deadlines.arm(last)
        assert _eventually(lambda: last in fired)
        assert fired == [sentinel, project, last], "the deadline fired more than once"

    def test_a_deadline_armed_anew_many_times_fires_once(self, deadlines: _IdleDeadlines, fired: list[Any]) -> None:
        project: Any = object()
        sentinel: Any = object()

        for _ in range(200):
            deadlines.arm(project)
        deadlines.arm(sentinel)

        assert _eventually(lambda: sentinel in fired)
        assert fired == [project, sentinel]

    def test_a_cancelled_deadline_never_fires_and_another_projects_does(self, deadlines: _IdleDeadlines, fired: list[Any]) -> None:
        cancelled: Any = object()
        kept: Any = object()
        deadlines.arm(cancelled)
        deadlines.arm(kept)

        deadlines.cancel(cancelled)

        assert _eventually(lambda: kept in fired)
        assert fired == [kept], "the cancelled deadline, due before the kept one, fired"

    @staticmethod
    def _failing_first_start(monkeypatch: pytest.MonkeyPatch) -> list[threading.Thread]:
        """
        Makes the first start of the deadlines' thread raise, as it does when the process can start no more threads.

        :return: the threads whose start raised
        """
        failed: list[threading.Thread] = []
        start = threading.Thread.start

        def failing_first(thread: threading.Thread) -> None:
            if thread.name == "LanguageServerIdleDeadlines" and not failed:
                failed.append(thread)
                raise RuntimeError("can't start new thread")
            start(thread)

        monkeypatch.setattr(threading.Thread, "start", failing_first)
        return failed

    def test_a_deadline_armed_when_the_thread_could_not_start_fires_once_a_later_arming_starts_it(
        self, deadlines: _IdleDeadlines, fired: list[Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        failed = self._failing_first_start(monkeypatch)
        first: Any = object()
        second: Any = object()

        deadlines.arm(first)
        deadlines.arm(second)

        assert len(failed) == 1
        assert _eventually(lambda: len(fired) == 2)
        assert fired == [first, second]

    def test_a_cancel_after_an_arming_whose_thread_could_not_start_withdraws_its_deadline(
        self, deadlines: _IdleDeadlines, fired: list[Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._failing_first_start(monkeypatch)
        cancelled: Any = object()
        kept: Any = object()
        deadlines.arm(cancelled)

        deadlines.cancel(cancelled)
        deadlines.arm(kept)

        assert _eventually(lambda: kept in fired)
        assert fired == [kept], "the deadline cancelled while no thread ran fired"

    def test_deadlines_fire_in_the_order_they_were_armed(self, deadlines: _IdleDeadlines, fired: list[Any]) -> None:
        sooner: Any = object()
        later: Any = object()

        deadlines.arm(sooner)
        deadlines.arm(later)

        assert _eventually(lambda: len(fired) == 2)
        assert fired == [sooner, later]

    def test_a_deadline_due_after_the_shutdown_never_fires(self, deadlines: _IdleDeadlines, fired: list[Any]) -> None:
        deadlines.arm(cast(Any, object()))

        deadlines.shutdown()
        deadlines._thread.join(_WAIT)

        # the thread that alone fires the deadlines has ended
        assert not deadlines._thread.is_alive()
        assert fired == []


class TestIdleDeadlineOfOneProject:
    """the expiry of one project's idle deadline, which runs on the thread of the deadlines"""

    def test_a_deadline_expiring_after_the_shutdown_stops_no_server(
        self, agent_idle_at_once: SerenaAgent, factory: _RunningStateLanguageServerFactory, tmp_path: Path
    ) -> None:
        project = _bind_project(agent_idle_at_once, tmp_path / "project", factory)
        (server,) = factory.created
        idle_stop = agent_idle_at_once._language_server_idle_stop
        idle_stop.shutdown()

        idle_stop._expire(project)

        server.stop.assert_not_called()

    def test_a_deadline_whose_stop_fails_logs_the_failure_and_does_not_raise(
        self, agent_idle_at_once: SerenaAgent, caplog: pytest.LogCaptureFixture
    ) -> None:
        project: Any = _ProjectWhoseHoldersOwnerHasEnded()

        with caplog.at_level(logging.ERROR, logger="serena.agent"):
            agent_idle_at_once._language_server_idle_stop._expire(project)

        assert any(
            "Error stopping the language servers of idle project 'ended-project'" in record.getMessage() for record in caplog.records
        )


def test_a_call_after_the_idle_stop_of_its_project_gets_a_restarted_server_from_the_same_manager(
    agent_idle_at_once: SerenaAgent, factory: _RunningStateLanguageServerFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _bind_project(agent_idle_at_once, tmp_path / "project", factory)
    manager = project.language_server_manager
    (server,) = factory.created
    _stop_and_wait(agent_idle_at_once, project)
    assert not server.is_running()
    probe = _activated(_ServerProbeTool(agent_idle_at_once), monkeypatch)

    result = probe.apply_ex(mcp_ctx=_ForwardedMcpContext.for_session("session-1"))

    assert result == "obtained", result
    (restarted,) = probe.obtained
    assert restarted.is_running()
    assert factory.created == [server, restarted]
    assert project.language_server_manager is manager
    assert list(manager.iter_language_servers()) == [restarted]


def test_an_idle_timeout_of_zero_stops_no_server(factory: _RunningStateLanguageServerFactory, tmp_path: Path) -> None:
    agent = _agent(0)
    try:
        _bind_project(agent, tmp_path / "project", factory)
        (server,) = factory.created

        time.sleep(_QUIET)

        server.stop.assert_not_called()
    finally:
        agent.on_shutdown(timeout=0.1)

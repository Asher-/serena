"""
Tests of the tool-call task queue: the calls of each session run on a queue of that session's own, so a call of one
session is never delayed by a running task of another, and a call that exceeds its deadline is answered with a typed
timeout state naming the tool and the deadline while the next call of its session still runs.

Ordering is fixed by gates, never by the clock: a held call waits on its gate's ``release`` until the test sets it,
and every assertion about what was answered first is made while that gate is still unreleased. A deadline appears
only as the subject under test (the timeout cases) or as the bound on how long a failing run waits for an answer
that the fix makes immediate.
"""

from __future__ import annotations

import asyncio
import contextvars
import errno
import logging
import os
import signal
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar
from unittest.mock import MagicMock

import pytest

from serena.agent import _SESSION_KEY_VAR, SerenaAgent
from serena.config.serena_config import ProjectConfig, ProjectRegistry, RegisteredProject, SerenaConfig
from serena.ls_manager import LanguageServerManager
from serena.mcp import SerenaMCPFactory
from serena.project import Project
from serena.task_executor import TaskExecutor
from serena.tools.config_tools import ActivateProjectTool
from serena.tools.cursor_tools import CursorFindTool
from serena.tools.file_tools import StatTool
from serena.tools.tools_base import Tool, ToolCallError, ToolMarkerDoesNotRequireActiveProject
from solidlsp.ls_config import LanguageServerId
from solidlsp.util.serial_executor import SerialExecutor
from test.serena.ends import config_closed_with_test, end_with_test
from test.serena.session_owners import run_on_session_owners
from test.serena.test_language_server_retention import _CountingLanguageServerFactory

TTool = TypeVar("TTool", bound=Tool)


@dataclass
class _Gate:
    """
    A pair of events fixing the order of a held call: ``entered`` is set once the call's body runs, and the body then
    waits on ``release`` until the test sets it.
    """

    entered: threading.Event = field(default_factory=threading.Event)
    release: threading.Event = field(default_factory=threading.Event)

    def hold(self) -> None:
        """Signals that the held body runs, then waits until the test releases it."""
        self.entered.set()
        self.release.wait()


@dataclass
class _ForwardedRequest:
    """The inbound HTTP request double carrying the multiplexer's forwarded headers."""

    headers: dict[str, str]


@dataclass
class _ForwardedRequestContext:
    """The FastMCP request-context double through which ``Tool.apply_ex`` reads the forwarded headers."""

    request: _ForwardedRequest


@dataclass
class _ForwardedMcpContext:
    """
    An ``mcp_ctx`` double for a call the multiplexer forwards on behalf of one client session: its
    ``X-Forwarded-Mcp-Session-Id`` is the session key ``Tool.apply_ex`` derives.
    """

    request_context: _ForwardedRequestContext
    session: Any = None

    @classmethod
    def for_session(cls, session_id: str) -> _ForwardedMcpContext:
        """
        :param session_id: the forwarded client session id
        :return: the context of a call forwarded on behalf of that session
        """
        return cls(_ForwardedRequestContext(_ForwardedRequest({"x-forwarded-mcp-session-id": session_id})))


class _OutsideRequestMcpContext:
    """
    An ``mcp_ctx`` double for a call made outside any request, as FastMCP's ``Context`` is when no request is in
    flight: reading its request context or its session raises, so no session key can be derived for the call.
    """

    @property
    def request_context(self) -> Any:
        raise ValueError("Context is not available outside of a request")

    @property
    def session(self) -> Any:
        raise ValueError("Context is not available outside of a request")


_ZERO_CROSSOVER_REFUSAL = "Error: RuntimeError - Internal error: MCP call is in flight but _SESSION_KEY_VAR is unset."
"""The error state of an MCP call refused because no session is bound to it (``SerenaAgent.issue_task``)."""


class _GatedProbeTool(Tool, ToolMarkerDoesNotRequireActiveProject):
    """A tool whose call holds on a gate until the test releases it."""

    def __init__(self, agent: SerenaAgent, gate: _Gate) -> None:
        super().__init__(agent)
        self._gate = gate

    def apply(self) -> str:
        """
        Holds on the gate.

        :return: a fixed marker, once released
        """
        self._gate.hold()
        return "released"


class _ImmediateProbeTool(Tool, ToolMarkerDoesNotRequireActiveProject):
    """A tool whose call completes at once."""

    def apply(self) -> str:
        """
        Completes at once.

        :return: a fixed marker
        """
        return "ran"


class _FailingProbeTool(Tool, ToolMarkerDoesNotRequireActiveProject):
    """A tool whose call raises."""

    def apply(self) -> str:
        """
        Raises at once.

        :return: nothing; the call raises a ``ValueError``
        """
        raise ValueError("boom")


class _DaemonWideQueueProbeTool(Tool, ToolMarkerDoesNotRequireActiveProject):
    """A tool whose call reports the tasks the agent's daemon-wide executor is running."""

    def apply(self) -> str:
        """
        Reads the daemon-wide executor's running tasks from inside the call.

        :return: the names of those tasks, comma-separated
        """
        return ",".join(task.name for task in self.agent._task_executor.get_current_tasks())


class _ActivatingProbeTool(Tool, ToolMarkerDoesNotRequireActiveProject):
    """
    A tool whose call activates a project for its session, as the self-heal does, and then waits for the project's
    language server manager, as the read path of the healed tool's body does.
    """

    def __init__(self, agent: SerenaAgent, project: Project) -> None:
        super().__init__(agent)
        self._project = project

    def apply(self) -> str:
        """
        Activates the project and waits for its language server manager.

        :return: a fixed marker, once the language server manager is ready
        """
        self.agent.activate_project_from_path_or_name(
            self._project.project_name, update_active_modes=False, update_active_tools=False, record_explicit=False
        )
        self._project.get_language_server_manager_or_raise()
        return "language server ready"


class _LanguageAddingProbeTool(Tool, ToolMarkerDoesNotRequireActiveProject):
    """A tool whose call adds a language to the active project of its session."""

    def apply(self) -> str:
        """
        Adds TypeScript to the active project.

        :return: a fixed marker, once the addition has returned
        """
        self.agent.add_language_server(LanguageServerId.TYPESCRIPT)
        return "added"


class _LanguageRemovingProbeTool(Tool, ToolMarkerDoesNotRequireActiveProject):
    """A tool whose call removes a language from the active project of its session and reports whether the removal ran."""

    def __init__(self, agent: SerenaAgent, removals: list[LanguageServerId]) -> None:
        """
        :param agent: the agent
        :param removals: the languages the active project has removed, in removal order
        """
        super().__init__(agent)
        self._removals = removals

    def apply(self) -> str:
        """
        Removes Python from the active project, then reads the removals made so far, still inside the call.

        :return: ``removed`` if the removal ran before ``remove_language_server`` returned, ``pending`` otherwise
        """
        self.agent.remove_language_server(LanguageServerId.PYTHON)
        return "removed" if self._removals == [LanguageServerId.PYTHON] else "pending"


class _GatedLanguageServer:
    """A language-server double whose symbol-tree request holds on a gate, as a server that never answers does."""

    def __init__(self, gate: _Gate) -> None:
        self._gate = gate

    def request_full_symbol_tree(self, within_relative_path: str | None = None, named: str | None = None) -> list:
        self._gate.hold()
        return []


class _SingleLanguageServerManager:
    """A language-server-manager double serving one language server."""

    def __init__(self, language_server: object) -> None:
        self._language_server = language_server

    def iter_language_servers(self) -> Iterator[object]:
        yield self._language_server

    def save_all_caches(self) -> None:
        pass

    def stop_all(self, save_cache: bool = False, timeout: float = 2.0) -> None:
        pass

    def close(self, save_cache: bool = False, timeout: float = 2.0) -> None:
        pass


@dataclass
class _IssueSignal:
    """
    A signal that a given number of tasks have been issued through an agent's ``issue_task``: a task issued on a
    session's queue behind a held task of that session is queued, not running, once the signal is set.
    """

    count: int
    issued: threading.Event = field(default_factory=threading.Event)
    _issued_count: int = 0

    def install(self, agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch) -> None:
        """
        Replaces the agent's ``issue_task`` by one that issues the task and then counts it.

        :param agent: the agent whose issued tasks to count
        :param monkeypatch: the fixture that restores the agent's ``issue_task`` at teardown
        """
        issue_task = agent.issue_task

        def issue_task_and_count(*args: Any, **kwargs: Any) -> Any:
            task = issue_task(*args, **kwargs)
            self._issued_count += 1
            if self._issued_count == self.count:
                self.issued.set()
            return task

        monkeypatch.setattr(agent, "issue_task", issue_task_and_count)


@pytest.fixture
def agent(monkeypatch: pytest.MonkeyPatch) -> Iterator[SerenaAgent]:
    """A minimal agent with no active project, whose tool-usage recording is disabled."""
    a = SerenaAgent(serena_config=config_closed_with_test(SerenaConfig(gui_log_window=False, web_dashboard=False)))
    monkeypatch.setattr(a, "record_tool_usage", lambda *args, **kwargs: None)
    yield a
    a.on_shutdown(timeout=0.5)


@pytest.fixture
def gate() -> Iterator[_Gate]:
    """A gate released at teardown: a held task's thread is not a daemon thread, so an unreleased one would keep the test process alive."""
    g = _Gate()
    yield g
    g.release.set()


def _activated(tool: TTool, monkeypatch: pytest.MonkeyPatch) -> TTool:
    """Marks the tool active, so its call runs its body rather than answering with the not-active error."""
    monkeypatch.setattr(tool, "is_active", lambda: True)
    return tool


def _project(root: Path, agent: SerenaAgent) -> Project:
    """
    :param root: the project root
    :param agent: the agent whose configuration the project uses
    :return: a project over the root, with no language server manager started
    """
    project = Project(
        project_root=str(root),
        project_config=ProjectConfig(project_name=root.name, language_servers=[LanguageServerId.PYTHON]),
        serena_config=agent.serena_config,
    )
    # registered in a registry of its own, which persists nothing: an instance of no registration may not be held
    registry = ProjectRegistry()
    registry.register(RegisteredProject.from_project_instance(project))
    end_with_test(registry.close)
    return project


def _registered_project(root: Path, agent: SerenaAgent) -> Project:
    """
    :param root: the project root
    :param agent: the agent with whose configuration the project is registered under its name
    :return: a project over the root, with no language server manager started, which an activation by its name
        activates
    """
    project = Project(
        project_root=str(root),
        project_config=ProjectConfig(project_name=root.name, language_servers=[LanguageServerId.PYTHON]),
        serena_config=agent.serena_config,
    )
    agent.serena_config.projects.register(RegisteredProject.from_project_instance(project))
    return project


def _bind_project(agent: SerenaAgent, session_id: str, root: Path) -> Project:
    """
    Binds a project over the root as the active project of the session, as an activation by that session does: on the
    session's own owner, which the agent's shutdown empties the session's slot on.
    """
    project = _project(root, agent)
    run_on_session_owners(agent, lambda: None)
    agent._session_owner(session_id).run(lambda: agent._set_session_slot(session_id, project))
    return project


def test_a_call_of_one_session_is_answered_while_a_task_of_another_session_is_held(
    agent: SerenaAgent, gate: _Gate, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    While a call of session A holds on its gate, ``stat`` for session B is answered from B's own queue. The failing
    shape is one queue shared by every session: B's task waits behind A's held task and B is answered with a timeout.
    The calls are made through ``Tool.apply_ex`` on threads, as the pipe transport makes them.
    """
    agent.serena_config.tool_timeout = 10.0
    held = _activated(_GatedProbeTool(agent, gate), monkeypatch)
    stat = _activated(StatTool(agent), monkeypatch)
    (tmp_path / "probe.txt").write_text("probe\n", encoding="utf-8")
    _bind_project(agent, "session-b", tmp_path)

    held_results: list[str] = []
    held_call = threading.Thread(target=lambda: held_results.append(held.apply_ex(mcp_ctx=_ForwardedMcpContext.for_session("session-a"))))
    held_call.start()
    gate.entered.wait()

    stat_result = stat.apply_ex(relative_path="probe.txt", mcp_ctx=_ForwardedMcpContext.for_session("session-b"))
    released_before_stat_answered = gate.release.is_set()
    gate.release.set()
    held_call.join()

    assert not released_before_stat_answered
    assert stat_result.startswith("probe.txt: file"), stat_result
    assert held_results == ["released"]


def test_an_mcp_call_of_one_session_is_answered_while_a_task_of_another_session_is_held(
    agent: SerenaAgent, gate: _Gate, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    The same ordering through the MCP tools the server registers, on one event loop, as the streamable-HTTP transport
    runs them. Besides the shared queue, the failing shape includes a tool function that blocks the event loop while
    it waits, so that no request of any other session is served until the held call is answered.
    """
    agent.serena_config.tool_timeout = 10.0
    held = SerenaMCPFactory.make_mcp_tool(_activated(_GatedProbeTool(agent, gate), monkeypatch))
    stat = SerenaMCPFactory.make_mcp_tool(_activated(StatTool(agent), monkeypatch))
    (tmp_path / "probe.txt").write_text("probe\n", encoding="utf-8")
    _bind_project(agent, "session-b", tmp_path)

    async def scenario() -> tuple[str, bool, str]:
        held_call = asyncio.create_task(held.run({}, context=_ForwardedMcpContext.for_session("session-a")))
        await asyncio.to_thread(gate.entered.wait)
        stat_result = await stat.run({"relative_path": "probe.txt"}, context=_ForwardedMcpContext.for_session("session-b"))
        released_before_stat_answered = gate.release.is_set()
        gate.release.set()
        return stat_result, released_before_stat_answered, await held_call

    stat_result, released_before_stat_answered, held_result = asyncio.run(scenario())

    assert not released_before_stat_answered
    assert stat_result.startswith("probe.txt: file"), stat_result
    assert held_result == "released"


def test_a_call_past_its_deadline_returns_the_typed_timeout_and_the_next_call_of_its_session_runs(
    agent: SerenaAgent, gate: _Gate, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A call of session A that holds on its gate past the deadline is answered with the typed timeout state naming the
    tool and the deadline, and the next call of session A runs to completion while the first is still held: the
    abandoned task no longer occupies the session's queue.
    """
    held = _activated(_GatedProbeTool(agent, gate), monkeypatch)
    immediate = _activated(_ImmediateProbeTool(agent), monkeypatch)
    session_a = _ForwardedMcpContext.for_session("session-a")

    agent.serena_config.tool_timeout = 2.0
    timed_out = held.apply_ex(mcp_ctx=session_a)
    held_at_deadline = gate.entered.is_set() and not gate.release.is_set()

    agent.serena_config.tool_timeout = 10.0
    next_result = immediate.apply_ex(mcp_ctx=session_a)
    released_before_next_answered = gate.release.is_set()

    assert held_at_deadline
    assert timed_out == "Error: tool 'gated_probe' timed out: it did not complete within its deadline of 2 s."
    assert next_result == "ran"
    assert not released_before_next_answered


def test_an_mcp_call_past_its_deadline_returns_the_typed_timeout_and_the_next_call_of_its_session_runs(
    agent: SerenaAgent, gate: _Gate, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    The same deadline through the MCP tools on one event loop: the held call is answered with the typed timeout state
    while its gate is still held, and the next call of its session is answered on the same loop.
    """
    held = SerenaMCPFactory.make_mcp_tool(_activated(_GatedProbeTool(agent, gate), monkeypatch))
    immediate = SerenaMCPFactory.make_mcp_tool(_activated(_ImmediateProbeTool(agent), monkeypatch))

    async def scenario() -> tuple[str, bool, str, bool]:
        agent.serena_config.tool_timeout = 2.0
        timed_out = await held.run({}, context=_ForwardedMcpContext.for_session("session-a"))
        held_at_deadline = gate.entered.is_set() and not gate.release.is_set()
        agent.serena_config.tool_timeout = 10.0
        next_result = await immediate.run({}, context=_ForwardedMcpContext.for_session("session-a"))
        return timed_out, held_at_deadline, next_result, gate.release.is_set()

    timed_out, held_at_deadline, next_result, released_before_next_answered = asyncio.run(scenario())

    assert held_at_deadline
    assert timed_out == "Error: tool 'gated_probe' timed out: it did not complete within its deadline of 2 s."
    assert next_result == "ran"
    assert not released_before_next_answered


def test_cursor_find_without_a_relative_path_returns_the_typed_timeout_while_the_language_server_is_held(
    agent: SerenaAgent, gate: _Gate, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    ``cursor_find`` within the project's root directory asks every language server for its full symbol tree. Against a language
    server that never answers, the call is answered at the deadline with the typed timeout state, not with an untyped
    ``TimeoutError`` that names neither the tool nor the deadline.
    """
    project = _bind_project(agent, "session-a", tmp_path)
    project.language_server_manager = _SingleLanguageServerManager(_GatedLanguageServer(gate))  # type: ignore[assignment]
    find = _activated(CursorFindTool(agent), monkeypatch)

    agent.serena_config.tool_timeout = 5.0
    result = find.apply_ex(
        name_path_pattern="anything",
        because="to observe the deadline",
        relative_path=".",
        mcp_ctx=_ForwardedMcpContext.for_session("session-a"),
    )

    assert gate.entered.is_set() and not gate.release.is_set()
    assert result == "Error: tool 'cursor_find' timed out: it did not complete within its deadline of 5 s."


def test_an_activation_within_a_session_call_does_not_queue_language_server_startup_behind_that_call(
    agent: SerenaAgent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    An activation made inside a call of session A (``activate_project``, or the self-heal before a tool body) starts
    the project's language server manager without queueing it behind that call, so a call whose read path waits for
    the manager is answered before its deadline. Queued on the session's own queue, the start would wait for the very
    call that waits for it, and the call would be answered with a timeout.
    """
    project = _registered_project(tmp_path, agent)
    monkeypatch.setattr(LanguageServerManager, "from_languages", staticmethod(lambda *args: MagicMock(spec=LanguageServerManager)))
    activating = _activated(_ActivatingProbeTool(agent, project), monkeypatch)

    agent.serena_config.tool_timeout = 10.0
    result = activating.apply_ex(mcp_ctx=_ForwardedMcpContext.for_session("session-a"))

    assert result == "language server ready"


def test_an_activation_outside_any_session_queues_language_server_startup_on_the_daemon_wide_queue(
    agent: SerenaAgent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    An activation made outside any session (the CLI, the dashboard, a startup activation) starts the project's
    language server manager as a task of the daemon-wide queue; only an activation inside a call of a session starts it
    on a thread of its own. The name of the thread the start runs on tells the two apart.
    """
    project = _registered_project(tmp_path, agent)
    started_on: list[str] = []
    wait_for_replaced_project = project.wait_for_replaced_project

    def record_start() -> None:  # the start is issued from the thread of the task that runs it
        started_on.append(threading.current_thread().name)
        wait_for_replaced_project()

    monkeypatch.setattr(LanguageServerManager, "from_languages", staticmethod(lambda *args: MagicMock(spec=LanguageServerManager)))
    monkeypatch.setattr(project, "wait_for_replaced_project", record_start)
    agent.activate_project_from_path_or_name(
        project.project_name, update_active_modes=False, update_active_tools=False, record_explicit=False
    )
    project.get_language_server_manager_or_raise()

    assert len(started_on) == 1 and started_on[0].endswith(":init_project_services"), started_on


def test_an_mcp_call_with_no_derivable_session_is_refused_rather_than_run_on_the_daemon_wide_queue(
    agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    An MCP call whose session key cannot be derived is answered with the zero-crossover refusal, raised when the call
    is issued, rather than run on the daemon-wide queue that the calls of every session would share.
    """
    agent.serena_config.tool_timeout = 10.0
    immediate = _activated(_ImmediateProbeTool(agent), monkeypatch)

    result = immediate.apply_ex(mcp_ctx=_OutsideRequestMcpContext())

    assert result.startswith(_ZERO_CROSSOVER_REFUSAL), result


def test_an_awaited_mcp_call_with_no_derivable_session_is_refused_rather_than_run_on_the_daemon_wide_queue(
    agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same refusal through ``Tool.apply_ex_async``."""
    agent.serena_config.tool_timeout = 10.0
    immediate = _activated(_ImmediateProbeTool(agent), monkeypatch)

    result = asyncio.run(immediate.apply_ex_async(mcp_ctx=_OutsideRequestMcpContext()))

    assert result.startswith(_ZERO_CROSSOVER_REFUSAL), result


def test_a_call_outside_any_session_is_issued_on_the_daemon_wide_queue(agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    A call made outside any session, as the CLI and the dashboard make it (no ``mcp_ctx`` and no pipe session), binds
    neither the session key nor the MCP marker in the context it is issued from, so it runs on the daemon-wide queue and
    no queue of a session is created for it. The daemon-wide executor records its running task before starting it, so
    the call's own body observes itself there.
    """
    agent.serena_config.tool_timeout = 10.0
    probe = _activated(_DaemonWideQueueProbeTool(agent), monkeypatch)

    result = probe.apply_ex()

    assert result.endswith(":_DaemonWideQueueProbeTool"), result
    assert agent._task_executors_by_session == {}


def test_the_cache_save_after_a_call_starts_no_server_in_place_of_one_found_not_running(
    agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    After every call, the tool saves the caches of the active language-server manager. A server of that manager found
    not running is skipped by that save, not replaced, so a call does not start a language server.
    """
    agent.serena_config.tool_timeout = 10.0
    factory = _CountingLanguageServerFactory()
    manager = LanguageServerManager.from_languages([LanguageServerId.PYTHON], factory, project=None)
    held = factory.created[0]
    held.is_running.return_value = False
    monkeypatch.setattr(agent, "get_language_server_manager", lambda: manager)
    probe = _activated(_DaemonWideQueueProbeTool(agent), monkeypatch)

    probe.apply_ex()
    # the save runs as a task queued behind the call: a task queued after the call runs once it has
    agent.issue_task(lambda: None).result()

    assert factory.created == [held]
    held.save_cache.assert_not_called()


def test_a_queued_call_of_an_evicted_session_is_answered_with_the_cancellation(
    agent: SerenaAgent, gate: _Gate, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A call of session A queued behind A's held call is answered with the cancellation error state once session A is
    evicted, which shuts down A's queue and cancels the tasks still queued on it, while the held call is still held:
    the queued call does not wait out its deadline. The calls are made through ``Tool.apply_ex`` on threads.
    """
    agent.serena_config.tool_timeout = 10.0
    held = _activated(_GatedProbeTool(agent, gate), monkeypatch)
    queued = _activated(_ImmediateProbeTool(agent), monkeypatch)
    issue_signal = _IssueSignal(count=2)
    issue_signal.install(agent, monkeypatch)
    session_a = _ForwardedMcpContext.for_session("session-a")

    held_results: list[str] = []
    held_call = threading.Thread(target=lambda: held_results.append(held.apply_ex(mcp_ctx=session_a)))
    held_call.start()
    gate.entered.wait()
    queued_results: list[str] = []
    queued_call = threading.Thread(target=lambda: queued_results.append(queued.apply_ex(mcp_ctx=session_a)))
    queued_call.start()
    issue_signal.issued.wait()

    agent._evict_session_state("session-a")
    queued_call.join()
    released_before_queued_answered = gate.release.is_set()
    gate.release.set()
    held_call.join()

    assert not released_before_queued_answered
    assert queued_results == ["Error: CancelledError - "]
    assert held_results == ["released"]


def test_an_awaited_call_queued_for_an_evicted_session_is_answered_with_the_cancellation(
    agent: SerenaAgent, gate: _Gate, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    The same eviction through ``Tool.apply_ex_async`` on one event loop. The cancellation of the queued task's future
    reaches the loop as the loop's own ``CancelledError``; the failing shape lets it escape the call as though the
    request itself had been cancelled, so the call is never answered.
    """
    agent.serena_config.tool_timeout = 10.0
    held = _activated(_GatedProbeTool(agent, gate), monkeypatch)
    queued = _activated(_ImmediateProbeTool(agent), monkeypatch)
    issue_signal = _IssueSignal(count=2)
    issue_signal.install(agent, monkeypatch)

    async def scenario() -> tuple[str, bool, str]:
        held_call = asyncio.create_task(held.apply_ex_async(mcp_ctx=_ForwardedMcpContext.for_session("session-a")))
        await asyncio.to_thread(gate.entered.wait)
        queued_call = asyncio.create_task(queued.apply_ex_async(mcp_ctx=_ForwardedMcpContext.for_session("session-a")))
        await asyncio.to_thread(issue_signal.issued.wait)
        agent._evict_session_state("session-a")
        queued_result = await queued_call
        released_before_queued_answered = gate.release.is_set()
        gate.release.set()
        return queued_result, released_before_queued_answered, await held_call

    queued_result, released_before_queued_answered, held_result = asyncio.run(scenario())

    assert not released_before_queued_answered
    assert queued_result == "Error: CancelledError - "
    assert held_result == "released"


def test_an_awaited_call_whose_request_is_cancelled_propagates_the_cancellation_and_frees_its_session_queue(
    agent: SerenaAgent, gate: _Gate, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A call awaited through ``Tool.apply_ex_async`` whose request is cancelled while its task holds on the gate passes
    the cancellation on to the request rather than answering it, and cancels its task, so the next call of its session
    runs while the first is still held.
    """
    agent.serena_config.tool_timeout = 10.0
    held = _activated(_GatedProbeTool(agent, gate), monkeypatch)
    immediate = _activated(_ImmediateProbeTool(agent), monkeypatch)

    async def scenario() -> tuple[bool, str, bool]:
        held_call = asyncio.create_task(held.apply_ex_async(mcp_ctx=_ForwardedMcpContext.for_session("session-a")))
        await asyncio.to_thread(gate.entered.wait)
        held_call.cancel()
        await asyncio.wait([held_call])
        next_result = await immediate.apply_ex_async(mcp_ctx=_ForwardedMcpContext.for_session("session-a"))
        return held_call.cancelled(), next_result, gate.release.is_set()

    request_cancelled, next_result, released_before_next_answered = asyncio.run(scenario())

    assert request_cancelled
    assert next_result == "ran"
    assert not released_before_next_answered


def test_an_awaited_call_whose_task_raises_is_answered_with_the_error_state(agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    A call awaited through ``Tool.apply_ex_async`` with ``catch_exceptions=False``, whose tool raises, is answered with
    the error state naming the exception the call's task completed with.
    """
    agent.serena_config.tool_timeout = 10.0
    failing = _activated(_FailingProbeTool(agent), monkeypatch)

    result = asyncio.run(failing.apply_ex_async(catch_exceptions=False, mcp_ctx=_ForwardedMcpContext.for_session("session-a")))

    assert result == "Error: ValueError - boom"


def test_an_awaited_call_whose_task_raises_a_tool_call_error_passes_it_on_when_exceptions_are_not_caught(
    agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A call awaited through ``Tool.apply_ex_async`` with ``catch_exceptions=False``, whose tool raises a ``ToolCallError``,
    raises that error to the awaiting request rather than answering it.
    """
    agent.serena_config.tool_timeout = 10.0
    refusal = ToolCallError("Error: refused")
    refusing = _activated(_RaisingProbeTool(agent, refusal), monkeypatch)

    with pytest.raises(ToolCallError) as raised:
        asyncio.run(refusing.apply_ex_async(catch_exceptions=False, mcp_ctx=_ForwardedMcpContext.for_session("session-a")))

    assert raised.value.get_error_message() == "Error: refused"


def test_a_call_whose_task_raises_a_tool_call_error_passes_it_on_when_exceptions_are_not_caught(
    agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A call through ``Tool.apply_ex`` with ``catch_exceptions=False``, whose tool raises a ``ToolCallError``, raises that error
    to the caller rather than answering it.
    """
    agent.serena_config.tool_timeout = 10.0
    refusal = ToolCallError("Error: refused")
    refusing = _activated(_RaisingProbeTool(agent, refusal), monkeypatch)

    with pytest.raises(ToolCallError) as raised:
        refusing.apply_ex(catch_exceptions=False, mcp_ctx=_ForwardedMcpContext.for_session("session-a"))

    assert raised.value.get_error_message() == "Error: refused"


def test_a_call_abandoned_at_its_deadline_is_answered_with_the_timeout_unless_its_task_completed_in_the_meantime(
    agent: SerenaAgent,
) -> None:
    """
    ``Tool._timeout_result`` abandons a call whose task has not completed: it cancels the task's future, which frees
    the session's queue, and answers with the typed timeout state. A task that completed between the deadline passing
    and its abandonment cannot be cancelled, and the call is answered with the outcome it completed with: its result,
    or the error state of its exception. The race is fixed by completing the future before the abandonment, never by a
    clock.
    """
    tool = _ImmediateProbeTool(agent)
    pending: TaskExecutor.Task[str] = TaskExecutor.Task(lambda: "unused", name="pending")
    returned: TaskExecutor.Task[str] = TaskExecutor.Task(lambda: "unused", name="returned")
    returned.future.set_result("ran")
    raised: TaskExecutor.Task[str] = TaskExecutor.Task(lambda: "unused", name="raised")
    raised.future.set_exception(ValueError("boom"))

    abandoned = tool._timeout_result(pending, 2.0)

    assert abandoned == "Error: tool 'immediate_probe' timed out: it did not complete within its deadline of 2 s."
    assert pending.future.cancelled()
    assert tool._timeout_result(returned, 2.0) == "ran"
    assert tool._timeout_result(raised, 2.0) == "Error: ValueError - boom"


def _hold_first_activation(agent: SerenaAgent, gate: _Gate, monkeypatch: pytest.MonkeyPatch, held_step: str) -> threading.Event:
    """
    Holds the named step of the first activation on the gate.

    :return: set once the activation of the project ``first`` has ended
    """
    step, activate_project = getattr(agent, held_step), agent.activate_project_from_path_or_name
    ended = threading.Event()

    def hold_first(*args: Any) -> None:
        if not gate.entered.is_set():
            gate.hold()
        step(*args)

    def signal_end(project: str, *args: Any, **kwargs: Any) -> bool:
        try:
            return activate_project(project, *args, **kwargs)
        finally:
            if project == "first":
                ended.set()

    monkeypatch.setattr(agent, held_step, hold_first)
    monkeypatch.setattr(agent, "activate_project_from_path_or_name", signal_end)
    return ended


@pytest.mark.parametrize("held_step", ["_adopt_project_language_backend", "_clear_startup_activation_failure"])
def test_an_activation_answered_as_timed_out_leaves_its_session_on_the_project_activated_since(
    agent: SerenaAgent, gate: _Gate, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held_step: str
) -> None:
    """
    An activation of the project ``first`` is held past its deadline and answered as timed out, its session then activates
    ``second``, and the held activation is released: the session stays on ``second``, in its slot and in its durable record
    (pg://serena/session/project/order). It is held once before it binds the session's slot and once between that and the
    rest of the session's state.
    """
    for name in ("first", "second"):
        (tmp_path / name).mkdir()
        _registered_project(tmp_path / name, agent)
    monkeypatch.setattr(agent, "_start_project_services", lambda project: None)
    activate = _activated(ActivateProjectTool(agent), monkeypatch)
    ended = _hold_first_activation(agent, gate, monkeypatch, held_step)

    agent.serena_config.tool_timeout = 2.0
    timed_out = activate.apply_ex(project="first", mcp_ctx=_ForwardedMcpContext.for_session("session-a"))
    agent.serena_config.tool_timeout = 10.0
    activate.apply_ex(project="second", mcp_ctx=_ForwardedMcpContext.for_session("session-a"))
    gate.release.set()
    ended.wait()
    run_on_session_owners(agent, lambda: None)

    assert "timed out" in timed_out
    assert agent._active_projects_by_session["session-a"].project_name == "second"
    assert agent._explicit_project_root_store.get("session-a") == str(tmp_path / "second")


def test_a_language_addition_within_a_session_call_completes_while_the_daemon_wide_queue_is_held(
    agent: SerenaAgent, gate: _Gate, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A language addition requested inside a call of session A completes while a task of the daemon-wide queue holds on
    its gate, so the call is answered with the addition made and the gate still closed. The failing shape runs the
    addition on the daemon-wide queue: it waits behind the held task there, and the call is answered with a timeout.
    """
    agent.serena_config.tool_timeout = 10.0
    project = _bind_project(agent, "session-a", tmp_path)
    additions: list[LanguageServerId] = []
    monkeypatch.setattr(project, "add_language_server", additions.append)
    adding = _activated(_LanguageAddingProbeTool(agent), monkeypatch)
    agent.issue_task(gate.hold, name="DaemonWideHold")
    gate.entered.wait()

    result = adding.apply_ex(mcp_ctx=_ForwardedMcpContext.for_session("session-a"))

    assert result == "added", result
    assert additions == [LanguageServerId.TYPESCRIPT]
    assert not gate.release.is_set()


def test_a_language_removal_within_a_session_call_has_completed_when_the_request_returns(
    agent: SerenaAgent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A language removal requested inside a call of session A has completed when ``remove_language_server`` returns, while that
    call still runs. The failing shape issues the removal on session A's own queue, behind the very call that requested
    it, so the call reads the removal as pending.
    """
    agent.serena_config.tool_timeout = 10.0
    project = _bind_project(agent, "session-a", tmp_path)
    removals: list[LanguageServerId] = []
    monkeypatch.setattr(project, "remove_language_server", removals.append)
    removing = _activated(_LanguageRemovingProbeTool(agent, removals), monkeypatch)

    result = removing.apply_ex(mcp_ctx=_ForwardedMcpContext.for_session("session-a"))

    assert result == "removed", result


def test_the_report_of_current_tasks_lists_a_held_daemon_wide_task_and_then_a_held_session_call(
    agent: SerenaAgent, gate: _Gate, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    While a task of the daemon-wide queue and a call of session A both hold on their gates, the report of current
    tasks lists the daemon-wide task and then the call, each as running. The failing shape reports the daemon-wide
    queue alone, so a held call of a session, which nearly every MCP call is, is absent from the report.
    """
    agent.serena_config.tool_timeout = 10.0
    held = _activated(_GatedProbeTool(agent, gate), monkeypatch)
    daemon_wide_gate = _Gate()
    held_call = threading.Thread(target=lambda: held.apply_ex(mcp_ctx=_ForwardedMcpContext.for_session("session-a")))
    try:
        agent.issue_task(daemon_wide_gate.hold, name="DaemonWideHold")
        daemon_wide_gate.entered.wait()
        held_call.start()
        gate.entered.wait()

        reported = [(task.name.split(":", 1)[1], task.is_running) for task in agent.get_current_tasks()]
    finally:
        daemon_wide_gate.release.set()
        gate.release.set()
    held_call.join()

    assert reported == [("DaemonWideHold", True), ("_GatedProbeTool", True)], reported


def test_the_report_of_the_last_executed_task_names_a_session_call_that_finished_after_a_daemon_wide_task(
    agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    After a logged task finishes on the daemon-wide queue and then a call of session A finishes on A's queue, the report
    of the last executed task names the call. The failing shape reports the daemon-wide queue alone and names the
    daemon-wide task. An unlogged task issued behind each fixes the order, because a queue records the task it ran
    before it starts the next one.
    """
    agent.serena_config.tool_timeout = 10.0
    immediate = _activated(_ImmediateProbeTool(agent), monkeypatch)

    agent.issue_task(lambda: None, name="DaemonWideTask").result()
    agent.issue_task(lambda: None, name="DaemonWideRecordBarrier", logged=False).result()
    immediate.apply_ex(mcp_ctx=_ForwardedMcpContext.for_session("session-a"))
    agent._task_executors_by_session["session-a"].issue_task(lambda: None, name="SessionRecordBarrier", logged=False).result()

    last_executed = agent.get_last_executed_task()

    assert last_executed is not None
    assert last_executed.name.endswith(":_ImmediateProbeTool"), last_executed.name


def test_a_language_addition_outside_any_session_runs_as_the_running_task_of_the_daemon_wide_queue(
    agent: SerenaAgent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A language addition requested outside any session, as the dashboard and the CLI request one, runs as the running
    task of the daemon-wide queue and has completed when ``add_language_server`` returns: the addition reads the daemon-wide
    queue's running tasks while it runs, and that reading is present once ``add_language_server`` has returned.
    """
    project = _project(tmp_path, agent)
    agent._active_project = project
    running_during_addition: list[list[str]] = []

    def add_language(language: LanguageServerId) -> None:
        running = [task.name.split(":", 1)[1] for task in agent._task_executor.get_current_tasks() if task.is_running]
        running_during_addition.append(running)

    monkeypatch.setattr(project, "add_language_server", add_language)

    agent.add_language_server(LanguageServerId.TYPESCRIPT)

    assert running_during_addition == [["AddLanguage:typescript"]], running_during_addition


def test_the_report_of_the_last_executed_task_names_none_while_no_queue_has_recorded_a_logged_task(agent: SerenaAgent) -> None:
    """
    While neither the daemon-wide queue nor the queue of a session has recorded a logged task, the report of the last
    executed task names none: each queue has run an unlogged task only, which a queue does not record.
    """
    agent.issue_task(lambda: None, name="DaemonWideUnlogged", logged=False).result()

    def issue_unlogged_session_task() -> None:
        _SESSION_KEY_VAR.set(1001)
        agent.issue_task(lambda: None, name="SessionUnlogged", logged=False).result()

    contextvars.copy_context().run(issue_unlogged_session_task)

    assert list(agent._task_executors_by_session) == [1001]
    assert agent.get_last_executed_task() is None


class _RaisingProbeTool(Tool, ToolMarkerDoesNotRequireActiveProject):
    """A tool whose call raises the exception it was given."""

    def __init__(self, agent: SerenaAgent, raised: Exception) -> None:
        """
        :param agent: the agent the tool belongs to
        :param raised: the exception every call of the tool raises
        """
        super().__init__(agent)
        self._raised = raised

    def apply(self) -> str:
        """
        Raises the given exception at once.

        :return: nothing; the call raises the exception the tool was given
        """
        raise self._raised


class _ShutdownRecorder:
    """A stand-in for ``SerenaAgent.shutdown`` that counts its calls instead of ending the process."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self) -> None:
        self.calls += 1


def _exhaustion_cause() -> RuntimeError:
    """A failure whose cause is the system file table being full."""
    try:
        raise OSError(errno.ENFILE, "Too many open files in system")
    except OSError as cause:
        try:
            raise RuntimeError("could not start the language server") from cause
        except RuntimeError as failure:
            return failure


def _exhaustion_context() -> RuntimeError:
    """A failure raised, with an unrelated cause, while handling the process running out of file descriptors."""
    try:
        raise OSError(errno.EMFILE, "Too many open files")
    except OSError:
        try:
            raise RuntimeError("could not read the file") from ValueError("unreadable")
        except RuntimeError as failure:
            return failure


@pytest.mark.parametrize(
    "raised",
    [OSError(errno.EMFILE, "Too many open files"), _exhaustion_cause(), _exhaustion_context()],
    ids=["emfile", "enfile-as-cause", "emfile-as-context-beside-a-cause"],
)
def test_a_call_failing_for_want_of_file_descriptors_is_answered_naming_it_and_shuts_the_daemon_down(
    agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch, raised: Exception
) -> None:
    """
    A call whose tool fails with descriptor exhaustion, raised directly or anywhere in the failure's cause chain, is
    answered with an error stating that serena ran out of file descriptors and is restarting, and shuts the daemon
    down once, so its supervisor starts a fresh one.
    """
    agent.serena_config.tool_timeout = 10.0
    shutdown = _ShutdownRecorder()
    monkeypatch.setattr(agent, "shutdown", shutdown)
    probe = _activated(_RaisingProbeTool(agent, raised), monkeypatch)

    result = probe.apply_ex()

    assert "ran out of file descriptors" in result, result
    assert "restarting" in result, result
    assert shutdown.calls == 1


def test_a_call_failing_with_another_os_error_is_answered_as_before_and_leaves_the_daemon_running(
    agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A call whose tool fails with an OS error other than descriptor exhaustion is answered with the tool's error and
    does not shut the daemon down.
    """
    agent.serena_config.tool_timeout = 10.0
    shutdown = _ShutdownRecorder()
    monkeypatch.setattr(agent, "shutdown", shutdown)
    raised = OSError(errno.ENOENT, "No such file or directory")
    probe = _activated(_RaisingProbeTool(agent, raised), monkeypatch)

    result = probe.apply_ex()

    assert result == f"Error executing tool: {type(raised).__name__} - {raised}"
    assert shutdown.calls == 0


def test_a_refusal_caused_by_running_out_of_file_descriptors_is_answered_naming_it_and_shuts_the_daemon_down(
    agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A call refused with a ToolCallError whose cause is descriptor exhaustion is answered with an error stating that serena
    ran out of file descriptors and is restarting, and runs the agent's real shutdown, which sends the daemon's own process
    SIGTERM, so its supervisor starts a fresh one.
    """
    agent.serena_config.tool_timeout = 10.0
    signals: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "kill", lambda process_id, signal_number: signals.append((process_id, signal_number)))
    refusal = ToolCallError("Error: could not read the file")
    refusal.__cause__ = OSError(errno.EMFILE, "Too many open files")
    probe = _activated(_RaisingProbeTool(agent, refusal), monkeypatch)

    result = probe.apply_ex()

    assert "ran out of file descriptors" in result, result
    assert "restarting" in result, result
    assert signals == [(os.getpid(), signal.SIGTERM)]


def test_a_call_failing_for_want_of_file_descriptors_tears_down_held_projects_and_signals_the_daemon_to_end(
    agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """
    A call whose tool fails with descriptor exhaustion runs the agent's real shutdown: every project a session holds is
    shut down, and the daemon's own process is sent SIGTERM, so its supervisor starts a fresh one.
    """
    agent.serena_config.tool_timeout = 10.0
    project = _bind_project(agent, "session-a", tmp_path)
    # recorded, and still the project's own end, which ends the owners the agent's shutdown started on it
    project_shutdown = MagicMock(wraps=project.shutdown)
    monkeypatch.setattr(project, "shutdown", project_shutdown)
    signals: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "kill", lambda process_id, signal_number: signals.append((process_id, signal_number)))
    probe = _activated(_RaisingProbeTool(agent, OSError(errno.EMFILE, "Too many open files")), monkeypatch)

    result = probe.apply_ex()

    assert "ran out of file descriptors" in result, result
    assert project_shutdown.call_count == 1
    assert signals == [(os.getpid(), signal.SIGTERM)]


def test_a_call_of_a_session_is_answered_while_the_holders_owner_of_its_project_is_occupied(
    agent: SerenaAgent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A call of session B is answered while another session's work occupies the holders owner of B's project."""
    agent.serena_config.tool_timeout = 10.0
    immediate = _activated(_ImmediateProbeTool(agent), monkeypatch)
    project = _bind_project(agent, "session-b", tmp_path)
    occupied, release, vacated = threading.Event(), threading.Event(), threading.Event()

    def occupy() -> None:
        occupied.set()
        release.wait(5)
        vacated.set()

    project.holders_owner.post(occupy)
    assert occupied.wait(1)
    try:
        result = immediate.apply_ex(mcp_ctx=_ForwardedMcpContext.for_session("session-b"))
        vacated_before_answered = vacated.is_set()
    finally:
        release.set()

    assert result == "ran"
    assert not vacated_before_answered


def test_a_call_whose_hold_the_removed_registration_refuses_leaves_the_sessions_hold_counted(
    agent: SerenaAgent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """
    A call of a session whose project's registration was removed is answered, and its end takes no count it was refused:
    the session's own hold of the project is still counted afterwards.
    """
    agent.serena_config.tool_timeout = 10.0
    immediate = _activated(_ImmediateProbeTool(agent), monkeypatch)
    project = _bind_project(agent, "session-b", tmp_path)
    project.holders_owner.run(lambda: setattr(project.holds, "removed", True))

    result = immediate.apply_ex(mcp_ctx=_ForwardedMcpContext.for_session("session-b"))

    assert result == "ran"
    assert project.holders_owner.run(lambda: project.holds.holds(project))
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == []


def test_binding_a_sessions_slot_completes_while_the_holders_owner_of_the_project_is_occupied(agent: SerenaAgent, tmp_path: Path) -> None:
    """
    The binding of a session's slot to a project, as its activation makes it, completes while work of another session
    occupies the project's holders owner; the slot's hold is counted once that work ends.
    """
    project = _project(tmp_path, agent)
    occupied, release, vacated = threading.Event(), threading.Event(), threading.Event()
    project.holders_owner.post(lambda: (occupied.set(), release.wait(5), vacated.set()))
    assert occupied.wait(1)
    try:
        agent._session_owner("session-b").run(lambda: agent._set_session_slot("session-b", project))
        vacated_before_bound = vacated.is_set()
    finally:
        release.set()

    assert not vacated_before_bound
    assert project.holders_owner.run(lambda: project.holds.holds(project))


class _RebindingProbeTool(Tool, ToolMarkerDoesNotRequireActiveProject):
    """A tool whose call binds its session to another project before it completes."""

    rebind_to: "Project | None" = None

    def apply(self) -> str:
        """
        Binds the calling session to :attr:`rebind_to`.

        :return: a fixed marker
        """
        self.agent._active_project = self.rebind_to
        return "rebound"


def test_a_slots_hold_a_removal_refuses_on_the_owner_is_left_uncounted_and_its_release_counts_nothing(
    agent: SerenaAgent, tmp_path: Path
) -> None:
    project = _bind_project(agent, "session-a", tmp_path / "removed_meanwhile")
    removed_on_owner = threading.Event()

    def remove_when_released() -> None:
        # as the registry's removal does on the owner: marked removed, and its owner kept, as session-a holds it
        removed_on_owner.wait(2.0)
        project.holds.removed = True

    project.holders_owner.post(remove_when_released)
    agent._session_owner("session-b").run(lambda: agent._set_session_slot("session-b", project))
    removed_on_owner.set()
    agent._session_owner("session-b").run(lambda: agent._set_session_slot("session-b", None))

    assert project.holders_owner.run(lambda: set(project.holds.uncounted)) == set()
    agent._session_owner("session-a").run(lambda: agent._set_session_slot("session-a", None))


def test_a_call_whose_refused_hold_moves_to_another_project_releases_nothing_of_the_project_it_left(
    agent: SerenaAgent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    agent.serena_config.tool_timeout = 10.0
    rebinding = _activated(_RebindingProbeTool(agent), monkeypatch)
    left = _bind_project(agent, "session-b", tmp_path / "left")
    rebinding.rebind_to = _project(tmp_path / "taken", agent)
    left.holders_owner.run(lambda: setattr(left.holds, "removed", True))

    result = rebinding.apply_ex(mcp_ctx=_ForwardedMcpContext.for_session("session-b"))

    assert result == "rebound"
    assert agent._session_owner("session-b").run(lambda: agent._active_projects_by_session.get("session-b")) is rebinding.rebind_to
    # the removed project the session left is held by nothing: released, its owner ends once that is decided
    try:
        still_held = left.holders_owner.run(lambda: left.holds.holds(left))
    except SerialExecutor.Ended:
        still_held = False
    assert still_held is False
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == []

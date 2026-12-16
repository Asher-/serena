"""unit tests for the eviction of every per-session slot under a forwarded session id (pg://serena/session/eviction).

serena keys a tier-2 slot of a call carrying no session identifier on the forwarded session id, optionally followed by
``/agent/<id>``, and the slot of a call carrying one on ``session/<id>``, which no forwarded session id prefixes. When
the multiplexer reports that a forwarded session has ended, by posting /sessions/end to the streamable-http listener
``start-mcp-server`` builds, every slot whose key equals that id or begins with that id followed by ``/`` is evicted, and
no other slot is touched. The tests wait on the exit of each bridge process and on the stop of each language-server
manager; the timeout only bounds how long a broken implementation can hang a test.
"""

from __future__ import annotations

import contextvars
import logging
import os
import subprocess
import sys
import threading
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import psutil
import pytest
from click.testing import CliRunner
from mcp.server.mcpserver import MCPServer as FastMCP
from starlette.testclient import TestClient

from serena.agent import _SESSION_KEY_VAR, SerenaAgent
from serena.cli import TopLevelCommands
from serena.config.serena_config import ProjectConfig, SerenaConfig, SerenaPaths
from serena.cursor import StructuralCursorState
from serena.language_backend import BuiltinLanguageBackend
from serena.ls_manager import LanguageServerManager
from serena.mcp import SessionEndRoute
from serena.project import Project
from serena.tools import Tool
from serena.tools.tools_base import AGENT_ID_ARGUMENT, SESSION_ID_ARGUMENT
from serena.util.claude_session_processes import ClaudeProcess, ClaudeSessionProcesses
from serena.util.session_project_roots import ExplicitProjectRootStore
from solidlsp.ls_config import LanguageServerId
from test.serena.ends import registered_with_test
from test.serena.factory_serve import awaited_serve
from test.serena.test_session_agent_separation import _activatable_project_at, _RecordingActivationTool
from test.serena.test_streamable_http_cc_session_key import _CursorFindingTool, _CursorPlantingTool

_GATE_TIMEOUT = 10.0
"""the seconds a test waits on a bridge process's exit before failing; a bound on a hang, never the ordering under test"""

_BRIDGE_PROCESS_NAME = "serena-go-bridge"
_GO_FILE = "hello.go"

_FORWARDED = "f" * 64
"""the forwarded session id the multiplexer reports ended"""

_UNDER_FORWARDED = (_FORWARDED, f"{_FORWARDED}/agent/A1")
"""the slot keys that lie under the ended forwarded session id"""

_LIVE_KEY = "session/S2"
"""the slot key of a Claude Code session, which no forwarded session end evicts"""

_SESSION_END_PATH = "/sessions/end"
"""the path on which the multiplexer reports an ended forwarded session"""

_LISTENER_BASE_URL = "http://127.0.0.1:8000"
"""the URL the tests address the listener at, whose host the listener's DNS-rebinding protection admits"""

_MCP_HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}
"""the headers of a request on the listener's streamable-http MCP endpoint"""

_INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "brain-mcp-multiplexer", "version": "0"}},
}
"""the request with which the multiplexer opens an MCP session with serena"""


@pytest.fixture
def agent() -> Iterator[SerenaAgent]:
    serena_config = SerenaConfig(gui_log_window=False, web_dashboard=False, log_level=logging.ERROR)
    a = SerenaAgent(serena_config=serena_config)
    yield a
    a.on_shutdown(timeout=0.1)
    # the agent was given its configuration, so its registry closes after the agent's shutdown
    serena_config.projects.close().result(timeout=5)


@pytest.fixture
def make_go_project(agent: SerenaAgent, work_dir: Path) -> Callable[[str], Project]:
    """
    :return: a factory building, under its own directory, a project holding ``hello.go`` and a language-server manager
        double, so the project never starts a language server; the double's ``stopped`` event is set when it is stopped
    """

    def make(name: str) -> Project:
        root = work_dir / name
        root.mkdir()
        (root / _GO_FILE).write_text("package main\n\nfunc Hello() {}\n", encoding="utf-8")
        project_config = ProjectConfig(
            project_name=name, language_servers=[LanguageServerId.GO], language_backend=BuiltinLanguageBackend.LSP.get_instance()
        )
        project = registered_with_test(Project(project_root=str(root), project_config=project_config, serena_config=agent.serena_config))
        manager = MagicMock(spec=LanguageServerManager)
        manager.stopped = threading.Event()
        manager.close.side_effect = lambda *args, **kwargs: manager.stopped.set()
        project.language_server_manager = manager
        return project

    return make


@pytest.fixture
def listener(agent: SerenaAgent) -> FastMCP:
    """
    :return: the server ``start-mcp-server --transport streamable-http`` builds around ``agent``, with its run suppressed so
        a test serves the server's streamable-http app in process
    """
    server = FastMCP(name="Serena")
    root_handlers = list(logging.root.handlers)
    root_level = logging.root.level
    with (
        patch("serena.mcp.SerenaMCPFactory") as factory_cls,
        patch("serena.util.watchdog.start_wedge_watchdog"),
        patch("serena.mcp.serve_over_http", new_callable=AsyncMock) as serve,
    ):
        factory_cls.return_value.agent = agent
        factory_cls.return_value.configure_mock(**{"create_mcp_server.return_value": server, "serve": awaited_serve})
        result = CliRunner().invoke(TopLevelCommands.start_mcp_server, ["--transport", "streamable-http"])

    # the log handlers start-mcp-server installs on the root logger, removed so they do not outlive the test
    for handler in [handler for handler in logging.root.handlers if handler not in root_handlers]:
        logging.root.removeHandler(handler)
        handler.close()
    logging.root.setLevel(root_level)

    assert result.exit_code == 0, repr(result.exception)
    serve.assert_awaited_once_with(server, agent, "streamable-http", "127.0.0.1", 8000)
    return server


def _bridge_pids() -> set[int]:
    """
    :return: the process ids of this process's serena-go-bridge descendants, each a child of its supervisor
    """
    return {child.pid for child in psutil.Process().children(recursive=True) if child.name() == _BRIDGE_PROCESS_NAME}


def _miss(*args: object, **kwargs: object) -> None:
    """
    Raises a fresh error on every call, as a language server that knows no such symbol does; a single shared error
    instance would keep the traceback of its last raise, and with it the cursor manager that caught it, alive
    """
    raise ValueError("no language-server symbol")


def _open_go_cursor(agent: SerenaAgent, session_key: str, project: Project) -> set[int]:
    """
    Activates ``project`` in the session ``session_key`` and opens a structural cursor on ``hello.go`` there.

    :return: the process ids of the serena-go-bridge processes the cursor started
    """
    bridges_before = _bridge_pids()

    def run() -> None:
        _SESSION_KEY_VAR.set(session_key)
        agent._activate_project(project, update_active_modes=False, update_active_tools=False)
        # no language server knows the symbol, so the cursor falls through to the Go structural backend
        with patch("serena.cursor.LanguageServerSymbolRetriever") as retriever_cls:
            retriever_cls.return_value.find_unique.side_effect = _miss
            _cursor_id, state = agent.get_cursor_manager().start_cursor("Hello", relative_path=_GO_FILE)
        assert isinstance(state, StructuralCursorState)

    contextvars.copy_context().run(run)
    started = _bridge_pids() - bridges_before
    assert started, f"the structural Go cursor of {session_key} started no serena-go-bridge process"
    return started


def _manager_double(project: Project) -> MagicMock:
    """
    :return: the language-server manager double ``make_go_project`` attached to ``project``
    """
    return cast(MagicMock, project.language_server_manager)


def _client(server: FastMCP) -> TestClient:
    """
    :return: a client of ``server``'s streamable-http app, addressing it at a host its DNS-rebinding protection admits
    """
    return TestClient(server.streamable_http_app(), base_url=_LISTENER_BASE_URL)


def _forwarded_call_context(forwarded_session_id: str) -> MagicMock:
    """
    :return: the MCP context of a tool call the multiplexer forwards on behalf of ``forwarded_session_id``
    """
    ctx = MagicMock()
    ctx.session.client_params = None
    ctx.request_context.request.headers = {"x-forwarded-mcp-session-id": forwarded_session_id}
    return ctx


class _ActiveProjectRootTool(Tool):
    """a tool that requires an active project and answers with the root of the project its call runs on"""

    def apply(self) -> str:
        return self.agent.get_active_project_or_raise().project_root


class TestEvictionUnderAForwardedSessionId:
    """verifies that ending a forwarded session evicts exactly the slots that lie under its id."""

    def test_slots_under_the_ended_id_are_evicted_and_their_bridges_stop(
        self, agent: SerenaAgent, make_go_project: Callable[[str], Project]
    ) -> None:
        ended_bridges: set[int] = set()
        for index, key in enumerate(_UNDER_FORWARDED):
            ended_bridges |= _open_go_cursor(agent, key, make_go_project(f"ended_{index}"))
        live_bridges = _open_go_cursor(agent, _LIVE_KEY, make_go_project("live"))

        # the bridge processes are taken before eviction, since one that has already exited can no longer be looked up
        ended = [psutil.Process(pid) for pid in ended_bridges]
        evicted = agent.evict_forwarded_session(_FORWARDED)

        assert sorted(evicted) == sorted(_UNDER_FORWARDED)
        for key in _UNDER_FORWARDED:
            assert key not in agent._cursor_managers_by_session
            assert key not in agent._active_projects_by_session
        _gone, alive = psutil.wait_procs(ended, timeout=_GATE_TIMEOUT)
        assert alive == [], f"serena-go-bridge processes still running after their slots were evicted: {[p.pid for p in alive]}"
        assert _LIVE_KEY in agent._cursor_managers_by_session
        assert _LIVE_KEY in agent._active_projects_by_session
        assert all(psutil.pid_exists(pid) for pid in live_bridges)

    def test_a_key_sharing_the_ids_characters_without_a_separator_is_kept(
        self, agent: SerenaAgent, make_go_project: Callable[[str], Project]
    ) -> None:
        lookalike = f"{_FORWARDED}0/agent/A3"
        _open_go_cursor(agent, _FORWARDED, make_go_project("ended"))
        lookalike_bridges = _open_go_cursor(agent, lookalike, make_go_project("lookalike"))

        evicted = agent.evict_forwarded_session(_FORWARDED)

        assert evicted == [_FORWARDED]
        assert lookalike in agent._cursor_managers_by_session
        assert lookalike in agent._active_projects_by_session
        assert all(psutil.pid_exists(pid) for pid in lookalike_bridges)

    def test_ending_a_forwarded_session_once_the_agent_has_shut_down_evicts_nothing(self, agent: SerenaAgent) -> None:
        agent.on_shutdown(timeout=0.1)

        assert agent.evict_forwarded_session(_FORWARDED) == []


class TestSessionEndRoute:
    """verifies the /sessions/end route on the streamable-http listener ``start-mcp-server`` builds."""

    def test_ending_a_forwarded_session_evicts_its_slots_and_releases_their_resources(
        self, agent: SerenaAgent, listener: FastMCP, make_go_project: Callable[[str], Project]
    ) -> None:
        ended_projects = [make_go_project(f"ended_{index}") for index in range(len(_UNDER_FORWARDED))]
        ended_bridges: set[int] = set()
        for key, project in zip(_UNDER_FORWARDED, ended_projects, strict=True):
            ended_bridges |= _open_go_cursor(agent, key, project)
        live_project = make_go_project("live")
        live_bridges = _open_go_cursor(agent, _LIVE_KEY, live_project)

        # the managers and bridge processes are taken before eviction, which detaches the one and ends the other
        ended_managers = [_manager_double(project) for project in ended_projects]
        live_manager = _manager_double(live_project)
        ended = [psutil.Process(pid) for pid in ended_bridges]
        response = _client(listener).post(_SESSION_END_PATH, json={"forwarded_session_id": _FORWARDED})

        assert response.status_code == 200, response.text
        assert response.json() == {"evicted": sorted(_UNDER_FORWARDED)}
        for key in _UNDER_FORWARDED:
            assert key not in agent._cursor_managers_by_session
            assert key not in agent._active_projects_by_session
        _gone, alive = psutil.wait_procs(ended, timeout=_GATE_TIMEOUT)
        assert alive == [], f"serena-go-bridge processes still running after their slots were evicted: {[p.pid for p in alive]}"
        for manager in ended_managers:
            assert manager.stopped.wait(timeout=_GATE_TIMEOUT), "the manager of a project no remaining slot holds was never stopped"
        assert _LIVE_KEY in agent._cursor_managers_by_session
        assert agent._active_projects_by_session[_LIVE_KEY] is live_project
        assert all(psutil.pid_exists(pid) for pid in live_bridges)
        live_manager.close.assert_not_called()

    @pytest.mark.parametrize(
        "body",
        [b"{}", b'{"forwarded_session_id": ""}', b'{"forwarded_session_id": 7}', b'["forwarded_session_id"]', b"{"],
        ids=["absent", "empty", "not_a_string", "not_an_object", "not_json"],
    )
    def test_a_body_naming_no_forwarded_session_is_refused_and_evicts_nothing(
        self, agent: SerenaAgent, listener: FastMCP, make_go_project: Callable[[str], Project], body: bytes
    ) -> None:
        bridges = _open_go_cursor(agent, _FORWARDED, make_go_project("kept"))

        response = _client(listener).post(_SESSION_END_PATH, content=body, headers={"content-type": "application/json"})

        assert response.status_code == 400, response.text
        assert _FORWARDED in agent._cursor_managers_by_session
        assert _FORWARDED in agent._active_projects_by_session
        assert all(psutil.pid_exists(pid) for pid in bridges)

    def test_ending_a_forwarded_session_that_holds_no_slot_evicts_nothing(
        self, agent: SerenaAgent, listener: FastMCP, make_go_project: Callable[[str], Project]
    ) -> None:
        live_bridges = _open_go_cursor(agent, _LIVE_KEY, make_go_project("live"))

        response = _client(listener).post(_SESSION_END_PATH, json={"forwarded_session_id": _FORWARDED})

        assert response.status_code == 200, response.text
        assert response.json() == {"evicted": []}
        assert _LIVE_KEY in agent._cursor_managers_by_session
        assert _LIVE_KEY in agent._active_projects_by_session
        assert all(psutil.pid_exists(pid) for pid in live_bridges)

    def test_a_reconnection_between_the_multiplexer_and_serena_evicts_nothing(
        self, agent: SerenaAgent, listener: FastMCP, make_go_project: Callable[[str], Project]
    ) -> None:
        held_keys = (*_UNDER_FORWARDED, _LIVE_KEY)
        bridges: set[int] = set()
        for index, key in enumerate(held_keys):
            bridges |= _open_go_cursor(agent, key, make_go_project(f"held_{index}"))
        forwarded = {**_MCP_HEADERS, "x-forwarded-mcp-session-id": _FORWARDED}

        # the multiplexer ends its MCP session with serena and opens another, sending no session-end notification
        with _client(listener) as client:
            first = client.post("/mcp", headers=forwarded, json=_INITIALIZE)
            assert first.status_code == 200, first.text
            ended = client.delete("/mcp", headers={**forwarded, "mcp-session-id": first.headers["mcp-session-id"]})
            assert ended.status_code == 200, ended.text
            second = client.post("/mcp", headers=forwarded, json=_INITIALIZE)
            assert second.status_code == 200, second.text

        for key in held_keys:
            assert key in agent._cursor_managers_by_session
            assert key in agent._active_projects_by_session
        assert all(psutil.pid_exists(pid) for pid in bridges)


_CLAUDE_SESSION = "S1"
"""the Claude Code session id whose end the brain SessionEnd hook reports"""

_CARRYING_CLAUDE_SESSION = (f"session/{_CLAUDE_SESSION}", f"session/{_CLAUDE_SESSION}/agent/A1")
"""the slot keys of the ended Claude Code session: the session's own and its agent's"""

_NOT_CARRYING_CLAUDE_SESSION = ("session/S2", "session/S10", _FORWARDED)
"""slot keys that do not carry the ended Claude Code session id: another session's, one whose session id begins with the
ended id's characters, and the bare forwarded session id"""


class TestEvictionOfAClaudeSession:
    """verifies that ending a Claude Code session evicts exactly the slots whose keys are ``session/<id>`` or lie under it."""

    def test_slots_carrying_the_ended_id_are_evicted_and_their_bridges_stop(
        self, agent: SerenaAgent, make_go_project: Callable[[str], Project]
    ) -> None:
        ended_bridges: set[int] = set()
        for index, key in enumerate(_CARRYING_CLAUDE_SESSION):
            ended_bridges |= _open_go_cursor(agent, key, make_go_project(f"ended_{index}"))
        kept_bridges: set[int] = set()
        for index, key in enumerate(_NOT_CARRYING_CLAUDE_SESSION):
            kept_bridges |= _open_go_cursor(agent, key, make_go_project(f"kept_{index}"))

        # the bridge processes are taken before eviction, since one that has already exited can no longer be looked up
        ended = [psutil.Process(pid) for pid in ended_bridges]
        evicted = agent.evict_claude_session(_CLAUDE_SESSION)

        assert sorted(evicted) == sorted(_CARRYING_CLAUDE_SESSION)
        for key in _CARRYING_CLAUDE_SESSION:
            assert key not in agent._cursor_managers_by_session
            assert key not in agent._active_projects_by_session
        _gone, alive = psutil.wait_procs(ended, timeout=_GATE_TIMEOUT)
        assert alive == [], f"serena-go-bridge processes still running after their slots were evicted: {[p.pid for p in alive]}"
        for key in _NOT_CARRYING_CLAUDE_SESSION:
            assert key in agent._cursor_managers_by_session
            assert key in agent._active_projects_by_session
        assert all(psutil.pid_exists(pid) for pid in kept_bridges)

    def test_ending_a_claude_session_that_holds_no_slot_evicts_nothing(
        self, agent: SerenaAgent, make_go_project: Callable[[str], Project]
    ) -> None:
        live_bridges = _open_go_cursor(agent, _LIVE_KEY, make_go_project("live"))

        evicted = agent.evict_claude_session(_CLAUDE_SESSION)

        assert evicted == []
        assert _LIVE_KEY in agent._cursor_managers_by_session
        assert _LIVE_KEY in agent._active_projects_by_session
        assert all(psutil.pid_exists(pid) for pid in live_bridges)


def _forwarded_caller(monkeypatch: pytest.MonkeyPatch) -> Callable[..., str]:
    """:return: a function applying a tool, made active, in a call under the forwarded session id it is given"""

    def call(tool: Tool, forwarded: str, **arguments: str) -> str:
        monkeypatch.setattr(tool, "is_active", lambda: True)
        return tool.apply_ex(log_call=False, mcp_ctx=_forwarded_call_context(forwarded), **arguments)

    return call


def _restore_without_language_server(agent: SerenaAgent, project: Project, monkeypatch: pytest.MonkeyPatch) -> None:
    """Makes the agent's re-activation of the recorded root yield ``project``, starting no language server or usage record."""

    def activate(root: str, **kwargs: object) -> bool:
        recorded = {project.project_root: project}[root]
        return agent._activate_project(recorded, update_active_modes=False, update_active_tools=False, record_explicit=False)

    monkeypatch.setattr(agent, "activate_project_from_path_or_name", activate)
    monkeypatch.setattr(agent, "record_tool_usage", lambda *args, **kwargs: None)


def _open_cursors(call: Callable[..., str], agent: SerenaAgent, opened: tuple[tuple[str, str, dict[str, str]], ...]) -> None:
    """
    Opens each cursor of ``opened``, given as its id, the forwarded session id of its call and its caller's arguments, and
    checks that the first is found under the second forwarded id.
    """
    for cursor_id, forwarded, caller in opened:
        assert call(_CursorPlantingTool(agent), forwarded, cursor_id=cursor_id, **caller) == "planted"
    first_id, _forwarded, first_caller = opened[0]
    assert call(_CursorFindingTool(agent), opened[1][1], cursor_id=first_id, **first_caller) == "found"


def _find_after_resuming(call: Callable[..., str], agent: SerenaAgent, project: Project, cursor_id: str, caller: dict[str, str]) -> str:
    """
    Resumes ``caller``'s session after its end under forwarded session id F3, which activates its project again
    (decision://serena/explicit_activation_record_events/plan_ratification_four_points_user_ruled), and looks for a cursor.

    :param call: applies a tool in a call under the forwarded session id given
    :return: the answer to finding the cursor of ``cursor_id``
    """
    assert call(_RecordingActivationTool(agent, project), "F3", **caller) == "activated"
    return call(_CursorFindingTool(agent), "F3", cursor_id=cursor_id, **caller)


class TestSessionEndRouteForAClaudeSession:
    """verifies the answer of the /sessions/end route to a body naming a Claude Code session id."""

    def test_ending_a_claude_session_evicts_its_slots_and_releases_their_resources(
        self, agent: SerenaAgent, listener: FastMCP, make_go_project: Callable[[str], Project]
    ) -> None:
        ended_projects = [make_go_project(f"ended_{index}") for index in range(len(_CARRYING_CLAUDE_SESSION))]
        ended_bridges: set[int] = set()
        for key, project in zip(_CARRYING_CLAUDE_SESSION, ended_projects, strict=True):
            ended_bridges |= _open_go_cursor(agent, key, project)
        kept_projects = [make_go_project(f"kept_{index}") for index in range(len(_NOT_CARRYING_CLAUDE_SESSION))]
        kept_bridges: set[int] = set()
        for key, project in zip(_NOT_CARRYING_CLAUDE_SESSION, kept_projects, strict=True):
            kept_bridges |= _open_go_cursor(agent, key, project)

        # the managers and bridge processes are taken before eviction, which detaches the one and ends the other
        ended_managers = [_manager_double(project) for project in ended_projects]
        kept_managers = [_manager_double(project) for project in kept_projects]
        ended = [psutil.Process(pid) for pid in ended_bridges]
        response = _client(listener).post(_SESSION_END_PATH, json={"claude_session_id": _CLAUDE_SESSION})

        assert response.status_code == 200, response.text
        assert response.json() == {"evicted": sorted(_CARRYING_CLAUDE_SESSION)}
        for key in _CARRYING_CLAUDE_SESSION:
            assert key not in agent._cursor_managers_by_session
            assert key not in agent._active_projects_by_session
        _gone, alive = psutil.wait_procs(ended, timeout=_GATE_TIMEOUT)
        assert alive == [], f"serena-go-bridge processes still running after their slots were evicted: {[p.pid for p in alive]}"
        for manager in ended_managers:
            assert manager.stopped.wait(timeout=_GATE_TIMEOUT), "the manager of a project no remaining slot holds was never stopped"
        for key, project in zip(_NOT_CARRYING_CLAUDE_SESSION, kept_projects, strict=True):
            assert key in agent._cursor_managers_by_session
            assert agent._active_projects_by_session[key] is project
        assert all(psutil.pid_exists(pid) for pid in kept_bridges)
        for manager in kept_managers:
            manager.close.assert_not_called()

    def test_ending_a_claude_session_leaves_no_cursor_its_calls_opened_under_any_forwarded_id(
        self, agent: SerenaAgent, listener: FastMCP, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """After S ends, calls of S and its agent A1 resumed under F3 find none of the cursors they opened under F1 and F2."""
        session = {SESSION_ID_ARGUMENT: _CLAUDE_SESSION}
        of_agent = {SESSION_ID_ARGUMENT: _CLAUDE_SESSION, AGENT_ID_ARGUMENT: "A1"}
        call = _forwarded_caller(monkeypatch)

        # session S and its agent A1 activate a project holding data.json and open cursors under F1 and F2
        (tmp_path / "data.json").write_text('{"key": 1}\n')
        project = _activatable_project_at(tmp_path, tmp_path.name)
        project.read_file.side_effect = lambda relative_path: (tmp_path / relative_path).read_text()
        for caller in (session, of_agent):
            assert call(_RecordingActivationTool(agent, project), "F1", **caller) == "activated"
        _restore_without_language_server(agent, project, monkeypatch)
        opened = (("k1", "F1", session), ("k2", "F2", session), ("k3", "F2", of_agent))
        _open_cursors(call, agent, opened)

        response = _client(listener).post(_SESSION_END_PATH, json={"claude_session_id": _CLAUDE_SESSION})
        assert response.status_code == 200, response.text

        for cursor_id, _forwarded, caller in opened:
            answer = _find_after_resuming(call, agent, project, cursor_id, caller)
            assert f"No cursor with id '{cursor_id}'" in answer, f"cursor {cursor_id} outlived the end of its session: {answer!r}"

    def test_a_body_naming_both_a_forwarded_and_a_claude_session_is_refused_and_evicts_nothing(
        self, agent: SerenaAgent, listener: FastMCP, make_go_project: Callable[[str], Project]
    ) -> None:
        # the key carries the Claude Code session id, so the claude_session_id reading alone would evict it
        key = f"session/{_CLAUDE_SESSION}"
        bridges = _open_go_cursor(agent, key, make_go_project("kept"))

        response = _client(listener).post(
            _SESSION_END_PATH, json={"forwarded_session_id": _FORWARDED, "claude_session_id": _CLAUDE_SESSION}
        )

        assert response.status_code == 400, response.text
        assert key in agent._cursor_managers_by_session
        assert key in agent._active_projects_by_session
        assert all(psutil.pid_exists(pid) for pid in bridges)


_SESSION_START_PATH = "/sessions/start"
"""the path on which the brain SessionStart hook registers the Claude Code process of a session"""

_RECORD_END_SECONDS = 1.0
"""the seconds within which the exit of a session's registered process removes the session's records"""


def _records() -> ExplicitProjectRootStore:
    """
    :return: a store over the directory every agent of the suite records into, reading it as a restarted daemon does
    """
    return ExplicitProjectRootStore(SerenaPaths().explicit_project_roots_dir)


def _session_id() -> str:
    """:return: a Claude Code session id no other test uses, since the suite's agents share one store"""
    return uuid.uuid4().hex


@pytest.fixture
def exits_handled(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], threading.Event]:
    """
    :return: given a session id, before its process's exit or registration is handled, the event set once any agent's
        handling of the end of that session's registered process has returned
    """
    events: dict[str, threading.Event] = {}
    handle = ClaudeSessionProcesses._exited

    def handle_and_announce(processes: ClaudeSessionProcesses, process: ClaudeProcess) -> None:
        try:
            handle(processes, process)
        finally:
            if (event := events.get(process.claude_session_id)) is not None:
                event.set()

    monkeypatch.setattr(ClaudeSessionProcesses, "_exited", handle_and_announce)
    return lambda session_id: events.setdefault(session_id, threading.Event())


def _ends(handled: threading.Event, session_id: str) -> bool:
    """
    :param handled: the event the end of the session's registered process sets, from ``exits_handled``
    :param session_id: the session
    :return: whether that end is handled within the plan's bound and leaves no record of the session
    """
    return handled.wait(_RECORD_END_SECONDS) and _records().get(f"session/{session_id}") is None


@pytest.fixture
def children() -> Iterator[Callable[[], subprocess.Popen[bytes]]]:
    """
    :return: a factory starting a child process that runs until its standard input is closed; each still running when
        the test ends is ended
    """
    started: list[subprocess.Popen[bytes]] = []

    def start() -> subprocess.Popen[bytes]:
        child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
        started.append(child)
        return child

    yield start
    for child in started:
        _end(child)


def _end(child: subprocess.Popen[bytes]) -> None:
    """Ends a child the ``children`` factory started, and reaps it."""
    if child.stdin is not None and not child.stdin.closed:
        child.stdin.close()
    child.wait(timeout=_GATE_TIMEOUT)


def _process_start(pid: int) -> str:
    """:return: the start time of the live process of the pid as Claude Code records it: in UTC, as ``ps -o lstart`` prints it"""
    utc = {**os.environ, "TZ": "UTC"}
    return subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, check=True, env=utc).stdout.strip()


def _start_body(session_id: str, child: subprocess.Popen[bytes], process_start: str | None = None) -> dict[str, object]:
    """
    :return: the body with which the brain SessionStart hook registers ``child`` as the Claude Code process of the session
    """
    start = _process_start(child.pid) if process_start is None else process_start
    return {"claude_session_id": session_id, "pid": child.pid, "process_start": start}


def _post_to_restarted_daemon(agent: SerenaAgent, body: dict[str, str]) -> Any:
    """
    Shuts ``agent`` down and posts ``body`` to /sessions/end of a freshly built agent over the same store, as a restarted
    daemon receives it.

    :return: the response
    """
    agent.on_shutdown(timeout=0.1)
    restarted = SerenaAgent(serena_config=SerenaConfig(gui_log_window=False, web_dashboard=False, log_level=logging.ERROR))
    try:
        server = FastMCP(name="Serena")
        SessionEndRoute(restarted).register(server)
        return _client(server).post(_SESSION_END_PATH, json=body)
    finally:
        restarted.on_shutdown(timeout=0.1)


class TestSessionEndRemovesTheEndedSessionsRecords:
    """verifies that /sessions/end removes the explicit-activation records of the session it reports ended, and no others."""

    @pytest.mark.parametrize("receiver", ["writing_agent", "restarted_daemon"])
    def test_ending_a_claude_session_removes_its_records_and_its_agents(
        self, agent: SerenaAgent, listener: FastMCP, children: Callable[[], subprocess.Popen[bytes]], tmp_path: Path, receiver: str
    ) -> None:
        ended, kept = _session_id(), _session_id()
        ended_keys = (f"session/{ended}", f"session/{ended}/agent/A")
        kept_keys = (f"session/{kept}", f"session/{kept}/agent/A")
        for session in (ended, kept):
            child = children()
            agent.register_claude_process(session, child.pid, _process_start(child.pid))
        for key in ended_keys + kept_keys:
            agent._explicit_project_root_store.set(key, str(tmp_path))

        if receiver == "writing_agent":
            response = _client(listener).post(_SESSION_END_PATH, json={"claude_session_id": ended})
        else:
            response = _post_to_restarted_daemon(agent, {"claude_session_id": ended})

        assert response.status_code == 200, response.text
        for key in ended_keys:
            assert _records().get(key) is None, f"the record of {key} outlived the end of its session"
        for key in kept_keys:
            assert _records().get(key) == str(tmp_path), f"the record of {key} was removed by another session's end"

    def test_ending_a_forwarded_session_removes_the_records_keyed_on_it_alone(
        self, agent: SerenaAgent, listener: FastMCP, children: Callable[[], subprocess.Popen[bytes]], tmp_path: Path
    ) -> None:
        forwarded, other_forwarded, session = _session_id(), _session_id(), _session_id()
        ended_keys = (forwarded, f"{forwarded}/agent/A")
        kept_keys = (f"session/{session}", other_forwarded)
        child = children()
        agent.register_claude_process(session, child.pid, _process_start(child.pid))
        for key in ended_keys + kept_keys:
            agent._explicit_project_root_store.set(key, str(tmp_path))

        response = _client(listener).post(_SESSION_END_PATH, json={"forwarded_session_id": forwarded})

        assert response.status_code == 200, response.text
        for key in ended_keys:
            assert _records().get(key) is None, f"the record of {key} outlived the end of its forwarded session"
        for key in kept_keys:
            assert _records().get(key) == str(tmp_path), f"the record of {key} was removed by another session's end"


class TestSessionStartRoute:
    """verifies that the exit of the Claude Code process /sessions/start registers for a session ends the session's records."""

    def test_the_exit_of_the_registered_process_removes_the_sessions_record(
        self,
        agent: SerenaAgent,
        listener: FastMCP,
        children: Callable[[], subprocess.Popen[bytes]],
        exits_handled: Callable[[str], threading.Event],
        tmp_path: Path,
    ) -> None:
        session = _session_id()
        handled = exits_handled(session)
        child = children()

        response = _client(listener).post(_SESSION_START_PATH, json=_start_body(session, child))
        assert response.status_code == 200, response.text
        agent._explicit_project_root_store.set(f"session/{session}", str(tmp_path))
        assert _records().get(f"session/{session}") == str(tmp_path), "the registered session's record was not written"
        _end(child)

        assert _ends(handled, session), "the record outlived the exit of its session's process"

    def test_a_restarted_daemon_awaits_the_exit_of_a_process_registered_before_it_started(
        self,
        agent: SerenaAgent,
        listener: FastMCP,
        children: Callable[[], subprocess.Popen[bytes]],
        exits_handled: Callable[[str], threading.Event],
        tmp_path: Path,
    ) -> None:
        session = _session_id()
        handled = exits_handled(session)
        child = children()
        response = _client(listener).post(_SESSION_START_PATH, json=_start_body(session, child))
        assert response.status_code == 200, response.text
        agent._explicit_project_root_store.set(f"session/{session}", str(tmp_path))
        assert _records().get(f"session/{session}") == str(tmp_path), "the registered session's record was not written"
        agent.on_shutdown(timeout=0.1)

        restarted = SerenaAgent(serena_config=SerenaConfig(gui_log_window=False, web_dashboard=False, log_level=logging.ERROR))
        try:
            _end(child)
            assert _ends(handled, session), "the restarted daemon missed the exit"
        finally:
            restarted.on_shutdown(timeout=0.1)

    def test_a_restarted_daemon_ends_a_session_whose_process_exited_while_it_was_down(
        self,
        agent: SerenaAgent,
        listener: FastMCP,
        children: Callable[[], subprocess.Popen[bytes]],
        exits_handled: Callable[[str], threading.Event],
        tmp_path: Path,
    ) -> None:
        session = _session_id()
        handled = exits_handled(session)
        child = children()
        response = _client(listener).post(_SESSION_START_PATH, json=_start_body(session, child))
        assert response.status_code == 200, response.text
        agent._explicit_project_root_store.set(f"session/{session}", str(tmp_path))
        assert _records().get(f"session/{session}") == str(tmp_path), "the registered session's record was not written"
        agent.on_shutdown(timeout=0.1)
        _end(child)

        restarted = SerenaAgent(serena_config=SerenaConfig(gui_log_window=False, web_dashboard=False, log_level=logging.ERROR))
        try:
            assert _ends(handled, session), "the restarted daemon kept an exited process's session"
        finally:
            restarted.on_shutdown(timeout=0.1)

    @pytest.mark.parametrize("registered", ["exited_process", "other_start_time"])
    def test_registering_a_process_that_is_not_the_sessions_removes_the_sessions_record(
        self,
        agent: SerenaAgent,
        listener: FastMCP,
        children: Callable[[], subprocess.Popen[bytes]],
        exits_handled: Callable[[str], threading.Event],
        tmp_path: Path,
        registered: str,
    ) -> None:
        session = _session_id()
        handled = exits_handled(session)
        response = _client(listener).post(_SESSION_START_PATH, json=_start_body(session, children()))
        assert response.status_code == 200, response.text
        agent._explicit_project_root_store.set(f"session/{session}", str(tmp_path))
        assert _records().get(f"session/{session}") == str(tmp_path), "the registered session's record was not written"
        child = children()
        if registered == "exited_process":
            body = _start_body(session, child)
            _end(child)
        else:
            body = _start_body(session, child, process_start="Thu Jan  1 00:00:00 1970")
        response = _client(listener).post(_SESSION_START_PATH, json=body)
        assert response.status_code == 200, response.text
        assert _ends(handled, session), "the record outlived a registration of no live process"

    def test_the_exit_of_a_process_a_later_registration_replaced_leaves_the_record(
        self,
        agent: SerenaAgent,
        listener: FastMCP,
        children: Callable[[], subprocess.Popen[bytes]],
        exits_handled: Callable[[str], threading.Event],
        tmp_path: Path,
    ) -> None:
        session, witness = _session_id(), _session_id()
        handled, replaced_handled = exits_handled(witness), exits_handled(session)
        first, second = children(), children()
        client = _client(listener)
        for body in (_start_body(session, first), _start_body(witness, first), _start_body(session, second)):
            response = client.post(_SESSION_START_PATH, json=body)
            assert response.status_code == 200, response.text
        for key in (f"session/{session}", f"session/{witness}"):
            agent._explicit_project_root_store.set(key, str(tmp_path))

        _end(first)

        # the witness session, registered with the first process alone, ends by that process's exit
        assert _ends(handled, witness), "the exit of the first process never ended the witness session"
        assert replaced_handled.wait(_RECORD_END_SECONDS), "the exit of the replaced process was never handled"
        assert _records().get(f"session/{session}") == str(tmp_path), "the exit of a replaced process ended the session"

    def test_an_unregistered_sessions_activation_is_kept_in_memory_alone_and_lost_on_a_restart(
        self, agent: SerenaAgent, listener: FastMCP, children: Callable[[], subprocess.Popen[bytes]], tmp_path: Path
    ) -> None:
        registered, unregistered = _session_id(), _session_id()
        response = _client(listener).post(_SESSION_START_PATH, json=_start_body(registered, children()))
        assert response.status_code == 200, response.text

        for session in (registered, unregistered):
            agent._record_explicit_project_root(f"session/{session}", MagicMock(project_root=str(tmp_path)))

        assert _records().get(f"session/{unregistered}") is None, "a restarted daemon would restore an unregistered session"
        assert _records().get(f"session/{registered}") == str(tmp_path), "a restarted daemon would lose a registered session"

    @pytest.mark.parametrize(
        "body",
        [
            {"pid": 1, "process_start": "Thu Jan  1 00:00:00 1970"},
            {"claude_session_id": 7, "pid": 1, "process_start": "Thu Jan  1 00:00:00 1970"},
            {"claude_session_id": "S", "pid": "1", "process_start": "Thu Jan  1 00:00:00 1970"},
            {"claude_session_id": "S", "pid": True, "process_start": "Thu Jan  1 00:00:00 1970"},
            {"claude_session_id": "S", "pid": 1, "process_start": 0},
            ["claude_session_id"],
        ],
        ids=["no_session_id", "session_id_not_a_string", "pid_a_string", "pid_a_bool", "process_start_not_a_string", "not_an_object"],
    )
    def test_a_malformed_body_is_refused(self, listener: FastMCP, body: object) -> None:
        response = _client(listener).post(_SESSION_START_PATH, json=body)

        assert response.status_code == 400, response.text

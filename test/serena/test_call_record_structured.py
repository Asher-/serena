"""
A call that resolves against a project reports, beside its text, that project's root, and a cursor tool reports every cursor it
opened or moved with the path of the file it is on, as the ``root`` and ``cursors`` fields of the result's structured content,
over the MCP server and over the pipe transport alike (task://issue_bin_closure_gate_cursor_path.2). A call resolving against no
project reports neither.
"""

import asyncio
import contextvars
import json
import logging
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from mcp.server.mcpserver.server import MCPServer

from serena.agent import _PIPE_SESSION_ID_VAR, SerenaAgent
from serena.call_record import CallRecord
from serena.config.serena_config import SerenaConfig
from serena.mcp import SerenaFastMCPTool, SerenaPipeFrameHandler
from serena.tools import (
    ActivateProjectTool,
    CursorGrepTool,
    CursorMoveTool,
    CursorStartTool,
    GetCurrentConfigTool,
    StatTool,
    Tool,
)

PACKAGE_FILE = "node_modules/@types/x/package.json"
"""a file whose path holds an '@', as a scoped npm package's does"""

SERVICES_FILE = "test_repo/services.py"
"""a file of the Python test repo, whose symbols its language server resolves"""

HOLD_BOUND_SECONDS = 30.0
"""how long a test waits for a held call to start or end before it fails"""


@contextmanager
def _new_agent() -> Iterator[SerenaAgent]:
    """:return: an agent holding no project, shut down when the block ends; a second one stands for a restarted daemon"""
    serena_agent = SerenaAgent(serena_config=SerenaConfig(gui_log_window=False, web_dashboard=False, log_level=logging.ERROR))
    serena_agent.record_tool_usage = lambda *args, **kwargs: None  # type: ignore[method-assign]
    try:
        yield serena_agent
    finally:
        serena_agent.on_shutdown(timeout=0.1)
        serena_agent.serena_config.projects.close().result(timeout=5)


@pytest.fixture
def agent() -> Iterator[SerenaAgent]:
    """An agent holding no project"""
    with _new_agent() as serena_agent:
        yield serena_agent


@pytest.fixture
def pipe_session() -> str:
    """:return: the pipe session, unique to the test, that every call of the test runs under"""
    return f"test-call-record-{uuid.uuid4().hex}"


@pytest.fixture
def python_agent(python_serena_agent: SerenaAgent, pipe_session: str) -> Iterator[SerenaAgent]:
    """The module's Python test-repo agent with test_repo_python active for the test's session, which is evicted at its end"""
    _call(python_serena_agent, pipe_session, ActivateProjectTool, project="test_repo_python")
    yield python_serena_agent
    python_serena_agent.evict_pipe_session(pipe_session)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """:return: a project root holding '. <Capital>', with a JSON file under a path holding '@'"""
    project_root = tmp_path / "Mr. Robot" / "app"
    package = project_root / PACKAGE_FILE
    package.parent.mkdir(parents=True)
    package.write_text(json.dumps({"name": "x", "version": "1.0.0", "main": "index.js"}, indent=2) + "\n", encoding="utf-8")
    return project_root.resolve()


def _call(
    agent: SerenaAgent, session_id: str, tool_class: type[Tool] | Tool, structured_output: bool | None = None, **arguments: Any
) -> tuple[str, dict[str, Any]]:
    """
    :param session_id: the pipe session the call runs under
    :param tool_class: the agent's tool of this class, or this tool
    :param structured_output: the tool's structured-output setting; False is the claude-code context's
    :return: the text of one call of the tool through an MCP server, and the structured content it answered with
    """
    tool = tool_class if isinstance(tool_class, Tool) else agent.get_tool(tool_class)
    server = MCPServer("test", tools=[SerenaFastMCPTool(tool, openai_tool_compatible=False, structured_output=structured_output)])

    # an in-memory server carries no request headers, so the call runs under a pipe session's key, as a pipe transport's does
    def run() -> Any:
        _PIPE_SESSION_ID_VAR.set(session_id)
        return asyncio.run(server.call_tool(tool.get_name(), arguments))

    result = contextvars.copy_context().run(run)
    text = "".join(block.text for block in result.content if block.type == "text")
    return text, dict(result.structured_content or {})


def _pipe_call(agent: SerenaAgent, session_id: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """:return: the result of one tools/call frame dispatched through the pipe handler, as the daemon dispatches it"""
    frame = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
    response = asyncio.run(SerenaPipeFrameHandler(agent).handle(session_id, frame))
    assert response is not None and "result" in response, response
    return response["result"]


def _python_root(agent: SerenaAgent) -> str:
    """:return: the root of the Python test repo as the agent registered it"""
    registered = agent.serena_config.get_registered_project("test_repo_python")
    assert registered is not None
    return str(registered.project_root)


class TestStructuredRoot:
    def test_existing_project_not_yet_active_reports_its_root(self, python_serena_agent: SerenaAgent, pipe_session: str) -> None:
        text, structured = _call(python_serena_agent, pipe_session, ActivateProjectTool, project="test_repo_python")
        python_serena_agent.evict_pipe_session(pipe_session)
        assert "is activated" in text
        assert structured["root"] == _python_root(python_serena_agent)

    def test_new_activation_reports_root(self, agent: SerenaAgent, root: Path, pipe_session: str) -> None:
        text, structured = _call(agent, pipe_session, ActivateProjectTool, project=str(root))
        assert text.startswith("Created and activated")
        assert structured["root"] == str(root)
        assert structured["result"] == text

    def test_existing_and_already_active_activation_report_root(self, python_agent: SerenaAgent, pipe_session: str) -> None:
        root = python_agent.serena_config.get_registered_project("test_repo_python").project_root
        text, structured = _call(python_agent, pipe_session, ActivateProjectTool, project="test_repo_python")
        assert "is activated" in text
        assert structured["root"] == str(root)
        _, again = _call(python_agent, pipe_session, ActivateProjectTool, project="test_repo_python")
        assert again["root"] == str(root)

    def test_a_read_tool_without_the_root_marker_reports_root(self, agent: SerenaAgent, root: Path, pipe_session: str) -> None:
        _call(agent, pipe_session, ActivateProjectTool, project=str(root))
        text, structured = _call(agent, pipe_session, StatTool, relative_path=PACKAGE_FILE)
        assert PACKAGE_FILE in text and not text.startswith("Error"), text
        assert structured["root"] == str(root)
        assert "cursors" not in structured

    def test_a_call_naming_a_parameter_by_its_alias_reports_root(
        self, agent: SerenaAgent, root: Path, pipe_session: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(StatTool, "get_param_aliases", classmethod(lambda cls: {"path": "relative_path"}))
        _call(agent, pipe_session, ActivateProjectTool, project=str(root))
        text, structured = _call(agent, pipe_session, StatTool, path=PACKAGE_FILE)
        assert PACKAGE_FILE in text and not text.startswith("Error"), text
        assert structured["root"] == str(root)

    def test_a_tool_without_structured_output_still_reports_root(self, agent: SerenaAgent, root: Path, pipe_session: str) -> None:
        _call(agent, pipe_session, ActivateProjectTool, project=str(root))
        text, structured = _call(agent, pipe_session, StatTool, structured_output=False, relative_path=PACKAGE_FILE)
        assert structured == {"result": text, "root": str(root)}

    def test_call_resolving_against_no_project_reports_no_root(self, agent: SerenaAgent, pipe_session: str) -> None:
        _, structured = _call(agent, pipe_session, GetCurrentConfigTool)
        assert "root" not in structured
        assert "cursors" not in structured


class TestStructuredCursors:
    def test_cursor_start_reports_its_cursor_and_file(self, agent: SerenaAgent, root: Path, pipe_session: str) -> None:
        _call(agent, pipe_session, ActivateProjectTool, project=str(root))
        _, structured = _call(
            agent,
            pipe_session,
            CursorStartTool,
            name_path="version",
            relative_path=PACKAGE_FILE,
            because="to test the structured cursor",
            cursor_id="s1",
        )
        assert structured["root"] == str(root)
        assert structured["cursors"] == {"s1": PACKAGE_FILE}

    def test_cursor_move_reports_the_moved_cursor_and_its_file(self, python_agent: SerenaAgent, pipe_session: str) -> None:
        _call(
            python_agent,
            pipe_session,
            CursorStartTool,
            name_path="UserService",
            relative_path=SERVICES_FILE,
            edge_types=["contains"],
            because="to test the structured move",
            cursor_id="m1",
        )
        text, structured = _call(
            python_agent, pipe_session, CursorMoveTool, cursor_id="m1", target_name="create_user", because="to test the move"
        )
        assert structured.get("cursors") == {"m1": SERVICES_FILE}, text
        assert structured["root"] == _python_root(python_agent)

    def test_cursor_grep_reports_every_cursor_it_opens(self, python_agent: SerenaAgent, pipe_session: str) -> None:
        text, structured = _call(
            python_agent,
            pipe_session,
            CursorGrepTool,
            substring_pattern=r"def (get_user|list_users)\(",
            relative_path=SERVICES_FILE,
            because="to test the structured grep",
        )
        opened = [line.split("]")[0].lstrip("[") for line in text.splitlines() if line.startswith("[")]
        assert len(opened) == 2, text
        assert structured["cursors"] == dict.fromkeys(opened, SERVICES_FILE)
        assert structured["root"] == _python_root(python_agent)


class TestCallRecord:
    def test_a_call_with_no_open_record_records_nothing(self) -> None:
        CallRecord.record_root("/r")
        CallRecord.record_cursor("c1", "a.py")
        with CallRecord.opened() as record:
            pass
        assert record.fields() == {}

    def test_an_open_record_holds_the_root_and_each_cursor_on_a_file(self) -> None:
        with CallRecord.opened() as record:
            CallRecord.record_root("/r")
            CallRecord.record_cursor("c1", "a.py")
            CallRecord.record_cursor("c2", None)
            CallRecord.record_cursor("c3", "b.py")
        assert record.fields() == {"root": "/r", "cursors": {"c1": "a.py", "c3": "b.py"}}

    def test_a_snapshot_does_not_change_when_the_record_does(self) -> None:
        with CallRecord.opened() as record:
            CallRecord.record_cursor("c1", "a.py")
            snapshot = record.fields()
            CallRecord.record_cursor("c2", "b.py")
        assert snapshot == {"cursors": {"c1": "a.py"}}

    def test_an_abandoned_record_reports_the_abandonment_root_alone(self) -> None:
        CallRecord.record_abandonment("/unrecorded")
        with CallRecord.opened() as record:
            CallRecord.record_root("/task")
            CallRecord.record_cursor("c1", "a.py")
            CallRecord.record_abandonment("/r")
        assert record.fields() == {"root": "/r"}

    def test_a_record_abandoned_with_no_root_reports_nothing(self) -> None:
        with CallRecord.opened() as record:
            CallRecord.record_root("/task")
            CallRecord.record_abandonment(None)
        assert record.fields() == {}


class TestPipeTransport:
    """the daemon's pipe transport, which serves the MCP host that spawns src/serena/pipe.py, answers with the same structured content"""

    def test_pipe_call_recording_nothing_answers_text_only(self, agent: SerenaAgent, pipe_session: str) -> None:
        answer = _pipe_call(agent, pipe_session, "get_current_config", {})
        assert "structuredContent" not in answer, answer
        assert answer["content"][0]["text"]

    def test_pipe_activation_and_cursor_report_root_and_cursors(self, agent: SerenaAgent, root: Path, pipe_session: str) -> None:
        activation = _pipe_call(agent, pipe_session, "activate_project", {"project": str(root)})
        assert activation["structuredContent"]["root"] == str(root)
        assert activation["structuredContent"]["result"] == activation["content"][0]["text"]
        start = _pipe_call(
            agent,
            pipe_session,
            "cursor_start",
            {"name_path": "version", "relative_path": PACKAGE_FILE, "because": "to test the pipe", "cursor_id": "p1"},
        )
        assert start["structuredContent"]["root"] == str(root)
        assert start["structuredContent"]["cursors"] == {"p1": PACKAGE_FILE}


class TestRestoredProject:
    """a call that restores its session's project after a daemon restart reports that project's root"""

    def test_a_call_restoring_its_session_project_reports_root(self, agent: SerenaAgent, root: Path, pipe_session: str) -> None:
        _call(agent, pipe_session, ActivateProjectTool, project=str(root))
        with _new_agent() as restarted:
            text, structured = _call(restarted, pipe_session, StatTool, relative_path=PACKAGE_FILE)
        assert PACKAGE_FILE in text and not text.startswith("Error"), text
        assert structured["root"] == str(root)


class _HeldReadTool(Tool):
    """A read whose call holds until the test releases it, so the next call of its session waits in the session's queue."""

    def __init__(self, agent: SerenaAgent) -> None:
        super().__init__(agent)
        self.entered = threading.Event()
        self.release = threading.Event()

    def apply(self) -> str:
        """:return: a fixed text, once the test releases the call"""
        self.entered.set()
        self.release.wait()
        return "read"

    @contextmanager
    def holding(self, session_id: str) -> Iterator[None]:
        """Runs a call of this tool under the session for the block, so a call of the session issued in it waits"""
        context = contextvars.copy_context()
        context.run(_PIPE_SESSION_ID_VAR.set, session_id)
        held = context.run(self._issue_call, False, True, None)
        try:
            assert self.entered.wait(HOLD_BOUND_SECONDS), "the holding call never started"
            yield
        finally:
            self.release.set()
        held.future.result(timeout=HOLD_BOUND_SECONDS)


class TestAbandonedCall:
    """a call abandoned at its deadline, before its task ever ran, still reports the root of its session's project"""

    def test_a_call_abandoned_before_its_task_starts_reports_root(
        self, agent: SerenaAgent, root: Path, pipe_session: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _call(agent, pipe_session, ActivateProjectTool, project=str(root))
        holder = _HeldReadTool(agent)
        monkeypatch.setattr(holder, "is_active", lambda: True)
        with holder.holding(pipe_session):
            # the deadline is shortened only once the holding call runs, which keeps the deadline it was issued with
            monkeypatch.setattr(agent.serena_config, "tool_timeout", 1.0)
            answer = _pipe_call(agent, pipe_session, "stat", {"relative_path": PACKAGE_FILE})
        assert "timed out" in answer["content"][0]["text"], answer
        assert answer["structuredContent"]["root"] == str(root)


class _RecordingHeldTool(_HeldReadTool):
    """A read that records a cursor, holds until released, and records another: a task that runs on past its deadline"""

    def __init__(self, agent: SerenaAgent) -> None:
        super().__init__(agent)
        self.recorded = threading.Event()

    def apply(self) -> str:
        """:return: a fixed text, once the test releases the call"""
        CallRecord.record_cursor("early", PACKAGE_FILE)
        result = super().apply()
        CallRecord.record_cursor("late", PACKAGE_FILE)
        self.recorded.set()
        return result


class TestCallAbandonedWhileRunning:
    """a call abandoned at its deadline while its task runs reports its root alone, never what the running task records"""

    def test_a_call_abandoned_while_its_task_runs_reports_root_alone(
        self, agent: SerenaAgent, root: Path, pipe_session: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _call(agent, pipe_session, ActivateProjectTool, project=str(root))
        running = _RecordingHeldTool(agent)
        monkeypatch.setattr(running, "is_active", lambda: True)
        monkeypatch.setattr(agent.serena_config, "tool_timeout", 1.0)
        text, structured = _call(agent, pipe_session, running)
        running.release.set()
        assert running.recorded.wait(HOLD_BOUND_SECONDS), "the abandoned task never ran on"
        assert "timed out" in text, text
        assert structured == {"result": text, "root": str(root)}

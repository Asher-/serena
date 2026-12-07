"""
A call through the MCP server reports, beside its text, the project root it resolved against and every cursor it opened or
moved, as the ``root`` and ``cursors`` fields of the result's structured content (task://issue_bin_closure_gate_cursor_path.2).
brain's hooks/track-serena-cursor-path.sh reads these fields instead of parsing the text.
"""

import asyncio
import contextvars
import json
import logging
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from mcp.server.mcpserver.server import MCPServer

from serena.agent import _PIPE_SESSION_ID_VAR, SerenaAgent
from serena.config.serena_config import SerenaConfig
from serena.mcp import SerenaFastMCPTool
from serena.tools import ActivateProjectTool, CursorGrepTool, CursorMoveTool, CursorStartTool, GetCurrentConfigTool, Tool
from serena.tools.tools_base import _CALL_RECORD_VAR, record_call_cursor, record_call_root

PACKAGE_FILE = "node_modules/@types/x/package.json"
"""a file whose path holds an '@', as a scoped npm package's does"""

SERVICES_FILE = "test_repo/services.py"
"""a file of the Python test repo, whose symbols its language server resolves"""


@pytest.fixture
def agent() -> Iterator[SerenaAgent]:
    """An agent holding no project"""
    serena_agent = SerenaAgent(serena_config=SerenaConfig(gui_log_window=False, web_dashboard=False, log_level=logging.ERROR))
    serena_agent.record_tool_usage = lambda *args, **kwargs: None  # type: ignore[method-assign]
    yield serena_agent
    serena_agent.on_shutdown(timeout=0.1)
    serena_agent.serena_config.projects.close().result(timeout=5)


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


def _call(agent: SerenaAgent, session_id: str, tool_class: type[Tool], **arguments: Any) -> tuple[str, dict[str, Any]]:
    """
    :param session_id: the pipe session the call runs under
    :return: the text of one call of the tool through an MCP server, and the structured content it answered with
    """
    server = MCPServer("test")
    tool = agent.get_tool(tool_class)
    server._tool_manager._tools[tool.get_name()] = SerenaFastMCPTool(tool, openai_tool_compatible=False, structured_output=None)

    # an in-memory server carries no request headers, so the call runs under a pipe session's key, as a pipe transport's does
    def run() -> Any:
        _PIPE_SESSION_ID_VAR.set(session_id)
        return asyncio.run(server.call_tool(tool.get_name(), arguments))

    result = contextvars.copy_context().run(run)
    text = "".join(block.text for block in result.content if block.type == "text")
    return text, dict(result.structured_content or {})


class TestStructuredRoot:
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


class TestCallRecordFunctions:
    def test_record_call_root_outside_an_mcp_call_records_nothing(self) -> None:
        def outside() -> None:
            record_call_root("/r")
            assert _CALL_RECORD_VAR.get() is None

        contextvars.copy_context().run(outside)

    def test_record_call_root_inside_an_mcp_call_records_the_root(self) -> None:
        call_record: dict[str, Any] = {}

        def inside() -> None:
            _CALL_RECORD_VAR.set(call_record)
            record_call_root("/r")

        contextvars.copy_context().run(inside)
        assert call_record == {"root": "/r"}

    def test_record_call_cursor_records_cursors_on_a_file_and_skips_one_on_none(self) -> None:
        call_record: dict[str, Any] = {}

        def inside() -> None:
            _CALL_RECORD_VAR.set(call_record)
            record_call_cursor("c1", "a.py")
            record_call_cursor("c2", None)
            record_call_cursor("c3", "b.py")

        contextvars.copy_context().run(inside)
        assert call_record == {"cursors": {"c1": "a.py", "c3": "b.py"}}

    def test_record_call_cursor_outside_an_mcp_call_records_nothing(self) -> None:
        def outside() -> None:
            record_call_cursor("c1", "a.py")
            assert _CALL_RECORD_VAR.get() is None

        contextvars.copy_context().run(outside)

    def test_with_project_root_of_no_project_returns_the_result_unchanged_and_records_no_root(self) -> None:
        call_record: dict[str, Any] = {}

        def inside() -> str:
            _CALL_RECORD_VAR.set(call_record)
            return Tool._with_project_root("text", None)

        assert contextvars.copy_context().run(inside) == "text"
        assert call_record == {}

    def test_with_project_root_of_a_project_opens_the_result_with_its_root_and_records_it(self, load_project: Any, root: Path) -> None:
        project = load_project(root)
        call_record: dict[str, Any] = {}

        def inside() -> str:
            _CALL_RECORD_VAR.set(call_record)
            return Tool._with_project_root("text", project)

        assert contextvars.copy_context().run(inside) == f"root: {project.project_root}\ntext"
        assert call_record == {"root": project.project_root}

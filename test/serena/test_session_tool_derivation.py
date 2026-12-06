"""Tests deriving each session's active tools from the project that session holds.

These pin ``pg://serena/session/tool/derivation``: the tools active for a session follow from the daemon's
configuration and that session's project alone, so another session's project -- its ``read_only`` setting or
its tool exclusions -- never enables or disables a tool for it (bug://serena/agent/tool/set/session/sharing).
"""

from __future__ import annotations

import contextvars
import logging
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import TypeVar

import pytest

from serena.agent import _PIPE_SESSION_ID_VAR, _SESSION_KEY_VAR, SerenaAgent
from serena.config.serena_config import ProjectConfig, ProjectRegistry, RegisteredProject, SerenaConfig
from serena.constants import SERENA_MANAGED_DIR_NAME
from serena.project import Project
from serena.tools.config_tools import OpenDashboardTool
from serena.tools.file_tools import CreateTextFileTool
from test.serena.ends import end_with_test
from test.serena.test_session_project_binding import _HANG_GUARD_SECONDS
from test.serena.test_streamable_http_cc_session_key import _make_mcp_ctx

T = TypeVar("T")

_EDITING_TOOL = "create_text_file"
"""a tool a read_only project excludes"""

_EXCLUDABLE_TOOL = "find_file"
"""a tool a project's ``excluded_tools`` names in the exclusion test"""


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

    def activate(self, session: str, project: Project) -> None:
        """Activates ``project`` for ``session`` through the agent's activation path."""
        self.run(session, lambda: self._agent._activate_project(project))

    def tool_is_active(self, session: str, tool_name: str) -> bool:
        """:return: whether ``tool_name`` is active for ``session``"""
        return self.run(session, lambda: self._agent.tool_is_active(tool_name))


def _project(root: Path, name: str, read_only: bool = False, excluded_tools: list[str] | None = None) -> Project:
    """
    :param root: the project root, created if absent
    :param name: the project name
    :param read_only: whether the project is read-only
    :param excluded_tools: the tools the project excludes
    :return: a project with no languages, so activating it starts no language server
    """
    root.mkdir(parents=True, exist_ok=True)
    config = ProjectConfig(
        project_name=name,
        language_servers=[],
        ignored_paths=[],
        excluded_tools=excluded_tools or [],
        read_only=read_only,
        ignore_all_files_in_gitignore=True,
        initial_prompt="",
        encoding="utf-8",
    )
    return _registered(
        Project(project_root=str(root), project_config=config, serena_config=SerenaConfig(gui_log_window=False, web_dashboard=False))
    )


def _registered(project: Project) -> Project:
    """
    :return: the project, registered in a registry of its own, which persists nothing, since an instance of no registration
        may not be held; the project and the registry end with the test
    """
    registry = ProjectRegistry()
    registry.register(RegisteredProject.from_project_instance(project))
    end_with_test(registry.close)
    end_with_test(lambda: project.shutdown(timeout=0.1))
    return project


def _write_project_yml(root: Path, name: str, read_only: bool) -> Path:
    """
    :param root: the project root, created here
    :param name: the project name
    :param read_only: the value of the project.yml's ``read_only`` key
    :return: ``root``, holding a project.yml of a project with no languages, so activating it starts no language server
    """
    serena_dir = root / SERENA_MANAGED_DIR_NAME
    serena_dir.mkdir(parents=True)
    (serena_dir / ProjectConfig.SERENA_PROJECT_FILE).write_text(
        f"project_name: {name}\nlanguages: []\nread_only: {str(read_only).lower()}\n", encoding="utf-8"
    )
    return root


@pytest.fixture
def agent() -> Iterator[SerenaAgent]:
    """A minimal agent holding no project."""
    serena_config = SerenaConfig(gui_log_window=False, web_dashboard=False)
    serena_agent = SerenaAgent(serena_config=serena_config)
    yield serena_agent
    serena_agent.on_shutdown(timeout=0.5)
    # the agent was given its configuration, so the registry its activations registered in closes after its shutdown
    serena_config.projects.close().result(timeout=5)


@pytest.fixture(autouse=True)
def _no_pipe_session() -> Iterator[None]:
    """Keeps the pipe transport's session id out of scope, so the session key alone identifies a session."""
    token = _PIPE_SESSION_ID_VAR.set(None)
    yield
    _PIPE_SESSION_ID_VAR.reset(token)


class TestToolsDeriveFromOwnSessionProject:
    """pg://serena/session/tool/derivation"""

    def test_read_only_project_of_another_session_leaves_editing_tools_active(self, agent: SerenaAgent, tmp_path: Path) -> None:
        """Session 1 holds a writable project; session 2's read_only project disables editing for session 2 alone."""
        sessions = _Sessions(agent)
        sessions.activate("cc-session-1", _project(tmp_path / "writable", "writable"))
        sessions.activate("cc-session-2", _project(tmp_path / "read-only", "read-only", read_only=True))

        assert sessions.tool_is_active("cc-session-1", _EDITING_TOOL), "session 2's read_only project disabled editing for session 1"
        assert not sessions.tool_is_active("cc-session-2", _EDITING_TOOL), "session 2's read_only project left editing active for it"

    def test_read_only_in_project_yml_disables_editing_for_its_session_alone(self, agent: SerenaAgent, tmp_path: Path) -> None:
        """
        Session 1 activates a project whose project.yml leaves it writable, and session 2 one whose project.yml sets read_only:
        editing stays active for session 1 and is inactive for session 2.
        """
        sessions = _Sessions(agent)
        writable = _write_project_yml(tmp_path / "writable", "writable", read_only=False)
        read_only = _write_project_yml(tmp_path / "read-only", "read-only", read_only=True)
        sessions.run("cc-session-1", lambda: agent.activate_project_from_path_or_name(str(writable)))
        sessions.run("cc-session-2", lambda: agent.activate_project_from_path_or_name(str(read_only)))

        assert sessions.tool_is_active("cc-session-1", _EDITING_TOOL), "session 2's project.yml read_only disabled editing for session 1"
        assert not sessions.tool_is_active("cc-session-2", _EDITING_TOOL), "session 2's project.yml read_only left editing active for it"

    def test_writable_project_of_another_session_leaves_read_only_session_without_editing(self, agent: SerenaAgent, tmp_path: Path) -> None:
        """Session 1 holds a read_only project; session 2's writable project enables editing for session 2 alone."""
        sessions = _Sessions(agent)
        sessions.activate("cc-session-1", _project(tmp_path / "read-only", "read-only", read_only=True))
        sessions.activate("cc-session-2", _project(tmp_path / "writable", "writable"))

        assert not sessions.tool_is_active("cc-session-1", _EDITING_TOOL), "session 2's writable project enabled editing for session 1"
        assert sessions.tool_is_active("cc-session-2", _EDITING_TOOL), "session 2's writable project left editing inactive for it"

    def test_tool_exclusion_of_another_sessions_project_leaves_tool_active(self, agent: SerenaAgent, tmp_path: Path) -> None:
        """Session 2's project excludes a tool; that tool stays active for session 1."""
        sessions = _Sessions(agent)
        sessions.activate("cc-session-1", _project(tmp_path / "plain", "plain"))
        sessions.activate("cc-session-2", _project(tmp_path / "excluding", "excluding", excluded_tools=[_EXCLUDABLE_TOOL]))

        assert sessions.tool_is_active("cc-session-1", _EXCLUDABLE_TOOL), "session 2's tool exclusion disabled the tool for session 1"
        assert not sessions.tool_is_active("cc-session-2", _EXCLUDABLE_TOOL), "session 2's tool exclusion left the tool active for it"

    def test_modes_set_by_another_session_leave_the_tools_a_session_derives_unchanged(self, agent: SerenaAgent, tmp_path: Path) -> None:
        """Session 2 sets its modes; session 1, activating a project afterwards, derives its tools without session 2's modes."""
        sessions = _Sessions(agent)
        sessions.activate("cc-session-1", _project(tmp_path / "plain", "plain"))
        tools_before = sessions.run("cc-session-1", agent.get_active_tool_names)

        sessions.run("cc-session-2", lambda: agent.set_modes(["no-memories"]))
        sessions.activate("cc-session-1", _project(tmp_path / "plain-2", "plain-2"))

        assert sessions.run("cc-session-2", agent.get_active_tool_names) != tools_before, "session 2's modes left its own tools unchanged"
        assert sessions.run("cc-session-1", agent.get_active_tool_names) == tools_before, (
            "session 2's modes changed the tools session 1 derives"
        )

    def test_session_holding_no_project_is_answered_from_the_configuration(self, agent: SerenaAgent, tmp_path: Path) -> None:
        """Session 1 holds a read_only project; session 2, holding none, has the editing tools the Serena configuration gives."""
        sessions = _Sessions(agent)
        sessions.activate("cc-session-1", _project(tmp_path / "read-only", "read-only", read_only=True))

        assert sessions.tool_is_active("cc-session-2", _EDITING_TOOL), "a session holding no project was answered from another's"

    def test_session_holding_no_project_is_answered_with_the_modes_of_the_configuration(self, agent: SerenaAgent) -> None:
        """Session 1 sets its modes; session 2, which has activated nothing, has the modes the Serena configuration gives."""
        sessions = _Sessions(agent)
        configured = sorted(mode.name for mode in agent._config_active_modes.get_modes())
        sessions.run("cc-session-1", lambda: agent.set_modes(["no-memories"]))

        assert sessions.run("cc-session-1", lambda: sorted(mode.name for mode in agent.get_active_modes().get_modes())) != configured, (
            "session 1's set_modes left its own modes unchanged"
        )
        assert sessions.run("cc-session-2", lambda: sorted(mode.name for mode in agent.get_active_modes().get_modes())) == configured, (
            "a session holding no project was answered with another session's modes"
        )

    def test_caller_outside_any_session_is_answered_from_the_single_slot(self, agent: SerenaAgent, tmp_path: Path) -> None:
        """A caller outside any session activates a read_only project; a session holding a writable project keeps editing."""
        sessions = _Sessions(agent)
        sessions.activate("cc-session-1", _project(tmp_path / "writable", "writable"))
        agent._activate_project(_project(tmp_path / "read-only", "read-only", read_only=True))

        assert not agent.tool_is_active(_EDITING_TOOL), "the caller outside any session was not answered from its own read_only project"
        assert sessions.tool_is_active("cc-session-1", _EDITING_TOOL), "the single slot's read_only project disabled editing for session 1"


class TestToolCallsAnsweredFromOwnSessionTools:
    """pg://serena/session/tool/derivation"""

    def test_editing_call_of_each_session_is_admitted_by_its_own_project(self, agent: SerenaAgent, tmp_path: Path) -> None:
        """
        Through the tool-call path, session 1's create_text_file call writes into its writable project, while session 2's,
        whose project is read_only, is refused as inactive and writes nothing.
        """
        writable = _project(tmp_path / "writable", "writable")
        read_only = _project(tmp_path / "read-only", "read-only", read_only=True)
        sessions = _Sessions(agent)
        sessions.activate("cc-session-1", writable)
        sessions.activate("cc-session-2", read_only)
        tool = CreateTextFileTool(agent)

        written = tool._issue_call(False, True, _make_mcp_ctx(forwarded_header="cc-session-1"), relative_path="new.txt", content="x")
        refused = tool._issue_call(False, True, _make_mcp_ctx(forwarded_header="cc-session-2"), relative_path="new.txt", content="x")

        written_result = written.result(timeout=_HANG_GUARD_SECONDS)
        assert (Path(writable.project_root) / "new.txt").read_text() == "x", written_result
        refused_result = refused.result(timeout=_HANG_GUARD_SECONDS)
        assert refused_result.startswith(f"Error: Tool '{_EDITING_TOOL}' is not active"), refused_result
        assert not (Path(read_only.project_root) / "new.txt").exists(), "session 2's refused call wrote into its read_only project"


class TestActiveToolsOutsideTheExposedSet:
    """sg://serena/agent/fn/update/active/tools, route unexposed"""

    def test_project_including_an_unexposed_optional_tool_is_warned_of(
        self, agent: SerenaAgent, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """
        Session 1 activates a project whose configuration includes an optional tool the exposed tool set leaves out: the tool
        is active for session 1, and a warning names it.
        """
        unexposed = OpenDashboardTool.get_name_from_cls()
        assert unexposed not in agent._exposed_tools.tool_names, f"{unexposed} is exposed, so including it leaves no active tool unexposed"
        root = tmp_path / "including"
        root.mkdir()
        config = ProjectConfig(project_name="including", language_servers=[], included_optional_tools=[unexposed])
        project = _registered(Project(project_root=str(root), project_config=config, serena_config=agent.serena_config))
        sessions = _Sessions(agent)

        with caplog.at_level(logging.WARNING, logger="serena.agent"):
            sessions.activate("cc-session-1", project)

        assert sessions.tool_is_active("cc-session-1", unexposed), f"the project's inclusion left {unexposed} inactive for session 1"
        warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
        assert any(unexposed in message for message in warnings), f"no warning named the unexposed active tool: {warnings}"

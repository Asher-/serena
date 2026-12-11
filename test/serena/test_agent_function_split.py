"""
Characterization tests of the prompt parameters :class:`SerenaAgent` derives for its agent interface and language backend.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterator

import pytest

import serena.agent
from serena.agent import SerenaAgent, ToolSet
from serena.config.serena_config import AgentInterface, ProjectConfig, SerenaConfig
from serena.language_backend import BuiltinLanguageBackend
from serena.tools import DeleteLinesTool, FindSymbolTool, ReadFileTool, RenameSymbolTool
from solidlsp.ls_config import LanguageServerId
from test.serena.ends import config_closed_with_test

_LEGACY_TOOL_NAMES = {"former_find_symbol": "find_symbol", "former_read_file": "read_file"}
"""legacy tool names, each mapped to the name of the tool that replaced it"""


def _jetbrains_agent(monkeypatch: pytest.MonkeyPatch, agent_interface: AgentInterface, excluded_apis: list[str]) -> SerenaAgent:
    """
    :param agent_interface: the agent interface of the agent
    :param excluded_apis: the REPL facades and facade methods the agent's configuration excludes
    :return: an agent with the JetBrains backend, which replaces some tools, and with legacy tool names in effect
    """
    monkeypatch.setattr(serena.agent, "serena_version", lambda: "test")
    monkeypatch.setattr(ToolSet, "LEGACY_TOOL_NAME_MAPPING", _LEGACY_TOOL_NAMES)
    config = SerenaConfig(gui_log_window=False, web_dashboard=False, log_level=logging.ERROR)
    config.agent_interface = agent_interface
    config.language_backend = BuiltinLanguageBackend.JETBRAINS.get_instance()
    config.excluded_apis = excluded_apis
    return SerenaAgent(serena_config=config)


@pytest.fixture
def tools_agent(monkeypatch: pytest.MonkeyPatch) -> Iterator[SerenaAgent]:
    a = _jetbrains_agent(monkeypatch, AgentInterface.TOOLS, [])
    yield a
    a.on_shutdown(timeout=0.1)


@pytest.fixture
def repl_agent(monkeypatch: pytest.MonkeyPatch) -> Iterator[SerenaAgent]:
    """
    :return: an agent with the REPL interface whose JetBrains rename method is excluded, so that the rename tool is replaced by a
        tool with no enabled facade method
    """
    a = _jetbrains_agent(monkeypatch, AgentInterface.REPL, ["jb.rename"])
    yield a
    a.on_shutdown(timeout=0.1)


def test_tools_interface_prompt_params_map_each_legacy_name_to_its_tool_name(tools_agent: SerenaAgent) -> None:
    params = tools_agent._get_prompt_params()

    assert params.tool_names_mapping["former_find_symbol"] == "find_symbol"
    assert params.tool_names_mapping["former_read_file"] == "read_file"
    assert params.get_function_name(FindSymbolTool) == "jet_brains_find_symbol"
    assert params.get_function_name(ReadFileTool) == "read_file"
    assert params.available_tools == {tool.get_name() for tool in tools_agent.get_exposed_tool_instances()}
    assert tools_agent._get_prompt_params() is params


def test_repl_interface_prompt_params_name_each_tool_by_its_facade_method(repl_agent: SerenaAgent) -> None:
    params = repl_agent._get_prompt_params()

    assert params.tool_names_mapping["former_find_symbol"] == "jb.find_symbol"
    assert params.tool_names_mapping["former_read_file"] == "fs.read_file"
    assert params.get_function_name(FindSymbolTool) == "jb.find_symbol"
    assert params.get_function_name(ReadFileTool) == "fs.read_file"
    assert params.get_function_name(RenameSymbolTool) == "rename_symbol"
    assert params.get_function_name(DeleteLinesTool) == "delete_lines"
    assert {"jet_brains_find_symbol", "read_file", "activate_project"} <= params.available_tools
    assert repl_agent._get_prompt_params() is params


def test_a_startup_project_first_written_is_activated_off_the_main_thread(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "main.py").write_text("print('Python')", encoding="utf-8")
    scanning_threads: list[str] = []
    detect = ProjectConfig._languages_detected_in_tree
    # each scan of a tree for its languages records the thread it runs on
    monkeypatch.setattr(
        ProjectConfig,
        "_languages_detected_in_tree",
        classmethod(lambda cls, root: scanning_threads.append(threading.current_thread().name) or detect(root)),
    )
    config = config_closed_with_test(SerenaConfig(gui_log_window=False, web_dashboard=False, log_level=logging.ERROR))

    agent = SerenaAgent(project=str(tmp_path), serena_config=config)
    try:
        # the first caller waits for the activation run off the main thread
        project = agent.get_active_project()
    finally:
        agent.on_shutdown(timeout=0.1)

    assert scanning_threads == ["startup-activation"]
    assert project is not None and project.project_config.language_servers == [LanguageServerId.PYTHON]

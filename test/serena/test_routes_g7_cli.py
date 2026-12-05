"""Route tests for the command helpers and commands of serena.cli, run without a language server, browser or window."""

import logging
import os
import threading
from logging import Logger
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import click
import pytest
from click.testing import CliRunner

import serena.agent
import serena.cli as cli
import serena.project_server
from serena.cli import MemoryCommands, ProjectCommands, SerenaConfigCommands, TopLevelCommands
from serena.config.serena_config import SerenaPaths
from solidlsp import SolidLanguageServer

_BOUND = 5.0
"""the seconds a test waits at most for an event another thread sets"""


@pytest.fixture
def config(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """The configuration every command loads, in place of the user's configuration file."""
    loaded = MagicMock()
    monkeypatch.setattr(cli.SerenaConfig, "from_config_file", MagicMock(return_value=loaded))
    return loaded


@pytest.fixture
def proj(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> MagicMock:
    """The project every command loads through ``Project.load``, rooted at ``tmp_path``."""
    loaded = MagicMock(project_root=str(tmp_path))
    monkeypatch.setattr(cli.Project, "load", MagicMock(return_value=loaded))
    return loaded


def _source_file(path: Path) -> SimpleNamespace:
    return SimpleNamespace(dir_entry=SimpleNamespace(path=str(path)), rel_path=path.name)


def test_find_analyzable_file_skips_unreadable_and_small_files(tmp_path: Path) -> None:
    (tmp_path / "small.py").write_text("x")
    (tmp_path / "large.py").write_text("x" * 1001)
    files = [_source_file(tmp_path / name) for name in ("gone.py", "small.py", "large.py")]
    project = MagicMock(gather_source_files=MagicMock(return_value=files))
    assert ProjectCommands._find_analyzable_file(project) == "large.py"


def test_load_memory_manager_returns_the_registered_projects_memory_manager(config: MagicMock) -> None:
    registered = config.get_registered_project.return_value
    manager = MemoryCommands._load_memory_manager("p")
    assert manager is registered.get_project_instance.return_value.memory_manager
    config.projects.close.assert_called_once_with()


def test_load_memory_manager_refuses_an_unregistered_project(config: MagicMock) -> None:
    config.get_registered_project.return_value = None
    with pytest.raises(click.UsageError, match="No Serena project found for 'p'"):
        MemoryCommands._load_memory_manager("p")
    config.projects.close.assert_called_once_with()


@pytest.fixture
def project_steps(monkeypatch: pytest.MonkeyPatch, config: MagicMock) -> SimpleNamespace:
    """Stand-ins for the project creation and indexing that the create and index commands run."""
    steps = SimpleNamespace(create=MagicMock(), index=MagicMock())
    monkeypatch.setattr(ProjectCommands, "_create_project", staticmethod(steps.create))
    monkeypatch.setattr(ProjectCommands, "_index_project", staticmethod(steps.index))
    return steps


def test_index_indexes_a_registered_project(project_steps: SimpleNamespace, config: MagicMock, tmp_path: Path) -> None:
    result = CliRunner().invoke(ProjectCommands.index, [str(tmp_path)])
    assert result.exit_code == 0, result.output
    project_steps.create.assert_not_called()
    assert project_steps.index.call_args.args[0] is config.get_registered_project.return_value


def test_index_reports_a_failed_auto_creation(project_steps: SimpleNamespace, config: MagicMock, tmp_path: Path) -> None:
    config.get_registered_project.return_value = None
    project_steps.create.side_effect = RuntimeError("cannot create")
    result = CliRunner().invoke(ProjectCommands.index, [str(tmp_path)])
    assert result.exit_code == 1
    assert "cannot create" in result.output
    project_steps.index.assert_not_called()


def test_config_edit_opens_the_configuration_file(monkeypatch: pytest.MonkeyPatch, config: MagicMock) -> None:
    opened = MagicMock()
    monkeypatch.setattr(cli, "_open_in_editor", opened)
    config.config_file_path = "/config/serena_config.yml"
    result = CliRunner().invoke(SerenaConfigCommands.edit, [])
    assert result.exit_code == 0, result.output
    opened.assert_called_once_with("/config/serena_config.yml")
    config.projects.close.assert_called_once_with()


@pytest.mark.parametrize(("absolute", "ignored", "word"), [(True, True, "IS"), (False, False, "IS NOT")])
def test_is_ignored_path_reports_the_relative_path_and_whether_it_is_ignored(
    config: MagicMock, proj: MagicMock, tmp_path: Path, absolute: bool, ignored: bool, word: str
) -> None:
    proj.is_ignored_path.return_value = ignored
    path = str(tmp_path / "a.py") if absolute else "a.py"
    result = CliRunner().invoke(ProjectCommands.is_ignored_path, [path, str(tmp_path)])
    assert result.exit_code == 0, result.output
    proj.is_ignored_path.assert_called_once_with("a.py")
    assert f"Path 'a.py' {word} ignored by the project configuration." in result.output
    proj.shutdown.assert_called_once_with()


def test_index_file_refuses_an_ignored_file(config: MagicMock, proj: MagicMock, tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("x")
    proj.is_ignored_path.return_value = True
    result = CliRunner().invoke(ProjectCommands.index_file, [str(tmp_path / "a.py"), str(tmp_path)])
    assert result.exit_code == 1
    assert "'a.py' is ignored or declared as non-code file" in result.output
    proj.create_language_server_manager.assert_not_called()


@pytest.mark.parametrize("verbose", [True, False])
def test_index_file_saves_the_files_symbols_and_lists_them_when_verbose(
    config: MagicMock, proj: MagicMock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verbose: bool
) -> None:
    (tmp_path / "a.py").write_text("x")
    monkeypatch.chdir(tmp_path)
    proj.is_ignored_path.return_value = False
    ls = proj.create_language_server_manager.return_value.get_language_server.return_value
    symbol = {"name": "f", "selectionRange": {"start": {"line": 3}}, "kind": 12}
    ls.request_document_symbols.return_value.get_all_symbols_and_roots.return_value = ([symbol], [])
    result = CliRunner().invoke(ProjectCommands.index_file, ["a.py", str(tmp_path)] + (["-v"] if verbose else []))
    assert result.exit_code == 0, result.output
    ls.request_document_symbols.assert_called_once_with("a.py")
    ls.save_cache.assert_called_once_with()
    assert ("  - f at line 3 of kind 12" in result.output) is verbose


@pytest.mark.parametrize(("log_level", "expected"), [("DEBUG", logging.DEBUG), (None, logging.INFO)])
def test_init_project_server_logging_logs_to_its_own_file_at_the_given_level(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, log_level: str | None, expected: int
) -> None:
    monkeypatch.setattr(SerenaPaths(), "get_next_log_file_path", lambda prefix: str(tmp_path / f"{prefix}.log"))
    monkeypatch.setattr(Logger.root, "handlers", [])
    monkeypatch.setattr(Logger.root, "level", Logger.root.level)
    try:
        assert TopLevelCommands._init_project_server_logging(log_level) == str(tmp_path / "project-server.log")
        assert Logger.root.level == expected
    finally:
        for handler in Logger.root.handlers:
            handler.close()


def test_a_project_server_log_call_returns_while_its_log_file_write_is_blocked(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(SerenaPaths(), "get_next_log_file_path", lambda prefix: str(tmp_path / f"{prefix}.log"))
    monkeypatch.setattr(Logger.root, "handlers", [])
    monkeypatch.setattr(Logger.root, "level", Logger.root.level)
    writing, written = threading.Event(), threading.Event()
    emit = logging.FileHandler.emit

    def blocked_emit(handler: logging.FileHandler, record: logging.LogRecord) -> None:
        writing.set()
        written.wait(_BOUND)
        emit(handler, record)

    monkeypatch.setattr(logging.FileHandler, "emit", blocked_emit)
    with click.Context(TopLevelCommands.start_project_server):
        TopLevelCommands._init_project_server_logging("INFO")
        logging_call = threading.Thread(target=lambda: logging.getLogger("probe").info("the probe record"))
        logging_call.start()
        assert writing.wait(_BOUND)
        logging_call.join(_BOUND)
        returned = not logging_call.is_alive()
        written.set()
    assert returned, "the log call waited for the blocked write of the log file"
    assert "the probe record" in (tmp_path / "project-server.log").read_text()


def test_start_project_server_logs_to_its_own_file_and_shuts_the_server_down_after_it_runs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    server_class = MagicMock()
    monkeypatch.setattr(serena.project_server, "ProjectServer", server_class)
    monkeypatch.setattr(SerenaPaths(), "get_next_log_file_path", lambda prefix: str(tmp_path / f"{prefix}.log"))
    monkeypatch.setattr(Logger.root, "handlers", [])
    monkeypatch.setattr(Logger.root, "level", Logger.root.level)
    server_class.return_value.run.side_effect = RuntimeError("stopped")
    try:
        result = CliRunner().invoke(TopLevelCommands.start_project_server, ["--port", "4321", "--log-level", "DEBUG"])
        assert Logger.root.level == logging.DEBUG
    finally:
        for handler in Logger.root.handlers:
            handler.close()
    assert isinstance(result.exception, RuntimeError)
    assert "Starting Serena project server" in (tmp_path / "project-server.log").read_text()
    server_class.assert_called_once_with(host="127.0.0.1", port=4321)
    server_class.return_value.shutdown.assert_called_once_with()


@pytest.mark.parametrize(("args", "expected"), [(["--only-instructions", "--mode", "m"], "INSTR\n"), ([], "tasks.\n")])
def test_print_system_prompt_prints_the_agents_prompt(
    monkeypatch: pytest.MonkeyPatch, config: MagicMock, args: list[str], expected: str
) -> None:
    monkeypatch.setattr(cli.SerenaAgentContext, "load", MagicMock())
    monkeypatch.setattr(serena.agent, "SerenaAgent", MagicMock())
    serena.agent.SerenaAgent.return_value.create_system_prompt.return_value = "INSTR"
    result = CliRunner().invoke(TopLevelCommands.print_system_prompt, args)
    assert result.exit_code == 0, result.output
    assert result.output.endswith(expected)
    assert (serena.agent.SerenaAgent.call_args.kwargs["modes"] is None) is (not args)
    config.with_headless_mode_overrides.assert_called_once_with()
    serena.agent.SerenaAgent.return_value.on_shutdown.assert_called_once_with()


def test_download_ls_dependencies_installs_without_a_configuration_file(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli.SerenaConfig, "from_config_file", MagicMock(side_effect=FileNotFoundError("no config")))
    created = MagicMock()
    monkeypatch.setattr(SolidLanguageServer, "create", created)
    result = CliRunner().invoke(TopLevelCommands.download_ls_dependencies, ["python"])
    assert result.exit_code == 0, result.output
    assert created.call_args.kwargs["solidlsp_settings"].ls_specific_settings == {}
    created.return_value.install_dependencies.assert_called_once_with()
    assert "Successfully downloaded dependencies for 1 language server(s)." in result.output
    assert not os.path.exists(created.call_args.args[1])

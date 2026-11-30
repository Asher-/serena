"""
The routes of the agno agent provider's creation steps that no other test runs: a Serena agent whose loading fails, a
database path with no previous database, and a project the command line names.
"""

import sys
from pathlib import Path
from typing import Any

import pytest

from serena import agno
from serena.agno import SerenaAgnoAgentProvider


def test_a_serena_agent_failing_to_load_is_shown_as_fatal_and_raised(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    error = RuntimeError("the language server failed to start")
    shown: list[BaseException] = []

    def failing_serena_agent(project_file: str | None, context: Any) -> Any:
        raise error

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(agno, "REPO_ROOT", str(tmp_path))
    monkeypatch.setattr(agno, "load_dotenv", lambda: None)
    monkeypatch.setattr(agno, "SerenaAgent", failing_serena_agent)
    monkeypatch.setattr(agno, "show_fatal_exception_safe", shown.append)
    monkeypatch.setattr(sys, "argv", ["agno"])

    with pytest.raises(RuntimeError) as raised:
        SerenaAgnoAgentProvider._create_agent(object())

    assert raised.value is error
    assert shown == [error]


def test_a_database_path_with_no_previous_database_is_returned_with_its_directory_created(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)

    path = SerenaAgnoAgentProvider._fresh_database_path()

    assert path == tmp_path / "temp" / "agno_agent_storage.db"
    assert path.parent.is_dir() and not path.exists()


def test_a_project_the_command_line_names_is_returned_as_an_absolute_normalised_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["agno", "--project", "projects/../my-project"])

    assert SerenaAgnoAgentProvider._project_file_from_arguments() == str((tmp_path / "my-project").resolve())

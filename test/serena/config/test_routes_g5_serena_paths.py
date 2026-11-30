"""
The routes of SerenaPaths.__init__: a SERENA_HOME that is unset or blank leaves the home at the managed directory under
the user's home, and any other SERENA_HOME is the home with its surrounding whitespace stripped.
"""

from pathlib import Path
from typing import Any

import pytest

from serena.config.serena_config import SerenaConfig
from serena.config.serena_paths import SerenaPaths
from serena.constants import SERENA_MANAGED_DIR_NAME


def _construct() -> Any:
    """:return: a new SerenaPaths, built by the class the singleton wraps, so the process's singleton is untouched"""
    cells = dict(zip(SerenaPaths.__code__.co_freevars, SerenaPaths.__closure__, strict=True))
    return cells["cls"].cell_contents()


@pytest.mark.parametrize("home", [None, "", "   "])
def test_an_unset_or_blank_serena_home_is_the_managed_directory_under_the_user_home(
    home: str | None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    if home is None:
        monkeypatch.delenv("SERENA_HOME", raising=False)
    else:
        monkeypatch.setenv("SERENA_HOME", home)

    paths = _construct()

    assert paths.serena_user_home_dir == str(tmp_path / SERENA_MANAGED_DIR_NAME)
    assert paths.user_contexts_dir == str(tmp_path / SERENA_MANAGED_DIR_NAME / "contexts")


def test_a_given_serena_home_is_the_home_with_its_whitespace_stripped(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SERENA_HOME", f"  {tmp_path}\n")

    paths = _construct()

    assert paths.serena_user_home_dir == str(tmp_path)
    assert paths.user_modes_dir == str(tmp_path / "modes")


def test_a_projects_home_data_folder_lies_under_the_home_serena_paths_reads(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("SERENA_HOME", f" {home} ")
    monkeypatch.setattr("serena.config.serena_config.SerenaPaths", _construct)

    folder = Path(SerenaConfig.get_home_project_serena_folder(tmp_path / "project"))

    assert folder.parent == home / "projects"
    assert folder.name.startswith("project-")

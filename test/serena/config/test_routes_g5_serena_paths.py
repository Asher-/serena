"""
The routes of SerenaPaths.__init__: a SERENA_HOME that is unset or blank leaves the home at the managed directory under
the user's home, and any other SERENA_HOME is the home with its surrounding whitespace stripped. SerenaPaths is a
singleton per process, so each route is read from a fresh process.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from serena.config.serena_config import SerenaConfig
from serena.config.serena_paths import SerenaPaths
from serena.constants import SERENA_MANAGED_DIR_NAME

_PRINT_PATHS = (
    "import json; from serena.config.serena_paths import SerenaPaths; paths = SerenaPaths(); "
    "print(json.dumps({'home': paths.serena_user_home_dir, 'contexts': paths.user_contexts_dir, 'modes': paths.user_modes_dir}))"
)


def _paths_of_a_fresh_process(user_home: Path, serena_home: str | None) -> dict[str, str]:
    """
    :return: the home, contexts and modes directories SerenaPaths gives in a new interpreter with the given environment,
        which imports from this one's path and runs none of the site hooks that would slow its start
    """
    env = dict(os.environ, HOME=str(user_home), PYTHONPATH=os.pathsep.join(entry for entry in sys.path if entry))
    env.pop("SERENA_HOME", None)
    if serena_home is not None:
        env["SERENA_HOME"] = serena_home
    result = subprocess.run([sys.executable, "-S", "-c", _PRINT_PATHS], env=env, capture_output=True, text=True, check=True)
    return json.loads(result.stdout.splitlines()[-1])


@pytest.mark.parametrize("home", [None, "", "   "])
def test_an_unset_or_blank_serena_home_is_the_managed_directory_under_the_user_home(home: str | None, tmp_path: Path) -> None:
    paths = _paths_of_a_fresh_process(tmp_path, home)

    assert paths["home"] == str(tmp_path / SERENA_MANAGED_DIR_NAME)
    assert paths["contexts"] == str(tmp_path / SERENA_MANAGED_DIR_NAME / "contexts")


def test_a_given_serena_home_is_the_home_with_its_whitespace_stripped(tmp_path: Path) -> None:
    home = tmp_path / "serena-home"

    paths = _paths_of_a_fresh_process(tmp_path, f"  {home}\n")

    assert paths["home"] == str(home)
    assert paths["modes"] == str(home / "modes")


def test_a_projects_home_data_folder_lies_under_the_serena_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    home = tmp_path / "home"
    monkeypatch.setattr(SerenaPaths(), "serena_user_home_dir", str(home))

    folder = Path(SerenaConfig.get_home_project_serena_folder(tmp_path / "project"))

    assert folder.parent == home / "projects"
    assert folder.name.startswith("project-")

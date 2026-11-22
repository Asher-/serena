"""
The writes of Serena's configuration: a reader never sees part of a file, each registration, removal and saved setting
is kept whatever another process saves meanwhile, and the user's configuration file is never rewritten
(bug://serena/config/file/write/atomicity).
"""

import os
import stat
from pathlib import Path
from typing import Any

import pytest

from serena.config.serena_config import SerenaConfig, SerenaPaths
from serena.language_backend import BuiltinLanguageBackend
from serena.util import file_lifecycle
from serena.util.yaml import load_yaml, save_yaml


@pytest.fixture(autouse=True)
def home(work_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = work_dir / "home"
    directory.mkdir()
    monkeypatch.setattr(SerenaPaths(), "serena_user_home_dir", str(directory))
    return directory


def _project(work_dir: Path, name: str) -> Path:
    root = work_dir / name
    root.mkdir()
    (root / "module.py").write_text("x = 1\n")
    return root.resolve()


def _configure(home: Path, text: str) -> Path:
    """:return: the configuration file, written as the user writes it"""
    path = home / SerenaConfig.CONFIG_FILE
    path.write_text(text)
    return path


def _registered() -> set[str]:
    """:return: the roots a newly started process finds registered"""
    return set(SerenaConfig.from_config_file().project_paths)


def test_a_dump_that_raises_leaves_the_file_as_it_was(work_dir: Path) -> None:
    target = work_dir / "config.yml"
    target.write_text("projects: []\n")

    with pytest.raises(Exception, match="cannot represent"):
        save_yaml(str(target), {"unrepresentable": object()})

    assert target.read_text() == "projects: []\n"


def test_a_save_creates_the_file_and_its_directory(work_dir: Path) -> None:
    target = work_dir / "absent" / "config.yml"

    save_yaml(str(target), {"projects": []})

    assert load_yaml(str(target))["projects"] == []


def test_a_save_replaces_the_whole_file_at_once(work_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = work_dir / "files" / "config.yml"
    target.parent.mkdir()
    target.write_text("projects: []\n")
    seen: list[tuple[str, str]] = []
    replace = os.replace

    def spying_replace(source: Any, destination: Any) -> None:
        seen.append((target.read_text(), Path(source).read_text()))
        replace(source, destination)

    monkeypatch.setattr(file_lifecycle.os, "replace", spying_replace)

    save_yaml(str(target), {"projects": ["/a"]})

    # the file held its whole old text until the rename brought in the whole new text
    assert seen == [("projects: []\n", target.read_text())]
    assert "/a" in target.read_text()
    assert [path.name for path in target.parent.iterdir()] == ["config.yml"]


def test_two_instances_that_each_register_a_project_keep_both(work_dir: Path) -> None:
    first = SerenaConfig.from_config_file()
    second = SerenaConfig.from_config_file()
    one, other = _project(work_dir, "one"), _project(work_dir, "other")

    first.add_project_from_path(one)
    second.add_project_from_path(other)

    assert _registered() == {str(one), str(other)}


def test_a_removal_by_one_instance_is_not_undone_by_a_later_save_of_another(work_dir: Path) -> None:
    gone, kept = _project(work_dir, "gone"), _project(work_dir, "kept")
    SerenaConfig.from_config_file().add_project_from_path(gone)
    remover = SerenaConfig.from_config_file()
    bystander = SerenaConfig.from_config_file()

    remover.remove_project(remover.projects[0].project_name)
    bystander.add_project_from_path(kept)
    bystander.save_web_dashboard_open_on_launch(False)

    assert _registered() == {str(kept)}


def test_a_project_removed_and_registered_again_is_registered(work_dir: Path) -> None:
    config = SerenaConfig.from_config_file()
    root = _project(work_dir, "one")

    config.add_project_from_path(root)
    config.remove_project(config.projects[0].project_name)
    assert _registered() == set()
    config.add_project_from_path(root)

    assert _registered() == {str(root)}


def test_a_project_the_configuration_file_lists_stays_removed_until_registered_again(home: Path, work_dir: Path) -> None:
    root = _project(work_dir, "listed")
    SerenaConfig.from_config_file().add_project_from_path(root)
    path = _configure(home, f"projects:\n- {root}\n")
    config = SerenaConfig.from_config_file()

    config.remove_project(config.projects[0].project_name)

    assert path.read_text() == f"projects:\n- {root}\n"
    assert _registered() == set()
    SerenaConfig.from_config_file().add_project_from_path(root)
    assert _registered() == {str(root)}


def test_saving_leaves_the_configuration_file_as_the_user_wrote_it(home: Path, work_dir: Path) -> None:
    text = "# mine\nprojects: []\ntool_timeout: 42  # seconds\njetbrains: false\n"
    path = _configure(home, text)

    config = SerenaConfig.init(BuiltinLanguageBackend.JETBRAINS)
    config.add_project_from_path(_project(work_dir, "one"))
    config.save_web_dashboard_open_on_launch(True)

    assert path.read_text() == text
    reloaded = SerenaConfig.from_config_file()
    assert reloaded.language_backend.get_key() == BuiltinLanguageBackend.JETBRAINS.get_instance().get_key()
    assert reloaded.web_dashboard_open_on_launch is True
    assert reloaded.tool_timeout == 42


def test_a_saved_setting_takes_precedence_over_the_configuration_file(home: Path) -> None:
    _configure(home, "projects: []\nweb_dashboard_open_on_launch: true\n")

    SerenaConfig.from_config_file().save_web_dashboard_open_on_launch(False)

    assert SerenaConfig.from_config_file().web_dashboard_open_on_launch is False


@pytest.mark.parametrize(
    ("legacy", "edited", "setting", "expected"),
    [
        ("gui_log_level: 10", "gui_log_level: 40", "log_level", 10),
        ("edit_global_memories: false", "edit_global_memories: true", "read_only_memory_patterns", ["global/.*"]),
    ],
    ids=["gui_log_level", "edit_global_memories"],
)
def test_a_legacy_key_is_migrated_once_and_a_later_edit_of_it_does_not_override_the_saved_value(
    home: Path, legacy: str, edited: str, setting: str, expected: object
) -> None:
    _configure(home, f"projects: []\n{legacy}\n")
    assert getattr(SerenaConfig.from_config_file(), setting) == expected
    saved = home / "settings" / f"{setting}.yml"
    written = saved.stat().st_ino

    assert getattr(SerenaConfig.from_config_file(), setting) == expected
    assert saved.stat().st_ino == written

    _configure(home, f"projects: []\n{edited}\n")
    assert getattr(SerenaConfig.from_config_file(), setting) == expected


def test_the_legacy_jetbrains_key_is_migrated_once(home: Path) -> None:
    jetbrains = BuiltinLanguageBackend.JETBRAINS.get_instance().get_key()
    _configure(home, "projects: []\njetbrains: true\n")
    assert SerenaConfig.from_config_file().language_backend.get_key() == jetbrains

    _configure(home, "projects: []\njetbrains: false\n")

    assert SerenaConfig.from_config_file().language_backend.get_key() == jetbrains


def test_a_generated_secret_is_private_and_yields_to_one_the_user_configures(home: Path) -> None:
    _configure(home, "projects: []\n")
    generated = SerenaConfig.from_config_file().auth_secret

    # compared outside the assert, whose report would print both secrets
    is_kept = SerenaConfig.from_config_file().auth_secret == generated
    assert is_kept, "a later load got another secret than the one generated"
    assert stat.S_IMODE((home / "settings" / "auth_secret.yml").stat().st_mode) == 0o600
    _configure(home, "projects: []\nauth_secret: mine\n")
    is_configured = SerenaConfig.from_config_file().auth_secret == "mine"
    assert is_configured, "a load got another secret than the one the user configured"


def test_a_configuration_with_no_file_saves_nothing(home: Path, work_dir: Path) -> None:
    root = _project(work_dir, "one")
    config = SerenaConfig()

    config.save_web_dashboard_open_on_launch(False)
    config.add_project_from_path(root)

    assert not (home / "settings").exists()
    assert str(root) not in _registered()


def test_a_registration_does_not_need_the_configuration_file(home: Path, work_dir: Path) -> None:
    config = SerenaConfig.from_config_file()
    (home / SerenaConfig.CONFIG_FILE).unlink()
    root = _project(work_dir, "one")

    config.add_project_from_path(root)

    assert _registered() == {str(root)}


def test_a_load_refuses_a_file_it_cannot_read_and_leaves_it_as_it_was(home: Path) -> None:
    path = _configure(home, "projects: [unterminated\n")

    with pytest.raises(ValueError, match="Error loading Serena configuration"):
        SerenaConfig.from_config_file()

    assert path.read_text() == "projects: [unterminated\n"

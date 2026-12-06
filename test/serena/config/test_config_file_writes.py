"""
The writes of Serena's configuration: a reader never sees part of a file, each registration, removal and saved setting
is kept whatever another process saves meanwhile, and the user's configuration file is never rewritten
(bug://serena/config/file/write/atomicity).
"""

import hashlib
import os
import select
import shutil
import signal
import stat
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from serena.config import config_records
from serena.config.serena_config import (
    AgentInterface,
    ProjectConfig,
    ProjectConfigAutoGenerationMode,
    SerenaConfig,
    SerenaPaths,
)
from serena.language_backend import BuiltinLanguageBackend
from serena.util import file_lifecycle
from serena.util.yaml import load_yaml, save_yaml
from test.serena.ends import config_closed_with_test, registry_settled


@pytest.fixture(autouse=True)
def home(work_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = work_dir / "home"
    directory.mkdir()
    monkeypatch.setattr(SerenaPaths(), "serena_user_home_dir", str(directory))
    return directory


_configurations: list[SerenaConfig] = []
"""the configurations the running test loaded, whose posted registry work a later load follows"""


@pytest.fixture(autouse=True)
def _forget_configurations() -> Iterator[None]:
    yield
    _configurations.clear()


def _settled() -> None:
    """Returns once the registry work of every configuration the running test loaded has ended, as before a new process."""
    for configuration in _configurations:
        registry_settled(configuration.projects)


def _loaded() -> SerenaConfig:
    """
    :return: the configuration loaded from the configuration file, as a process started after every change made so far
        loads it, whose registry closes with the test
    """
    _settled()
    configuration = config_closed_with_test(SerenaConfig.from_config_file())
    _configurations.append(configuration)
    return configuration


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
    return set(_loaded().project_paths)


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
    first = _loaded()
    second = _loaded()
    one, other = _project(work_dir, "one"), _project(work_dir, "other")

    first.add_project_from_path(one)
    second.add_project_from_path(other)

    assert _registered() == {str(one), str(other)}


def test_a_removal_by_one_instance_is_not_undone_by_a_later_save_of_another(work_dir: Path) -> None:
    gone, kept = _project(work_dir, "gone"), _project(work_dir, "kept")
    _loaded().add_project_from_path(gone)
    remover = _loaded()
    bystander = _loaded()

    remover.remove_project(next(iter(remover.projects)).project_name)
    bystander.add_project_from_path(kept)
    bystander.save_web_dashboard_open_on_launch(False)

    assert _registered() == {str(kept)}


def test_a_project_removed_and_registered_again_is_registered(work_dir: Path) -> None:
    config = _loaded()
    root = _project(work_dir, "one")

    config.add_project_from_path(root)
    config.remove_project(next(iter(config.projects)).project_name)
    assert _registered() == set()
    config.add_project_from_path(root)

    assert _registered() == {str(root)}


def test_a_project_the_configuration_file_lists_stays_removed_until_registered_again(home: Path, work_dir: Path) -> None:
    root = _project(work_dir, "listed")
    _loaded().add_project_from_path(root)
    path = _configure(home, f"projects:\n- {root}\n")
    config = _loaded()

    config.remove_project(next(iter(config.projects)).project_name)

    assert path.read_text() == f"projects:\n- {root}\n"
    assert _registered() == set()
    _loaded().add_project_from_path(root)
    assert _registered() == {str(root)}


def test_saving_leaves_the_configuration_file_as_the_user_wrote_it(home: Path, work_dir: Path) -> None:
    text = "# mine\nprojects: []\ntool_timeout: 42  # seconds\njetbrains: false\n"
    path = _configure(home, text)

    config = config_closed_with_test(SerenaConfig.init(BuiltinLanguageBackend.JETBRAINS))
    config.add_project_from_path(_project(work_dir, "one"))
    config.save_web_dashboard_open_on_launch(True)

    assert path.read_text() == text
    reloaded = _loaded()
    assert reloaded.language_backend.get_key() == BuiltinLanguageBackend.JETBRAINS.get_instance().get_key()
    assert reloaded.web_dashboard_open_on_launch is True
    assert reloaded.tool_timeout == 42


def test_a_saved_setting_takes_precedence_over_the_configuration_file(home: Path) -> None:
    _configure(home, "projects: []\nweb_dashboard_open_on_launch: true\n")

    _loaded().save_web_dashboard_open_on_launch(False)

    assert _loaded().web_dashboard_open_on_launch is False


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
    assert getattr(_loaded(), setting) == expected
    saved = home / "settings" / f"{setting}.yml"
    written = saved.stat().st_ino

    assert getattr(_loaded(), setting) == expected
    assert saved.stat().st_ino == written

    _configure(home, f"projects: []\n{edited}\n")
    assert getattr(_loaded(), setting) == expected


def test_the_legacy_jetbrains_key_is_migrated_once(home: Path) -> None:
    jetbrains = BuiltinLanguageBackend.JETBRAINS.get_instance().get_key()
    _configure(home, "projects: []\njetbrains: true\n")
    assert _loaded().language_backend.get_key() == jetbrains

    _configure(home, "projects: []\njetbrains: false\n")

    assert _loaded().language_backend.get_key() == jetbrains


def test_a_generated_secret_is_private_and_yields_to_one_the_user_configures(home: Path) -> None:
    _configure(home, "projects: []\n")
    generated = _loaded().auth_secret

    # compared outside the assert, whose report would print both secrets
    is_kept = _loaded().auth_secret == generated
    assert is_kept, "a later load got another secret than the one generated"
    assert stat.S_IMODE((home / "settings" / "auth_secret.yml").stat().st_mode) == 0o600
    _configure(home, "projects: []\nauth_secret: mine\n")
    is_configured = _loaded().auth_secret == "mine"
    assert is_configured, "a load got another secret than the one the user configured"


def test_a_configuration_without_the_agent_interface_key_has_the_value_the_removed_backfill_saved(home: Path) -> None:
    # the backfill, removed by ruling (3) of decision://serena/lock_removal/owner_lifecycle_and_config_rulings, saved the
    # dataclass default's value for a missing key, and each later load parsed that value back
    saved_by_backfill = "tools"
    _configure(home, "projects: []\n")

    config = _loaded()

    assert config.agent_interface is AgentInterface.from_str(saved_by_backfill)
    assert config.determine_agent_interface() is AgentInterface.from_str(saved_by_backfill)
    assert not (home / "settings" / "agent_interface.yml").exists()


def _legacy_project_file(home: Path, work_dir: Path) -> tuple[Path, Path]:
    """:return: a project root and the legacy project configuration file, beside the configuration file, that names it"""
    root = _project(work_dir, "legacy")
    legacy = home / "legacy.yml"
    legacy.write_text(f"project_root: {root}\nlanguages:\n- python\n")
    return root, legacy


def _files(*directories: Path) -> dict[Path, bytes]:
    """:return: the contents of each file under the directories, except the saved settings, which a load may create"""
    return {
        path: path.read_bytes()
        for directory in directories
        for path in directory.rglob("*")
        if path.is_file() and "settings" not in path.relative_to(directory).parts
    }


def test_a_load_reads_a_legacy_project_file_where_it_is_and_writes_nothing(home: Path, work_dir: Path) -> None:
    root, legacy = _legacy_project_file(home, work_dir)
    _configure(home, f"projects:\n- {legacy}\n")
    before = _files(home, root)

    config = _loaded()

    assert [(project.project_root, project.project_name) for project in config.projects] == [(root, "legacy")]
    assert _files(home, root) == before


def test_the_first_save_of_a_legacy_project_moves_its_file_and_registers_its_root(home: Path, work_dir: Path) -> None:
    root, legacy = _legacy_project_file(home, work_dir)
    _configure(home, f"projects:\n- {legacy}\n")
    config = _loaded()
    project = next(iter(config.projects)).get_project_instance(config)

    project.save_config()

    assert not legacy.exists()
    assert Path(project.path_to_project_yml()).is_file()
    assert _registered() == {str(root)}


def _listed_under_two_spellings(home: Path, work_dir: Path) -> tuple[Path, Path]:
    """
    :return: a registered project's root and a symlink to it, the configuration file listing the project under both
    """
    root = _project(work_dir, "spelled")
    _loaded().add_project_from_path(root)
    link = work_dir / "link"
    link.symlink_to(root)
    _configure(home, f"projects:\n- {root}\n- {link}\n")
    return root, link


def _remove(config: SerenaConfig, root: Path) -> None:
    project = config.projects.find_by_root(root)
    assert project is not None
    config.remove_registered_project(project)


def test_a_removal_holds_for_every_spelling_the_configuration_file_lists(home: Path, work_dir: Path) -> None:
    root, _link = _listed_under_two_spellings(home, work_dir)
    config = _loaded()

    _remove(config, root)

    assert _registered() == set()


def test_a_removal_holds_for_a_listed_symlink_retargeted_after_it(home: Path, work_dir: Path) -> None:
    root, link = _listed_under_two_spellings(home, work_dir)
    config = _loaded()
    other = _project(work_dir, "other")
    ProjectConfig.load(other, serena_config=config, autogen=ProjectConfigAutoGenerationMode.SYNCHRONOUS)

    _remove(config, root)
    link.unlink()
    link.symlink_to(other)

    assert _registered() == set()


def test_a_removal_holds_for_a_listed_symlink_deleted_after_the_load_and_made_again(home: Path, work_dir: Path) -> None:
    # an entry whose target is missing when the configuration is read has no identity to index, so the deletion
    # follows the read (ruling G)
    root, link = _listed_under_two_spellings(home, work_dir)
    config = _loaded()
    link.unlink()

    _remove(config, root)
    link.symlink_to(root)

    assert _registered() == set()


def test_a_project_removed_under_a_listed_spelling_and_registered_again_is_registered(home: Path, work_dir: Path) -> None:
    root, _link = _listed_under_two_spellings(home, work_dir)
    _remove(_loaded(), root)

    _loaded().add_project_from_path(root)

    assert _registered() == {str(root)}


def test_a_configuration_with_no_file_saves_nothing(home: Path, work_dir: Path) -> None:
    root = _project(work_dir, "one")
    config = config_closed_with_test(SerenaConfig())

    config.save_web_dashboard_open_on_launch(False)
    config.add_project_from_path(root)

    assert not (home / "settings").exists()
    assert str(root) not in _registered()


def test_a_registration_does_not_need_the_configuration_file(home: Path, work_dir: Path) -> None:
    config = _loaded()
    (home / SerenaConfig.CONFIG_FILE).unlink()
    root = _project(work_dir, "one")

    config.add_project_from_path(root)

    assert _registered() == {str(root)}


def test_a_load_refuses_a_file_it_cannot_read_and_leaves_it_as_it_was(home: Path) -> None:
    path = _configure(home, "projects: [unterminated\n")

    with pytest.raises(ValueError, match="Error loading Serena configuration"):
        _loaded()

    assert path.read_text() == "projects: [unterminated\n"


def _in_home(home: Path) -> dict[str, str]:
    """:return: the environment of a process whose Serena home is the given one"""
    return {**os.environ, "SERENA_HOME": str(home)}


def _cold_start(gate: tuple[int, int]) -> tuple[int, int]:
    """
    Forks a process that starts Serena once the gate's write end is closed everywhere and writes the SHA-256 of the
    secret it got, never the secret. Forked from this process, it has Serena imported and its home set already.

    :param gate: the read and the write end of the pipe whose closing starts the process
    :return: the process's id and the read end of its report
    """
    report, reported = os.pipe()
    pid = os.fork()
    if pid == 0:
        code = 1
        try:
            os.close(report)
            os.close(gate[1])
            os.read(gate[0], 1)
            secret = SerenaConfig.from_config_file().auth_secret
            os.write(reported, hashlib.sha256(secret.encode()).hexdigest().encode())
            code = 0
        finally:
            os._exit(code)
    os.close(reported)
    return pid, report


def test_two_processes_starting_in_a_home_without_a_secret_get_one_secret(home: Path) -> None:
    # both processes are forked first, then start together as the gate closes
    gate = os.pipe()
    starts = [_cold_start(gate) for _ in range(2)]
    for end in gate:
        os.close(end)
    digests = []
    for pid, report in starts:
        with os.fdopen(report, "rb") as answer:
            assert select.select([answer], [], [], 60)[0], "a process did not report"
            digests.append(answer.read().decode())
        assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 0

    saved = config_records.SavedSettings(home).merged_into({})[config_records.SavedSetting.AUTH_SECRET.value]
    assert digests == [hashlib.sha256(saved.encode()).hexdigest()] * 2


def test_a_load_that_a_removal_overtakes_reads_the_project_as_removed(
    home: Path, work_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gone, kept = _project(work_dir, "gone"), _project(work_dir, "kept")
    config = _loaded()
    config.add_project_from_path(gone)
    config.add_project_from_path(kept)
    remover = _loaded()
    listdir = os.listdir

    def overtaken(path: Any) -> list[str]:
        # the removal runs whole between the load's listing of the registrations and its reading of them
        names = listdir(path)
        monkeypatch.setattr(config_records.os, "listdir", listdir)
        remover.remove_registered_project(remover.projects.find_by_root(gone))
        registry_settled(remover.projects)
        return names

    monkeypatch.setattr(config_records.os, "listdir", overtaken)

    assert _registered() == {str(kept)}


def test_a_register_that_comes_as_a_removal_is_recorded_leaves_the_project_registered(
    work_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _project(work_dir, "one")
    remover, registrar = _loaded(), _loaded()
    remover.add_project_from_path(root)
    link = os.link

    def overtaken(source: Any, destination: Any) -> None:
        # the register runs whole once the removal record is published
        link(source, destination)
        if str(destination).endswith(".removed"):
            monkeypatch.setattr(config_records.os, "link", link)
            registrar.add_project_from_path(root)
            registry_settled(registrar.projects)

    monkeypatch.setattr(config_records.os, "link", overtaken)
    remover.remove_project(next(iter(remover.projects)).project_name)

    assert _registered() == {str(root)}


_KILLED_REGISTER = """
import os, signal, sys
import serena.agent  # the package imports without a cycle only from its entry point
from serena.config import config_records
from serena.config.serena_config import SerenaConfig

def killed(self):
    os.kill(os.getpid(), signal.SIGKILL)

config_records.RecordFile.remove = killed
config = SerenaConfig.from_config_file()
config.add_project_from_path(sys.argv[1])
# the register is posted to the registration's owner: the close waits for it, as every command of the process does
config.projects.close().result()
"""
"""
a process killed as its register of a project removes the project's removal record, the second of the register's two
steps; the record file's private remove is replaced since it is the one step between them and nothing outside the
process can stop it there
"""


def test_a_removed_project_keeps_its_registration_file_and_is_not_loaded(home: Path, work_dir: Path) -> None:
    # decision://serena/lock_removal/r2_74f2e019_rulings (E): unregister does not unlink the registration file
    root = _project(work_dir, "one")
    config = _loaded()
    config.add_project_from_path(root)
    name = hashlib.sha256(str(root).encode()).hexdigest()

    config.remove_project(next(iter(config.projects)).project_name)
    _settled()

    assert (home / "projects" / name).exists()
    assert (home / "projects" / f"{name}.removed").exists()
    assert _registered() == set()


def test_a_register_killed_between_its_two_steps_leaves_the_project_removed_and_a_later_one_registers_it(
    home: Path, work_dir: Path
) -> None:
    root = _project(work_dir, "one")
    config = _loaded()
    config.add_project_from_path(root)
    config.remove_project(next(iter(config.projects)).project_name)
    _settled()
    name = hashlib.sha256(str(root).encode()).hexdigest()

    killed = subprocess.run([sys.executable, "-c", _KILLED_REGISTER, str(root)], env=_in_home(home), timeout=60, check=False)

    # the kill came between the steps: the registration is created and the removal it was to undo is still there
    assert killed.returncode == -signal.SIGKILL
    assert (home / "projects" / name).exists()
    assert (home / "projects" / f"{name}.removed").exists()
    assert _registered() == set()
    _loaded().add_project_from_path(root)
    assert _registered() == {str(root)}


@pytest.mark.parametrize("unread", ["empty", "gone"])
def test_a_registration_whose_file_is_empty_or_gone_once_listed_registers_nothing(
    home: Path, work_dir: Path, monkeypatch: pytest.MonkeyPatch, unread: str
) -> None:
    root = _project(work_dir, "one")
    config_records.ProjectRegistrations(home).register(root)
    registration = home / "projects" / hashlib.sha256(str(root).encode()).hexdigest()
    if unread == "empty":
        registration.write_text("")
    else:
        listdir = os.listdir

        def overtaken(path: Any) -> list[str]:
            # the registration file goes between the load's listing of the registrations and its reading of them
            names = listdir(path)
            monkeypatch.setattr(config_records.os, "listdir", listdir)
            registration.unlink()
            return names

        monkeypatch.setattr(config_records.os, "listdir", overtaken)

    assert config_records.ProjectRegistrations(home).load([]) == []


def test_a_home_with_no_registrations_loads_the_listed_roots_alone(home: Path, work_dir: Path) -> None:
    root = _project(work_dir, "listed")
    assert not (home / "projects").exists()

    assert config_records.ProjectRegistrations(home).load([str(root)]) == [root]


def test_a_removal_of_a_project_whose_root_is_gone_holds(home: Path, work_dir: Path) -> None:
    root = _project(work_dir, "gone")
    registrations = config_records.ProjectRegistrations(home)
    registrations.register(root)
    shutil.rmtree(root)

    registrations.unregister(root)

    assert config_records.ProjectRegistrations(home).load([]) == []


def test_a_value_saved_if_unsaved_is_the_one_saved_first(home: Path) -> None:
    setting = config_records.SavedSetting.LOG_LEVEL

    assert config_records.SavedSettings(home).save_if_unsaved(setting, 10) == 10
    assert config_records.SavedSettings(home).save_if_unsaved(setting, 40) == 10


def test_a_value_saved_if_unsaved_whose_file_is_gone_once_saved_is_the_given_one(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    link = os.link

    def removed_at_once(source: Any, destination: Any) -> None:
        # another process removes the setting's file as soon as it is published
        link(source, destination)
        os.unlink(destination)

    monkeypatch.setattr(config_records.os, "link", removed_at_once)

    assert config_records.SavedSettings(home).save_if_unsaved(config_records.SavedSetting.LOG_LEVEL, 10) == 10

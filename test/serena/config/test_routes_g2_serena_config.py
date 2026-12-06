import os
import signal
import threading
import warnings
from pathlib import Path
from types import SimpleNamespace

import pytest

from serena.config import serena_config
from serena.config.serena_config import (
    BuiltinLanguageBackend,
    ProjectConfig,
    ProjectHolds,
    ProjectRegistry,
    RegisteredProject,
    SerenaConfig,
    _ProjectInstanceSlot,
)
from test.serena.ends import config_closed_with_test, end_with_test

FORKED_SAVE_HANG_THRESHOLD = 10.0
"""
the seconds after which a project-file save, or the start of one, that has not ended is taken to hang: a fault threshold,
not an estimate of a save's duration; a passing test waits only for the save itself, never for this bound
"""


def _project(root: Path) -> RegisteredProject:
    return RegisteredProject(str(root), SimpleNamespace(project_name=root.name))  # type: ignore[arg-type]


def test_a_closed_registration_takes_no_hold() -> None:
    holds = ProjectHolds()
    holds.closed = True
    with pytest.raises(RuntimeError, match="was closed"):
        holds.hold(object())
    assert holds.is_empty()


def test_an_election_that_kept_its_pair_withdraws_nothing(tmp_path: Path) -> None:
    project = _project(tmp_path)
    ProjectRegistry([project])
    ownership = project.ownership
    ProjectRegistry([_project(tmp_path), project])
    assert project.ownership is ownership


def test_an_initial_project_losing_its_root_is_not_indexed(tmp_path: Path) -> None:
    first, second = _project(tmp_path), _project(tmp_path)
    registry = ProjectRegistry([first, second])
    assert list(registry) == [first]
    assert second.ownership is None


def test_a_registry_is_not_comparable_with_a_non_sequence() -> None:
    assert ProjectRegistry().__eq__(1) is NotImplemented


def test_a_registry_contains_and_shows_its_projects(tmp_path: Path) -> None:
    project = _project(tmp_path)
    registry = ProjectRegistry([project])
    assert project in registry
    assert "x" not in registry
    assert repr(registry) == repr([project])


def test_an_unbuilt_registration_has_no_instance(tmp_path: Path) -> None:
    assert _project(tmp_path)._project_instance is None


def test_a_slot_replaced_before_its_build_yields_its_replacement(tmp_path: Path) -> None:
    project = _project(tmp_path)
    built = object()
    replacement = _ProjectInstanceSlot(project.project_config, instance=built)  # type: ignore[arg-type]

    def superseded(build: object) -> None:
        project._slot = replacement

    project._slot.get = superseded  # type: ignore[method-assign]
    assert project.get_project_instance(SimpleNamespace()) is built  # type: ignore[arg-type]


def test_a_local_file_takes_the_overridden_keys_it_has(tmp_path: Path) -> None:
    local = tmp_path / "project.local.yml"
    local.write_text("a: 1\nb: 2\n")
    config = SimpleNamespace(_local_override_keys=["a", "b"], _load_yaml_dict=ProjectConfig._load_yaml_dict)
    ProjectConfig._write_project_local_yml(config, str(local), {"a": 5})  # type: ignore[arg-type]
    assert local.read_text().split() == ["a:", "5", "b:", "2"]


def test_a_configuration_overriding_nothing_leaves_the_local_file_alone(tmp_path: Path) -> None:
    local = tmp_path / "project.local.yml"
    local.write_text("a: 1\n")
    config = SimpleNamespace(_local_override_keys=[])
    ProjectConfig._write_project_local_yml(config, str(local), {"a": 5})  # type: ignore[arg-type]
    assert local.read_text() == "a: 1\n"


def test_initialising_a_configuration_with_no_file_saves_no_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    config = config_closed_with_test(SerenaConfig())
    monkeypatch.setattr(SerenaConfig, "from_config_file", classmethod(lambda cls: config))
    assert SerenaConfig.init(BuiltinLanguageBackend.LSP) is config


def test_a_project_with_a_configuration_file_is_registered_on_lookup(tmp_path: Path) -> None:
    config = config_closed_with_test(SerenaConfig())
    ProjectConfig.autogenerate(tmp_path, config, languages=[])
    registered = config.get_registered_project(str(tmp_path), autoregister=True)
    assert registered is not None and registered.project_root == tmp_path.resolve()


def test_a_directory_with_no_configuration_file_is_not_registered_on_lookup(tmp_path: Path) -> None:
    config = config_closed_with_test(SerenaConfig())
    assert config.get_registered_project(str(tmp_path), autoregister=True) is None


def test_removing_an_unregistered_project_is_refused(tmp_path: Path) -> None:
    config = config_closed_with_test(SerenaConfig())
    with pytest.raises(ValueError, match="is not registered"):
        config.remove_registered_project(_project(tmp_path))
    with pytest.raises(ValueError, match="not found"):
        config.remove_project("absent")


def test_a_configuration_with_a_file_makes_its_registrations_once(tmp_path: Path) -> None:
    config = config_closed_with_test(SerenaConfig())
    config._config_file_path = str(tmp_path / SerenaConfig.CONFIG_FILE)
    registrations = config._registrations()
    assert registrations is not None and config._registrations() is registrations


def _exit_code_within(pid: int, bound: float) -> int | None:
    """:return: the exit code of the child, or None if it has not exited within the bound, in which case it is killed"""
    statuses: list[int] = []
    reaper = threading.Thread(target=lambda: statuses.append(os.waitpid(pid, 0)[1]), daemon=True)
    reaper.start()
    reaper.join(bound)
    if not statuses:
        os.kill(pid, signal.SIGKILL)
        reaper.join()
        return None
    return os.waitstatus_to_exitcode(statuses[0])


def _hold_saves_of_this_process(monkeypatch: pytest.MonkeyPatch) -> tuple[threading.Event, threading.Event]:
    """
    Makes every save_yaml of this process wait, once begun, until released; the saves of a process forked from it go on.

    :return: the event set as a save of this process begins, and the event that releases it
    """
    parent = os.getpid()
    started, released = threading.Event(), threading.Event()
    save_yaml = serena_config.save_yaml

    def held_in_parent(*args: object, **kwargs: object) -> None:
        if os.getpid() == parent:
            started.set()
            released.wait()
        save_yaml(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(serena_config, "save_yaml", held_in_parent)
    return started, released


def _fork_a_saving_child(project_root: Path, config: SerenaConfig) -> int:
    """
    Forks a child that saves the project file under the name forked-child and exits 0 only if the file then holds that name.

    :return: the child's pid
    """
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        pid = os.fork()
    if pid == 0:
        saved = False
        try:
            ProjectConfig.autogenerate(project_root, config, project_name="forked-child", languages=[])
            saved = "forked-child" in Path(config.get_project_yml_location(project_root)).read_text()
        finally:
            os._exit(0 if saved else 1)
    return pid


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
def test_a_forked_child_saves_a_project_file_whose_save_the_parent_has_under_way(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    config = config_closed_with_test(SerenaConfig())
    parent_save_started, parent_save_released = _hold_saves_of_this_process(monkeypatch)
    parent_save = threading.Thread(target=ProjectConfig.autogenerate, args=(tmp_path, config), kwargs={"languages": []})
    parent_save.start()
    try:
        assert parent_save_started.wait(FORKED_SAVE_HANG_THRESHOLD)
        assert _exit_code_within(_fork_a_saving_child(tmp_path, config), FORKED_SAVE_HANG_THRESHOLD) == 0
    finally:
        parent_save_released.set()
        parent_save.join()


def _fork_a_registering_child(project_root: Path) -> int:
    """
    Forks a child that registers a project at the given root in a registry of its own and exits 0 only if it is then
    registered there.

    :return: the child's pid
    """
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        pid = os.fork()
    if pid == 0:
        registered = False
        try:
            registry, project = ProjectRegistry(), _project(project_root)
            registered = registry.register(project) is project and registry.find_by_root(project_root) is project
        finally:
            os._exit(0 if registered else 1)
    return pid


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
def test_a_forked_child_registers_a_project_at_a_root_whose_registration_the_parent_has_under_way(tmp_path: Path) -> None:
    registry = ProjectRegistry()
    end_with_test(registry.close)
    parent_persist_started, parent_persist_released = threading.Event(), threading.Event()
    end_with_test(parent_persist_released.set)

    def held_persist() -> None:
        parent_persist_started.set()
        parent_persist_released.wait()

    parent_registration = threading.Thread(target=registry.register, args=(_project(tmp_path), held_persist))
    parent_registration.start()
    try:
        assert parent_persist_started.wait(FORKED_SAVE_HANG_THRESHOLD)
        assert _exit_code_within(_fork_a_registering_child(tmp_path), FORKED_SAVE_HANG_THRESHOLD) == 0
    finally:
        parent_persist_released.set()
        parent_registration.join()

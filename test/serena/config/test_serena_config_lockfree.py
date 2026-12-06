"""
The project registry of Serena's configuration: a lookup costs the same however many projects are registered,
saves made at the same time each reach the configuration file, and registrations of one new root made at the same
time register it once.
"""

import contextvars
import logging
import os
import statistics
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

import serena.agent
from serena.agent import _PIPE_SESSION_ID_VAR, SerenaAgent
from serena.config import serena_config
from serena.config.serena_config import ProjectConfig, ProjectRegistry, RegisteredProject, SerenaConfig, SerenaPaths
from serena.ls_manager import LanguageServerManager
from serena.project import Project
from serena.util.yaml import load_yaml
from solidlsp.ls_config import LanguageServerId
from test.serena.ends import agent_shut_down_with_test, config_closed_with_test
from test.serena.test_project_instance_reload import _ManagerFactory, _Sessions

_LOOKUPS = 100
_SMALL_REGISTRY = 1
_LARGE_REGISTRY = 250
_SAVING_THREADS = 5
_SAVE_ROUNDS = 50
_REGISTERING_THREADS = 8
_WAIT = 5.0
"""the seconds a test waits on an event or a thread before failing; a bound on a hang, never the ordering under test"""


def _new_project_root(directory: Path) -> Path:
    """
    :return: the resolved root of a new directory holding a Python module and no project configuration
    """
    directory.mkdir()
    (directory / "module.py").write_text("x = 1\n")
    return directory.resolve()


def _use_new_serena_home(directory: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Makes a new directory, holding a configuration of no projects, Serena's home."""
    home = directory / "home"
    home.mkdir()
    (home / "serena_config.yml").write_text("projects: []\n")
    monkeypatch.setattr(SerenaPaths(), "serena_user_home_dir", str(home))


def _run_at_once(calls: list[Callable[[], object]]) -> tuple[list[object], list[BaseException]]:
    """
    Runs the given calls on threads of their own, released together.

    :return: the results of the calls that returned and the errors of those that raised
    """
    results: list[object] = []
    errors: list[BaseException] = []
    all_ready = threading.Barrier(len(calls), timeout=30)

    def run(call: Callable[[], object]) -> None:
        all_ready.wait()
        try:
            results.append(call())
        except BaseException as e:
            errors.append(e)

    threads = [threading.Thread(target=run, args=(call,)) for call in calls]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not any(thread.is_alive() for thread in threads)
    return results, errors


def _registered_config(
    new_registry: Callable[[list[RegisteredProject]], ProjectRegistry], directory: Path, count: int
) -> tuple[SerenaConfig, Path]:
    """
    :param new_registry: the maker of the registry, which ends it with the test
    :return: a configuration with the given number of projects registered, and the root of the last one registered, the
        only one that exists on disk
    """
    directory.mkdir()
    roots = [directory / f"{directory.name}_{i}" for i in range(count)]
    roots[-1].mkdir()
    projects = [
        RegisteredProject(project_root=str(root), project_config=ProjectConfig(project_name=root.name, language_servers=[]))
        for root in roots
    ]
    return SerenaConfig(projects=new_registry(projects)), roots[-1]


def _median_seconds(call: Callable[[], object]) -> float:
    durations = []
    for _ in range(_LOOKUPS):
        start = time.perf_counter()
        call()
        durations.append(time.perf_counter() - start)
    return statistics.median(durations)


@pytest.mark.parametrize("by_name", [False, True], ids=["by_root", "by_name"])
def test_a_lookup_takes_no_longer_with_many_registered_projects_than_with_one(
    work_dir: Path, by_name: bool, new_registry: Callable[[list[RegisteredProject]], ProjectRegistry]
) -> None:
    small_config, small_root = _registered_config(new_registry, work_dir / "small", _SMALL_REGISTRY)
    large_config, large_root = _registered_config(new_registry, work_dir / "large", _LARGE_REGISTRY)
    small_key = small_root.name if by_name else str(small_root)
    large_key = large_root.name if by_name else str(large_root)
    assert small_config.get_registered_project(small_key) is not None
    assert large_config.get_registered_project(large_key) is not None

    small = _median_seconds(lambda: small_config.get_registered_project(small_key))
    large = _median_seconds(lambda: large_config.get_registered_project(large_key))

    assert large < 3 * small + 20e-6, f"a lookup among {_LARGE_REGISTRY} projects took {large:.2e}s, among one {small:.2e}s"


def test_a_lookup_by_a_case_variant_of_the_root_finds_the_project_exactly_when_the_filesystem_names_the_same_directory(
    work_dir: Path,
    new_registry: Callable[[list[RegisteredProject]], ProjectRegistry],
) -> None:
    config, root = _registered_config(new_registry, work_dir / "CaseProbe", _SMALL_REGISTRY)
    variant = root.parent / root.name.swapcase()
    names_same_directory = os.path.exists(variant) and os.path.samefile(root, variant)

    found = config.get_registered_project(str(variant))

    assert (found is not None and found.project_root == root.resolve()) == names_same_directory


def test_saves_made_at_the_same_time_each_reach_the_configuration_file(work_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _use_new_serena_home(work_dir, monkeypatch)
    configs = [config_closed_with_test(SerenaConfig.from_config_file()) for _ in range(_SAVING_THREADS)]

    # the roots' project configurations, written ahead of the saves
    roots = [work_dir / f"saved_{i}" for i in range(_SAVING_THREADS)]
    for root in roots:
        project_file = Path(configs[0].get_project_yml_location(str(root)))
        project_file.parent.mkdir(parents=True)
        project_file.write_text(f"project_name: {root.name}\nlanguages: []\n")

    def register(config: SerenaConfig, root: Path) -> Callable[[], object]:
        project_config = ProjectConfig(project_name=root.name, language_servers=[])
        project = RegisteredProject(project_root=str(root), project_config=project_config)
        return lambda: config.add_registered_project(project)

    _, errors = _run_at_once([register(config, root) for config, root in zip(configs, roots, strict=True)])

    assert errors == []
    assert set(config_closed_with_test(SerenaConfig.from_config_file()).project_paths) == {str(root.resolve()) for root in roots}


def _project_yml(directory: Path, name: str) -> str:
    """:return: the path of a new project.yml in the directory of the given name, naming a project of no save yet"""
    path = directory / name / "project.yml"
    path.parent.mkdir(parents=True)
    path.write_text("project_name: unsaved\nlanguages: []\n")
    return str(path)


class _ObservedWrites:
    """The project file writes of a test, each noted as it starts and as it ends."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.writing: list[str] = []
        self.overlaps: list[list[str]] = []
        self.written: list[str] = []
        self._save = serena_config.save_yaml
        monkeypatch.setattr(serena_config, "save_yaml", self._observed)

    def _observed(self, target: str, data: object) -> None:
        self.writing.append(target)
        if len(self.writing) > 1:
            self.overlaps.append(list(self.writing))
        self._save(target, data)
        self.written.append(target)
        self.writing.remove(target)


def test_saves_of_one_project_file_racing_its_owners_idle_end_each_apply_alone(work_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _project_yml(work_dir, "one")
    writes = _ObservedWrites(monkeypatch)

    # each round's two saves come as the owner that applied the round before ends for want of work
    for round_number in range(_SAVE_ROUNDS):
        configs = [_project_config(f"name_{round_number}_{i}") for i in range(2)]
        _, errors = _run_at_once([lambda config=config: config.save(path) for config in configs])
        assert errors == []

    assert writes.overlaps == []
    assert len(writes.written) == 2 * _SAVE_ROUNDS
    assert load_yaml(path)["project_name"] in {f"name_{_SAVE_ROUNDS - 1}_{i}" for i in range(2)}


def test_a_save_of_one_project_file_waits_on_no_save_of_another(work_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    held, other = _project_yml(work_dir, "held"), _project_yml(work_dir, "other")
    entered, release = threading.Event(), threading.Event()
    save = serena_config.save_yaml

    def held_back(target: str, data: object) -> None:
        if target == held:
            entered.set()
            assert release.wait(_WAIT)
        save(target, data)

    monkeypatch.setattr(serena_config, "save_yaml", held_back)
    blocked = threading.Thread(target=lambda: _project_config("held").save(held))
    blocked.start()
    try:
        assert entered.wait(_WAIT)
        _project_config("other").save(other)
        assert blocked.is_alive(), "the save of the other file waited for the held one"
    finally:
        release.set()
        blocked.join(_WAIT)

    assert not blocked.is_alive()
    assert (load_yaml(held)["project_name"], load_yaml(other)["project_name"]) == ("held", "other")


def test_registrations_of_one_new_root_made_at_the_same_time_register_it_once(work_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _use_new_serena_home(work_dir, monkeypatch)
    config = config_closed_with_test(SerenaConfig.from_config_file())
    root = _new_project_root(work_dir / "fresh")

    registered, errors = _run_at_once([lambda: config.get_or_register_project_from_path(root)] * _REGISTERING_THREADS)

    assert errors == []
    assert len(registered) == _REGISTERING_THREADS
    assert all(project is registered[0] for project in registered)
    assert [str(project.project_root) for project in config.projects] == [str(root)]
    assert config_closed_with_test(SerenaConfig.from_config_file()).project_paths == [str(root)]


def test_activations_of_one_new_path_made_at_the_same_time_both_succeed_with_one_project(
    work_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(LanguageServerManager, "from_languages", staticmethod(_ManagerFactory().build))
    monkeypatch.setattr(serena.agent, "serena_version", lambda: "test")  # else read from git by several subprocesses
    agent = agent_shut_down_with_test(
        SerenaAgent(serena_config=SerenaConfig(gui_log_window=False, web_dashboard=False, log_level=logging.ERROR))
    )
    agent.record_tool_usage = lambda *args, **kwargs: None  # type: ignore[method-assign]
    root = _new_project_root(work_dir / "fresh")
    sessions = _Sessions(agent)

    def activate(session: str) -> Project | None:
        _PIPE_SESSION_ID_VAR.set(None)
        sessions.activate(session, root)
        return sessions.held(session)

    held, errors = _run_at_once(
        [lambda session=session: contextvars.copy_context().run(activate, session) for session in ("cc-session-1", "cc-session-2")]
    )

    assert errors == []
    assert len(held) == 2 and held[0] is not None and held[0] is held[1]
    assert [str(project.project_root) for project in agent.serena_config.projects] == [str(root)]


def _registered_project(directory: Path) -> RegisteredProject:
    """:return: a project, not yet registered, at a new root in the directory"""
    return RegisteredProject(str(_new_project_root(directory)), _project_config(directory.name))


def _project_config(name: str) -> ProjectConfig:
    return ProjectConfig(project_name=name, language_servers=[LanguageServerId.PYTHON])


def test_a_registration_waits_on_no_other_roots_persistence(work_dir: Path, new_registry: Callable[[], ProjectRegistry]) -> None:
    registry = new_registry()
    one, other = _registered_project(work_dir / "one"), _registered_project(work_dir / "other")
    persisting, release = threading.Event(), threading.Event()

    def persist() -> None:
        persisting.set()
        release.wait(_WAIT)

    first = threading.Thread(target=registry.register, args=(one, persist))
    first.start()
    try:
        assert persisting.wait(_WAIT)

        # while the first root's registration is still persisting
        assert registry.register(other) is other
        assert registry.find_by_name("other") == [other]
    finally:
        release.set()
        first.join(_WAIT)
    assert registry.find_by_name("one") == [one]


def _configuration_file_of(roots: list[Path], work_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Makes a new directory Serena's home, holding a configuration file that lists the given roots, each with a project file."""
    _use_new_serena_home(work_dir, monkeypatch)
    probe = config_closed_with_test(SerenaConfig.from_config_file())
    for root in roots:
        project_file = Path(probe.get_project_yml_location(str(root)))
        project_file.parent.mkdir(parents=True)
        project_file.write_text(f"project_name: {root.name}\nlanguages: []\n")
    listed = "".join(f"- {root}\n" for root in roots)
    (Path(SerenaPaths().serena_user_home_dir) / "serena_config.yml").write_text(f"projects:\n{listed}")


def _observed_index(root: Path, monkeypatch: pytest.MonkeyPatch) -> threading.Event:
    """:return: an event set once a project at the root is indexed on its root's owner: a private hook, see the caller"""
    indexed, index = threading.Event(), ProjectRegistry._index

    def observed_index(registry: ProjectRegistry, project: RegisteredProject, key: tuple[int, int] | str) -> None:
        index(registry, project, key)
        if project.project_root == root:
            indexed.set()

    monkeypatch.setattr(ProjectRegistry, "_index", observed_index)
    return indexed


def test_a_configuration_file_of_two_roots_registers_the_second_while_the_first_roots_owner_is_held(
    work_dir: Path, monkeypatch: pytest.MonkeyPatch, new_registry: Callable[[], ProjectRegistry]
) -> None:
    """The index of a project on its root's owner is observed, a private hook: from_config_file returns only once it registered all."""
    first, second = _new_project_root(work_dir / "first"), _new_project_root(work_dir / "second")
    _configuration_file_of([first, second], work_dir, monkeypatch)
    second_indexed, persisting, release = _observed_index(second, monkeypatch), threading.Event(), threading.Event()
    held_project = RegisteredProject(str(first), _project_config("held"))
    holder = threading.Thread(target=new_registry().register, args=(held_project, lambda: (persisting.set(), release.wait(_WAIT))))
    loaded: list[SerenaConfig] = []
    loader = threading.Thread(target=lambda: loaded.append(SerenaConfig.from_config_file()))
    holder.start()
    try:
        assert persisting.wait(_WAIT)
        loader.start()
        assert second_indexed.wait(1)  # while the first root's owner is held by another registration's persistence
    finally:
        release.set()
        holder.join(_WAIT)
        if loader.ident:
            loader.join(_WAIT)
    assert config_closed_with_test(loaded[0]).project_paths == [str(first), str(second)]


def test_a_root_registered_twice_elects_the_first_project_and_persists_once(
    work_dir: Path, new_registry: Callable[[], ProjectRegistry]
) -> None:
    registry = new_registry()
    first = _registered_project(work_dir / "root")
    second = RegisteredProject(str(first.project_root), _project_config("root"))
    persisted: list[RegisteredProject] = []

    assert registry.register(first, lambda: persisted.append(first)) is first
    assert registry.register(second, lambda: persisted.append(second)) is first

    assert persisted == [first]
    assert second.owner is None


def test_a_removal_persists_before_it_returns_and_a_second_removal_finds_nothing(
    work_dir: Path, new_registry: Callable[[], ProjectRegistry]
) -> None:
    registry = new_registry()
    project = _registered_project(work_dir / "root")
    registry.register(project)
    persisted: list[str] = []

    assert registry.unregister(project, lambda: persisted.append("removed"))
    # persisted before it returns, so that no crash loses a removal already reported
    assert persisted == ["removed"]
    assert not registry.unregister(project, lambda: persisted.append("again"))

    assert persisted == ["removed"]
    assert registry.find_by_name("root") == []

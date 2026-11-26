"""
The owner of a registration, which a project has from the moment another thread can find it in a registry, and which
replaces the project's configuration and instance one change at a time.
"""

import re
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from pathlib import Path

import pytest

from serena.config.serena_config import (
    ProjectConfig,
    ProjectGoneError,
    ProjectRegistry,
    RegisteredProject,
    RegistrationOwnership,
    SerenaConfig,
    UnelectedRegistrationError,
    await_config_file_changes,
    post_config_file_change,
)
from serena.constants import SERENA_MANAGED_DIR_NAME
from solidlsp.util.serial_executor import SerialExecutor

_GATE_TIMEOUT = 5.0
"""the seconds a test waits on a gate or a thread before failing; a bound on a hang, never the ordering under test"""


def _registration(root: Path) -> RegisteredProject:
    return RegisteredProject(str(root), ProjectConfig(project_name=root.name, language_servers=[]))


class _HeldPublication(dict):
    """
    The registrations of a registry by root, where a registration that has just been published goes on only once released.
    The publication is gated at this dictionary because no public operation ends between it and the registration's end.
    """

    def __init__(self) -> None:
        super().__init__()
        self.published = threading.Event()
        self.released = threading.Event()

    def setdefault(self, key, default=None):  # type: ignore[no-untyped-def]
        value = super().setdefault(key, default)
        self.published.set()
        assert self.released.wait(_GATE_TIMEOUT)
        return value


def test_a_project_found_as_its_registration_is_under_way_has_an_owner(tmp_path: Path) -> None:
    registry = ProjectRegistry()
    publication = _HeldPublication()
    registry._by_root = publication
    project = _registration(tmp_path)
    registering = threading.Thread(target=lambda: registry.register(project))
    registering.start()
    try:
        assert publication.published.wait(_GATE_TIMEOUT)
        found = registry.find_by_root(tmp_path)
        assert found is project
        owner = found.owner
    finally:
        publication.released.set()
        registering.join(_GATE_TIMEOUT)
        registry.close()
    assert owner is not None


def test_a_registration_whose_publication_loses_has_no_owner_and_leaves_no_thread(tmp_path: Path) -> None:
    registry = ProjectRegistry()
    first, second = _registration(tmp_path), _registration(tmp_path)
    try:
        assert registry.register(first) is first
        unretired = SerialExecutor.unretired()

        assert registry.register(second) is first

        assert second.owner is None
        assert SerialExecutor.unretired() == unretired
    finally:
        registry.close()


class _ReloadedProject:
    """
    A project over a project.yml of its own, whose change on disk a reload finds.
    """

    def __init__(self, root: Path) -> None:
        self.registry = ProjectRegistry()
        self.config = SerenaConfig(gui_log_window=False, web_dashboard=False)
        self._yml = root / SERENA_MANAGED_DIR_NAME / ProjectConfig.SERENA_PROJECT_FILE
        self._yml.parent.mkdir(parents=True)
        self._yml.write_text("project_name: first\nlanguages:\n  - python\n", encoding="utf-8")
        # the load completes project.yml on disk, so that a later load writes nothing
        self.registered = RegisteredProject.from_project_root(root, serena_config=self.config)

    def rename(self, name: str) -> None:
        """Gives the project another name in its project.yml."""
        text = self._yml.read_text(encoding="utf-8")
        renamed, count = re.subn(r"(?m)^project_name:.*$", f"project_name: {name}", text)
        assert count == 1
        self._yml.write_text(renamed, encoding="utf-8")

    def close(self) -> None:
        self.registry.close()
        self.config.projects.close()


@pytest.fixture
def reloaded(tmp_path: Path) -> Iterator[_ReloadedProject]:
    project = _ReloadedProject(tmp_path)
    yield project
    project.close()


@pytest.fixture
def held_config_worker() -> Iterator[None]:
    """A configuration worker that writes nothing while the test runs."""
    writing, release = threading.Event(), threading.Event()

    def write() -> None:
        writing.set()
        release.wait(_GATE_TIMEOUT)

    post_config_file_change(write)
    assert writing.wait(_GATE_TIMEOUT)
    yield
    release.set()
    await_config_file_changes()


def _run_bounded(work: Callable[[], object]) -> object:
    """:return: what the work returned on a thread of its own, within the bound of a test's waits"""
    outcome: Future[object] = Future()

    def run() -> None:
        try:
            outcome.set_result(work())
        except BaseException as e:
            outcome.set_exception(e)

    threading.Thread(target=run, daemon=True).start()
    return outcome.result(timeout=_GATE_TIMEOUT / 10)


def test_a_reload_waits_for_no_configuration_write(reloaded: _ReloadedProject, request: pytest.FixtureRequest) -> None:
    reloaded.registry.register(reloaded.registered)
    reloaded.rename("second")
    request.getfixturevalue("held_config_worker")

    assert _run_bounded(lambda: reloaded.registered.reload_if_changed(reloaded.config)) is True

    assert reloaded.registered.project_name == "second"


def test_a_call_after_a_failed_build_builds_again_while_a_configuration_write_is_under_way(
    reloaded: _ReloadedProject, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    reloaded.registry.register(reloaded.registered)
    request.getfixturevalue("held_config_worker")
    builds = iter([ValueError("first build"), "built"])

    def build(**_: object) -> object:
        outcome = next(builds)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr("serena.project.Project", build)

    with pytest.raises(ValueError, match="first build"):
        _run_bounded(lambda: reloaded.registered.get_project_instance(reloaded.config))

    assert _run_bounded(lambda: reloaded.registered.get_project_instance(reloaded.config)) == "built"


def test_a_reloaded_name_is_found_when_the_reload_returns(reloaded: _ReloadedProject) -> None:
    reloaded.registry.register(reloaded.registered)
    reloaded.rename("second")

    assert reloaded.registered.reload_if_changed(reloaded.config)

    assert reloaded.registry.find_by_name("second") == [reloaded.registered]
    assert reloaded.registry.find_by_name("first") == []


def test_of_reloads_made_at_the_same_time_one_replaces_the_configuration(reloaded: _ReloadedProject) -> None:
    reloaded.registry.register(reloaded.registered)
    reloaded.rename("second")
    owner = reloaded.registered.owner
    assert owner is not None
    started = threading.Barrier(5)
    outcomes: list[bool] = []

    def reload() -> None:
        started.wait(_GATE_TIMEOUT)
        outcomes.append(reloaded.registered.reload_if_changed(reloaded.config))

    threads = [threading.Thread(target=reload) for _ in range(4)]
    gate = threading.Event()
    owner.post(lambda: gate.wait(_GATE_TIMEOUT))
    for thread in threads:
        thread.start()
    started.wait(_GATE_TIMEOUT)
    gate.set()
    for thread in threads:
        thread.join(_GATE_TIMEOUT)

    assert sorted(outcomes) == [False, False, False, True]
    assert reloaded.registered.project_name == "second"


def test_nothing_is_built_from_a_replaced_configuration(
    reloaded: _ReloadedProject, monkeypatch: pytest.MonkeyPatch
) -> None:
    reloaded.registry.register(reloaded.registered)
    reloaded.rename("second")
    replaced_slot = reloaded.registered._slot
    built: list[str] = []

    def build(project_config: ProjectConfig, **_: object) -> object:
        built.append(project_config.project_name)
        return object()

    monkeypatch.setattr("serena.project.Project", build)
    assert reloaded.registered.reload_if_changed(reloaded.config)

    # a caller that read the configuration before the reload, and goes on to build after it: no public operation ends
    # between the two, so it is placed there by the slot it would have read
    assert replaced_slot.get(lambda config, replaced: build(config)) is None  # type: ignore[arg-type,return-value]
    reloaded.registered.get_project_instance(reloaded.config)

    assert built == ["second"]


def test_replacing_the_configuration_of_a_project_no_registry_elected_is_refused(reloaded: _ReloadedProject) -> None:
    reloaded.rename("second")

    with pytest.raises(UnelectedRegistrationError):
        reloaded.registered.reload_if_changed(reloaded.config)

    assert reloaded.registered.project_name == "first"


def test_replacing_the_configuration_of_a_removed_project_says_that_it_is_gone(reloaded: _ReloadedProject) -> None:
    reloaded.registry.register(reloaded.registered)
    reloaded.registry.unregister(reloaded.registered)
    reloaded.rename("second")

    with pytest.raises(ProjectGoneError):
        reloaded.registered.reload_if_changed(reloaded.config)


def test_a_project_registered_anew_takes_a_changed_configuration(reloaded: _ReloadedProject) -> None:
    reloaded.registry.register(reloaded.registered)
    reloaded.registry.unregister(reloaded.registered)
    reloaded.registry.register(reloaded.registered)
    reloaded.rename("second")

    assert reloaded.registered.reload_if_changed(reloaded.config)

    assert reloaded.registry.find_by_name("second") == [reloaded.registered]


class _OwnerThatEndsFirst:
    """
    A registration's owner whose first work finds that the project was removed, and registered anew, meanwhile.
    """

    def __init__(self, reloaded: _ReloadedProject, ownership: RegistrationOwnership) -> None:
        self._reloaded = reloaded
        self._ownership = ownership

    def run(self, work: Callable[[], object]) -> object:
        self._reloaded.registered._ownership = self._ownership
        self._reloaded.registry.unregister(self._reloaded.registered)
        self._reloaded.registry.register(self._reloaded.registered)
        return self._ownership.owner.run(work)


def test_a_replacement_whose_owner_ended_as_its_project_was_registered_anew_runs_on_the_fresh_owner(
    reloaded: _ReloadedProject,
) -> None:
    reloaded.registry.register(reloaded.registered)
    reloaded.rename("second")
    ownership = reloaded.registered.ownership
    assert ownership is not None
    owner = ownership.owner
    # no public operation ends between the reading of the owner and its use, so the owner read is a double
    reloaded.registered._ownership = RegistrationOwnership(_OwnerThatEndsFirst(reloaded, ownership), ownership.holds)  # type: ignore[arg-type]

    assert reloaded.registered.reload_if_changed(reloaded.config)

    assert reloaded.registered.owner is not owner
    assert reloaded.registry.find_by_name("second") == [reloaded.registered]

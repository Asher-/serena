"""
The owner of a registration, which a project has from the moment another thread can find it in a registry, and which
replaces the project's configuration and instance one change at a time.
"""

import re
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from serena.config.serena_config import (
    ProjectConfig,
    ProjectGoneError,
    ProjectRegistry,
    RegisteredProject,
    RegistrationOwnership,
    SerenaConfig,
    UnelectedRegistrationError,
)
from serena.constants import SERENA_MANAGED_DIR_NAME
from serena.project import Project
from solidlsp.util.elected_slot import ElectedSlot
from solidlsp.util.serial_executor import IdleEndingExecutor, SerialExecutor
from test.serena.ends import owner_taken

_GATE_TIMEOUT = 5.0
"""the seconds a test waits on a gate or a thread before failing; a bound on a hang, never the ordering under test"""


def _registration(root: Path) -> RegisteredProject:
    return RegisteredProject(str(root), ProjectConfig(project_name=root.name, language_servers=[]))


class _HeldPublication:
    """
    The election of a registry's root slots, where a registration that has just been published goes on only once released.
    The publication is gated at the slot's election because no public operation ends between it and the registration's end.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.published = threading.Event()
        self.released = threading.Event()
        claim = ElectedSlot.claim

        def held_claim(slot: Any, value: Any) -> Any:
            elected = claim(slot, value)
            if isinstance(value, RegisteredProject):
                self.published.set()
                assert self.released.wait(_GATE_TIMEOUT)
            return elected

        monkeypatch.setattr(ElectedSlot, "claim", held_claim)


def test_a_project_found_as_its_registration_is_under_way_has_an_owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    registry = ProjectRegistry()
    publication = _HeldPublication(monkeypatch)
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
        registry.close().result(timeout=5)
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
        registry.close().result(timeout=5)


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
        self.registry.close().result(timeout=5)
        self.config.projects.close().result(timeout=5)


@pytest.fixture
def reloaded(tmp_path: Path) -> Iterator[_ReloadedProject]:
    project = _ReloadedProject(tmp_path)
    yield project
    project.close()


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


def test_a_reload_takes_the_changed_name(reloaded: _ReloadedProject) -> None:
    reloaded.registry.register(reloaded.registered)
    reloaded.rename("second")

    assert _run_bounded(lambda: reloaded.registered.reload_if_changed(reloaded.config)) is True

    assert reloaded.registered.project_name == "second"


def test_a_call_after_a_failed_build_builds_again(reloaded: _ReloadedProject, monkeypatch: pytest.MonkeyPatch) -> None:
    reloaded.registry.register(reloaded.registered)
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


def test_nothing_is_built_from_a_replaced_configuration(reloaded: _ReloadedProject, monkeypatch: pytest.MonkeyPatch) -> None:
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


class _HeldElection:
    """
    The lookup of a registry's root owners, where the registration of one project, elected and not yet published, goes on
    to its root's owner only once released. The window is gated at this lookup because no public operation ends between the
    election and the publication.
    """

    def __init__(self, registry: ProjectRegistry, held: RegisteredProject) -> None:
        self._root_owner = registry._root_owner
        self._held = held
        self.elected = threading.Event()
        self.released = threading.Event()

    def __call__(self, project: RegisteredProject) -> IdleEndingExecutor:
        if project is self._held and not self.elected.is_set():
            self.elected.set()
            assert self.released.wait(_GATE_TIMEOUT)
        return self._root_owner(project)


def _outcome_thread(work: Callable[[], RegisteredProject]) -> tuple[threading.Thread, Future[RegisteredProject]]:
    """:return: an unstarted thread that runs the work, and the work's outcome, set as the thread ends"""
    outcome: Future[RegisteredProject] = Future()

    def run() -> None:
        try:
            outcome.set_result(work())
        except BaseException as e:
            outcome.set_exception(e)

    return threading.Thread(target=run), outcome


@contextmanager
def _held_at_its_election(reloaded: _ReloadedProject) -> Iterator[Future[RegisteredProject]]:
    """
    Registers the reloaded project on a thread of its own, held between its election and its publication until the block
    ends. The window is held by replacing the registry's lookup of its root owners, a private hook, since no public
    operation ends between a registration's election and its publication.

    :return: the registration's outcome, set once the block has ended
    """
    registry = reloaded.config.projects
    election = _HeldElection(registry, reloaded.registered)
    registry._root_owner = election  # type: ignore[method-assign]
    registering, registered = _outcome_thread(lambda: reloaded.config.add_registered_project(reloaded.registered))
    registering.start()
    try:
        assert election.elected.wait(_GATE_TIMEOUT)
        yield registered
    finally:
        election.released.set()
        registering.join(_GATE_TIMEOUT)
    assert not registering.is_alive()


def _activation(reloaded: _ReloadedProject, instances: list[Project]) -> Future[RegisteredProject]:
    """
    Activates the reloaded project's root on a thread of its own, building its instance, which joins the instances.

    :return: the activation's outcome, set as the activation has ended
    """

    def activate() -> RegisteredProject:
        activated = reloaded.config.get_or_register_project_from_path(reloaded.registered.project_root)
        instances.append(activated.get_project_instance(reloaded.config))
        return activated

    activating, activation = _outcome_thread(activate)
    activating.start()
    activating.join(_GATE_TIMEOUT)
    assert not activating.is_alive()
    return activation


@dataclass(frozen=True)
class _ElectionWindow:
    """What an activation of the reloaded project's root, run between its registration's election and publication, left."""

    elected_owner: SerialExecutor
    """the owner elected for the held registration"""
    registered: RegisteredProject
    """what the held registration returned"""
    activated: RegisteredProject
    """what the activation returned"""
    unretired: frozenset[threading.Thread]
    """the owners unretired before the registration"""


@pytest.fixture
def instances() -> Iterator[list[Project]]:
    """The project instances the test built, shut down after it"""
    built: list[Project] = []
    yield built
    for instance in built:
        instance.shutdown(timeout=0.1)


@pytest.fixture
def election_window(reloaded: _ReloadedProject, instances: list[Project]) -> _ElectionWindow:
    """An activation of the reloaded project's root run while its registration is elected and not yet published"""
    unretired = SerialExecutor.unretired()
    with _held_at_its_election(reloaded) as registered:
        elected_owner = reloaded.registered.owner
        assert elected_owner is not None
        assert reloaded.config.projects.find_by_root(reloaded.registered.project_root) is None
        activation = _activation(reloaded, instances)
    activated = activation.result(timeout=0)
    return _ElectionWindow(elected_owner, registered.result(timeout=0), activated, unretired)


def test_an_activation_between_a_registrations_election_and_its_publication_wins_and_the_unelected_slot_is_never_replaced(
    reloaded: _ReloadedProject, election_window: _ElectionWindow
) -> None:
    """decision://serena/lock_removal/session_end_premises_second, ruling (1)."""
    gated, activated = reloaded.registered, election_window.activated
    assert activated is not gated
    assert election_window.registered is activated
    assert reloaded.config.projects.find_by_root(gated.project_root) is activated
    activated_owner = activated.owner
    assert activated_owner is not None

    # the losing registration has no owner, and the one it was elected never started
    assert gated.owner is None
    with pytest.raises(SerialExecutor.Ended):
        election_window.elected_owner.run(lambda: None)
    activated_thread = activated_owner.run(threading.current_thread)
    assert SerialExecutor.unretired() - election_window.unretired == {activated_thread}

    reloaded.rename("second")
    with pytest.raises(UnelectedRegistrationError):
        gated.reload_if_changed(reloaded.config)
    assert gated.project_name == "first"


def test_replacing_the_configuration_of_a_removed_project_says_that_it_is_gone(reloaded: _ReloadedProject) -> None:
    reloaded.registry.register(reloaded.registered)
    reloaded.registry.unregister(reloaded.registered)
    assert reloaded.registered.owner is not None
    owner_taken(reloaded.registered.owner)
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

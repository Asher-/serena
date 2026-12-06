"""
The end of the registrations' owners of a discarded registry
(decision://serena/lock_removal/registry_close_and_eviction_test_helpers): ProjectRegistry.close ends each unremoved
registration's owner once nothing holds the registration, and the shutdown of an agent that owns its configuration closes
its registry.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from serena.agent import SerenaAgent
from serena.config.serena_config import ProjectConfig, ProjectRegistry, RegisteredProject, SerenaConfig
from serena.language_backend import BuiltinLanguageBackend
from serena.project import Project
from solidlsp.ls_config import LanguageServerId
from solidlsp.util.serial_executor import SerialExecutor

_BOUND = 2.0
"""the seconds within which every wait in these tests ends"""

_projects: list[Project] = []
"""the projects the running test made, which shut down with it"""


@pytest.fixture(autouse=True)
def _shut_down_projects() -> Iterator[None]:
    yield
    while _projects:
        _projects.pop().shutdown(timeout=0.1)


def _config() -> SerenaConfig:
    return SerenaConfig(gui_log_window=False, web_dashboard=False, log_level=logging.ERROR)


def _project(root: Path, serena_config: SerenaConfig) -> Project:
    root.mkdir()
    project_config = ProjectConfig(
        project_name=root.name, language_servers=[LanguageServerId.PYTHON], language_backend=BuiltinLanguageBackend.LSP.get_instance()
    )
    project = Project(project_root=str(root), project_config=project_config, serena_config=serena_config)
    _projects.append(project)
    return project


def _registered(registry: ProjectRegistry, project: Project) -> threading.Thread:
    """:return: the thread of the owner of the project's registration in the registry, whose end is under test"""
    registered = registry.register(RegisteredProject.from_project_instance(project))
    assert registered.owner is not None
    return registered.owner.run(threading.current_thread)


def test_close_ends_the_owner_of_a_registration_nothing_holds(tmp_path: Path) -> None:
    registry = ProjectRegistry()
    owner = _registered(registry, _project(tmp_path / "p", _config()))

    registry.close().result(timeout=5)

    owner.join(_BOUND)
    assert not owner.is_alive()


def test_close_ends_a_held_registrations_owner_only_as_its_last_holder_leaves(tmp_path: Path) -> None:
    agent = SerenaAgent(serena_config=_config())
    try:
        registry = ProjectRegistry()
        project = _project(tmp_path / "p", agent.serena_config)
        owner = _registered(registry, project)
        agent._post_slot_hold("holder", project)
        project.holders_owner.run(lambda: None)

        registry.close().result(timeout=5)
        project.holders_owner.run(lambda: None)
        assert owner.is_alive()

        agent._unhold(project)

        owner.join(_BOUND)
        assert not owner.is_alive()
    finally:
        agent.on_shutdown(timeout=0.1)


class _Race:
    """
    The removal of a project's registration racing the agent's last unhold of the project. Each operation, once running on
    the registration's owner, notes what came before it; the first waits for the second's call, which the owner then runs
    after it.
    """

    def __init__(self, agent: SerenaAgent, project: Project, removal_first: bool, monkeypatch: pytest.MonkeyPatch) -> None:
        self.agent, self.project, self.removal_first = agent, project, removal_first
        self.first, self.second = ("removal", "unhold") if removal_first else ("unhold", "removal")
        self.registry = ProjectRegistry()
        self.registered = self.registry.register(RegisteredProject.from_project_instance(project))
        executor, holds = self.registered.owner, self.registered.holds
        assert executor is not None and holds is not None
        self.holds = holds
        self.owner = executor.run(threading.current_thread)
        agent._post_slot_hold("holder", project)
        executor.run(lambda: None)
        self.running = {"removal": threading.Event(), "unhold": threading.Event()}
        self.called = {"removal": threading.Event(), "unhold": threading.Event()}
        self.retirements: list[None] = []
        self.retired_before: dict[str, int] = {}
        self.removed_before: dict[str, bool] = {}
        self.outcomes: dict[str, bool] = {}
        self.threads: list[threading.Thread] = []
        self._count_retirements(executor, monkeypatch)
        self._gate_the_unhold(monkeypatch)
        self._gate_the_removal(monkeypatch)

    def _gate_the_removal(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """
        Gates the removal at its end of the holds on the registration's owner, a private hook, since no public operation
        ends between its posting and its run there.
        """
        end = self.registry._end_removed_holds

        def gated_end(ownership: Any) -> None:
            self._gate("removal")
            end(ownership)

        monkeypatch.setattr(self.registry, "_end_removed_holds", gated_end)

    def _count_retirements(self, executor: SerialExecutor, monkeypatch: pytest.MonkeyPatch) -> None:
        """Notes each retirement of the registration's owner in the retirements."""
        retire = executor.retire

        def counted_retire() -> None:
            self.retirements.append(None)
            retire()

        monkeypatch.setattr(executor, "retire", counted_retire)

    def _gate_the_unhold(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """
        Gates the last unhold at the agent's idle stop forgetting the project, a private hook, since no public operation ends
        between its submission to the registration's owner and its count.
        """
        idle_stop = self.agent._language_server_idle_stop
        forget = idle_stop.forget

        def gated_forget(forgotten: Project) -> None:
            self._gate("unhold")
            forget(forgotten)

        monkeypatch.setattr(idle_stop, "forget", gated_forget)

    def _gate(self, operation: str) -> None:
        self.retired_before[operation] = len(self.retirements)
        self.removed_before[operation] = self.holds.removed
        self.running[operation].set()
        if operation == self.first:
            assert self.called[self.second].wait(_BOUND)

    def _call(self, operation: str, run: Callable[[], bool]) -> None:
        if operation == self.second:
            assert self.running[self.first].wait(_BOUND)
        self.called[operation].set()
        self.outcomes[operation] = run()

    def run(self) -> None:
        """Runs the removal, gated at its end of the holds, and the last unhold on threads of their own until both have ended."""
        self.threads = [
            threading.Thread(
                target=self._call, args=("removal", lambda: self.registry.unregister(self.registered))
            ),
            threading.Thread(target=self._call, args=("unhold", lambda: self.agent._unhold(self.project))),
        ]
        for thread in self.threads:
            thread.start()
        for thread in self.threads:
            thread.join(_BOUND)
            assert not thread.is_alive()

    def join(self) -> None:
        for thread in self.threads:
            thread.join(_BOUND)


@pytest.fixture
def agent() -> Iterator[SerenaAgent]:
    agent = SerenaAgent(serena_config=_config())
    yield agent
    agent.on_shutdown(timeout=0.1)


@pytest.fixture(params=[True, False], ids=["removal_first", "unhold_first"])
def race(agent: SerenaAgent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> Iterator[_Race]:
    """A race, in either order, over the registration of a project the agent holds"""
    race = _Race(agent, _project(tmp_path / "p", agent.serena_config), request.param, monkeypatch)
    yield race
    race.join()


def test_a_removal_racing_the_last_unhold_ends_the_owner_once_after_both(agent: SerenaAgent, race: _Race) -> None:
    """decision://serena/lock_removal/owner_lifecycle_and_config_rulings_premises, ruling A, in both orders."""
    race.run()
    # the owner ends only once both have run on it: the removal's end of the holds may run after its caller returned
    race.owner.join(_BOUND)

    # neither operation ended the owner before the other ran, and the removal came before the unhold only if it was first
    assert race.retired_before == {"removal": 0, "unhold": 0}
    assert race.removed_before == {"removal": False, "unhold": race.removal_first}
    # the second decided the end: the last unhold of a removed project, or the removal of a project nothing holds
    assert race.outcomes == {"removal": True, "unhold": race.removal_first}
    assert race.retirements == [None]
    assert not race.owner.is_alive()
    assert race.owner not in SerialExecutor.unretired()
    with pytest.raises(RuntimeError, match="removed from Serena's configuration"):
        agent._post_slot_hold("holder", race.project)
    assert race.holds.is_empty()


def test_the_shutdown_of_an_agent_owning_its_configuration_closes_its_registry(tmp_path: Path) -> None:
    serena_config = _config()
    agent = SerenaAgent(serena_config=serena_config)
    agent._owns_serena_config = True  # as when the agent loaded its configuration itself
    owner = _registered(serena_config.projects, _project(tmp_path / "p", serena_config))

    agent.on_shutdown(timeout=0.1)

    owner.join(_BOUND)
    assert not owner.is_alive()


def test_the_shutdown_of_an_agent_given_its_configuration_leaves_the_registry_to_its_owner(tmp_path: Path) -> None:
    serena_config = _config()
    agent = SerenaAgent(serena_config=serena_config)
    owner = _registered(serena_config.projects, _project(tmp_path / "p", serena_config))

    agent.on_shutdown(timeout=0.1)

    assert owner.is_alive()
    serena_config.projects.close().result(timeout=5)

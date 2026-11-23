"""
The end of the registrations' owners of a discarded registry
(decision://serena/lock_removal/registry_close_and_eviction_test_helpers): ProjectRegistry.close ends each unremoved
registration's owner once nothing holds the registration, and the shutdown of an agent that owns its configuration closes
its registry.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from serena.agent import SerenaAgent
from serena.config.serena_config import ProjectConfig, ProjectRegistry, RegisteredProject, SerenaConfig
from serena.language_backend import BuiltinLanguageBackend
from serena.project import Project
from solidlsp.ls_config import LanguageServerId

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

    registry.close()

    owner.join(_BOUND)
    assert not owner.is_alive()


def test_close_ends_a_held_registrations_owner_only_as_its_last_holder_leaves(tmp_path: Path) -> None:
    agent = SerenaAgent(serena_config=_config())
    try:
        registry = ProjectRegistry()
        project = _project(tmp_path / "p", agent.serena_config)
        owner = _registered(registry, project)
        agent._hold(project)

        registry.close()
        project.holders_owner.run(lambda: None)
        assert owner.is_alive()

        agent._unhold(project)

        owner.join(_BOUND)
        assert not owner.is_alive()
    finally:
        agent.on_shutdown(timeout=0.1)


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
    serena_config.projects.close()

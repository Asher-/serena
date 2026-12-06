"""
The end of a project instance's owner of its language server manager work (decision://serena/lock_removal/owner_end_events,
item 5): it ends at the instance's shutdown, or when the instance replacing it drops it once its language servers have
stopped; never at a removal and never by collection.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterator
from concurrent.futures import Future
from pathlib import Path

import pytest

from serena.config.serena_config import ProjectConfig, SerenaConfig
from serena.language_backend import BuiltinLanguageBackend
from serena.ls_manager import LanguageServerManager
from serena.project import Project
from solidlsp.ls_config import LanguageServerId
from solidlsp.util.serial_executor import SerialExecutor

_BOUND = 1.0
"""the seconds within which every wait in these tests ends"""

_projects: list[Project] = []
"""the projects the running test made, which shut down with it"""


@pytest.fixture(autouse=True)
def _shut_down_projects() -> Iterator[None]:
    yield
    while _projects:
        _projects.pop().shutdown(timeout=0.1)


def _project(root: Path, replaced_project: Project | None = None, languages: list[LanguageServerId] | None = None) -> Project:
    root.mkdir(exist_ok=True)
    project_config = ProjectConfig(
        project_name=root.name,
        language_servers=[LanguageServerId.PYTHON] if languages is None else languages,
        language_backend=BuiltinLanguageBackend.LSP.get_instance(),
    )
    serena_config = SerenaConfig(gui_log_window=False, web_dashboard=False, log_level=logging.ERROR)
    project = Project(project_root=str(root), project_config=project_config, serena_config=serena_config, replaced_project=replaced_project)
    _projects.append(project)
    return project


def _owner_thread(project: Project) -> threading.Thread:
    """:return: the thread of the project's owner of its language server manager work, whose end is under test"""
    return project.serialize_language_server_manager_work(threading.current_thread)


def test_the_work_owner_ends_at_the_projects_shutdown(tmp_path: Path) -> None:
    project = _project(tmp_path / "p")
    owner = _owner_thread(project)

    project.shutdown(timeout=0.1)

    owner.join(_BOUND)
    assert not owner.is_alive()


def test_a_replaced_instances_work_owner_ends_when_its_replacement_drops_it_and_the_replacement_keeps_its_own(
    tmp_path: Path,
) -> None:
    replaced = _project(tmp_path / "p")
    replaced_owner = _owner_thread(replaced)
    replacement = _project(tmp_path / "p", replaced_project=replaced)
    replaced.mark_language_servers_stopped()

    replacement.wait_for_replaced_project()

    replaced_owner.join(_BOUND)
    assert not replaced_owner.is_alive()
    assert replacement.serialize_language_server_manager_work(lambda: "ran") == "ran"


def test_an_unheld_instance_whose_servers_stopped_keeps_its_work_owner(tmp_path: Path) -> None:
    # a project nothing holds any longer stops its servers, and a later session takes it up again on the same instance
    project = _project(tmp_path / "p")
    owner = _owner_thread(project)

    project.mark_language_servers_stopped()

    assert owner.is_alive()
    assert project.serialize_language_server_manager_work(lambda: "ran") == "ran"


def test_a_creation_queued_behind_the_shutdowns_close_is_refused_and_installs_no_manager(tmp_path: Path) -> None:
    # bug://serena/project/shutdown/creation/race: a creation queued after the shutdown's close was submitted, but before it
    # ran, must not build a manager that nothing closes
    project = _project(tmp_path / "p", languages=[])
    owner = _owner_thread(project)
    created: Future[LanguageServerManager] = Future()

    def creation_queued_then_shutdown() -> None:
        # run on the owner, the shutdown's close runs inline, with the creation queued behind it
        project.post_language_server_manager_work(
            lambda: project.begin_language_server_manager_creation(created), on_ended=created.set_exception
        )
        project.shutdown(timeout=0.1)

    project.post_language_server_manager_work(creation_queued_then_shutdown)

    owner.join(_BOUND)
    assert not owner.is_alive()
    assert isinstance(created.exception(timeout=_BOUND), SerialExecutor.Ended)
    assert project.language_server_manager is None


def test_the_watch_of_a_projects_memories_ends_at_its_shutdown(tmp_path: Path) -> None:
    project = _project(tmp_path / "p")
    project.memory_manager.version()

    project.shutdown(timeout=0.1)

    assert project.memory_manager.version() is None


def test_a_replaced_instances_memory_watch_ends_when_its_replacement_drops_it_and_the_replacement_follows_outside_edits(
    tmp_path: Path,
) -> None:
    replaced = _project(tmp_path / "p")
    replaced.memory_manager.save_memory("present", "content", is_tool_context=False)
    replaced.memory_manager.version()
    replacement = _project(tmp_path / "p", replaced_project=replaced)
    replacement.memory_manager.version()
    changed = threading.Event()
    version = replacement.memory_manager._project_version
    advance = version.advance

    def advance_and_signal() -> None:
        advance()
        changed.set()

    # the watch's advances are observed by wrapping the version's advance: production code has no hook for it
    version.advance = advance_and_signal  # type: ignore[method-assign]
    replaced.mark_language_servers_stopped()

    replacement.wait_for_replaced_project()
    (tmp_path / "p" / ".serena" / "memories" / "present.md").write_text("edited outside serena")

    assert replaced.memory_manager.version() is None
    assert changed.wait(5), "the watch reported no change"

"""
Routes of :class:`serena.project.Project` that no other test exercises: an unbounded language server call timeout,
LS-specific settings of an untrusted project, a construction failure that is no Exception, the end of a creation that
replaced a manager, a registration attached to an instance that has one, kept ownership, and a repeated shutdown.
"""

from concurrent.futures import Future
from pathlib import Path
from unittest.mock import MagicMock

from serena.config.serena_config import ProjectConfig, SerenaConfig
from serena.ls_manager import LanguageServerManager
from serena.project import Project
from solidlsp.ls_config import LanguageServerId


def _project(project_root: Path, registration: object = None) -> Project:
    config = ProjectConfig(project_name="routes_g5", language_servers=[LanguageServerId.PYTHON], ignore_all_files_in_gitignore=False)
    serena_config = SerenaConfig().with_headless_mode_overrides()
    return Project(
        project_root=str(project_root),
        project_config=config,
        serena_config=serena_config,
        registration=registration,  # type: ignore[arg-type]
    )


def test_a_negative_tool_timeout_leaves_language_server_calls_unbounded(tmp_path: Path) -> None:
    project = _project(tmp_path)
    project.serena_config.tool_timeout = -1

    assert project._ls_timeout() is None


def test_an_untrusted_project_keeps_only_the_global_ls_specific_settings(tmp_path: Path) -> None:
    project = _project(tmp_path)
    project.serena_config.ls_specific_settings = {"cpp": {"ls_path": "/global"}}
    project.project_config.ls_specific_settings = {"cpp": {"ls_path": "/project"}}

    assert project._ls_specific_settings(is_trusted=False) == {"cpp": {"ls_path": "/global"}}


def test_a_construction_failure_that_is_no_exception_is_not_recorded_as_the_init_error(tmp_path: Path) -> None:
    project = _project(tmp_path)
    created: Future[LanguageServerManager] = Future()
    failure = KeyboardInterrupt()

    project._fail_language_server_manager_creation(created, failure)

    assert created.exception() is failure
    assert project._language_server_manager_init_error is None


def test_the_end_of_a_replacing_creation_logs_a_failed_stop_and_sets_the_new_manager() -> None:
    created: Future[LanguageServerManager] = Future()
    new_manager = MagicMock(spec=LanguageServerManager)

    Project._end_language_server_manager_creation(created, new_manager, RuntimeError("stop failed"))

    assert created.result(timeout=0) is new_manager


def test_a_built_manager_replaces_the_previous_one_which_is_then_stopped(tmp_path: Path) -> None:
    project = _project(tmp_path)
    previous_manager = MagicMock(spec=LanguageServerManager)
    new_manager = MagicMock(spec=LanguageServerManager)
    project.language_server_manager = previous_manager
    created: Future[LanguageServerManager] = Future()
    try:
        project.serialize_language_server_manager_work(lambda: project._install_built_language_server_manager(created, new_manager, None))
        assert created.result(timeout=1) is new_manager
    finally:
        project.shutdown(timeout=0.1)
    assert project.language_server_manager is None
    previous_manager.close.assert_called_once_with()


def test_an_instance_that_belongs_to_a_registration_keeps_it_when_attached_to_another(tmp_path: Path) -> None:
    registration = MagicMock()
    project = _project(tmp_path, registration=registration)

    project.attach_registration(MagicMock())

    assert project.ownership is registration.ownership


def test_kept_ownership_takes_precedence_over_the_registrations(tmp_path: Path) -> None:
    registration = MagicMock()
    kept = MagicMock()
    project = _project(tmp_path, registration=registration)

    project.keep_ownership(kept)

    assert project.ownership is kept
    assert project.holders_owner is kept.owner
    assert project.holds is kept.holds


def test_a_second_shutdown_finds_the_manager_work_ended_and_returns(tmp_path: Path) -> None:
    project = _project(tmp_path)
    project.shutdown(timeout=0.1)

    project.shutdown(timeout=0.1)

    assert project.language_server_manager is None

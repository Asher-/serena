"""unit tests for the degraded-start behaviour of :class:`LanguageServerManager`.

these tests exercise the fault-isolation policy introduced to replace the earlier fail-fast one:
a failure in a single language's LS startup no longer tears down the other languages' servers;
instead, the manager is constructed with the successfully-started servers, and callers that ask for
an unavailable language receive a typed :class:`LanguageUnavailableError`.
"""

from __future__ import annotations

import errno
import json
import logging
import math
import socket
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import MagicMock

import pytest

from serena.agent import DashboardManager, SerenaAgent
from serena.config.serena_config import (
    ProjectConfig,
    RegisteredProject,
    SerenaConfig,
)
from serena.dashboard.dashboard_api import DashboardServingListener, SerenaDashboardAPI
from serena.language_backend import BuiltinLanguageBackend
from serena.ls_manager import LanguageServerFactory, LanguageServerManager, LanguageUnavailableError
from serena.project import Project, ReadinessWaitListener
from serena.tools.config_tools import GetLanguageServerStatusTool
from solidlsp import SolidLanguageServer
from solidlsp.ls_config import LanguageServerId
from test.conftest import get_repos_dir


class _ScriptedLanguageServerFactory(LanguageServerFactory):
    def __init__(self, failures: dict[LanguageServerId, Exception] | None = None) -> None:
        # stored as instance state only; the base constructor is deliberately not invoked because
        # it validates paths and builds file filters, neither of which is needed here
        self._failures: dict[LanguageServerId, Exception] = dict(failures or {})
        self._created: dict[LanguageServerId, SolidLanguageServer] = {}
        self.restart_attempts: dict[LanguageServerId, int] = {}

    def create_language_server(self, language: LanguageServerId) -> SolidLanguageServer:  # type: ignore[override]
        # count attempts so tests can verify restart retries actually call the factory
        self.restart_attempts[language] = self.restart_attempts.get(language, 0) + 1

        if language in self._failures:
            raise self._failures[language]

        mock_server = MagicMock(spec=SolidLanguageServer)
        mock_server.language = language
        mock_server.ls_id = language
        # the manager's startup thread calls start(), then is_running(); is_running() must be True
        mock_server.is_running.return_value = True
        # stop() is called when the manager tears down
        mock_server.stop.return_value = None
        self._created[language] = mock_server
        return mock_server

    def clear_failure(self, language: LanguageServerId) -> None:
        """Allows a test to flip a previously-failing language to healthy before a restart."""
        self._failures.pop(language, None)

    def set_failure(self, language: LanguageServerId, failure: Exception) -> None:
        """Makes each later creation of the language's server raise the given failure."""
        self._failures[language] = failure


@pytest.fixture
def scripted_factory() -> _ScriptedLanguageServerFactory:
    return _ScriptedLanguageServerFactory()


class TestDegradedStartup:
    """verifies that a single-language failure no longer takes out the whole manager."""

    def test_partial_failure_still_constructs_manager(self) -> None:
        # one language fails, one succeeds: the manager must come up with the working language only
        factory = _ScriptedLanguageServerFactory(failures={LanguageServerId.SCALA: RuntimeError("metals crashed")})

        manager = LanguageServerManager.from_languages([LanguageServerId.PYTHON, LanguageServerId.SCALA], factory, project=None)

        assert manager.get_active_language_server_ids() == [LanguageServerId.PYTHON]
        assert manager.is_language_available(LanguageServerId.PYTHON)
        assert not manager.is_language_available(LanguageServerId.SCALA)

        unavailable = manager.get_unavailable_languages()
        assert set(unavailable.keys()) == {LanguageServerId.SCALA}
        assert isinstance(unavailable[LanguageServerId.SCALA], RuntimeError)
        assert "metals crashed" in str(unavailable[LanguageServerId.SCALA])

    def test_all_failures_still_produce_a_manager_whose_calls_raise_typed_error(self) -> None:
        # when every requested language fails, the manager still constructs (stable object) but each
        # request for a language server raises LanguageUnavailableError carrying the underlying cause
        scala_failure = RuntimeError("metals crashed")
        python_failure = RuntimeError("pyright missing")
        factory = _ScriptedLanguageServerFactory(failures={LanguageServerId.SCALA: scala_failure, LanguageServerId.PYTHON: python_failure})

        manager = LanguageServerManager.from_languages([LanguageServerId.PYTHON, LanguageServerId.SCALA], factory, project=None)

        assert manager.get_active_language_server_ids() == []
        assert manager.get_unavailable_languages().keys() == {LanguageServerId.PYTHON, LanguageServerId.SCALA}

        with pytest.raises(LanguageUnavailableError) as exc_info:
            manager.get_language_server("some_file.py")

        # the failure surface carries the full set of unavailable languages so the caller can report them
        assert exc_info.value.unavailable_languages.keys() == {LanguageServerId.PYTHON, LanguageServerId.SCALA}

    def test_successful_startup_leaves_no_unavailable_entries(self) -> None:
        # baseline: when every requested language starts, nothing is recorded as unavailable
        factory = _ScriptedLanguageServerFactory()

        manager = LanguageServerManager.from_languages([LanguageServerId.PYTHON, LanguageServerId.TYPESCRIPT], factory, project=None)

        assert manager.get_active_language_server_ids() == [LanguageServerId.PYTHON, LanguageServerId.TYPESCRIPT]
        assert manager.get_unavailable_languages() == {}

    def test_file_of_unavailable_language_raises_naming_that_language(self) -> None:
        # python runs and go failed: a go file is not answered by the python server
        go_failure = RuntimeError("gopls missing")
        factory = _ScriptedLanguageServerFactory(failures={LanguageServerId.GO: go_failure})
        manager = LanguageServerManager.from_languages([LanguageServerId.PYTHON, LanguageServerId.GO], factory, project=None)

        with pytest.raises(LanguageUnavailableError) as exc_info:
            manager.get_language_server("cmd/main.go")

        assert exc_info.value.language == LanguageServerId.GO
        assert LanguageServerId.GO.get_key() in str(exc_info.value)
        assert "gopls missing" in str(exc_info.value)


def _server_serving(language: LanguageServerId, suffix: str) -> SolidLanguageServer:
    # a running server that serves exactly the files ending in ``suffix``
    server = MagicMock(spec=SolidLanguageServer)
    server.ls_id = language
    server.is_running.return_value = True
    server.is_ignored_path.side_effect = lambda path, ignore_unsupported_files=False: not path.endswith(suffix)
    return server


class TestFileRouting:
    """verifies which server answers a file, and when the manager refuses to answer it."""

    def test_file_is_answered_by_the_running_server_that_serves_it(self) -> None:
        python = _server_serving(LanguageServerId.PYTHON, ".py")
        typescript = _server_serving(LanguageServerId.TYPESCRIPT, ".ts")
        manager = LanguageServerManager({LanguageServerId.PYTHON: python, LanguageServerId.TYPESCRIPT: typescript})

        assert manager.get_language_server("web/app.ts") is typescript

    def test_directory_is_refused_when_several_servers_run(self, tmp_path: Path) -> None:
        python = _server_serving(LanguageServerId.PYTHON, ".py")
        typescript = _server_serving(LanguageServerId.TYPESCRIPT, ".ts")
        manager = LanguageServerManager({LanguageServerId.PYTHON: python, LanguageServerId.TYPESCRIPT: typescript})

        with pytest.raises(ValueError):
            manager.get_language_server(str(tmp_path))

    def test_file_of_no_unavailable_language_is_answered_by_the_running_server(self) -> None:
        python = _server_serving(LanguageServerId.PYTHON, ".py")
        manager = LanguageServerManager(
            {LanguageServerId.PYTHON: python}, unavailable_languages={LanguageServerId.GO: RuntimeError("gopls missing")}
        )

        assert manager.get_language_server("pkg/module.py") is python

    def test_file_a_running_server_serves_is_answered_even_if_an_unavailable_language_claims_it(self) -> None:
        # vue also claims .ts files; its server is down, typescript's runs and serves them
        typescript = _server_serving(LanguageServerId.TYPESCRIPT, ".ts")
        manager = LanguageServerManager(
            {LanguageServerId.TYPESCRIPT: typescript}, unavailable_languages={LanguageServerId.VUE: RuntimeError("vue server missing")}
        )

        assert manager.get_language_server("web/app.ts") is typescript

    def test_manager_with_no_language_raises(self) -> None:
        manager = LanguageServerManager({})

        with pytest.raises(LanguageUnavailableError):
            manager.get_language_server("pkg/module.py")


class TestRestartRecoversUnavailableLanguage:
    """verifies that restart_language_server can promote a previously-failed language back to running."""

    def test_restart_recovers_unavailable_language(self) -> None:
        # initial start fails for Scala; after the underlying fault is cleared, a restart must succeed
        # and move Scala from unavailable to available without affecting Python
        factory = _ScriptedLanguageServerFactory(failures={LanguageServerId.SCALA: RuntimeError("metals crashed")})
        manager = LanguageServerManager.from_languages([LanguageServerId.PYTHON, LanguageServerId.SCALA], factory, project=None)
        assert not manager.is_language_available(LanguageServerId.SCALA)

        factory.clear_failure(LanguageServerId.SCALA)
        server = manager.restart_language_server(LanguageServerId.SCALA)

        assert server is not None
        assert manager.is_language_available(LanguageServerId.SCALA)
        assert LanguageServerId.SCALA not in manager.get_unavailable_languages()
        # python was already running and must stay running
        assert manager.is_language_available(LanguageServerId.PYTHON)

    def test_restart_still_failing_raises_typed_error_and_keeps_unavailable(self) -> None:
        # restart of a still-broken language re-records the unavailability with the new failure cause
        first_failure = RuntimeError("metals crashed")
        factory = _ScriptedLanguageServerFactory(failures={LanguageServerId.SCALA: first_failure})
        manager = LanguageServerManager.from_languages([LanguageServerId.SCALA], factory, project=None)

        # swap the scripted failure for a different exception so we can distinguish the two
        second_failure = RuntimeError("metals still broken")
        factory.set_failure(LanguageServerId.SCALA, second_failure)

        with pytest.raises(LanguageUnavailableError) as exc_info:
            manager.restart_language_server(LanguageServerId.SCALA)

        assert exc_info.value.language == LanguageServerId.SCALA
        assert exc_info.value.cause is second_failure
        # the manager's unavailability record is updated with the newer failure
        assert manager.get_unavailable_languages()[LanguageServerId.SCALA] is second_failure

    def test_restart_rejects_unknown_language(self) -> None:
        # a language that was never requested is neither running nor tracked as unavailable;
        # restart must refuse rather than silently trying to add it
        factory = _ScriptedLanguageServerFactory()
        manager = LanguageServerManager.from_languages([LanguageServerId.PYTHON], factory, project=None)

        with pytest.raises(ValueError, match="cannot restart"):
            manager.restart_language_server(LanguageServerId.SCALA)


@dataclass
class _InactiveAgent:
    """
    An inactive agent and the registered project it is to activate.
    """

    agent: SerenaAgent
    project: Project


@dataclass
class _SwitchingAgent:
    """
    An inactive agent, the project it activates first, and the projects it then switches to in turn.
    """

    agent: SerenaAgent
    first: Project
    projects: list[Project]


def _fake_manager(
    active: list[LanguageServerId] | None = None,
    unavailable: dict[LanguageServerId, Exception] | None = None,
) -> LanguageServerManager:
    """
    :param active: the languages the manager reports as running
    :param unavailable: the languages the manager reports as failed, with their causes
    :return: a mock manager reporting the given languages
    """
    manager = MagicMock(spec=LanguageServerManager)
    manager.get_active_language_server_ids.return_value = list(active or [])
    manager.get_unavailable_languages.return_value = dict(unavailable or {})
    manager.stop_all.return_value = None
    return manager


class _ScriptedManagerConstruction:
    """
    A scripted :meth:`LanguageServerManager.from_languages`, installed for the duration of a test, so that
    :meth:`Project.create_language_server_manager` runs in full but starts no language servers.
    """

    def __init__(
        self,
        manager: LanguageServerManager | None = None,
        error: Exception | None = None,
        held: bool = False,
    ) -> None:
        """
        :param manager: the manager each construction returns; a manager reporting no languages if None
        :param error: the error each construction raises instead of returning, if any
        :param held: whether each construction waits for :meth:`release` before it completes
        """
        self.entered = threading.Event()
        self._released = threading.Event()
        if not held:
            self._released.set()
        self._manager = manager if manager is not None else _fake_manager()
        self._error = error

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """
        :param monkeypatch: the test's monkeypatch, which restores the real construction at teardown
        """
        monkeypatch.setattr(LanguageServerManager, "from_languages", self.from_languages)

    def release(self) -> None:
        """
        Lets every held construction complete.
        """
        self._released.set()

    def from_languages(self, languages: list[LanguageServerId], factory: LanguageServerFactory, project: Project) -> LanguageServerManager:
        """
        Signals :attr:`entered`, waits for :meth:`release` if held, then returns the scripted manager or raises the
        scripted error.
        """
        self.entered.set()
        self._released.wait(timeout=5.0)
        if self._error is not None:
            raise self._error
        return self._manager


class _DashboardServingSignal(DashboardServingListener):
    """
    A dashboard serving listener that records the outcome of the bind and sets :attr:`served` or :attr:`failed`.
    """

    def __init__(self) -> None:
        self.served = threading.Event()
        self.failed = threading.Event()
        self.port: int | None = None
        self.error: Exception | None = None

    def on_serving(self, port: int) -> None:
        self.port = port
        self.served.set()

    def on_failed(self, error: Exception) -> None:
        self.error = error
        self.failed.set()


class _ReadinessWaitSignal(ReadinessWaitListener):
    """
    A readiness-wait listener that sets :attr:`waiting` once a caller begins waiting for the manager to become ready.
    """

    def __init__(self) -> None:
        self.waiting = threading.Event()

    def on_readiness_wait(self, project: Project) -> None:
        self.waiting.set()


class TestActivationMessageDoesNotWaitForLsInit:
    """
    Covers the activation message while the backgrounded language-server-manager init task runs: the message reports
    the servers as starting without waiting for them, and once they have started it reports the active servers and
    the per-language failures.
    """

    _PYTHON_REPO = str(get_repos_dir("python") / "test_repo")

    def _build_agent(self) -> tuple[SerenaAgent, Project]:
        """
        :return: an inactive agent and a registered project configured for python and scala, so that the test can
            drive the activation and observe the message produced by that specific call
        """
        config = SerenaConfig(
            gui_log_window=False,
            web_dashboard=False,
            log_level=logging.ERROR,
            language_backend=BuiltinLanguageBackend.LSP.get_instance(),
        )
        project = Project(
            project_root=self._PYTHON_REPO,
            project_config=ProjectConfig(
                project_name="race_test",
                language_servers=[LanguageServerId.PYTHON, LanguageServerId.SCALA],
                language_backend=BuiltinLanguageBackend.LSP.get_instance(),
            ),
            serena_config=config,
        )
        config.projects = [RegisteredProject.from_project_instance(project)]
        agent = SerenaAgent(project=None, serena_config=config)
        return agent, project

    @pytest.fixture
    def inactive_agent(self) -> Iterator[_InactiveAgent]:
        """
        An inactive agent, constructed during setup and shut down during teardown, with a registered project.
        """
        agent, project = self._build_agent()
        yield _InactiveAgent(agent=agent, project=project)
        agent.on_shutdown(timeout=5)

    def test_activation_message_surfaces_per_language_failure_after_init_completes(
        self, monkeypatch: pytest.MonkeyPatch, inactive_agent: _InactiveAgent
    ) -> None:
        manager = _fake_manager(active=[LanguageServerId.PYTHON], unavailable={LanguageServerId.SCALA: RuntimeError("metals crashed")})
        _ScriptedManagerConstruction(manager=manager).install(monkeypatch)

        agent, project = inactive_agent.agent, inactive_agent.project
        agent.activate_project_from_path_or_name(project.project_name)
        assert agent.get_active_project_or_raise().get_language_server_manager_or_raise() is manager
        msg = agent.get_project_activation_message(agent.get_calling_session_id())

        assert "Active language servers: python" in msg
        assert "Language servers that failed to start" in msg
        assert "scala: metals crashed" in msg

    @pytest.fixture
    def held_start_agent(self, monkeypatch: pytest.MonkeyPatch) -> Iterator[_InactiveAgent]:
        """
        An inactive agent, constructed during setup and shut down during teardown, with a project whose scripted
        server start is held until teardown releases it.
        """
        construction = _ScriptedManagerConstruction(held=True)
        construction.install(monkeypatch)
        agent, project = self._build_agent()
        yield _InactiveAgent(agent=agent, project=project)

        construction.release()
        agent.on_shutdown(timeout=5)

    def test_activation_returns_the_starting_statement_while_server_start_is_held(self, held_start_agent: _InactiveAgent) -> None:
        # the scripted server start is held until after the test has returned: an activation that waited for the
        # servers could not return while it is held
        agent, project = held_start_agent.agent, held_start_agent.project
        agent.activate_project_from_path_or_name(project.project_name)
        msg = agent.get_project_activation_message(agent.get_calling_session_id())

        assert "Language servers (python, scala) are starting" in msg

    def test_activation_statement_names_no_starting_servers_when_none_are_configured(self) -> None:
        backend = BuiltinLanguageBackend.LSP.get_instance()
        config = SerenaConfig(gui_log_window=False, web_dashboard=False, log_level=logging.ERROR, language_backend=backend)
        project = Project(
            project_root=self._PYTHON_REPO,
            project_config=ProjectConfig(project_name="no_servers_test", language_servers=[], language_backend=backend),
            serena_config=config,
        )

        statement = backend.get_project_activation_statement(project)

        assert statement == "Programming languages: none. No language servers are configured for this project.\n"

    @pytest.fixture
    def switching_agent(self, monkeypatch: pytest.MonkeyPatch) -> Iterator[_SwitchingAgent]:
        """
        An inactive agent, constructed during setup and shut down during teardown, with a registered project to
        activate first and fifty further registered projects to switch to in turn, each of whose activations runs a
        scripted manager construction, which starts no server, in the background.
        """
        _ScriptedManagerConstruction().install(monkeypatch)
        agent, first = self._build_agent()
        projects = [
            Project(
                project_root=first.project_root,
                project_config=ProjectConfig(
                    project_name=f"switch_test_{index}",
                    language_servers=first.project_config.language_servers,
                    language_backend=BuiltinLanguageBackend.LSP.get_instance(),
                ),
                serena_config=first.serena_config,
            )
            for index in range(50)
        ]
        config = first.serena_config
        config.projects = [*config.projects, *(RegisteredProject.from_project_instance(project) for project in projects)]
        yield _SwitchingAgent(agent=agent, first=first, projects=projects)
        agent.on_shutdown(timeout=5)

    def test_activation_p95_cpu_time_over_fifty_activations_is_at_most_20ms(self, switching_agent: _SwitchingAgent) -> None:
        # the calling thread's CPU time, not wall-clock time: the thread is at times kept off the CPU by something
        # outside this code (symptom://serena/agent/activation/duration), which this test does not measure
        agent = switching_agent.agent
        durations: list[float] = []
        agent.activate_project_from_path_or_name(switching_agent.first.project_name)
        for project in switching_agent.projects:
            started = time.thread_time()
            agent.activate_project_from_path_or_name(project.project_name)
            agent.get_project_activation_message(agent.get_calling_session_id())
            durations.append(time.thread_time() - started)

        # nearest-rank p95
        p95 = sorted(durations)[math.ceil(0.95 * len(durations)) - 1]
        assert p95 <= 0.02, f"p95 activation CPU time {p95 * 1000:.2f}ms over {len(durations)} activations"


class TestGetLanguageServerManagerOrRaiseBlocksOnReadiness:
    """
    Covers the race between a tool call's read path (:meth:`Project.get_language_server_manager_or_raise`)
    and the backgrounded language-server-manager construction. The read path must wait for an in-flight
    construction so that it is not surfaced as the misleading "could not be constructed at all" exception.
    """

    _PYTHON_REPO = str(get_repos_dir("python") / "test_repo")

    def _build_project(self) -> Project:
        """
        :return: a project configured for python, whose read path waits at most the default tool timeout
        """
        config = SerenaConfig(
            gui_log_window=False,
            web_dashboard=False,
            log_level=logging.ERROR,
            language_backend=BuiltinLanguageBackend.LSP.get_instance(),
        )
        return Project(
            project_root=self._PYTHON_REPO,
            project_config=ProjectConfig(
                project_name="readiness_test",
                language_servers=[LanguageServerId.PYTHON],
                language_backend=BuiltinLanguageBackend.LSP.get_instance(),
            ),
            serena_config=config,
        )

    def test_read_path_blocks_until_in_flight_construction_completes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # a read waiting while the construction is held must return the manager that construction builds rather than
        # raising the "could not be constructed at all" message
        manager = _fake_manager()
        construction = _ScriptedManagerConstruction(manager=manager, held=True)
        construction.install(monkeypatch)
        project = self._build_project()
        signal = _ReadinessWaitSignal()
        project.add_readiness_wait_listener(signal)

        with ThreadPoolExecutor(max_workers=2) as pool:
            built = pool.submit(project.create_language_server_manager)
            assert construction.entered.wait(timeout=5.0), "construction never started"
            read = pool.submit(project.get_language_server_manager_or_raise)
            assert signal.waiting.wait(timeout=5.0), "the read did not wait for the held construction"
            construction.release()

            assert read.result(timeout=5.0) is manager
            assert built.result(timeout=5.0) is manager

    def test_read_path_surfaces_init_error_after_construction_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # a read waiting while the failing construction is held must surface the construction's error once it fails
        synthetic_error_text = "synthetic config failure"
        construction = _ScriptedManagerConstruction(error=RuntimeError(synthetic_error_text), held=True)
        construction.install(monkeypatch)
        project = self._build_project()
        signal = _ReadinessWaitSignal()
        project.add_readiness_wait_listener(signal)

        with ThreadPoolExecutor(max_workers=2) as pool:
            built = pool.submit(project.create_language_server_manager)
            assert construction.entered.wait(timeout=5.0), "construction never started"
            read = pool.submit(project.get_language_server_manager_or_raise)
            assert signal.waiting.wait(timeout=5.0), "the read did not wait for the held construction"
            construction.release()

            with pytest.raises(Exception) as exc_info:
                read.result(timeout=5.0)
            with pytest.raises(RuntimeError, match=synthetic_error_text):
                built.result(timeout=5.0)

        assert synthetic_error_text in str(exc_info.value)
        assert "could not be constructed at all" in str(exc_info.value)

    def test_read_path_times_out_when_construction_never_completes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # the construction is held until cleanup, so the read path's wait, bounded by the tool timeout, must expire
        # and raise the "could not be constructed at all" message
        construction = _ScriptedManagerConstruction(held=True)
        construction.install(monkeypatch)
        project = self._build_project()

        with ThreadPoolExecutor(max_workers=1) as pool:
            built = pool.submit(project.create_language_server_manager)
            try:
                assert construction.entered.wait(timeout=5.0), "construction never started"
                project.serena_config.tool_timeout = 0.1
                with pytest.raises(Exception) as exc_info:
                    project.get_language_server_manager_or_raise()
                assert "could not be constructed at all" in str(exc_info.value)
            finally:
                construction.release()
                built.result(timeout=5.0)

    def test_read_path_returns_a_ready_manager_without_waiting(self) -> None:
        manager = _fake_manager()
        project = self._build_project()
        project.language_server_manager = manager
        signal = _ReadinessWaitSignal()
        project.add_readiness_wait_listener(signal)

        assert project.get_language_server_manager_or_raise() is manager
        assert not signal.waiting.is_set()

    def test_read_after_a_failed_construction_notifies_no_listener(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _ScriptedManagerConstruction(error=RuntimeError("synthetic config failure")).install(monkeypatch)
        project = self._build_project()
        with pytest.raises(RuntimeError):
            project.create_language_server_manager()
        signal = _ReadinessWaitSignal()
        project.add_readiness_wait_listener(signal)

        with pytest.raises(Exception, match="could not be constructed at all"):
            project.get_language_server_manager_or_raise()
        assert not signal.waiting.is_set()

    def test_read_before_any_construction_notifies_no_listener(self) -> None:
        project = self._build_project()
        project.serena_config.tool_timeout = 0.1
        signal = _ReadinessWaitSignal()
        project.add_readiness_wait_listener(signal)

        with pytest.raises(Exception, match="could not be constructed at all"):
            project.get_language_server_manager_or_raise()
        assert not signal.waiting.is_set()


class TestLanguageServerStatus:
    """
    Covers the report of configured languages that have no running server, through the status tool and
    through the project that owns the language-server manager.
    """

    _PYTHON_REPO = str(get_repos_dir("python") / "test_repo")

    @pytest.fixture
    def agent_whose_manager_construction_fails(self) -> Iterator[_InactiveAgent]:
        """
        An inactive agent, constructed during setup and shut down during teardown, with a registered project whose
        tool timeout below the minimum makes the manager's construction fail before any server starts.
        """
        config = SerenaConfig(
            gui_log_window=False,
            web_dashboard=False,
            log_level=logging.ERROR,
            language_backend=BuiltinLanguageBackend.LSP.get_instance(),
        )
        config.tool_timeout = 5
        project = self._project([LanguageServerId.PYTHON], config)
        config.projects = [RegisteredProject.from_project_instance(project)]
        agent = SerenaAgent(project=None, serena_config=config)
        yield _InactiveAgent(agent=agent, project=project)
        agent.on_shutdown(timeout=5)

    def test_status_reports_each_configured_language_with_the_construction_failure(
        self, agent_whose_manager_construction_fails: _InactiveAgent
    ) -> None:
        agent, project = agent_whose_manager_construction_fails.agent, agent_whose_manager_construction_fails.project

        agent.activate_project_from_path_or_name(project.project_name)
        with pytest.raises(Exception, match="could not be constructed at all"):
            agent.get_active_project_or_raise().get_language_server_manager_or_raise()
        payload = json.loads(GetLanguageServerStatusTool(agent=agent).apply())

        python = LanguageServerId.PYTHON.get_key()
        assert payload["configured"] == [python]
        assert payload["active"] == []
        assert "Tool timeout must be at least 10 seconds" in payload["unavailable"].get(python, "")

    def test_activation_statement_reports_each_configured_language_with_the_construction_failure(
        self, agent_whose_manager_construction_fails: _InactiveAgent
    ) -> None:
        agent, project = agent_whose_manager_construction_fails.agent, agent_whose_manager_construction_fails.project

        agent.activate_project_from_path_or_name(project.project_name)
        with pytest.raises(Exception, match="could not be constructed at all"):
            agent.get_active_project_or_raise().get_language_server_manager_or_raise()
        message = agent.get_project_activation_message(agent.get_calling_session_id())

        assert f"{LanguageServerId.PYTHON.get_key()}: Tool timeout must be at least 10 seconds" in message

    def test_agent_reports_each_configured_language_with_the_construction_failure(
        self, agent_whose_manager_construction_fails: _InactiveAgent
    ) -> None:
        agent, project = agent_whose_manager_construction_fails.agent, agent_whose_manager_construction_fails.project

        agent.activate_project_from_path_or_name(project.project_name)
        with pytest.raises(Exception, match="could not be constructed at all"):
            agent.get_active_project_or_raise().get_language_server_manager_or_raise()

        assert list(agent.get_configured_lsp_languages()) == [LanguageServerId.PYTHON]
        assert "Tool timeout must be at least 10 seconds" in str(agent.get_unavailable_lsp_languages().get(LanguageServerId.PYTHON, ""))

    @pytest.fixture
    def dashboard_port(self, agent_whose_manager_construction_fails: _InactiveAgent) -> Iterator[int]:
        """
        The port of a dashboard over the agent whose manager construction fails, serving during the test and shut
        down during teardown.
        """
        dashboard = SerenaDashboardAPI(memory_log_handler=MagicMock(), tool_names=[], agent=agent_whose_manager_construction_fails.agent)
        serving = _DashboardServingSignal()
        thread = dashboard.run_in_thread(serving)
        assert serving.served.wait(timeout=5.0), f"the dashboard was not bound: {serving.error}"
        assert serving.port is not None
        assert dashboard.wait_until_serving(timeout=0.0)
        yield serving.port
        dashboard.shutdown()
        thread.join(timeout=5.0)

    def test_dashboard_status_route_reports_each_configured_language_with_the_construction_failure(
        self, agent_whose_manager_construction_fails: _InactiveAgent, dashboard_port: int
    ) -> None:
        agent, project = agent_whose_manager_construction_fails.agent, agent_whose_manager_construction_fails.project

        agent.activate_project_from_path_or_name(project.project_name)
        with pytest.raises(Exception, match="could not be constructed at all"):
            agent.get_active_project_or_raise().get_language_server_manager_or_raise()
        with urllib.request.urlopen(f"http://127.0.0.1:{dashboard_port}/get_language_server_status", timeout=5.0) as response:
            payload = json.loads(response.read())

        python = LanguageServerId.PYTHON.get_key()
        assert payload["configured"] == [python]
        assert payload["active"] == []
        assert "Tool timeout must be at least 10 seconds" in payload["unavailable"].get(python, "")

    def test_shutdown_of_a_dashboard_never_started_returns(self, agent_whose_manager_construction_fails: _InactiveAgent) -> None:
        dashboard = SerenaDashboardAPI(memory_log_handler=MagicMock(), tool_names=[], agent=agent_whose_manager_construction_fails.agent)

        dashboard.shutdown()

    def test_a_dashboard_never_started_is_not_serving(self, agent_whose_manager_construction_fails: _InactiveAgent) -> None:
        dashboard = SerenaDashboardAPI(memory_log_handler=MagicMock(), tool_names=[], agent=agent_whose_manager_construction_fails.agent)

        assert not dashboard.wait_until_serving(timeout=0.0)

    def test_a_dashboard_whose_bind_fails_reports_the_failure_and_does_not_serve(
        self, agent_whose_manager_construction_fails: _InactiveAgent
    ) -> None:
        # 203.0.113.1 (TEST-NET-3) is assigned to no local interface, so every bind to it fails
        dashboard = SerenaDashboardAPI(
            memory_log_handler=MagicMock(), tool_names=[], agent=agent_whose_manager_construction_fails.agent, host="203.0.113.1"
        )
        serving = _DashboardServingSignal()

        dashboard.run_in_thread(serving)

        assert serving.failed.wait(timeout=5.0), "the failed bind was not reported"
        assert not serving.served.is_set()
        assert not dashboard.wait_until_serving(timeout=0.0)
        dashboard.shutdown()

    def test_status_without_an_active_project_is_empty(self) -> None:
        config = SerenaConfig(gui_log_window=False, web_dashboard=False, log_level=logging.ERROR)
        agent = SerenaAgent(project=None, serena_config=config)

        try:
            payload = json.loads(GetLanguageServerStatusTool(agent=agent).apply())
        finally:
            agent.on_shutdown(timeout=5)

        assert payload == {"configured": [], "active": [], "unavailable": {}}

    def _project(self, languages: list[LanguageServerId], config: SerenaConfig | None = None) -> Project:
        """
        :param languages: the language servers of the project
        :param config: the Serena configuration of the project; None for one with no GUI log window and no dashboard
        :return: a project named ``status_test`` over the Python test repository
        """
        if config is None:
            config = SerenaConfig(
                gui_log_window=False,
                web_dashboard=False,
                log_level=logging.ERROR,
                language_backend=BuiltinLanguageBackend.LSP.get_instance(),
            )
        return Project(
            project_root=self._PYTHON_REPO,
            project_config=ProjectConfig(
                project_name="status_test",
                language_servers=languages,
                language_backend=BuiltinLanguageBackend.LSP.get_instance(),
            ),
            serena_config=config,
        )

    def test_project_reports_the_start_failures_of_its_manager(self) -> None:
        project = self._project([LanguageServerId.PYTHON, LanguageServerId.SCALA])
        factory = _ScriptedLanguageServerFactory(failures={LanguageServerId.SCALA: RuntimeError("metals crashed")})
        project.language_server_manager = LanguageServerManager.from_languages(
            [LanguageServerId.PYTHON, LanguageServerId.SCALA], factory, project=None
        )

        unavailable = project.get_unavailable_languages()

        assert {language: str(cause) for language, cause in unavailable.items()} == {LanguageServerId.SCALA: "metals crashed"}

    def test_failed_reconstruction_leaves_the_previous_managers_languages_as_they_were(self) -> None:
        # python runs and scala failed under the previous manager; a forced reconstruction then fails
        project = self._project([LanguageServerId.PYTHON, LanguageServerId.SCALA])
        factory = _ScriptedLanguageServerFactory(failures={LanguageServerId.SCALA: RuntimeError("metals crashed")})
        project.language_server_manager = LanguageServerManager.from_languages(
            [LanguageServerId.PYTHON, LanguageServerId.SCALA], factory, project=None
        )
        project.serena_config.tool_timeout = 5
        with pytest.raises(ValueError):
            project.create_language_server_manager(force_recreate=True)

        unavailable = project.get_unavailable_languages()

        assert {language: str(cause) for language, cause in unavailable.items()} == {LanguageServerId.SCALA: "metals crashed"}


class _HeldDashboardManager(DashboardManager):
    """
    A dashboard manager whose construction sets :attr:`constructing` and is then held until :attr:`release` is set.
    Each built manager is listed in :attr:`built` and records the names of the active projects pushed to it.
    """

    constructing: ClassVar[threading.Event] = threading.Event()
    release: ClassVar[threading.Event] = threading.Event()
    built: ClassVar[list["_HeldDashboardManager"]] = []

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.pushed_project_names: list[str | None] = []
        type(self).constructing.set()
        type(self).release.wait()
        super().__init__(*args, **kwargs)
        type(self).built.append(self)

    def update_active_project(self, active_project: Project | None) -> None:
        self.pushed_project_names.append(None if active_project is None else active_project.project_name)
        super().update_active_project(active_project)


class TestAgentDashboard:
    """
    The web dashboard a real agent starts on construction, as observed through the agent's wait for its dashboard URL,
    the URL's port and the agent's log.
    """

    _TIMEOUT_SECONDS = 5.0

    @staticmethod
    def _agent(listen_address: str) -> SerenaAgent:
        """
        :param listen_address: the address the agent's dashboard is to listen on
        :return: an agent with no project and no GUI log window, whose dashboard opens nothing on launch
        """
        config = SerenaConfig(
            gui_log_window=False,
            web_dashboard=True,
            web_dashboard_open_on_launch=False,
            web_dashboard_interface="browser",
            web_dashboard_listen_address=listen_address,
            log_level=logging.ERROR,
            language_backend=BuiltinLanguageBackend.LSP.get_instance(),
        )
        return SerenaAgent(project=None, serena_config=config)

    def test_an_agent_whose_dashboard_binds_reports_a_url_that_is_served(self) -> None:
        agent = self._agent("127.0.0.1")
        try:
            url = agent.wait_for_dashboard_url()

            assert url is not None
            with urllib.request.urlopen(url, timeout=self._TIMEOUT_SECONDS) as response:
                assert response.status == 200
        finally:
            agent.on_shutdown(timeout=5)

    def test_an_agent_whose_dashboard_cannot_bind_reports_the_bind_error_logs_it_and_reports_no_url(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.ERROR):
            # 203.0.113.1 (TEST-NET-3) is assigned to no local interface, so every bind to it fails
            agent = self._agent("203.0.113.1")
            try:
                with pytest.raises(OSError):
                    agent.wait_for_dashboard_url()

                assert self._dashboard_failure_logged(caplog), "the failed bind was not logged"
                assert agent.get_dashboard_url() is None
            finally:
                agent.on_shutdown(timeout=5)

    def test_a_shut_down_agent_no_longer_serves_its_dashboard(self) -> None:
        agent = self._agent("127.0.0.1")
        try:
            url = agent.wait_for_dashboard_url()
        finally:
            agent.on_shutdown(timeout=5)

        assert url is not None
        port = urllib.parse.urlsplit(url).port
        with pytest.raises(ConnectionRefusedError):
            socket.create_connection(("127.0.0.1", port), timeout=self._TIMEOUT_SECONDS).close()

    def test_an_agent_without_a_dashboard_has_no_dashboard_url_to_wait_for(self) -> None:
        config = SerenaConfig(gui_log_window=False, web_dashboard=False, log_level=logging.ERROR)
        agent = SerenaAgent(project=None, serena_config=config)
        try:
            assert agent.wait_for_dashboard_url() is None
        finally:
            agent.on_shutdown(timeout=5)

    def test_a_project_activated_while_the_dashboard_manager_is_built_reaches_the_manager(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(_HeldDashboardManager, "constructing", threading.Event())
        monkeypatch.setattr(_HeldDashboardManager, "release", threading.Event())
        monkeypatch.setattr(_HeldDashboardManager, "built", [])
        monkeypatch.setattr("serena.agent.DashboardManager", _HeldDashboardManager)
        inactive = self._agent_with_registered_project()
        try:
            # the activation runs while the serving thread is held inside the manager's construction
            assert _HeldDashboardManager.constructing.wait(timeout=self._TIMEOUT_SECONDS), "no dashboard manager was built"
            inactive.agent.activate_project_from_path_or_name(inactive.project.project_name)
            _HeldDashboardManager.release.set()
            inactive.agent.wait_for_dashboard_url()

            (manager,) = _HeldDashboardManager.built
            assert manager.pushed_project_names[-1:] == [inactive.project.project_name]
        finally:
            _HeldDashboardManager.release.set()
            inactive.agent.on_shutdown(timeout=5)

    @staticmethod
    def _agent_with_registered_project() -> _InactiveAgent:
        """
        :return: an inactive agent whose dashboard listens on the loopback address and opens nothing on launch, with a
            registered project whose tool timeout below the minimum makes its manager's construction fail before any
            server starts
        """
        config = SerenaConfig(
            gui_log_window=False,
            web_dashboard=True,
            web_dashboard_open_on_launch=False,
            web_dashboard_interface="browser",
            web_dashboard_listen_address="127.0.0.1",
            log_level=logging.ERROR,
            language_backend=BuiltinLanguageBackend.LSP.get_instance(),
        )
        config.tool_timeout = 5
        project_config = ProjectConfig(
            project_name="dashboard_test",
            language_servers=[LanguageServerId.PYTHON],
            language_backend=BuiltinLanguageBackend.LSP.get_instance(),
        )
        project = Project(project_root=str(get_repos_dir("python") / "test_repo"), project_config=project_config, serena_config=config)
        config.projects = [RegisteredProject.from_project_instance(project)]
        return _InactiveAgent(agent=SerenaAgent(project=None, serena_config=config), project=project)

    @staticmethod
    def _dashboard_failure_logged(caplog: pytest.LogCaptureFixture) -> bool:
        """
        :param caplog: the captured log
        :return: whether an error record says the web dashboard could not be started
        """
        return any(
            record.levelno == logging.ERROR and "web dashboard could not be started" in record.getMessage() for record in caplog.records
        )


class _PortRefused(Exception):
    """
    The refusal of a bound dashboard port by a dashboard serving listener.
    """


class _PortRefusingServingSignal(_DashboardServingSignal):
    """
    A dashboard serving listener that records the bound port, then refuses it by raising :class:`_PortRefused`.
    """

    def on_serving(self, port: int) -> None:
        self.port = port
        raise _PortRefused(port)


class _BasePortRefusingSocket(socket.socket):
    """
    A socket whose bind to the dashboard's base port is refused with a permission error, as the operating system
    refuses a bind to a port it reserves.
    """

    def bind(self, address: object) -> None:
        if isinstance(address, tuple) and address[1] == SerenaDashboardAPI.BASE_PORT:
            raise PermissionError(errno.EACCES, "the port is reserved")
        super().bind(address)


class TestDashboardServing:
    """
    The serving of a dashboard started by :meth:`SerenaDashboardAPI.run_in_thread`, as observed through its serving
    listener, its port and its shutdown.
    """

    _TIMEOUT_SECONDS = 5.0

    @staticmethod
    def _dashboard() -> SerenaDashboardAPI:
        """
        :return: a dashboard over a stand-in agent, listening on the loopback address
        """
        return SerenaDashboardAPI(memory_log_handler=MagicMock(), tool_names=[], agent=MagicMock())

    def test_a_dashboard_whose_base_port_is_refused_serves_on_a_later_port(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(socket, "socket", _BasePortRefusingSocket)
        dashboard = self._dashboard()
        serving = _DashboardServingSignal()

        dashboard.run_in_thread(serving)

        try:
            assert serving.served.wait(timeout=self._TIMEOUT_SECONDS), f"the dashboard was not bound: {serving.error}"
            assert serving.port is not None and serving.port != SerenaDashboardAPI.BASE_PORT
            socket.create_connection(("127.0.0.1", serving.port), timeout=self._TIMEOUT_SECONDS).close()
        finally:
            dashboard.shutdown()

    def test_a_dashboard_whose_listener_refuses_the_port_reports_the_failure_and_releases_the_port(self) -> None:
        dashboard = self._dashboard()
        serving = _PortRefusingServingSignal()

        dashboard.run_in_thread(serving)

        assert serving.failed.wait(timeout=self._TIMEOUT_SECONDS), "the listener's refusal was not reported"
        assert isinstance(serving.error, _PortRefused)
        assert not dashboard.wait_until_serving(timeout=0.0)
        assert serving.port is not None
        with pytest.raises(ConnectionRefusedError):
            socket.create_connection(("127.0.0.1", serving.port), timeout=self._TIMEOUT_SECONDS).close()
        self._assert_shutdown_returns(dashboard)

    @classmethod
    def _assert_shutdown_returns(cls, dashboard: SerenaDashboardAPI) -> None:
        """
        Asserts that the dashboard's shutdown returns within the timeout.

        :param dashboard: the dashboard to shut down
        """
        stopping = threading.Thread(target=dashboard.shutdown, daemon=True)
        stopping.start()
        stopping.join(timeout=cls._TIMEOUT_SECONDS)
        assert not stopping.is_alive(), "the dashboard's shutdown did not return"

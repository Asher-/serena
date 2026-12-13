"""unit tests for the degraded-start behaviour of :class:`LanguageServerManager`.

these tests exercise the fault-isolation policy introduced to replace the earlier fail-fast one:
a failure in a single language's LS startup no longer tears down the other languages' servers;
instead, the manager is constructed with the successfully-started servers, and callers that ask for
an unavailable language receive a typed :class:`LanguageUnavailableError`.
"""

from __future__ import annotations

import contextvars
import errno
import json
import logging
import math
import os
import socket
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from serena.agent import _SESSION_KEY_VAR, DashboardManager, SerenaAgent
from serena.config.serena_config import (
    ProjectConfig,
    RegisteredProject,
    SerenaConfig,
)
from serena.config.serena_paths import SerenaPaths
from serena.dashboard.dashboard_api import DashboardServingListener, DashboardShutDownError, SerenaDashboardAPI
from serena.dashboard.dashboard_tray_manager import SerenaDashboardTrayManager
from serena.language_backend import BuiltinLanguageBackend
from serena.ls_manager import LanguageServerFactory, LanguageServerManager, LanguageUnavailableError
from serena.project import ManagerReadiness, Project, ReadinessWaitListener
from serena.tools.config_tools import GetLanguageServerStatusTool
from serena.util.logging import MemoryLogHandler
from solidlsp import SolidLanguageServer
from solidlsp.ls_config import LanguageServerId
from test.conftest import get_repos_dir
from test.serena.ends import end_with_test, manager_closed_with_test


@pytest.fixture(autouse=True)
def _no_real_tray(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Refuses to start the real tray manager process, which would put a tray icon on the developer's desktop; a test
    that composes the tray installs :class:`_StandInTray` over this refusal.
    """

    def refuse() -> None:
        raise AssertionError("a test reached the real tray manager; install _StandInTray first")

    monkeypatch.setattr("serena.agent.SerenaDashboardTrayManager.ensure_running", staticmethod(refuse))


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

        manager = manager_closed_with_test(
            LanguageServerManager.from_languages([LanguageServerId.PYTHON, LanguageServerId.SCALA], factory, project=None)
        )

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

        manager = manager_closed_with_test(
            LanguageServerManager.from_languages([LanguageServerId.PYTHON, LanguageServerId.SCALA], factory, project=None)
        )

        assert manager.get_active_language_server_ids() == []
        assert manager.get_unavailable_languages().keys() == {LanguageServerId.PYTHON, LanguageServerId.SCALA}

        with pytest.raises(LanguageUnavailableError) as exc_info:
            manager.get_language_server("some_file.py")

        # the failure surface carries the full set of unavailable languages so the caller can report them
        assert exc_info.value.unavailable_languages.keys() == {LanguageServerId.PYTHON, LanguageServerId.SCALA}

    def test_successful_startup_leaves_no_unavailable_entries(self) -> None:
        # baseline: when every requested language starts, nothing is recorded as unavailable
        factory = _ScriptedLanguageServerFactory()

        manager = manager_closed_with_test(
            LanguageServerManager.from_languages([LanguageServerId.PYTHON, LanguageServerId.TYPESCRIPT], factory, project=None)
        )

        assert manager.get_active_language_server_ids() == [LanguageServerId.PYTHON, LanguageServerId.TYPESCRIPT]
        assert manager.get_unavailable_languages() == {}

    def test_file_of_unavailable_language_raises_naming_that_language(self) -> None:
        # python runs and go failed: a go file is not answered by the python server
        go_failure = RuntimeError("gopls missing")
        factory = _ScriptedLanguageServerFactory(failures={LanguageServerId.GO: go_failure})
        manager = manager_closed_with_test(
            LanguageServerManager.from_languages([LanguageServerId.PYTHON, LanguageServerId.GO], factory, project=None)
        )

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
        manager = manager_closed_with_test(
            LanguageServerManager({LanguageServerId.PYTHON: python, LanguageServerId.TYPESCRIPT: typescript})
        )

        assert manager.get_language_server("web/app.ts") is typescript

    def test_directory_is_refused_when_several_servers_run(self, tmp_path: Path) -> None:
        python = _server_serving(LanguageServerId.PYTHON, ".py")
        typescript = _server_serving(LanguageServerId.TYPESCRIPT, ".ts")
        manager = manager_closed_with_test(
            LanguageServerManager({LanguageServerId.PYTHON: python, LanguageServerId.TYPESCRIPT: typescript})
        )

        with pytest.raises(ValueError):
            manager.get_language_server(str(tmp_path))

    def test_file_of_no_unavailable_language_is_answered_by_the_running_server(self) -> None:
        python = _server_serving(LanguageServerId.PYTHON, ".py")
        manager = manager_closed_with_test(
            LanguageServerManager(
                {LanguageServerId.PYTHON: python}, unavailable_languages={LanguageServerId.GO: RuntimeError("gopls missing")}
            )
        )

        assert manager.get_language_server("pkg/module.py") is python

    def test_file_a_running_server_serves_is_answered_even_if_an_unavailable_language_claims_it(self) -> None:
        # vue also claims .ts files; its server is down, typescript's runs and serves them
        typescript = _server_serving(LanguageServerId.TYPESCRIPT, ".ts")
        manager = manager_closed_with_test(
            LanguageServerManager(
                {LanguageServerId.TYPESCRIPT: typescript}, unavailable_languages={LanguageServerId.VUE: RuntimeError("vue server missing")}
            )
        )

        assert manager.get_language_server("web/app.ts") is typescript

    def test_manager_with_no_language_raises(self) -> None:
        manager = manager_closed_with_test(LanguageServerManager({}))

        with pytest.raises(LanguageUnavailableError):
            manager.get_language_server("pkg/module.py")


class TestRestartRecoversUnavailableLanguage:
    """verifies that restart_language_server can promote a previously-failed language back to running."""

    def test_restart_recovers_unavailable_language(self) -> None:
        # initial start fails for Scala; after the underlying fault is cleared, a restart must succeed
        # and move Scala from unavailable to available without affecting Python
        factory = _ScriptedLanguageServerFactory(failures={LanguageServerId.SCALA: RuntimeError("metals crashed")})
        manager = manager_closed_with_test(
            LanguageServerManager.from_languages([LanguageServerId.PYTHON, LanguageServerId.SCALA], factory, project=None)
        )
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
        manager = manager_closed_with_test(LanguageServerManager.from_languages([LanguageServerId.SCALA], factory, project=None))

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
        manager = manager_closed_with_test(LanguageServerManager.from_languages([LanguageServerId.PYTHON], factory, project=None))

        with pytest.raises(ValueError, match="cannot restart"):
            manager.restart_language_server(LanguageServerId.SCALA)


def _new_directory(path: Path) -> Path:
    """
    :param path: the path of a directory to make
    :return: the path, once the directory is made
    """
    path.mkdir()
    return path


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


class TestManagerReadiness:
    """
    The readiness of a project's language server manager, as observed by a caller of
    :meth:`ManagerReadiness.await_construction` and by its wait listeners.
    """

    @staticmethod
    def _readiness() -> tuple[ManagerReadiness, _ReadinessWaitSignal]:
        """
        :return: a readiness with no construction yet, and the wait listener added to it
        """
        readiness = ManagerReadiness()
        signal = _ReadinessWaitSignal()
        readiness.add_wait_listener(signal)
        return readiness, signal

    def test_begin_makes_a_caller_wait_on_the_construction_in_flight(self) -> None:
        readiness, signal = self._readiness()

        readiness.begin()
        readiness.await_construction(MagicMock(), timeout=0.0)

        assert signal.waiting.is_set()

    def test_end_lets_a_caller_through_without_waiting(self) -> None:
        readiness, signal = self._readiness()
        readiness.begin()
        waiter = threading.Thread(target=readiness.await_construction, args=(MagicMock(), None), daemon=True)
        waiter.start()
        assert signal.waiting.wait(timeout=5.0), "the caller did not wait on the construction in flight"

        readiness.end()

        waiter.join(timeout=5.0)
        assert not waiter.is_alive(), "end did not wake the waiting caller"
        signal.waiting.clear()
        readiness.await_construction(MagicMock(), timeout=None)
        assert not signal.waiting.is_set()

    def test_reset_makes_the_next_construction_waited_on_again(self) -> None:
        readiness, signal = self._readiness()
        readiness.begin()
        readiness.end()

        readiness.reset()
        readiness.begin()
        readiness.await_construction(MagicMock(), timeout=0.0)

        assert signal.waiting.is_set()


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
        end_with_test(lambda: config.projects.close())  # the agent is given the configuration, so its registry closes with the test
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

    def test_the_activation_statement_of_a_built_manager_names_its_active_and_failed_servers(self, inactive_agent: _InactiveAgent) -> None:
        inactive_agent.project.language_server_manager = manager_closed_with_test(
            LanguageServerManager.from_languages(
                [LanguageServerId.PYTHON, LanguageServerId.SCALA],
                _ScriptedLanguageServerFactory(failures={LanguageServerId.SCALA: RuntimeError("metals crashed")}),
                project=None,
            )
        )

        assert BuiltinLanguageBackend.LSP.get_instance().get_project_activation_statement(inactive_agent.project) == (
            "Programming languages: python, scala.\n"
            "Active language servers: python.\n"
            "Language servers that failed to start: scala: metals crashed. Tools that target these languages will raise a "
            "LanguageUnavailableError until the servers are restarted (use restart_language_server).\n"
        )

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

    @staticmethod
    def _switch_project(tmp_path: Path, index: int, first: Project) -> Project:
        """
        :return: the project to switch to at the given index, in a directory of its own, with the first project's
            language servers and configuration
        """
        return Project(
            project_root=str(_new_directory(tmp_path / f"switch_test_{index}")),
            project_config=ProjectConfig(
                project_name=f"switch_test_{index}",
                language_servers=first.project_config.language_servers,
                language_backend=BuiltinLanguageBackend.LSP.get_instance(),
            ),
            serena_config=first.serena_config,
        )

    @pytest.fixture
    def switching_agent(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[_SwitchingAgent]:
        """
        An inactive agent, constructed during setup and shut down during teardown, with a registered project to
        activate first and fifty further registered projects to switch to in turn, each of whose activations runs a
        scripted manager construction, which starts no server, in the background; each project has a root of its own,
        as a registry registers one project per root.
        """
        _ScriptedManagerConstruction().install(monkeypatch)
        agent, first = self._build_agent()
        projects = [self._switch_project(tmp_path, index, first) for index in range(50)]
        for project in projects:
            first.serena_config.projects.register(RegisteredProject.from_project_instance(project))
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
        project = Project(
            project_root=self._PYTHON_REPO,
            project_config=ProjectConfig(
                project_name="readiness_test",
                language_servers=[LanguageServerId.PYTHON],
                language_backend=BuiltinLanguageBackend.LSP.get_instance(),
            ),
            serena_config=config,
        )
        end_with_test(lambda: project.shutdown(timeout=0.1))
        return project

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

    def test_a_read_after_a_failed_construction_raises_its_error_and_tells_the_caller_to_stop(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _ScriptedManagerConstruction(error=RuntimeError("synthetic config failure")).install(monkeypatch)
        project = self._build_project()
        with pytest.raises(RuntimeError):
            project.create_language_server_manager()

        with pytest.raises(
            Exception, match=r"(?s)could not be constructed at all.*synthetic config failure.*IMPORTANT: Stop, do not attempt workarounds\."
        ):
            project.get_language_server_manager_or_raise()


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
        # the agents are given the configuration, so its registry closes with the test
        end_with_test(lambda: config.projects.close())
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
        assert payload["file_change_watch_failure"] is None
        assert payload["file_change_events_lost"] is None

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
        log_handler = MemoryLogHandler()
        dashboard = SerenaDashboardAPI(memory_log_handler=log_handler, tool_names=[], agent=agent_whose_manager_construction_fails.agent)
        serving = _DashboardServingSignal()
        thread = dashboard.run_in_thread(serving)
        assert serving.served.wait(timeout=5.0), f"the dashboard was not bound: {serving.error}"
        assert serving.port is not None
        assert dashboard.wait_until_serving(timeout=0.0)
        yield serving.port
        dashboard.shutdown()
        thread.join(timeout=5.0)
        log_handler.close()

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

        assert payload == {
            "configured": [],
            "active": [],
            "unavailable": {},
            "file_change_watch_failure": None,
            "file_change_events_lost": None,
        }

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
        project = Project(
            project_root=self._PYTHON_REPO,
            project_config=ProjectConfig(
                project_name="status_test",
                language_servers=languages,
                language_backend=BuiltinLanguageBackend.LSP.get_instance(),
            ),
            serena_config=config,
        )
        end_with_test(lambda: project.shutdown(timeout=0.1))
        return project

    def test_project_reports_the_start_failures_of_its_manager(self) -> None:
        project = self._project([LanguageServerId.PYTHON, LanguageServerId.SCALA])
        factory = _ScriptedLanguageServerFactory(failures={LanguageServerId.SCALA: RuntimeError("metals crashed")})
        project.language_server_manager = manager_closed_with_test(
            LanguageServerManager.from_languages([LanguageServerId.PYTHON, LanguageServerId.SCALA], factory, project=None)
        )

        unavailable = project.get_unavailable_languages()

        assert {language: str(cause) for language, cause in unavailable.items()} == {LanguageServerId.SCALA: "metals crashed"}

    def test_failed_reconstruction_leaves_the_previous_managers_languages_as_they_were(self) -> None:
        # python runs and scala failed under the previous manager; a forced reconstruction then fails
        project = self._project([LanguageServerId.PYTHON, LanguageServerId.SCALA])
        factory = _ScriptedLanguageServerFactory(failures={LanguageServerId.SCALA: RuntimeError("metals crashed")})
        project.language_server_manager = manager_closed_with_test(
            LanguageServerManager.from_languages([LanguageServerId.PYTHON, LanguageServerId.SCALA], factory, project=None)
        )
        project.serena_config.tool_timeout = 5
        with pytest.raises(ValueError):
            project.create_language_server_manager(force_recreate=True)

        unavailable = project.get_unavailable_languages()

        assert {language: str(cause) for language, cause in unavailable.items()} == {LanguageServerId.SCALA: "metals crashed"}


@pytest.fixture
def worker_base_port(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Starts the port search of every dashboard the test starts at a base port of the test's own xdist worker, so that no
    dashboard of another worker binds a port this test releases.
    """
    worker = os.environ.get("PYTEST_XDIST_WORKER", "")
    if worker.startswith("gw"):
        monkeypatch.setattr(SerenaDashboardAPI, "BASE_PORT", SerenaDashboardAPI.BASE_PORT + 1000 * (int(worker[2:]) + 1))


def _as_session(session: int, operation: Callable[[], object]) -> None:
    """
    Runs the operation under the MCP session's key, as a tool call of that session runs.

    :param session: the key of the session to run the operation as
    :param operation: the operation to run
    """

    def bound() -> None:
        _SESSION_KEY_VAR.set(session)
        operation()

    contextvars.copy_context().run(bound)


def _serving_manager(port: int, open_dashboard_on_launch: bool, mode_str: str) -> DashboardManager:
    """
    :param port: the port the manager's dashboard serves on, on the loopback address
    :param open_dashboard_on_launch: whether the manager opens the dashboard on launch
    :param mode_str: the manager's interface mode
    :return: a manager whose dashboard's bind has ended, not yet started
    """
    manager = DashboardManager(open_dashboard_on_launch, mode_str=mode_str)
    manager.serve_on(port, "127.0.0.1")
    return manager


class _StandInTray:
    """
    A stand-in for the tray manager process, an external boundary the dashboard manager registers with
    (decision://serena/project_activation_language_walk/audit_8f3b432a_rulings H2): it holds, per dashboard port, the
    project the tray shows, and the ports registered with their viewer opened. A project update for a port not yet
    registered is dropped, since the tray has no instance to show it for. Making sure the tray is running sets
    :attr:`registration_entered` and is held until :attr:`registration_released` is set.
    """

    def __init__(self) -> None:
        self.projects: dict[int, str | None] = {}
        self.registration_entered = threading.Event()
        self.registration_released = threading.Event()
        self.registered = threading.Event()
        self.viewers_opened: list[int] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """
        Puts the stand-in in place of the tray manager process for the test.

        :param monkeypatch: the test's monkeypatch
        """
        tray_manager = "serena.agent.SerenaDashboardTrayManager"
        monkeypatch.setattr(f"{tray_manager}.is_current_platform_supported", staticmethod(lambda: True))
        monkeypatch.setattr(f"{tray_manager}.ensure_running", staticmethod(self._ensure_running))
        monkeypatch.setattr(f"{tray_manager}.register_instance", staticmethod(self._register_instance))
        monkeypatch.setattr(f"{tray_manager}.update_project", staticmethod(self._update_project))
        monkeypatch.setattr(f"{tray_manager}.unregister_instance", staticmethod(self._unregister_instance))

    def _ensure_running(self) -> None:
        self.registration_entered.set()
        assert self.registration_released.wait(timeout=TestAgentDashboard._TIMEOUT_SECONDS), "the registration was not released"

    def _register_instance(self, port: int, dashboard_url: str, project: str | None, started_at: str, open_viewer: bool) -> None:
        self.projects[port] = project
        if open_viewer:
            self.viewers_opened.append(port)
        self.registered.set()

    def _update_project(self, port: int, project: str | None) -> None:
        if port in self.projects:
            self.projects[port] = project

    def _unregister_instance(self, port: int) -> None:
        self.projects.pop(port, None)


class TestDashboardManagerModeResolution:
    """
    The dashboard interface mode a requested mode resolves to, observed through the resolved mode and the log.
    """

    def test_no_requested_mode_resolves_to_the_platform_default(self) -> None:
        assert DashboardManager.Mode.resolve(None) == DashboardManager.Mode.from_platform()

    def test_a_supported_requested_mode_is_kept(self) -> None:
        assert DashboardManager.Mode.resolve("browser") == DashboardManager.Mode.BROWSER

    def test_an_invalid_requested_mode_falls_back_to_the_platform_default(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.WARNING):
            mode = DashboardManager.Mode.resolve("no such mode")

        assert mode == DashboardManager.Mode.from_platform()
        assert "Invalid dashboard interface mode 'no such mode'" in caplog.text

    def test_an_unsupported_requested_mode_falls_back_to_the_platform_default(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr("serena.agent.SerenaDashboardViewer.is_current_platform_supported", staticmethod(lambda: False))
        with caplog.at_level(logging.WARNING):
            mode = DashboardManager.Mode.resolve("app")

        assert mode == DashboardManager.Mode.from_platform()
        assert "is not supported on the current platform" in caplog.text


class TestDashboardManagerStartup:
    """
    What a dashboard manager does when started in its interface mode, observed through the log. The display is an
    external boundary, patched as absent so that nothing is opened.
    """

    @pytest.fixture(autouse=True)
    def no_display(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("serena.agent.system_has_usable_display", lambda: False)

    def test_a_webview_manager_starts_no_viewer_without_a_display(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr("serena.agent.SerenaDashboardViewer.is_current_platform_supported", staticmethod(lambda: True))
        with caplog.at_level(logging.INFO):
            _serving_manager(SerenaDashboardAPI.BASE_PORT, True, mode_str="app").start()

        assert "Not starting the Serena dashboard viewer because no usable display was detected" in caplog.text

    def test_a_browser_manager_asked_to_open_on_launch_opens_nothing_without_a_display(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.INFO):
            _serving_manager(SerenaDashboardAPI.BASE_PORT, True, mode_str="browser").start()

        assert "Not opening the Serena dashboard because no usable display was detected" in caplog.text

    @pytest.mark.parametrize("mode_str", ["app", "browser"])
    def test_a_manager_shut_down_before_it_is_started_starts_no_interface(
        self, mode_str: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr("serena.agent.SerenaDashboardViewer.is_current_platform_supported", staticmethod(lambda: True))
        manager = _serving_manager(SerenaDashboardAPI.BASE_PORT, True, mode_str=mode_str)
        manager.shutdown()
        with caplog.at_level(logging.INFO):
            # as a stop that lands between the agent's install of the manager and its start
            manager.start()

        assert "no usable display was detected" not in caplog.text
        assert manager.viewer_process is None


class TestAgentDashboard:
    """
    The web dashboard a real agent starts on construction, as observed through the agent's wait for its dashboard URL,
    the URL's port and the agent's log.
    """

    _TIMEOUT_SECONDS = 5.0

    @staticmethod
    def _agent(listen_address: str, memory_log_handler: MemoryLogHandler | None = None) -> SerenaAgent:
        """
        :param listen_address: the address the agent's dashboard is to listen on
        :param memory_log_handler: the memory log handler to give the agent, if any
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
        return SerenaAgent(project=None, serena_config=config, memory_log_handler=memory_log_handler)

    def test_an_agent_given_a_memory_log_handler_serves_its_dashboard_from_it(self) -> None:
        handler, logged = MemoryLogHandler(), threading.Event()
        handler.add_emit_callback(lambda message: logged.set())
        handler.handle(logging.makeLogRecord({"msg": "logged to the given handler", "levelno": logging.INFO}))
        assert logged.wait(timeout=self._TIMEOUT_SECONDS), "the message was not emitted"
        agent = self._agent("127.0.0.1", memory_log_handler=handler)
        try:
            url = agent.wait_for_dashboard_url()
            assert url is not None
            request = urllib.request.Request(
                urllib.parse.urljoin(url, "/get_log_messages"), data=b"{}", headers={"Content-Type": "application/json"}, method="POST"
            )
            with urllib.request.urlopen(request, timeout=self._TIMEOUT_SECONDS) as response:
                messages = json.load(response)["messages"]
        finally:
            agent.on_shutdown(timeout=5)
            handler.close()

        assert any("logged to the given handler" in message for message in messages)

    def test_an_agent_whose_dashboard_binds_reports_a_url_that_is_served(self) -> None:
        agent = self._agent("127.0.0.1")
        try:
            url = agent.wait_for_dashboard_url()

            assert url is not None
            with urllib.request.urlopen(url, timeout=self._TIMEOUT_SECONDS) as response:
                assert response.status == 200
            assert url in agent.get_log_inspection_instructions()
            assert agent.get_dashboard_url() == url
        finally:
            agent.on_shutdown(timeout=5)

    def test_a_shut_down_agent_points_to_no_dashboard_for_its_live_logs(self) -> None:
        agent = self._agent("127.0.0.1")
        url = agent.wait_for_dashboard_url()
        agent.on_shutdown(timeout=5)

        assert url is not None
        assert url not in agent.get_log_inspection_instructions()

    @staticmethod
    def _hold_the_viewer_start(monkeypatch: pytest.MonkeyPatch) -> tuple[threading.Event, threading.Event]:
        """
        Holds a webview manager's start where it asks for a display, on the serving thread and outside the tray lock.

        :param monkeypatch: the test's monkeypatch
        :return: the event set once the start is held, and the event that releases it; it then finds no display, so
            no viewer is opened
        """
        starting, released = threading.Event(), threading.Event()

        def display_held() -> bool:
            starting.set()
            assert released.wait(timeout=TestAgentDashboard._TIMEOUT_SECONDS), "the manager's start was not released"
            return False

        monkeypatch.setattr("serena.agent.system_has_usable_display", display_held)
        monkeypatch.setattr("serena.agent.SerenaDashboardViewer.is_current_platform_supported", staticmethod(lambda: True))
        return starting, released

    def test_a_stop_that_lands_while_the_dashboard_manager_starts_leaves_no_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        starting, released = self._hold_the_viewer_start(monkeypatch)
        shut_down, shutdown = threading.Event(), DashboardManager.shutdown

        def shutdown_observed(manager: DashboardManager) -> None:
            shutdown(manager)
            shut_down.set()

        monkeypatch.setattr(DashboardManager, "shutdown", shutdown_observed)
        config = SerenaConfig(gui_log_window=False, web_dashboard=True, web_dashboard_open_on_launch=False, log_level=logging.ERROR)
        config.web_dashboard_interface, config.web_dashboard_listen_address = "app", "127.0.0.1"
        agent = SerenaAgent(project=None, serena_config=config)
        stopping = threading.Thread(target=agent.on_shutdown, kwargs={"timeout": self._TIMEOUT_SECONDS}, daemon=True)
        assert starting.wait(timeout=self._TIMEOUT_SECONDS), "the manager did not start"
        stopping.start()
        assert shut_down.wait(timeout=self._TIMEOUT_SECONDS), "the stop did not shut the manager down"
        released.set()

        with pytest.raises(DashboardShutDownError):
            agent.wait_for_dashboard_url()
        stopping.join(timeout=self._TIMEOUT_SECONDS)

    def test_an_agent_without_a_dashboard_points_to_the_log_file_being_written(self, monkeypatch: pytest.MonkeyPatch) -> None:
        paths = SerenaPaths()
        monkeypatch.setattr(paths, "last_returned_log_file_path", None)
        log_path = paths.get_next_log_file_path("test")
        agent = SerenaAgent(project=None, serena_config=SerenaConfig(gui_log_window=False, web_dashboard=False, log_level=logging.ERROR))
        try:
            assert log_path in agent.get_log_inspection_instructions()
        finally:
            agent.on_shutdown(timeout=5)

    def test_an_agent_without_a_dashboard_or_a_log_file_says_its_logs_are_not_available(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(SerenaPaths(), "last_returned_log_file_path", None)
        agent = SerenaAgent(project=None, serena_config=SerenaConfig(gui_log_window=False, web_dashboard=False, log_level=logging.ERROR))
        try:
            assert "logs are not available" in agent.get_log_inspection_instructions()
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

    @pytest.mark.usefixtures("worker_base_port")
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

    def test_an_agent_shut_down_during_its_dashboard_bind_returns_before_the_bind_ends_and_starts_no_manager(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(_BindHoldingSocket, "bind_entered", threading.Event(), raising=False)
        monkeypatch.setattr(_BindHoldingSocket, "bind_released", threading.Event(), raising=False)
        monkeypatch.setattr(socket, "socket", _BindHoldingSocket)
        agent = self._agent("127.0.0.1")
        assert _BindHoldingSocket.bind_entered.wait(timeout=self._TIMEOUT_SECONDS), "the dashboard's bind was not entered"
        try:
            # the bind is released only once the shutdown has returned, so the shutdown returns while the bind is held
            agent.on_shutdown(timeout=0.2)
            assert agent.get_dashboard_url() is None
        finally:
            _BindHoldingSocket.bind_released.set()

        with pytest.raises(DashboardShutDownError):
            agent.wait_for_dashboard_url()
        assert agent.get_dashboard_url() is None

    def test_an_agent_shut_down_during_its_dashboard_bind_logs_no_start_failure(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr(_BindHoldingSocket, "bind_entered", threading.Event(), raising=False)
        monkeypatch.setattr(_BindHoldingSocket, "bind_released", threading.Event(), raising=False)
        monkeypatch.setattr(socket, "socket", _BindHoldingSocket)
        with caplog.at_level(logging.ERROR):
            agent = self._agent("127.0.0.1")
            assert _BindHoldingSocket.bind_entered.wait(timeout=self._TIMEOUT_SECONDS), "the dashboard's bind was not entered"
            try:
                agent.on_shutdown(timeout=0.2)
            finally:
                _BindHoldingSocket.bind_released.set()
            with pytest.raises(DashboardShutDownError):
                agent.wait_for_dashboard_url()

        assert not self._dashboard_failure_logged(caplog), "an ordinary shutdown was logged as a failed start"
        assert agent.get_dashboard_url() is None

    def test_an_agent_without_a_dashboard_has_no_dashboard_url_to_wait_for(self) -> None:
        config = SerenaConfig(gui_log_window=False, web_dashboard=False, log_level=logging.ERROR)
        agent = SerenaAgent(project=None, serena_config=config)
        try:
            assert agent.wait_for_dashboard_url() is None
        finally:
            agent.on_shutdown(timeout=5)

    def test_a_dashboard_manager_started_after_the_agent_shut_down_is_refused_and_left_unset(self) -> None:
        config = SerenaConfig(gui_log_window=False, web_dashboard=False, log_level=logging.ERROR)
        agent = SerenaAgent(project=None, serena_config=config)
        agent.on_shutdown(timeout=5)

        with pytest.raises(DashboardShutDownError):
            agent.start_dashboard_manager(SerenaDashboardAPI.BASE_PORT)

        assert agent.get_dashboard_url() is None

    def test_a_dashboard_manager_whose_start_fails_is_left_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def no_viewer(*args: Any, **kwargs: Any) -> None:
            # stands in for the viewer process, an external boundary, failing to start; nothing is started or opened
            raise OSError("the viewer could not be started")

        monkeypatch.setattr("serena.agent.system_has_usable_display", lambda: True)
        monkeypatch.setattr("serena.agent.SerenaDashboardViewer.is_current_platform_supported", staticmethod(lambda: True))
        monkeypatch.setattr("serena.agent.supervise.Popen", no_viewer)
        config = SerenaConfig(
            gui_log_window=False,
            web_dashboard=True,
            web_dashboard_open_on_launch=False,
            web_dashboard_interface="app",
            web_dashboard_listen_address="127.0.0.1",
            log_level=logging.ERROR,
        )
        agent = SerenaAgent(project=None, serena_config=config)
        try:
            with pytest.raises(OSError, match="the viewer could not be started"):
                agent.wait_for_dashboard_url()

            assert agent.get_dashboard_url() is None
        finally:
            agent.on_shutdown(timeout=5)

    def test_an_agent_without_a_dashboard_refuses_to_open_it(self) -> None:
        config = SerenaConfig(gui_log_window=False, web_dashboard=False, log_level=logging.ERROR)
        agent = SerenaAgent(project=None, serena_config=config)
        try:
            with pytest.raises(Exception, match="Dashboard is not running"):
                agent.open_dashboard()
        finally:
            agent.on_shutdown(timeout=5)

    def test_an_agent_opens_nothing_for_its_dashboard_without_a_display(self, monkeypatch: pytest.MonkeyPatch) -> None:
        opened: list[str] = []
        # stands in for the browser, an external boundary; no tab is opened
        monkeypatch.setattr("serena.agent.open_url_in_browser", lambda url, use_subprocess: opened.append(url))
        monkeypatch.setattr("serena.agent.system_has_usable_display", lambda: False)
        agent = self._agent("127.0.0.1")
        try:
            agent.wait_for_dashboard_url()

            assert agent.open_dashboard() is False
            assert opened == []
        finally:
            agent.on_shutdown(timeout=5)

    def test_an_agent_opens_its_dashboard_in_the_browser(self, monkeypatch: pytest.MonkeyPatch) -> None:
        opened: list[str] = []
        # stands in for the browser, an external boundary; no tab is opened
        monkeypatch.setattr("serena.agent.open_url_in_browser", lambda url, use_subprocess: opened.append(url))
        monkeypatch.setattr("serena.agent.system_has_usable_display", lambda: True)
        agent = self._agent("127.0.0.1")
        try:
            url = agent.wait_for_dashboard_url()

            assert agent.open_dashboard() is True
            assert opened == [url]
        finally:
            agent.on_shutdown(timeout=5)

    def test_an_agent_whose_dashboard_bind_is_held_reports_its_dashboard_not_running_and_opens_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        opened: list[str] = []
        # stands in for the browser, an external boundary; no tab is opened
        monkeypatch.setattr("serena.agent.open_url_in_browser", lambda url, use_subprocess: opened.append(url))
        monkeypatch.setattr("serena.agent.system_has_usable_display", lambda: True)
        monkeypatch.setattr(_BindHoldingSocket, "bind_entered", threading.Event(), raising=False)
        monkeypatch.setattr(_BindHoldingSocket, "bind_released", threading.Event(), raising=False)
        monkeypatch.setattr(socket, "socket", _BindHoldingSocket)
        agent = self._agent("127.0.0.1")
        try:
            assert _BindHoldingSocket.bind_entered.wait(timeout=self._TIMEOUT_SECONDS), "the dashboard's bind was not entered"

            with pytest.raises(Exception, match="Dashboard is not running"):
                agent.open_dashboard()
            assert opened == []
        finally:
            _BindHoldingSocket.bind_released.set()
            agent.on_shutdown(timeout=5)

    def test_the_log_inspection_instructions_say_the_dashboard_is_starting_while_its_bind_is_in_flight(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(_BindHoldingSocket, "bind_entered", threading.Event(), raising=False)
        monkeypatch.setattr(_BindHoldingSocket, "bind_released", threading.Event(), raising=False)
        monkeypatch.setattr(socket, "socket", _BindHoldingSocket)
        agent = self._agent("127.0.0.1")
        try:
            assert _BindHoldingSocket.bind_entered.wait(timeout=self._TIMEOUT_SECONDS), "the dashboard's bind was not entered"
            instructions = agent.get_log_inspection_instructions()
        finally:
            _BindHoldingSocket.bind_released.set()
            agent.on_shutdown(timeout=5)

        assert "None" not in instructions
        assert "starting" in instructions

    def test_the_log_inspection_instructions_give_the_bind_error_after_the_dashboard_failed(self) -> None:
        # 203.0.113.1 (TEST-NET-3) is assigned to no local interface, so every bind to it fails
        agent = self._agent("203.0.113.1")
        try:
            with pytest.raises(OSError) as bind_error:
                agent.wait_for_dashboard_url()
            instructions = agent.get_log_inspection_instructions()
        finally:
            agent.on_shutdown(timeout=5)

        assert "None" not in instructions
        assert str(bind_error.value) in instructions

    def test_the_tray_is_given_the_project_active_when_the_manager_registers(self, monkeypatch: pytest.MonkeyPatch) -> None:
        tray = _StandInTray()
        tray.install(monkeypatch)
        inactive = self._agent_with_registered_project(interface="tray_manager")
        name = inactive.project.project_name
        try:
            assert tray.registration_entered.wait(timeout=self._TIMEOUT_SECONDS), "the manager did not register"
            # the activation changes the active project while the tray holds the manager's registration
            activation = threading.Thread(target=inactive.agent.activate_project_from_path_or_name, args=(name,), daemon=True)
            activation.start()
            tray.registration_released.set()
            activation.join(timeout=self._TIMEOUT_SECONDS)
            assert not activation.is_alive(), "the activation did not return"
            assert tray.registered.wait(timeout=self._TIMEOUT_SECONDS), "the registration did not complete"
            port = urllib.parse.urlsplit(inactive.agent.wait_for_dashboard_url()).port
            # the activation posts the push to the tray owner; the push has run once the owner has run what came before
            inactive.agent._dashboard_manager._tray_manager_work.run(lambda: None)

            assert tray.projects == {port: name}
        finally:
            tray.registration_released.set()
            inactive.agent.on_shutdown(timeout=5)

    def test_an_activation_after_the_manager_registers_pushes_its_project_to_the_tray(self, monkeypatch: pytest.MonkeyPatch) -> None:
        tray = _StandInTray()
        tray.install(monkeypatch)
        tray.registration_released.set()
        inactive = self._agent_with_registered_project(interface="tray_manager")
        name = inactive.project.project_name
        try:
            assert tray.registered.wait(timeout=self._TIMEOUT_SECONDS), "the registration did not complete"
            port = urllib.parse.urlsplit(inactive.agent.wait_for_dashboard_url()).port
            assert tray.projects == {port: None}

            inactive.agent.activate_project_from_path_or_name(name)
            # the activation posts the push to the tray owner; the push has run once the owner has run what came before
            inactive.agent._dashboard_manager._tray_manager_work.run(lambda: None)

            assert tray.projects == {port: name}
        finally:
            inactive.agent.on_shutdown(timeout=5)

    def test_a_project_activated_in_a_session_while_the_dashboard_binds_reaches_the_tray(self, monkeypatch: pytest.MonkeyPatch) -> None:
        tray = _StandInTray()
        tray.install(monkeypatch)
        tray.registration_released.set()
        monkeypatch.setattr(_BindHoldingSocket, "bind_entered", threading.Event(), raising=False)
        monkeypatch.setattr(_BindHoldingSocket, "bind_released", threading.Event(), raising=False)
        monkeypatch.setattr(socket, "socket", _BindHoldingSocket)
        inactive = self._agent_with_registered_project(interface="tray_manager")
        name = inactive.project.project_name
        try:
            assert _BindHoldingSocket.bind_entered.wait(timeout=self._TIMEOUT_SECONDS), "the dashboard's bind was not entered"
            # activated as a tool call of an MCP session activates, while the dashboard's bind is held
            _as_session(1, lambda: inactive.agent.activate_project_from_path_or_name(name))
            _BindHoldingSocket.bind_released.set()
            port = urllib.parse.urlsplit(inactive.agent.wait_for_dashboard_url()).port
            assert tray.registered.wait(timeout=self._TIMEOUT_SECONDS), "the registration did not complete"

            assert tray.projects == {port: name}
        finally:
            _BindHoldingSocket.bind_released.set()
            inactive.agent.on_shutdown(timeout=5)

    def test_a_manager_with_no_active_project_registers_no_project_with_the_tray(self, monkeypatch: pytest.MonkeyPatch) -> None:
        tray = _StandInTray()
        tray.install(monkeypatch)
        tray.registration_released.set()

        manager = _serving_manager(SerenaDashboardAPI.BASE_PORT, False, mode_str="tray_manager")
        try:
            manager.start()
            assert tray.registered.wait(timeout=self._TIMEOUT_SECONDS), "the registration did not complete"
            assert tray.projects == {SerenaDashboardAPI.BASE_PORT: None}
        finally:
            manager.shutdown()

    def test_a_tray_manager_registers_the_project_active_when_it_is_started(self, monkeypatch: pytest.MonkeyPatch) -> None:
        tray = _StandInTray()
        tray.install(monkeypatch)
        tray.registration_released.set()
        port = SerenaDashboardAPI.BASE_PORT

        manager = _serving_manager(port, False, mode_str="tray_manager")
        try:
            # the project is activated after the manager is constructed and before it is started
            manager.update_active_project(self._register_project(SerenaConfig(gui_log_window=False, web_dashboard=False)))
            manager.start()
            assert tray.registered.wait(timeout=self._TIMEOUT_SECONDS), "the registration did not complete"

            assert tray.projects == {port: "dashboard_test"}
        finally:
            manager.shutdown()

    def test_a_tray_manager_update_pushes_the_project_active_now(self, monkeypatch: pytest.MonkeyPatch) -> None:
        tray = _StandInTray()
        tray.install(monkeypatch)
        tray.registration_released.set()
        port = SerenaDashboardAPI.BASE_PORT

        manager = _serving_manager(port, False, mode_str="tray_manager")
        try:
            manager.start()
            assert tray.registered.wait(timeout=self._TIMEOUT_SECONDS), "the registration did not complete"
            manager.update_active_project(self._register_project(SerenaConfig(gui_log_window=False, web_dashboard=False)))
            manager._tray_manager_work.run(lambda: None)  # the update is posted to the tray owner
            assert tray.projects == {port: "dashboard_test"}
        finally:
            manager.shutdown()

    def test_a_tray_registration_started_during_a_shutdown_registers_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        tray = _StandInTray()
        tray.install(monkeypatch)
        tray.registration_released.set()
        unregistering, unregistered = threading.Event(), threading.Event()

        def unregister_held(port: int) -> None:
            unregistering.set()
            assert unregistered.wait(timeout=self._TIMEOUT_SECONDS), "the unregistration was not released"

        monkeypatch.setattr("serena.agent.SerenaDashboardTrayManager.unregister_instance", staticmethod(unregister_held))
        manager = _serving_manager(SerenaDashboardAPI.BASE_PORT, False, mode_str="tray_manager")
        stopping = threading.Thread(target=manager.shutdown, daemon=True)
        stopping.start()
        assert unregistering.wait(timeout=self._TIMEOUT_SECONDS), "the shutdown did not unregister"
        # the registration starts while the shutdown is still unregistering
        registration = manager.start()
        assert registration is not None
        registration.join(timeout=self._TIMEOUT_SECONDS)
        unregistered.set()
        stopping.join(timeout=self._TIMEOUT_SECONDS)

        assert not tray.registration_entered.is_set()
        assert tray.projects == {}

    def test_a_shutdown_that_lands_while_the_tray_registration_runs_leaves_nothing_registered(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tray = _StandInTray()
        tray.install(monkeypatch)
        manager = _serving_manager(SerenaDashboardAPI.BASE_PORT, True, mode_str="tray_manager")
        registration = manager.start()
        assert registration is not None
        assert tray.registration_entered.wait(timeout=self._TIMEOUT_SECONDS), "the registration did not begin"

        manager.shutdown()
        tray.registration_released.set()

        registration.join(timeout=self._TIMEOUT_SECONDS)
        assert not registration.is_alive(), "the registration did not end"
        assert tray.projects == {}
        assert tray.viewers_opened == []

    def test_a_shutdown_while_the_tray_registers_the_dashboard_leaves_nothing_registered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        tray = _StandInTray()
        tray.install(monkeypatch)
        tray.registration_released.set()
        registering, registered = threading.Event(), threading.Event()
        register = SerenaDashboardTrayManager.register_instance

        def register_held(**registration: Any) -> None:
            registering.set()
            assert registered.wait(timeout=self._TIMEOUT_SECONDS), "the registration was not released"
            register(**registration)

        monkeypatch.setattr("serena.agent.SerenaDashboardTrayManager.register_instance", staticmethod(register_held))
        manager = _serving_manager(SerenaDashboardAPI.BASE_PORT, False, mode_str="tray_manager")
        registration = manager.start()
        assert registration is not None
        assert registering.wait(timeout=self._TIMEOUT_SECONDS), "the manager did not register"

        manager.shutdown()
        registered.set()

        registration.join(timeout=self._TIMEOUT_SECONDS)
        assert not registration.is_alive(), "the registration did not end"
        assert tray.projects == {}

    def test_a_shutdown_held_in_its_tray_unregistration_does_not_hold_up_a_project_update(self, monkeypatch: pytest.MonkeyPatch) -> None:
        tray = _StandInTray()
        tray.install(monkeypatch)
        unregistering, unregistered = threading.Event(), threading.Event()

        def unregister_held(port: int) -> None:
            unregistering.set()
            # held past the update's wait, so a held unregistration cannot release the update in time
            assert unregistered.wait(timeout=3 * self._TIMEOUT_SECONDS), "the unregistration was not released"

        monkeypatch.setattr("serena.agent.SerenaDashboardTrayManager.unregister_instance", staticmethod(unregister_held))
        manager = _serving_manager(SerenaDashboardAPI.BASE_PORT, False, mode_str="tray_manager")
        stopping = threading.Thread(target=manager.shutdown, daemon=True)
        stopping.start()
        try:
            assert unregistering.wait(timeout=self._TIMEOUT_SECONDS), "the shutdown did not unregister"
            updating = threading.Thread(target=manager.update_active_project, args=(None,), daemon=True)
            updating.start()
            updating.join(timeout=self._TIMEOUT_SECONDS)

            assert not updating.is_alive(), "the project update waited for the held unregistration"
        finally:
            unregistered.set()
            stopping.join(timeout=self._TIMEOUT_SECONDS)

    def test_a_shutdown_returns_while_a_browser_manager_is_held_opening_the_browser(self, monkeypatch: pytest.MonkeyPatch) -> None:
        opening, opened = threading.Event(), threading.Event()

        def open_held(url: str, use_subprocess: bool) -> None:
            # stands in for the browser, an external boundary; no tab is opened
            opening.set()
            assert opened.wait(timeout=3 * self._TIMEOUT_SECONDS), "the browser open was not released"

        monkeypatch.setattr("serena.agent.system_has_usable_display", lambda: True)
        monkeypatch.setattr("serena.agent.open_url_in_browser", open_held)
        manager = _serving_manager(SerenaDashboardAPI.BASE_PORT, True, mode_str="browser")
        starting = threading.Thread(target=manager.start, daemon=True)
        starting.start()
        try:
            assert opening.wait(timeout=self._TIMEOUT_SECONDS), "the manager did not open the browser"
            stopping = threading.Thread(target=manager.shutdown, daemon=True)
            stopping.start()
            stopping.join(timeout=self._TIMEOUT_SECONDS)

            assert not stopping.is_alive(), "the shutdown waited for the held browser open"
        finally:
            opened.set()
            starting.join(timeout=self._TIMEOUT_SECONDS)

    def test_a_shutdown_that_lands_while_a_viewer_starts_has_that_viewer_terminated(self, monkeypatch: pytest.MonkeyPatch) -> None:
        starting, released, terminated = threading.Event(), threading.Event(), threading.Event()

        class _StandInViewer:  # stands in for the viewer process, an external boundary; nothing is started or opened
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                starting.set()
                assert released.wait(timeout=TestAgentDashboard._TIMEOUT_SECONDS), "the viewer start was not released"

            def terminate(self) -> None:
                terminated.set()

        monkeypatch.setattr("serena.agent.system_has_usable_display", lambda: True)
        monkeypatch.setattr("serena.agent.SerenaDashboardViewer.is_current_platform_supported", staticmethod(lambda: True))
        monkeypatch.setattr("serena.agent.supervise.Popen", _StandInViewer)
        manager = _serving_manager(SerenaDashboardAPI.BASE_PORT, False, mode_str="app")
        start = threading.Thread(target=manager.start, daemon=True)
        start.start()
        assert starting.wait(timeout=self._TIMEOUT_SECONDS), "the manager did not start its viewer"
        manager.shutdown()
        released.set()
        start.join(timeout=self._TIMEOUT_SECONDS)

        assert terminated.is_set()
        assert manager.viewer_process is None

    def test_a_webview_manager_shut_down_terminates_the_viewer_it_started(self, monkeypatch: pytest.MonkeyPatch) -> None:
        terminated = threading.Event()

        class _StandInViewer:
            # stands in for the viewer process, an external boundary; no process is started and no window opened
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                pass

            def terminate(self) -> None:
                terminated.set()

        monkeypatch.setattr("serena.agent.system_has_usable_display", lambda: True)
        monkeypatch.setattr("serena.agent.SerenaDashboardViewer.is_current_platform_supported", staticmethod(lambda: True))
        monkeypatch.setattr("serena.agent.supervise.Popen", _StandInViewer)
        manager = _serving_manager(SerenaDashboardAPI.BASE_PORT, False, mode_str="app")
        manager.start()
        started = manager.viewer_process
        manager.shutdown()

        assert isinstance(started, _StandInViewer)
        assert terminated.is_set()
        assert manager.viewer_process is None

    def test_a_browser_manager_update_pushes_nothing_to_the_tray(self, monkeypatch: pytest.MonkeyPatch) -> None:
        tray = _StandInTray()
        tray.install(monkeypatch)

        _serving_manager(SerenaDashboardAPI.BASE_PORT, False, mode_str="browser").update_active_project(None)

        assert tray.projects == {}
        assert not tray.registration_entered.is_set()

    def test_a_tray_manager_shut_down_before_its_dashboard_serves_unregisters_no_port(self, monkeypatch: pytest.MonkeyPatch) -> None:
        tray = _StandInTray()
        tray.install(monkeypatch)
        unregistered: list[int | None] = []
        monkeypatch.setattr(
            "serena.agent.SerenaDashboardTrayManager.unregister_instance", staticmethod(lambda port: unregistered.append(port))
        )

        DashboardManager(False, mode_str="tray_manager").shutdown()

        assert unregistered == []

    def test_a_manager_whose_dashboard_has_not_bound_serves_on_no_url_and_no_port(self) -> None:
        manager = DashboardManager(False, mode_str="browser")

        with pytest.raises(RuntimeError, match="no URL"):
            assert manager.served_url
        with pytest.raises(RuntimeError, match="no port"):
            assert manager.served_port

    def test_a_manager_whose_dashboard_listens_on_every_address_serves_on_localhost(self) -> None:
        manager = DashboardManager(False, mode_str="browser")
        manager.serve_on(24282, "0.0.0.0")

        assert manager.served_url == "http://localhost:24282/dashboard/index.html"
        assert manager.served_port == 24282

    @staticmethod
    def _agent_with_registered_project(interface: str = "browser") -> _InactiveAgent:
        """
        :param interface: the dashboard interface mode
        :return: an inactive agent whose dashboard listens on the loopback address and opens nothing on launch, with the
            project of :meth:`_register_project`
        """
        config = SerenaConfig(
            gui_log_window=False,
            web_dashboard=True,
            web_dashboard_open_on_launch=False,
            web_dashboard_interface=interface,
            web_dashboard_listen_address="127.0.0.1",
            log_level=logging.ERROR,
            language_backend=BuiltinLanguageBackend.LSP.get_instance(),
        )
        project = TestAgentDashboard._register_project(config)
        return _InactiveAgent(agent=SerenaAgent(project=None, serena_config=config), project=project)

    @staticmethod
    def _register_project(config: SerenaConfig) -> Project:
        """
        :param config: the configuration to register the project in
        :return: the registered project, whose tool timeout below the minimum makes its manager's construction fail
            before any server starts
        """
        config.tool_timeout = 5
        project_config = ProjectConfig(
            project_name="dashboard_test",
            language_servers=[LanguageServerId.PYTHON],
            language_backend=BuiltinLanguageBackend.LSP.get_instance(),
        )
        project = Project(project_root=str(get_repos_dir("python") / "test_repo"), project_config=project_config, serena_config=config)
        config.projects = [RegisteredProject.from_project_instance(project)]
        end_with_test(lambda: config.projects.close())  # the agent is given the configuration, so its registry closes with the test
        return project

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


class _ShutDownOnServingSignal(_DashboardServingSignal):
    """
    A serving signal that shuts its dashboard down as the bound port is reported, so the stop is posted after the
    report and before the serving thread serves.
    """

    def __init__(self, dashboard: SerenaDashboardAPI) -> None:
        super().__init__()
        self._dashboard = dashboard

    def on_serving(self, port: int) -> None:
        self._dashboard.shutdown()
        super().on_serving(port)


class _BasePortRefusingSocket(socket.socket):
    """
    A socket whose bind to the dashboard's base port is refused with a permission error, as the operating system
    refuses a bind to a port it reserves.
    """

    def bind(self, address: object) -> None:
        if isinstance(address, tuple) and address[1] == SerenaDashboardAPI.BASE_PORT:
            raise PermissionError(errno.EACCES, "the port is reserved")
        super().bind(address)


class _BasePortListenRefusingSocket(socket.socket):
    """
    A socket that binds the dashboard's base port but refuses to listen on it, as a port the operating system
    withdraws between the bind and the listen.
    """

    def listen(self, *args: Any) -> None:
        if self.getsockname()[1] == SerenaDashboardAPI.BASE_PORT:
            raise OSError(errno.EADDRINUSE, "the port was taken between bind and listen")
        super().listen(*args)


class _BindHoldingSocket(socket.socket):
    """
    A socket whose bind is held: it sets :attr:`bind_entered` and binds only once :attr:`bind_released` is set, as a
    bind still in flight when the dashboard is shut down. A test sets both events on the class before use.
    """

    bind_entered: threading.Event
    bind_released: threading.Event

    def bind(self, address: Any) -> None:
        type(self).bind_entered.set()
        assert type(self).bind_released.wait(timeout=TestDashboardServing._TIMEOUT_SECONDS), "the held bind was not released"
        super().bind(address)


def _refuse_to_start(thread: threading.Thread) -> None:
    """
    Refuses to start the thread, as the interpreter does when it can start no more threads.

    :param thread: the thread asked to start
    """
    raise RuntimeError(f"cannot start {thread.name}")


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

    @pytest.mark.usefixtures("worker_base_port")
    def test_a_serving_dashboard_shut_down_ends_its_serving_thread_and_releases_the_port(self) -> None:
        dashboard = self._dashboard()
        serving = _DashboardServingSignal()
        serving_thread = dashboard.run_in_thread(serving)
        assert serving.served.wait(timeout=self._TIMEOUT_SECONDS), f"the dashboard was not bound: {serving.error}"
        assert serving.port is not None

        dashboard.shutdown()

        serving_thread.join(timeout=self._TIMEOUT_SECONDS)
        assert not serving_thread.is_alive(), "the serving thread did not end"
        with pytest.raises(ConnectionRefusedError):
            socket.create_connection(("127.0.0.1", serving.port), timeout=self._TIMEOUT_SECONDS).close()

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

    @pytest.mark.usefixtures("worker_base_port")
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

    def test_a_dashboard_whose_base_port_refuses_to_listen_serves_on_a_later_port(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(socket, "socket", _BasePortListenRefusingSocket)
        dashboard = self._dashboard()
        serving = _DashboardServingSignal()

        dashboard.run_in_thread(serving)

        try:
            assert serving.served.wait(timeout=self._TIMEOUT_SECONDS), f"the dashboard was not bound: {serving.error}"
            assert serving.port is not None and serving.port != SerenaDashboardAPI.BASE_PORT
        finally:
            dashboard.shutdown()

    def test_a_dashboard_whose_serving_thread_fails_to_start_shuts_down_at_once(self) -> None:
        dashboard = self._dashboard()

        with pytest.raises(RuntimeError, match="cannot start"):
            dashboard.run_in_thread(_DashboardServingSignal(), start_thread=_refuse_to_start)

        self._assert_shutdown_returns(dashboard)

    def test_a_dashboard_shut_down_during_its_bind_returns_at_once_and_never_reports_serving(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(_BindHoldingSocket, "bind_entered", threading.Event(), raising=False)
        monkeypatch.setattr(_BindHoldingSocket, "bind_released", threading.Event(), raising=False)
        monkeypatch.setattr(socket, "socket", _BindHoldingSocket)
        dashboard = self._dashboard()
        serving = _DashboardServingSignal()

        serving_thread = dashboard.run_in_thread(serving)
        assert _BindHoldingSocket.bind_entered.wait(timeout=self._TIMEOUT_SECONDS), "the bind was not entered"
        try:
            self._assert_shutdown_returns(dashboard)
        finally:
            _BindHoldingSocket.bind_released.set()

        assert serving.failed.wait(timeout=self._TIMEOUT_SECONDS), "the bind ending after the shutdown was not reported"
        serving_thread.join(timeout=self._TIMEOUT_SECONDS)
        assert not serving_thread.is_alive(), "the serving thread did not end"
        assert not serving.served.is_set(), "a bind ending after the shutdown was reported as serving"
        assert not dashboard.wait_until_serving(timeout=0.0)

    @pytest.mark.usefixtures("worker_base_port")
    def test_a_dashboard_shut_down_once_its_port_is_reported_never_serves_and_releases_the_port(self) -> None:
        dashboard = self._dashboard()
        serving = _ShutDownOnServingSignal(dashboard)

        def start_and_hold_until_served(thread: threading.Thread) -> None:
            # holds run_in_thread from returning until the listener's shutdown has run on the serving thread
            thread.start()
            assert serving.served.wait(timeout=self._TIMEOUT_SECONDS), f"the dashboard was not bound: {serving.error}"

        serving_thread = dashboard.run_in_thread(serving, start_thread=start_and_hold_until_served)

        assert serving.served.wait(timeout=self._TIMEOUT_SECONDS), f"the dashboard was not bound: {serving.error}"
        serving_thread.join(timeout=self._TIMEOUT_SECONDS)
        assert not serving_thread.is_alive(), "the serving thread did not end"
        assert not dashboard.wait_until_serving(timeout=0.0)
        assert serving.port is not None
        with pytest.raises(ConnectionRefusedError):
            socket.create_connection(("127.0.0.1", serving.port), timeout=self._TIMEOUT_SECONDS).close()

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

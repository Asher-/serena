import logging
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock

import pytest
from flask import Flask
from werkzeug.serving import make_server

from serena.agent import SerenaAgent
from serena.config.serena_config import ProjectConfig, RegisteredProject, SerenaConfig
from serena.language_backend import BuiltinLanguageBackend
from serena.ls_manager import LanguageServerManager
from serena.project import Project
from serena.project_server import ProjectServer, ProjectServerClient, QueryProjectRequest
from serena.tools.tools_base import Tool, ToolMarkerDoesNotRequireActiveProject
from solidlsp.ls_config import LanguageServerId
from test.serena.ends import agent_shut_down_with_test, end_with_test
from test.serena.test_language_server_idle_stop import _RunningStateLanguageServerFactory
from test.serena.test_tool_call_session_queue import _activated, _Gate


@pytest.fixture
def project_server() -> ProjectServer:
    server = ProjectServer.__new__(ProjectServer)
    server._agent = MagicMock()
    server._project_loads_by_root = {}
    return server


@pytest.fixture
def routed_server(project_server: ProjectServer) -> ProjectServer:
    # expose the real HTTP routes, which authenticate with the configured secret
    project_server._agent.serena_config.auth_secret = "test-shared-secret"
    project_server._app = Flask(__name__)
    project_server._setup_routes()
    return project_server


@pytest.fixture
def authenticated_server(routed_server: ProjectServer, monkeypatch: pytest.MonkeyPatch) -> ProjectServer:
    # the real HTTP routes with a query handler that needs no language servers
    monkeypatch.setattr(routed_server, "_query_project", lambda req: req.project_name)
    return routed_server


@contextmanager
def _serving(app: Flask) -> Iterator[int]:
    """:return: the port of a local HTTP server, an ephemeral one, serving ``app`` until the context ends"""
    http_server = make_server("127.0.0.1", 0, app)
    thread = threading.Thread(target=http_server.serve_forever, daemon=True)
    thread.start()
    try:
        yield http_server.server_port
    finally:
        http_server.shutdown()
        thread.join(timeout=5)
        http_server.server_close()


def _client(auth_secret: str, port: int) -> ProjectServerClient:
    """:return: a client of the project server at ``port``, authenticating with ``auth_secret``"""
    serena_config = SerenaConfig()
    serena_config.auth_secret = auth_secret
    return ProjectServerClient(serena_config, port=port)


@pytest.mark.parametrize("authorization", [None, "Bearer wrong-secret", "test-shared-secret", "Bearer café"])
@pytest.mark.parametrize("path", ["/heartbeat", "/query_project"])
def test_project_server_rejects_invalid_credentials(authenticated_server: ProjectServer, authorization: str | None, path: str) -> None:
    # unauthorized requests are rejected even before query payload validation
    headers = {} if authorization is None else {"Authorization": authorization}
    with authenticated_server._app.test_client() as client:
        response = client.open(path, method="GET" if path == "/heartbeat" else "POST", headers=headers)
    assert response.status_code == 401


@pytest.mark.parametrize("use_wrong_password", [True, False])
def test_project_server_client_authenticates_requests(authenticated_server: ProjectServer, use_wrong_password: bool) -> None:
    # run the authenticated endpoints on an ephemeral local port
    with _serving(authenticated_server._app) as port:

        def check_client():
            client = _client("wrong-secret" if use_wrong_password else authenticated_server.get_auth_secret(), port)
            assert client.query_project("other", "find_symbol", "{}") == "other"

        # construction authenticates the heartbeat, raising a Connection error if using the wrong password
        if use_wrong_password:
            with pytest.raises(expected_exception=ConnectionError, match="401"):
                check_client()
        else:
            check_client()


def test_cached_project_lookup_is_not_blocked_by_unrelated_cold_load(project_server: ProjectServer) -> None:
    cached_root = Path("/cached")
    cold_root = Path("/cold")
    cached_project = MagicMock()
    cold_project = MagicMock()
    cold_load_started = threading.Event()
    allow_cold_load_to_finish = threading.Event()

    cached_registration = MagicMock(project_root=cached_root)
    cold_registration = MagicMock(project_root=cold_root)

    def block_cold_load() -> None:
        cold_load_started.set()
        assert allow_cold_load_to_finish.wait(timeout=5)

    cached_registration.get_project_instance.return_value = cached_project
    cold_registration.get_project_instance.return_value = cold_project
    cold_project.create_language_server_manager.side_effect = block_cold_load
    serena_config = cast(Any, project_server._agent.serena_config)
    serena_config.get_registered_project.side_effect = {"cached": cached_registration, "cold": cold_registration}.get
    assert project_server._get_project("cached") is cached_project

    with ThreadPoolExecutor(max_workers=2) as executor:
        cold_future = executor.submit(project_server._get_project, "cold")
        assert cold_load_started.wait(timeout=1)

        cached_future = executor.submit(project_server._get_project, "cached")
        try:
            assert cached_future.result(timeout=1) is cached_project
        finally:
            allow_cold_load_to_finish.set()

        assert cold_future.result(timeout=1) is cold_project


def test_cold_loads_for_different_projects_can_run_concurrently(project_server: ProjectServer) -> None:
    first_root = Path("/first")
    second_root = Path("/second")
    first_project = MagicMock()
    second_project = MagicMock()
    first_load_started = threading.Event()
    allow_first_load_to_finish = threading.Event()

    first_registration = MagicMock(project_root=first_root)
    second_registration = MagicMock(project_root=second_root)

    def block_first_load() -> None:
        first_load_started.set()
        assert allow_first_load_to_finish.wait(timeout=5)

    first_registration.get_project_instance.return_value = first_project
    first_project.create_language_server_manager.side_effect = block_first_load
    second_registration.get_project_instance.return_value = second_project
    serena_config = cast(Any, project_server._agent.serena_config)
    serena_config.get_registered_project.side_effect = {
        "first": first_registration,
        "second": second_registration,
    }.get

    with ThreadPoolExecutor(max_workers=2) as executor:
        first_future = executor.submit(project_server._get_project, "first")
        assert first_load_started.wait(timeout=1)

        second_future = executor.submit(project_server._get_project, "second")
        try:
            assert second_future.result(timeout=1) is second_project
        finally:
            allow_first_load_to_finish.set()

        assert first_future.result(timeout=1) is first_project


def test_concurrent_lookups_load_each_project_only_once(project_server: ProjectServer) -> None:
    project_root = Path("/project")
    project = MagicMock()
    load_started = threading.Event()
    second_lookup_started = threading.Event()
    allow_load_to_finish = threading.Event()
    registration = MagicMock(project_root=project_root)
    lookup_count = 0
    lookup_count_lock = threading.Lock()

    def block_load() -> None:
        load_started.set()
        assert allow_load_to_finish.wait(timeout=5)

    registration.get_project_instance.return_value = project
    project.create_language_server_manager.side_effect = block_load
    serena_config = cast(Any, project_server._agent.serena_config)

    def get_registration(project_name: str) -> MagicMock:
        nonlocal lookup_count
        assert project_name == "project"
        with lookup_count_lock:
            lookup_count += 1
            if lookup_count == 2:
                second_lookup_started.set()
        return registration

    serena_config.get_registered_project.side_effect = get_registration

    with ThreadPoolExecutor(max_workers=2) as executor:
        first_future = executor.submit(project_server._get_project, "project")
        assert load_started.wait(timeout=1)
        second_future = executor.submit(project_server._get_project, "project")
        assert second_lookup_started.wait(timeout=1)
        allow_load_to_finish.set()

        assert first_future.result(timeout=1) is project
        assert second_future.result(timeout=1) is project

    registration.get_project_instance.assert_called_once_with(serena_config)
    project.create_language_server_manager.assert_called_once_with()


class _ActiveProjectProbeTool(Tool, ToolMarkerDoesNotRequireActiveProject):
    """A tool whose call names the active project, after holding on a gate if it is asked to."""

    def __init__(self, agent: SerenaAgent, gate: _Gate) -> None:
        super().__init__(agent)
        self._gate = gate

    def apply(self, hold: bool = False) -> str:
        """
        Names the active project.

        :param hold: whether to hold on the gate first
        :return: the name of the active project
        """
        if hold:
            self._gate.hold()
        return self.project.project_name


@pytest.fixture
def real_agent() -> SerenaAgent:
    """:return: a real agent holding no project, shut down with the test"""
    return agent_shut_down_with_test(
        SerenaAgent(serena_config=SerenaConfig(gui_log_window=False, web_dashboard=False, log_level=logging.ERROR))
    )


@pytest.fixture
def projects(real_agent: SerenaAgent, tmp_path: Path) -> dict[str, Project]:
    """
    :return: two real projects, first and second, by name, registered in the real agent's configuration and shut down with
        the test; each has a real language-server manager whose servers are doubles
    """
    projects: dict[str, Project] = {}
    for name in ("first", "second"):
        root = tmp_path / name
        root.mkdir()
        project_config = ProjectConfig(
            project_name=name, language_servers=[LanguageServerId.PYTHON], language_backend=BuiltinLanguageBackend.LSP.get_instance()
        )
        project = Project(project_root=str(root), project_config=project_config, serena_config=real_agent.serena_config)
        project.language_server_manager = LanguageServerManager.from_languages(
            [LanguageServerId.PYTHON], _RunningStateLanguageServerFactory(), project=None
        )
        real_agent.serena_config.add_registered_project(RegisteredProject.from_project_instance(project))
        end_with_test(lambda project=project: project.shutdown(timeout=0.1))
        projects[name] = project
    return projects


@pytest.fixture
def probed(
    project_server: ProjectServer, real_agent: SerenaAgent, projects: dict[str, Project], monkeypatch: pytest.MonkeyPatch
) -> tuple[Callable[[str, str], str], _Gate, dict[str, threading.Event]]:
    """
    :return: a query of the probe tool, by project name and tool parameters, of a server of the real agent that loads the
        projects; the gate the probe holds on; and per project an event set once a query looks the tool up in its context
    """
    gate = _Gate()
    tool = _activated(_ActiveProjectProbeTool(real_agent, gate), monkeypatch)
    in_context: dict[str, threading.Event] = {name: threading.Event() for name in projects}
    project_server._agent = real_agent

    def get_tool_by_name(_: str) -> Tool:
        # looked up within the request's project context, right before the call is issued
        in_context[real_agent.get_active_project_or_raise().project_name].set()
        return tool

    def query(name: str, params_json: str) -> str:
        return project_server._query_project(QueryProjectRequest(project_name=name, tool_name="probe", tool_params_json=params_json))

    monkeypatch.setattr(real_agent, "get_tool_by_name", get_tool_by_name)
    return query, gate, in_context


def test_a_query_made_while_another_is_held_and_the_held_one_each_run_in_their_own_project(
    probed: tuple[Callable[[str, str], str], _Gate, dict[str, threading.Event]],
) -> None:
    # a real agent loading two real projects; only their language servers and the lookup of the tool are the test's own
    query, gate, in_context = probed
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(query, "first", '{"hold": true}')
        try:
            assert gate.entered.wait(timeout=1)
            second = executor.submit(query, "second", "{}")
            assert in_context["second"].wait(timeout=1)
        finally:
            gate.release.set()

        assert first.result(timeout=1) == "first"
        assert second.result(timeout=1) == "second"


@pytest.mark.parametrize("readonly", [True, False])
def test_a_query_leaves_no_project_active_once_it_ends_whether_it_answers_or_raises(
    project_server: ProjectServer, real_agent: SerenaAgent, projects: dict[str, Project], monkeypatch: pytest.MonkeyPatch, readonly: bool
) -> None:
    # the real HTTP route of a server of the real agent; the request runs on this thread, so its project would stay
    # active here if the request's hold outlived it. A tool that is not read-only is refused within the project context.
    tool = _activated(_ActiveProjectProbeTool(real_agent, _Gate()), monkeypatch)
    monkeypatch.setattr(tool, "is_readonly", lambda: readonly)
    monkeypatch.setattr(real_agent, "get_tool_by_name", lambda _: tool)
    project_server._agent = real_agent
    project_server._app = Flask(__name__)
    project_server._setup_routes()
    payload = QueryProjectRequest(project_name="first", tool_name="probe", tool_params_json="{}").model_dump()

    assert real_agent.get_active_project() is None
    with project_server._app.test_client() as client:
        response = client.post("/query_project", json=payload, headers={"Authorization": f"Bearer {project_server.get_auth_secret()}"})

    if readonly:
        assert (response.status_code, response.get_data(as_text=True)) == (200, "first")
    else:
        assert response.status_code == 500
    assert real_agent.get_active_project() is None


def test_many_concurrent_lookups_of_one_project_load_it_once_and_share_it(project_server: ProjectServer) -> None:
    lookup_count = 16
    registration = MagicMock(project_root=Path("/project"))
    registration.get_project_instance.side_effect = lambda config: MagicMock()
    cast(Any, project_server._agent.serena_config).get_registered_project.return_value = registration
    start = threading.Barrier(lookup_count)

    def look_up(_: int) -> Any:
        start.wait()
        return project_server._get_project("project")

    with ThreadPoolExecutor(max_workers=lookup_count) as executor:
        projects = list(executor.map(look_up, range(lookup_count)))

    assert registration.get_project_instance.call_count == 1
    assert all(project is projects[0] for project in projects)


def test_a_failed_load_raises_and_a_later_lookup_loads_afresh(project_server: ProjectServer) -> None:
    project = MagicMock()
    registration = MagicMock(project_root=Path("/project"))
    registration.get_project_instance.side_effect = [RuntimeError("load failed"), project]
    cast(Any, project_server._agent.serena_config).get_registered_project.return_value = registration

    with pytest.raises(RuntimeError, match="load failed"):
        project_server._get_project("project")

    assert project_server._get_project("project") is project
    assert project_server._get_project("project") is project


def test_a_lookup_of_a_project_not_registered_is_refused(project_server: ProjectServer) -> None:
    cast(Any, project_server._agent.serena_config).get_registered_project.return_value = None

    with pytest.raises(ValueError, match="Project 'unknown' is not registered with Serena."):
        project_server._get_project("unknown")


def test_a_query_sent_by_the_client_runs_its_tool_in_the_project_the_server_loads_for_it(routed_server: ProjectServer) -> None:
    # the real client, HTTP routes, query handling and project lookup; only the agent's tools and the project load are doubles
    registration = MagicMock(project_root=Path("/project"))
    project = registration.get_project_instance.return_value
    agent = cast(Any, routed_server._agent)
    agent.serena_config.get_registered_project.side_effect = {"project": registration}.get
    active: list[Any] = []

    @contextmanager
    def active_project_context(active_project: Any) -> Iterator[None]:
        active.append(active_project)
        yield

    tool = agent.get_tool_by_name.return_value
    tool.is_readonly.return_value = True
    tool.apply_ex.side_effect = lambda **params: f"applied {params['name']}"
    agent.active_project_context.side_effect = active_project_context
    with _serving(routed_server._app) as port:
        client = _client("test-shared-secret", port)
        answers = [client.query_project("project", "find_symbol", '{"name": "Foo"}') for _ in range(2)]

    assert answers == ["applied Foo", "applied Foo"]
    assert active == [project, project]
    registration.get_project_instance.assert_called_once_with(agent.serena_config)

from concurrent.futures import Future
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

import serena.agent
import serena.project_server
from serena.project_server import CallFacadeMethodRequest, ProjectServer, QueryProjectRequest


@pytest.fixture
def server() -> ProjectServer:
    server = ProjectServer.__new__(ProjectServer)
    server._agent = MagicMock()
    server._project_loads_by_root = {}
    return server


@pytest.fixture
def constructed(monkeypatch: pytest.MonkeyPatch) -> None:
    # construct without reading the user's configuration or starting an agent
    monkeypatch.setattr(serena.project_server.SerenaConfig, "from_config_file", MagicMock())
    monkeypatch.setattr(serena.agent, "SerenaAgent", MagicMock())


def test_a_server_built_without_a_port_listens_on_the_default_port_and_trusts_local_hosts(constructed: None) -> None:
    built = ProjectServer()
    assert built._port == ProjectServer.PORT
    assert built._app.config["TRUSTED_HOSTS"] == ["localhost", "127.0.0.1"]


def test_a_server_built_for_a_non_local_host_keeps_its_port_and_sets_no_trusted_hosts(constructed: None) -> None:
    built = ProjectServer(host="0.0.0.0", port=4321)
    assert built._port == 4321
    assert built._app.config.get("TRUSTED_HOSTS") is None


def test_a_query_for_a_tool_that_is_not_read_only_is_refused(server: ProjectServer, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "_get_project", MagicMock())
    server._agent.get_tool_by_name.return_value.is_readonly.return_value = False
    with pytest.raises(ValueError, match="not read-only"):
        server._query_project(QueryProjectRequest(project_name="p", tool_name="edit", tool_params_json="{}"))


def test_a_facade_call_runs_the_method_as_an_agent_task(server: ProjectServer, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "_get_project", MagicMock())
    method = MagicMock(return_value=7)
    server._agent.get_repl.return_value.entrypoint.get_facade_.return_value.get_method.return_value = method
    server._agent.execute_task.side_effect = lambda task: task()
    req = CallFacadeMethodRequest(project_name="p", facade_name="f", method_name="m", args=[1], kwargs={"k": 2})
    assert server._call_facade_method(req) == 7
    method.assert_called_once_with(1, k=2)


def _load(result: Any = None, error: BaseException | None = None) -> Future:
    load: Future = Future()
    if error is not None:
        load.set_exception(error)
    else:
        load.set_result(result)
    return load


def test_shutdown_ends_each_loaded_project_skips_a_failed_load_and_ends_the_agent(server: ProjectServer) -> None:
    project = MagicMock()
    server._project_loads_by_root = {"a": _load(project), "b": _load(error=RuntimeError("load failed"))}
    server.shutdown(timeout=0.5)
    project.shutdown.assert_called_once_with(timeout=0.5)
    assert server._project_loads_by_root == {}
    server._agent.on_shutdown.assert_called_once_with(timeout=0.5)
    server._agent.serena_config.projects.close_and_await.assert_called_once_with()


def _registered(server: ProjectServer, project: MagicMock) -> None:
    registration = MagicMock(project_root=Path("/project"))
    registration.get_project_instance.return_value = project
    server._agent.serena_config.get_registered_project.return_value = registration


def test_a_facade_call_runs_in_the_project_the_lookup_loads(server: ProjectServer) -> None:
    project = MagicMock()
    _registered(server, project)
    server._agent.execute_task.side_effect = lambda task: task()
    req = CallFacadeMethodRequest(project_name="p", facade_name="f", method_name="m", args=[], kwargs={})
    server._call_facade_method(req)
    server._agent.active_project_context.assert_called_once_with(project)
    project.create_language_server_manager.assert_called_once_with()


def test_shutdown_ends_the_project_a_lookup_loaded(server: ProjectServer) -> None:
    project = MagicMock()
    _registered(server, project)
    server._get_project("p")
    server.shutdown(timeout=0.5)
    project.shutdown.assert_called_once_with(timeout=0.5)


def test_shutdown_of_a_constructed_server_ends_the_agent_it_built(constructed: None) -> None:
    built = ProjectServer()
    built.shutdown(timeout=0.5)
    built._agent.on_shutdown.assert_called_once_with(timeout=0.5)


def test_shutdown_with_no_project_loaded_ends_only_the_agent(server: ProjectServer) -> None:
    server.shutdown()
    server._agent.on_shutdown.assert_called_once_with(timeout=2.0)
    server._agent.serena_config.projects.close_and_await.assert_called_once_with()

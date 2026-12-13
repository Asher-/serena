"""Route tests for ProcessEndingServer, serve_over_http and SerenaMCPFactory in serena.mcp."""

import asyncio
import signal
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import uvicorn

from serena import mcp as serena_mcp
from serena.mcp import ProcessEndingServer, SerenaMCPFactory, serve_over_http
from solidlsp.util import supervise


async def _app(scope, receive, send) -> None:
    """An ASGI app that is never called."""


class _StubMCPServer:
    """Records which app factory serve_over_http called."""

    def __init__(self) -> None:
        self.called: list[str] = []

    def sse_app(self, host: str):
        self.called.append("sse")
        return _app

    def streamable_http_app(self, host: str):
        self.called.append("streamable-http")
        return _app


def test_handle_exit_marks_the_agent_ending_its_process() -> None:
    agent = MagicMock()
    server = ProcessEndingServer(uvicorn.Config(_app), agent)
    server.handle_exit(signal.SIGTERM, None)
    agent.mark_ending_process.assert_called_once_with()
    assert server.should_exit


@pytest.mark.parametrize("transport", ["sse", "streamable-http"])
def test_serve_over_http_serves_the_transports_app(monkeypatch: pytest.MonkeyPatch, transport: str) -> None:
    served: list[ProcessEndingServer] = []

    async def serve(self: ProcessEndingServer) -> None:
        served.append(self)

    monkeypatch.setattr(ProcessEndingServer, "serve", serve)
    stub, agent, job = _StubMCPServer(), MagicMock(), MagicMock()
    agent.job_service.jobs.return_value = [job]
    asyncio.run(serve_over_http(stub, agent, transport, "127.0.0.1", 1))  # type: ignore[arg-type]
    assert stub.called == [transport]
    assert served[0].config.app is _app
    assert served[0].config.log_config is None
    # the agent's jobs are cancelled as the server ends
    agent.job_service.cancel.assert_called_once_with(job.uri)


def test_serve_over_http_refuses_another_transport() -> None:
    with pytest.raises(ValueError, match="Unsupported HTTP transport"):
        asyncio.run(serve_over_http(_StubMCPServer(), MagicMock(), "stdio", "127.0.0.1", 1))  # type: ignore[arg-type]


@pytest.mark.parametrize("with_agent", [True, False])
@pytest.mark.parametrize("with_journal", [True, False])
def test_on_process_exit_ends_what_the_factory_holds(with_agent: bool, with_journal: bool) -> None:
    factory = SerenaMCPFactory("stdio")
    agent, journal = MagicMock(), MagicMock()
    factory.agent = agent if with_agent else None
    factory._call_journal = journal if with_journal else None
    factory._on_process_exit()
    assert agent.on_shutdown.call_count == int(with_agent)
    assert journal.close.call_count == int(with_journal)


def _patch_factory(monkeypatch: pytest.MonkeyPatch, config: SimpleNamespace) -> MagicMock:
    """Replace what create_mcp_server reaches outside itself, returning the agent it creates."""
    agent = MagicMock()
    agent.create_connection_prompt.return_value = "instructions"
    monkeypatch.setattr(supervise, "OWNER", supervise.OWNER)
    monkeypatch.setattr(serena_mcp.SerenaConfig, "from_config_file", staticmethod(lambda: config))
    monkeypatch.setattr(SerenaMCPFactory, "_create_serena_agent", lambda self, c, **kw: agent)
    monkeypatch.setattr(SerenaMCPFactory, "_set_mcp_tools", lambda self, mcp, **kw: None)
    monkeypatch.setattr(serena_mcp.atexit, "register", lambda fn: None)
    monkeypatch.setattr(serena_mcp, "CallJournal", MagicMock)
    monkeypatch.setattr(serena_mcp, "serena_version", lambda: "0")
    return agent


def test_create_mcp_server_applies_every_override_and_listens(monkeypatch: pytest.MonkeyPatch) -> None:
    config = SimpleNamespace()
    agent = _patch_factory(monkeypatch, config)
    mcp = SerenaMCPFactory("sse").create_mcp_server(
        port=1,
        overrides=serena_mcp.SerenaConfigOverrides(
            language_backend="LSP",  # type: ignore[arg-type]
            agent_interface="mcp",  # type: ignore[arg-type]
            enable_web_dashboard=False,
            enable_gui_log_window=False,
            open_web_dashboard=False,
            log_level="debug",  # type: ignore[arg-type]
            trace_lsp_communication=True,
            tool_timeout=3.0,
        ),
    )
    assert isinstance(mcp, serena_mcp._JournaledFastMCP)
    agent.adopt_processes.assert_called_once()
    assert (config.web_dashboard, config.gui_log_window, config.web_dashboard_open_on_launch) == (False, False, False)
    assert (config.log_level, config.trace_lsp_communication, config.tool_timeout) == (10, True, 3.0)
    assert (config.language_backend, config.agent_interface) == ("LSP", "mcp")


def test_create_mcp_server_without_port_applies_no_override(monkeypatch: pytest.MonkeyPatch) -> None:
    config = SimpleNamespace()
    agent = _patch_factory(monkeypatch, config)
    factory = SerenaMCPFactory("stdio")
    mcp = factory.create_mcp_server(port=None)
    assert type(mcp) is serena_mcp.FastMCP
    agent.adopt_processes.assert_not_called()
    assert vars(config) == {}

    async def serve() -> None:
        async with factory.server_lifespan(mcp):
            pass

    # the agent is shut down as the one client's session ends, off the event loop's thread
    agent.on_shutdown.side_effect = lambda: shown.append(threading.current_thread())
    shown: list[threading.Thread] = []
    asyncio.run(serve())
    assert len(shown) == 1 and shown[0] is not threading.current_thread()
    factory.agent = None
    asyncio.run(serve())
    assert len(shown) == 1


def test_create_mcp_server_shows_and_reraises_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    shown: list[BaseException] = []
    monkeypatch.setattr(supervise, "OWNER", supervise.OWNER)
    monkeypatch.setattr(serena_mcp.SerenaConfig, "from_config_file", staticmethod(MagicMock(side_effect=OSError("x"))))
    monkeypatch.setattr(serena_mcp, "show_fatal_exception_safe", shown.append)
    with pytest.raises(OSError):
        SerenaMCPFactory("stdio").create_mcp_server(port=None)
    assert isinstance(shown[0], OSError)

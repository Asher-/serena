"""
Routes of TypeScriptLanguageServer's start-up, progress handlers and indexing waits that no other test runs.

The base class's construction and the language server's process are replaced by mocks, so no server is downloaded or started.
"""

from collections.abc import Callable
from unittest.mock import MagicMock, patch

from solidlsp.language_servers.typescript_language_server import TypeScriptLanguageServer
from solidlsp.ls import SolidLanguageServer


def _constructed_ts_server() -> TypeScriptLanguageServer:
    with patch.object(SolidLanguageServer, "__init__", lambda self, *args: None):
        server = TypeScriptLanguageServer(MagicMock(), "/repo", MagicMock())
    server.server = MagicMock()
    return server


def _started(server: TypeScriptLanguageServer, indexing_completes: bool) -> MagicMock:
    handle_timeout = MagicMock()
    with (
        patch.object(TypeScriptLanguageServer, "_create_initialize_params", return_value={}),
        patch.object(TypeScriptLanguageServer, "_verify_initialize_response"),
        patch.object(TypeScriptLanguageServer, "_wait_for_server_ready"),
        patch.object(TypeScriptLanguageServer, "_get_indexing_timeout", return_value=0.0),
        patch.object(TypeScriptLanguageServer, "wait_for_indexing", return_value=indexing_completes),
        patch.object(TypeScriptLanguageServer, "_handle_project_indexing_timeout", handle_timeout),
        patch.object(TypeScriptLanguageServer, "_activate_additional_workspaces"),
    ):
        server._start_server()
    return handle_timeout


def _handler(server: TypeScriptLanguageServer, method: str) -> Callable[[dict], object]:
    registered = server.server.on_request.call_args_list + server.server.on_notification.call_args_list
    return next(call.args[1] for call in registered if call.args[0] == method)


def test_start_server_with_indexing_complete_neither_times_out_nor_skips_the_workspaces() -> None:
    server = _constructed_ts_server()

    handle_timeout = _started(server, indexing_completes=True)

    handle_timeout.assert_not_called()
    server.server.start.assert_called_once()
    server.server.notify.initialized.assert_called_once_with({})


def test_start_server_with_indexing_timing_out_hands_the_timeout_on() -> None:
    server = _constructed_ts_server()

    handle_timeout = _started(server, indexing_completes=False)

    handle_timeout.assert_called_once_with(0.0)


def test_work_done_progress_create_begins_the_token() -> None:
    server = _constructed_ts_server()
    _started(server, indexing_completes=True)

    assert _handler(server, "window/workDoneProgress/create")({"token": "w"}) == {}

    assert server._active_progress_tokens == {"w"}
    assert not server._indexing_complete.is_set()


def test_progress_handler_begins_reports_and_ends_a_token() -> None:
    server = _constructed_ts_server()
    _started(server, indexing_completes=True)
    progress = _handler(server, "$/progress")

    progress({"token": "p", "value": {"kind": "begin", "title": "loading"}})
    progress({"token": "p", "value": {"kind": "report", "percentage": 50}})
    progress({"token": "p", "value": {"kind": "report", "message": "files"}})
    assert server._active_progress_tokens == {"p"}

    progress({"token": "p", "value": {"kind": "end"}})
    assert server._active_progress_tokens == set()
    assert server._indexing_complete.is_set()


def test_progress_handler_ignores_an_unknown_kind() -> None:
    server = _constructed_ts_server()
    _started(server, indexing_completes=True)

    _handler(server, "$/progress")({"token": "p"})

    assert server._active_progress_tokens == set()
    assert server._indexing_complete.is_set()


def test_a_progress_end_with_another_token_running_leaves_indexing_incomplete() -> None:
    server = _constructed_ts_server()
    server._on_progress_begin("a")
    server._on_progress_begin("b")

    server._on_progress_end("a")

    assert server._active_progress_tokens == {"b"}
    assert not server._indexing_complete.is_set()
    assert server.describe_indexing_state() == "complete=False, active_progress_tokens=b"


def test_describe_indexing_state_with_no_token_running() -> None:
    assert _constructed_ts_server().describe_indexing_state() == "complete=True, active_progress_tokens=<none>"


def test_additional_workspace_indexing_completing_proceeds() -> None:
    server = _constructed_ts_server()
    with (
        patch.object(TypeScriptLanguageServer, "_get_indexing_timeout", return_value=1.0),
        patch.object(TypeScriptLanguageServer, "_get_indexing_start_grace", return_value=0.0),
        patch.object(TypeScriptLanguageServer, "_wait_for_indexing_start_or_completion", return_value=True) as wait,
    ):
        server._wait_for_additional_workspace_indexing()

    wait.assert_called_once_with(timeout=1.0, start_grace=0.0)


def test_additional_workspace_indexing_timing_out_proceeds_with_the_state_described() -> None:
    server = _constructed_ts_server()
    with (
        patch.object(TypeScriptLanguageServer, "_get_indexing_timeout", return_value=1.0),
        patch.object(TypeScriptLanguageServer, "_get_indexing_start_grace", return_value=0.0),
        patch.object(TypeScriptLanguageServer, "_wait_for_indexing_start_or_completion", return_value=False),
        patch.object(TypeScriptLanguageServer, "describe_indexing_state", return_value="state") as describe,
    ):
        server._wait_for_additional_workspace_indexing()

    describe.assert_called_once_with()

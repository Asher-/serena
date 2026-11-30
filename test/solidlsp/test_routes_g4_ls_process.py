"""
Routes of the language server interface no other test runs: a response and an error response written by the owner, a
pending request a cancellation finds already taken, a request posted after the owner ended failing at once or finding
itself already answered, and a stdio server that keeps no state, saves nothing, or has no stdin to write to.
"""

import logging
from collections.abc import Iterator
from typing import Any

import pytest

from solidlsp.ls_config import LanguageServerId
from solidlsp.ls_process import (
    LanguageServerInterface,
    LanguageServerTerminatedException,
    ProcessLaunchInfo,
    Request,
    StdioLanguageServer,
)
from solidlsp.lsp_protocol_handler.lsp_types import ErrorCodes
from solidlsp.lsp_protocol_handler.server import LSPError


class _RecordingServer(LanguageServerInterface):
    """An interface whose writes are recorded rather than sent to a server."""

    def __init__(self) -> None:
        super().__init__(LanguageServerId.PYTHON, lambda _line: logging.INFO)
        self.payloads: list[dict] = []

    def is_running(self) -> bool:
        return True

    def _start(self) -> None:
        pass

    def _stop(self, timeout: float) -> None:
        pass

    def _send_payload(self, payload: dict) -> None:
        self.payloads.append(payload)


class _Taken(dict):
    """Pending requests another thread took between their listing and their pop."""

    def pop(self, key: Any, default: Any = None) -> Any:
        return default


class _States:
    def __init__(self) -> None:
        self.saved: list[Any] = []

    def save(self, state: Any) -> None:
        self.saved.append(state)


@pytest.fixture
def server() -> Iterator[_RecordingServer]:
    made = _RecordingServer()
    yield made
    made._end_owner()


def _stdio() -> StdioLanguageServer:
    return StdioLanguageServer(ProcessLaunchInfo(cmd="true"), LanguageServerId.PYTHON, lambda _line: logging.INFO)


def test_a_response_is_written_by_the_owner(server: _RecordingServer) -> None:
    server.send_response(3, {"answer": 1})
    server._owner.run(lambda: None)
    assert server.payloads == [{"jsonrpc": "2.0", "id": 3, "result": {"answer": 1}}]


def test_an_error_response_is_written_by_the_owner(server: _RecordingServer) -> None:
    server.send_error_response(4, LSPError(ErrorCodes.InternalError, "broken"))
    server._owner.run(lambda: None)
    assert server.payloads[0]["id"] == 4
    assert server.payloads[0]["error"]["message"] == "broken"


def test_a_cancellation_passes_over_a_request_already_taken(server: _RecordingServer) -> None:
    request = Request(request_id=1, method="m")
    server._pending_requests = _Taken({1: request})
    server._cancel_pending_requests(LanguageServerTerminatedException("stopped", LanguageServerId.PYTHON))
    assert request._result_queue.empty()


def test_a_request_posted_after_the_owner_ended_fails_unsent(server: _RecordingServer) -> None:
    request = Request(request_id=5, method="m")
    server._pending_requests[5] = request
    server._owner.run(lambda: setattr(server, "_owner_ended", True))
    server._post_request(5, request, "m", None)
    result = request.get_result(timeout=1.0)
    assert isinstance(result.error, LanguageServerTerminatedException)
    assert server.payloads == []
    assert 5 not in server._pending_requests


def test_a_request_answered_before_the_owner_reached_it_is_left_answered(server: _RecordingServer) -> None:
    request = Request(request_id=6, method="m")
    server._owner.run(lambda: setattr(server, "_owner_ended", True))
    server._post_request(6, request, "m", None)
    server._owner.run(lambda: None)
    assert request._result_queue.empty()
    assert server.payloads == []


def test_a_stdio_server_without_state_keeps_no_initialize_result() -> None:
    stdio, states = _stdio(), _States()
    stdio._states = states  # type: ignore[assignment]
    stdio._keep_initialize_result({"capabilities": {}})
    assert stdio._state is None
    assert states.saved == []


def test_a_stdio_server_without_state_saves_nothing() -> None:
    stdio, states = _stdio(), _States()
    stdio._states = states  # type: ignore[assignment]
    stdio._save_state()
    assert states.saved == []


def test_a_stdio_server_without_a_process_writes_nothing() -> None:
    traced: list[Any] = []
    stdio = StdioLanguageServer(
        ProcessLaunchInfo(cmd="true"), LanguageServerId.PYTHON, lambda _line: logging.INFO, logger=lambda *a: traced.append(a)
    )
    stdio._send_payload({"jsonrpc": "2.0", "method": "exit"})
    assert traced == []

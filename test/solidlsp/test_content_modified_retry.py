"""Unit tests: ``LanguageServerInterface.send_request`` retries LSP ``ContentModified`` errors.

Per the LSP spec, ``ContentModified`` (-32801) means the server discarded a stale, in-flight
computation because the workspace changed underneath it, not that the request itself is
invalid -- clients are expected to retry. This is what caused issue #1724 (flaky
``test_find_symbol[rust_add_function]`` on windows-latest): rust-analyzer returns
``ContentModified`` for cancelled hover requests, and Serena surfaced it as a hard error.

Retrying is only spec-compliant for methods the client actually declared, via
``general.staleRequestSupport.retryOnContentModified`` in its InitializeParams, that it will
retry -- so ``send_request`` only retries methods registered with it through
``set_content_modified_retry_methods`` (see ``SolidLanguageServer._create_initialize_params``).

No language markers: these use a local test double and run in catch-all.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from solidlsp import ls_process
from solidlsp.language_servers.erlang_language_server import ErlangLanguageServer
from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.ls_process import LanguageServerInterface, LanguageServerTerminatedException, Request
from solidlsp.lsp_protocol_handler.lsp_types import LSPErrorCodes
from solidlsp.lsp_protocol_handler.server import LSPError
from solidlsp.settings import SolidLSPSettings


class _NoSleepTime:
    """The time module as ls_process sees it, except that a sleep fails: a retry is driven by the response, never a timer."""

    def __getattr__(self, name: str) -> object:
        return getattr(time, name)

    @staticmethod
    def sleep(_seconds: float) -> None:
        raise AssertionError("ls_process slept on the request path")


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """ls_process's retry may not sleep; an Erlang server's start settling elsewhere is not waited out in these tests."""
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(ls_process, "time", _NoSleepTime())


_made: list[_ScriptedServer | ErlangLanguageServer] = []
"""the scripted servers and language servers the running test made, each stopped, last made first, as the test ends;
a language server's own stop stops its scripted server and ends the registry of its open files"""


@pytest.fixture(autouse=True)
def _stop_scripted_servers() -> Iterator[None]:
    yield
    while _made:
        _made.pop().stop()


class _ScriptedServer(LanguageServerInterface):
    """Test double that answers each request synchronously from a scripted list of results,
    without a real language server process. Its stop ends its owner, as a real server's does.
    """

    def __init__(self, results: list[Request.Result], retry_methods: tuple[str, ...] = ("textDocument/hover",)) -> None:
        super().__init__(LanguageServerId.PYTHON, lambda _line: logging.INFO)
        _made.append(self)
        self._results = list(results)
        self.sent_payload_count = 0
        self.set_content_modified_retry_methods(retry_methods)

    def is_running(self) -> bool:
        return True

    def _start(self) -> None:
        pass

    def _stop(self, timeout: float) -> None:
        self._end_owner()

    def _send_payload(self, payload: dict) -> None:
        self.sent_payload_count += 1
        request = self._pending_requests[payload["id"]]
        result = self._results.pop(0)
        if result.is_error():
            request.on_error(result.error)
        else:
            request.on_result(result.payload)


def _content_modified() -> Request.Result:
    return Request.Result(error=LSPError(LSPErrorCodes.ContentModified, "content modified"))


def test_content_modified_is_retried_until_success() -> None:
    server = _ScriptedServer([_content_modified(), _content_modified(), Request.Result(payload={"contents": "ok"})])
    assert server.send_request("textDocument/hover") == {"contents": "ok"}
    assert server.sent_payload_count == 3


def test_content_modified_gives_up_after_max_attempts() -> None:
    max_attempts = ls_process._CONTENT_MODIFIED_MAX_ATTEMPTS
    server = _ScriptedServer([_content_modified() for _ in range(max_attempts)])
    with pytest.raises(SolidLSPException):
        server.send_request("textDocument/hover")
    assert server.sent_payload_count == max_attempts


def test_content_modified_respects_configured_attempt_limit() -> None:
    server = _ScriptedServer([_content_modified() for _ in range(5)])
    server.set_content_modified_max_attempts(5)
    with pytest.raises(SolidLSPException):
        server.send_request("textDocument/hover")
    assert server.sent_payload_count == 5


def test_other_lsp_errors_are_not_retried() -> None:
    server = _ScriptedServer([Request.Result(error=LSPError(LSPErrorCodes.RequestFailed, "boom"))])
    with pytest.raises(SolidLSPException):
        server.send_request("textDocument/hover")
    assert server.sent_payload_count == 1


def test_request_cancelled_is_not_retried() -> None:
    """-32800 is client-initiated cancellation per the LSP spec, so it must not be retried here."""
    server = _ScriptedServer([Request.Result(error=LSPError(LSPErrorCodes.RequestCancelled, "cancelled"))])
    with pytest.raises(SolidLSPException):
        server.send_request("textDocument/hover")
    assert server.sent_payload_count == 1


def test_content_modified_is_not_retried_for_undeclared_method() -> None:
    """Retrying is a promise to the server about which methods will be reissued (per
    ``general.staleRequestSupport.retryOnContentModified``); a method that was never registered
    via ``set_content_modified_retry_methods`` must not be retried, even on ContentModified.
    This also covers non-idempotent requests like ``workspace/executeCommand``, which no server
    declaration should ever include.
    """
    server = _ScriptedServer([_content_modified()], retry_methods=("textDocument/hover",))
    with pytest.raises(SolidLSPException):
        server.send_request("workspace/executeCommand")
    assert server.sent_payload_count == 1


def test_content_modified_retry_methods_default_to_empty() -> None:
    """A server that never calls `set_content_modified_retry_methods` must not retry anything."""
    server = _ScriptedServer([_content_modified()], retry_methods=())
    with pytest.raises(SolidLSPException):
        server.send_request("textDocument/hover")
    assert server.sent_payload_count == 1


class _InitializingScriptedServer(_ScriptedServer):
    """Scripted transport that accepts initialization notifications."""

    def _send_payload(self, payload: dict) -> None:
        if "id" in payload:
            super()._send_payload(payload)


_ELP_RETRIED_READS = [
    "textDocument/documentSymbol",
    "textDocument/definition",
    "textDocument/references",
    "textDocument/hover",
    "workspace/symbol",
]
"""the reads the Erlang language server tells ELP it resends on ContentModified"""

_ELP_LOAD_SIGNALS = {
    "status": (
        lambda server: _deliver(server, "elp/status", {"status": "Loading"}),
        lambda server: _deliver(server, "elp/status", {"status": "Running"}),
    ),
    "loading bar": (lambda server: _progress(server, "begin", title="Reloading source files"), lambda server: _progress(server, "end")),
}
"""per way ELP reports a load: the signal that it loads and the signal that it runs again"""


@pytest.mark.parametrize("method", _ELP_RETRIED_READS)
def test_erlang_read_request_waits_while_elp_is_loading_until_elp_reports_it_is_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    """
    ELP answers ContentModified until it is running, with stretches in which it reports no work-done progress; once ELP's
    elp/status says Loading, the read is resent only when it says Running (crates/elp/src/server.rs:658-667, 1606-1610 at
    ELP 2026-08-10).
    """
    server, answered, read = _loading_elp(tmp_path, monkeypatch, method, _ELP_LOAD_SIGNALS["status"][0])
    read.join(timeout=0.2)
    assert read.is_alive(), "the read was resent while ELP was still loading"

    _deliver(server, "elp/status", {"status": "Running"})
    read.join(timeout=1.0)

    assert read.outcome == [[]]
    assert server.sent_payload_count == 3


def test_erlang_read_request_waits_for_the_end_of_an_older_elps_loading_bar(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An ELP that sends no elp/status ends its load with the end of its "Loading source files" progress bar."""
    server, answered, read = _loading_elp(tmp_path, monkeypatch, "textDocument/hover", _ELP_LOAD_SIGNALS["loading bar"][0])
    read.join(timeout=0.2)
    assert read.is_alive(), "the read was resent while ELP was still loading"

    _progress(server, "end")
    read.join(timeout=1.0)

    assert read.outcome == [[]]


@pytest.mark.parametrize("reload", sorted(_ELP_LOAD_SIGNALS))
def test_an_erlang_read_during_a_reload_after_elp_ran_waits_until_elp_runs_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reload: str
) -> None:
    """ELP loads again after it has run (a "Reloading source files" bar or elp/status Loading); a read then waits too."""
    loads_again, runs_again = _ELP_LOAD_SIGNALS[reload]
    server, answered = _scripted_elp(monkeypatch, [_content_modified(), Request.Result(payload=[])])
    language_server = _start_erlang_language_server(tmp_path, monkeypatch, server)
    # ELP ran, said so twice, then began loading again
    _deliver(server, "elp/status", {"status": "Running"})
    _deliver(server, "elp/status", {"status": "Running"})
    loads_again(server)
    read = _Read(language_server.server, "textDocument/hover")
    read.start()
    assert answered.wait(timeout=1.0)
    read.join(timeout=0.2)
    assert read.is_alive(), "the read was resent while ELP was reloading"

    runs_again(server)
    read.join(timeout=1.0)
    assert read.outcome == [[]]


def test_a_progress_that_is_no_loading_bar_neither_begins_nor_ends_elps_load(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Only ELP's loading bar begins or ends its load: other work-done progress leaves the load as it was."""
    server, answered = _scripted_elp(monkeypatch, [_content_modified(), Request.Result(payload=[])])
    language_server = _start_erlang_language_server(tmp_path, monkeypatch, server)
    _deliver(server, "elp/status", {"status": "Running"})
    server._notification_handler({"method": "$/progress", "params": {"token": "i", "value": {"kind": "begin", "title": "Indexing"}}})
    server._notification_handler({"method": "$/progress", "params": {"token": "i", "value": {"kind": "end"}}})
    _progress(server, "end")  # the end of a bar that was never a loading bar
    read = _Read(language_server.server, "textDocument/hover")
    read.start()
    read.join(timeout=1.0)

    assert read.outcome == [[]], "a read waited on a load that progress other than the loading bar began"
    assert language_server._elp_load is None


def test_an_erlang_read_before_elp_begins_any_load_is_resent_at_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """ELP loads only once a file is opened; a read sent before any load has begun waits for nothing and gets ELP's answer."""
    server, answered = _scripted_elp(monkeypatch, [_content_modified(), Request.Result(payload=[])])
    language_server = _start_erlang_language_server(tmp_path, monkeypatch, server)
    assert language_server._elp_load is None, "the start began a load ELP has not begun"
    read = _Read(language_server.server, "workspace/symbol")
    read.start()
    read.join(timeout=1.0)

    assert not read.is_alive(), "a read waited on a load ELP never began"
    assert read.outcome == [[]]


def test_elps_shutting_down_ends_its_load_and_begins_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """elp/status ShuttingDown releases a read waiting on ELP's load, and leaves no load in flight for a later read."""
    server, answered, read = _loading_elp(tmp_path, monkeypatch, "textDocument/hover", _ELP_LOAD_SIGNALS["status"][0])
    read.join(timeout=0.2)
    assert read.is_alive(), "the read did not wait for ELP's load"
    language_server = _made[-1]
    assert isinstance(language_server, ErlangLanguageServer)

    _deliver(server, "elp/status", {"status": "ShuttingDown"})
    read.join(timeout=1.0)
    assert read.outcome == [[]], "ShuttingDown did not release the read waiting on ELP's load"
    assert language_server._elp_load is None

    _deliver(server, "elp/status", {"status": "ShuttingDown"})
    assert language_server._elp_load is None, "ShuttingDown began a load"
    _deliver(server, "elp/status", {"status": "Loading"})
    assert language_server._elp_load is not None, "a load after ShuttingDown did not begin"


def _first_open(language_server: ErlangLanguageServer) -> None:
    """Opens a file through the language server, which sends ELP the client's first didOpen."""
    Path(language_server.repository_root_path, "hello.erl").write_text("-module(hello).\n")
    with language_server.open_file("hello.erl"):
        pass


def _show_and_end_config_bar(server: LanguageServerInterface) -> None:
    """Delivers ELP's "ELP loading project config" progress bar, begun and then ended."""
    server._notification_handler(
        {"method": "$/progress", "params": {"token": "config", "value": {"kind": "begin", "title": "ELP loading project config"}}}
    )
    server._notification_handler({"method": "$/progress", "params": {"token": "config", "value": {"kind": "end"}}})


def _assert_still_waiting(read: "_Read", why: str) -> None:
    """Asserts that the read is still unanswered after a short join."""
    read.join(timeout=0.2)
    assert read.is_alive(), why


def test_a_read_between_the_end_of_elps_config_bar_and_its_loading_status_waits_until_elp_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    After the first didOpen ELP ends its "ELP loading project config" bar and only then, some 10 ms later, says Loading;
    a read it answers with ContentModified in between waits for the load the first didOpen began, and is resent after Running.
    """
    server, answered = _scripted_elp(monkeypatch, [_content_modified(), Request.Result(payload=[])])
    language_server = _start_erlang_language_server(tmp_path, monkeypatch, server)
    _first_open(language_server)
    _show_and_end_config_bar(server)
    read = _Read(language_server.server, "textDocument/documentSymbol")
    read.start()
    assert answered.wait(timeout=1.0)
    threading.Event().wait(0.01)
    _assert_still_waiting(read, "the read was resent before ELP said it was loading")
    _deliver(server, "elp/status", {"status": "Loading"})
    _assert_still_waiting(read, "the read was resent while ELP was loading")
    _deliver(server, "elp/status", {"status": "Running"})
    read.join(timeout=1.0)

    assert read.outcome == [[]]
    assert server.sent_payload_count == 3
    assert language_server._elp_load is None


@pytest.mark.parametrize("status", ["ShuttingDown", "Invalid"])
def test_a_first_open_answered_by_a_status_other_than_loading_ends_the_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    """Every elp/status but Loading ends the load the first didOpen began, so no read waits on it for ever."""
    server, answered = _scripted_elp(monkeypatch, [_content_modified(), Request.Result(payload=[])])
    language_server = _start_erlang_language_server(tmp_path, monkeypatch, server)
    _first_open(language_server)
    read = _Read(language_server.server, "textDocument/hover")
    read.start()
    assert answered.wait(timeout=1.0)
    read.join(timeout=0.2)
    assert read.is_alive(), "the read did not wait for the load the first didOpen began"

    _deliver(server, "elp/status", {"status": status})
    read.join(timeout=1.0)

    assert read.outcome == [[]], f"elp/status {status} did not end the first load"
    assert language_server._elp_load is None
    _first_open(language_server)
    assert language_server._elp_load is None, "a later didOpen began a load after ELP had reported its status"


def test_an_erlang_read_waiting_for_elps_load_fails_when_the_server_stops(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    server, answered, read = _loading_elp(
        tmp_path, monkeypatch, "textDocument/hover", _ELP_LOAD_SIGNALS["status"][0], answers=[_content_modified()]
    )
    read.join(timeout=0.2)
    assert read.is_alive(), "the read did not wait for ELP's load"

    server.stop()
    read.join(timeout=1.0)

    assert not read.is_alive(), "the read waited on a stopped server"
    assert len(read.outcome) == 1 and isinstance(read.outcome[0], SolidLSPException)


class _Read(threading.Thread):
    """A read sent to a language server on a thread of its own, whose outcome, a result or an exception, is kept."""

    def __init__(self, server: LanguageServerInterface, method: str) -> None:
        super().__init__()
        self._server = server
        self._method = method
        self.outcome: list[object] = []

    def run(self) -> None:
        try:
            self.outcome.append(self._server.send_request(self._method, {}))
        except Exception as e:
            self.outcome.append(e)


def _loading_elp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    loads: Callable[[LanguageServerInterface], None],
    answers: list[Request.Result] | None = None,
) -> tuple[_InitializingScriptedServer, threading.Event, _Read]:
    """
    :param loads: delivers the signal with which ELP begins to load, before the read is sent
    :return: a started ErlangLanguageServer's scripted ELP, which answers initialize and then the given answers (by
        default ContentModified, then an empty result); an event set once ELP has answered the read's first send; and that
        read, started
    """
    answers = [_content_modified(), Request.Result(payload=[])] if answers is None else answers
    server, answered = _scripted_elp(monkeypatch, answers)
    language_server = _start_erlang_language_server(tmp_path, monkeypatch, server)
    loads(server)
    read = _Read(language_server.server, method)
    read.start()
    assert answered.wait(timeout=1.0)
    return server, answered, read


def _scripted_elp(monkeypatch: pytest.MonkeyPatch, answers: list[Request.Result]) -> tuple[_InitializingScriptedServer, threading.Event]:
    """
    :return: a scripted ELP, which answers initialize and then ``answers``, and an event set once it has answered the
        first request after initialize
    """
    server = _InitializingScriptedServer([Request.Result(payload={"capabilities": {}}), *answers], retry_methods=())
    answered = threading.Event()
    send_payload = server._send_payload

    def answer(payload: dict) -> None:
        send_payload(payload)
        if server.sent_payload_count == 2:
            answered.set()

    monkeypatch.setattr(server, "_send_payload", answer)
    return server, answered


def _start_erlang_language_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, server: _InitializingScriptedServer
) -> ErlangLanguageServer:
    """:return: an ErlangLanguageServer over the scripted ELP ``server``, started, and stopped with the test"""
    monkeypatch.setattr(ErlangLanguageServer, "_check_erlang_installation", staticmethod(lambda: True))
    monkeypatch.setattr(ErlangLanguageServer, "_create_language_server_interface", lambda _self, _logging_fn: server)
    language_server = ErlangLanguageServer(
        LanguageServerConfig(LanguageServerId.ERLANG),
        str(tmp_path),
        SolidLSPSettings(solidlsp_dir=str(tmp_path / "solidlsp"), project_data_path=str(tmp_path / "project-data")),
    )
    language_server.start()
    _made.append(language_server)
    return language_server


def _deliver(server: LanguageServerInterface, method: str, params: dict) -> None:
    """Delivers a notification from the server, as its reader does."""
    server._notification_handler({"method": method, "params": params})


def _progress(server: LanguageServerInterface, kind: str, title: str | None = None) -> None:
    """Delivers a work-done ``$/progress`` notification of the given kind (and title) from the server, as its reader does."""
    value = {"kind": kind} if title is None else {"kind": kind, "title": title}
    server._notification_handler({"method": "$/progress", "params": {"token": "load", "value": value}})


def test_an_end_of_work_before_its_begin_leaves_no_work_in_flight() -> None:
    server = _ScriptedServer([_content_modified(), Request.Result(payload={"contents": "ok"})])
    server.end_work("late")
    server.end_work("never begun")
    server.begin_work("late")

    assert server.send_request("textDocument/hover") == {"contents": "ok"}
    assert server.sent_payload_count == 2


class _LoadingServer(_ScriptedServer):
    """A scripted server that reports when it has sent its first answer, and records whether a resend followed the load's end."""

    def __init__(self, results: list[Request.Result]) -> None:
        super().__init__(results)
        self.first_answered = threading.Event()
        self.load_ended = threading.Event()
        self.resent_after_load_ended: list[bool] = []

    def _send_payload(self, payload: dict) -> None:
        if self.sent_payload_count > 0:
            self.resent_after_load_ended.append(self.load_ended.is_set())
        super()._send_payload(payload)
        self.first_answered.set()


def _request_in_thread(server: LanguageServerInterface) -> tuple[threading.Thread, list[object]]:
    """:return: a thread sending a hover request, and the list its outcome, a result or an exception, is appended to"""
    outcome: list[object] = []

    def send() -> None:
        try:
            outcome.append(server.send_request("textDocument/hover"))
        except Exception as e:
            outcome.append(e)

    thread = threading.Thread(target=send)
    thread.start()
    return thread, outcome


def test_content_modified_while_the_server_reports_work_in_progress_is_resent_after_that_work_ends() -> None:
    server = _LoadingServer([_content_modified(), Request.Result(payload={"contents": "ok"})])
    _progress(server, "begin")
    thread, outcome = _request_in_thread(server)
    assert server.first_answered.wait(timeout=1.0)
    # a request resent at once would end here with the scripted result; one that waits for the work stays blocked
    thread.join(timeout=0.2)
    assert thread.is_alive(), "the request was resent while the server's work was still in progress"

    server.load_ended.set()
    _progress(server, "end")
    thread.join(timeout=1.0)

    assert not thread.is_alive()
    assert outcome == [{"contents": "ok"}]
    assert server.resent_after_load_ended == [True]


def test_a_request_waiting_for_the_servers_work_to_end_fails_when_the_server_stops() -> None:
    server = _LoadingServer([_content_modified()])
    _progress(server, "begin")
    thread, outcome = _request_in_thread(server)
    assert server.first_answered.wait(timeout=1.0)
    thread.join(timeout=0.2)
    assert thread.is_alive(), "the request did not wait for the server's work in progress"

    server.stop()
    thread.join(timeout=1.0)

    assert not thread.is_alive(), "the request waited on a stopped server"
    assert len(outcome) == 1 and isinstance(outcome[0], SolidLSPException)
    assert isinstance(outcome[0].__cause__, LanguageServerTerminatedException)
    assert server.sent_payload_count == 1


def test_a_progress_report_or_a_malformed_progress_leaves_no_work_in_flight() -> None:
    server = _ScriptedServer([_content_modified(), Request.Result(payload={"contents": "ok"})])
    _progress(server, "report")
    server._notification_handler({"method": "$/progress", "params": None})

    assert server.send_request("textDocument/hover") == {"contents": "ok"}
    assert server.sent_payload_count == 2


def test_a_server_started_again_after_its_stop_serves_requests_on_a_fresh_owner_and_forgets_its_old_work() -> None:
    server = _ScriptedServer([Request.Result(payload={"contents": "first"}), Request.Result(payload={"contents": "again"})])
    server.start()
    first_owner = server._owner
    assert server.send_request("textDocument/hover") == {"contents": "first"}
    server.begin_work("left over")
    server.stop()

    server.start()

    assert server._owner is not first_owner
    assert server.send_request("textDocument/hover") == {"contents": "again"}
    assert not server._work_in_progress


def test_an_erlang_language_server_is_refused_where_erlang_is_not_installed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ErlangLanguageServer, "_check_erlang_installation", staticmethod(lambda: False))

    with pytest.raises(RuntimeError, match="Erlang/OTP not found"):
        ErlangLanguageServer(
            LanguageServerConfig(LanguageServerId.ERLANG),
            str(tmp_path),
            SolidLSPSettings(solidlsp_dir=str(tmp_path / "solidlsp"), project_data_path=str(tmp_path / "project-data")),
        )

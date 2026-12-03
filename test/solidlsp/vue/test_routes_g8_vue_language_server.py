# SPDX-License-Identifier: MIT
"""The Vue language server's construction, start, TypeScript indexing wait and stop, exercised without processes."""

import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import cast
from unittest.mock import Mock, patch

import pytest

from solidlsp.language_servers.typescript_language_server import TypeScriptLanguageServer
from solidlsp.language_servers.vue_language_server import VueLanguageServer
from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.settings import SolidLSPSettings


def _make_server(tmp_path: Path) -> VueLanguageServer:
    settings = SolidLSPSettings(
        solidlsp_dir=str(tmp_path / "global"),
        project_data_path=str(tmp_path / "project"),
        ls_specific_settings={LanguageServerId.VUE: {}},
    )
    dependencies = ("vue-ls", "/tsdk", "ts-ls")
    with (
        patch.object(VueLanguageServer, "_setup_runtime_dependencies", return_value=dependencies),
        patch.object(VueLanguageServer, "_create_language_server_interface", return_value=Mock()),
    ):
        return VueLanguageServer(LanguageServerConfig(ls_id=LanguageServerId.VUE), str(tmp_path), settings)


@pytest.fixture
def server(tmp_path: Path) -> Iterator[VueLanguageServer]:
    made = _make_server(tmp_path)
    yield made
    made.stop()


def test_a_constructed_server_holds_its_dependencies_and_no_warm_up(tmp_path: Path) -> None:
    server = _make_server(tmp_path)
    try:
        assert server.tsdk_path == "/tsdk"
        assert server._ts_ls_cmd == "ts-ls"
        assert Path(server._vue_ls_dir).name == "vue-lsp"
        # no warm-up has begun, so a request finds the server not started
        with pytest.raises(SolidLSPException, match="not started"):
            server.request_text_document_diagnostics("App.vue")
    finally:
        server.stop()


@contextmanager
def _processes_replaced(
    server: VueLanguageServer, warm_up: Mock, start_typescript_server: Callable[[], None] | None = None
) -> Iterator[Mock]:
    """
    Replaces the server's processes, so that its initialize is answered and the start of its TypeScript server runs
    ``start_typescript_server``, and runs ``warm_up`` in place of the real warm-up.

    :return: the replaced start of the TypeScript server
    """
    cast(Mock, server.server).send.initialize.return_value = {"capabilities": {"textDocumentSync": 2}}
    with (
        patch.object(VueLanguageServer, "_start_typescript_server", side_effect=start_typescript_server) as start_ts,
        patch.object(VueLanguageServer, "_create_initialize_params", return_value={}),
        patch.object(VueLanguageServer, "_run_ls_operational_warm_up", warm_up),
    ):
        yield start_ts


def _start(server: VueLanguageServer, ready_signalled: bool, warm_up: Mock) -> Mock:
    """
    Starts the server with its processes replaced, the given warm-up run in place of the real one, and makes a request.

    :return: the server's ready signal
    """
    ts_server = Mock()

    def start_typescript_server() -> None:
        server._ts_server = ts_server

    server_ready = Mock()
    server_ready.wait.return_value = ready_signalled
    server.server_ready = server_ready
    with _processes_replaced(server, warm_up, start_typescript_server) as start_ts:
        server._start_server()
        server.server_started = True
        # a request is answered by the companion server once the warm-up the start began has ended
        diagnostics = server.request_text_document_diagnostics("App.vue")
    assert diagnostics is ts_server.request_text_document_diagnostics.return_value
    start_ts.assert_called_once_with()
    server.server.notify.initialized.assert_called_once_with({})
    return server_ready


def test_a_start_with_a_ready_signal_begins_the_first_warm_up(server: VueLanguageServer) -> None:
    warm_up = Mock()
    server_ready = _start(server, True, warm_up)
    server_ready.set.assert_not_called()
    warm_up.assert_called_once_with()


def test_a_start_without_a_ready_signal_marks_the_server_ready_and_begins_the_first_warm_up(server: VueLanguageServer) -> None:
    warm_up = Mock()
    server_ready = _start(server, False, warm_up)
    server_ready.set.assert_called_once_with()
    warm_up.assert_called_once_with()


@pytest.mark.parametrize("signalled", [True, False])
def test_the_indexing_wait_waits_on_the_companion_progress(server: VueLanguageServer, signalled: bool) -> None:
    ts_server = Mock()
    ts_server._wait_for_indexing_start_or_completion.return_value = signalled
    server._ts_server = ts_server
    server._wait_for_ts_indexing_complete()
    timeout = TypeScriptLanguageServer.INDEXING_PROGRESS_TIMEOUT
    ts_server._wait_for_indexing_start_or_completion.assert_called_once_with(timeout=timeout)
    server._ts_server = None


def test_a_stop_lets_the_running_warm_up_end_first(server: VueLanguageServer) -> None:
    release, ended = threading.Event(), threading.Event()

    def held_warm_up() -> None:
        # the warm-up runs until the timer lets it end
        release.wait()
        ended.set()

    server.server_ready.set()
    with _processes_replaced(server, Mock(side_effect=held_warm_up)):
        server._start_server()
        server.server_started = True
        timer = threading.Timer(0.05, release.set)
        timer.start()
        server.stop()
    assert ended.is_set()
    assert not server.server_started
    # the stopped server answers no request
    with pytest.raises(SolidLSPException, match="not started"):
        server.request_text_document_diagnostics("App.vue")


def test_a_stop_without_a_warm_up_stops_the_server(server: VueLanguageServer) -> None:
    server.stop()
    server.server.stop.assert_called_once()
    assert not server.server_started
    with pytest.raises(SolidLSPException, match="not started"):
        server.request_text_document_diagnostics("App.vue")

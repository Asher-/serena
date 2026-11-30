# SPDX-License-Identifier: MIT
"""The Vue language server's construction, start, TypeScript indexing wait and stop, exercised without processes."""

import threading
from collections.abc import Iterator
from concurrent.futures import Future
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from solidlsp.language_servers.typescript_language_server import TypeScriptLanguageServer
from solidlsp.language_servers.vue_language_server import VueLanguageServer
from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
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
        assert server._ts_server is None
        assert not server._ls_operational_ready_event.is_set()
        assert server._ls_operational_attempts == {}
        assert server._ls_operational_attempt == 0
    finally:
        server.stop()


def _start(server: VueLanguageServer, ready_signalled: bool) -> tuple[Mock, Mock]:
    server.server.send.initialize.return_value = {"capabilities": {"textDocumentSync": 2}}
    server_ready = Mock()
    server_ready.wait.return_value = ready_signalled
    server.server_ready = server_ready
    server._ls_operational_attempts = {7: Future()}
    with (
        patch.object(VueLanguageServer, "_start_typescript_server") as start_ts,
        patch.object(VueLanguageServer, "_create_initialize_params", return_value={}),
        patch.object(VueLanguageServer, "_begin_ls_operational_warm_up") as begin,
    ):
        server._start_server()
    start_ts.assert_called_once_with()
    server.server.notify.initialized.assert_called_once_with({})
    assert server._ls_operational_attempts == {}
    return server_ready, begin


def test_a_start_with_a_ready_signal_begins_the_first_warm_up(server: VueLanguageServer) -> None:
    server_ready, begin = _start(server, ready_signalled=True)
    server_ready.set.assert_not_called()
    begin.assert_called_once_with(0)


def test_a_start_without_a_ready_signal_marks_the_server_ready_and_begins_the_first_warm_up(server: VueLanguageServer) -> None:
    server_ready, begin = _start(server, ready_signalled=False)
    server_ready.set.assert_called_once_with()
    begin.assert_called_once_with(0)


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
    settled: Future[None] = Future()
    server._ls_operational_attempts = {0: settled}
    server._ls_operational_ready_event.set()
    timer = threading.Timer(0.05, settled.set_result, args=(None,))
    timer.start()
    server.stop()
    assert settled.done()
    assert not server._ls_operational_ready_event.is_set()
    assert server._ls_operational_attempts == {}
    assert not server.server_started


def test_a_stop_without_a_warm_up_stops_the_server(server: VueLanguageServer) -> None:
    server.stop()
    server.server.stop.assert_called_once()
    assert server._ls_operational_attempts == {}
    assert not server.server_started

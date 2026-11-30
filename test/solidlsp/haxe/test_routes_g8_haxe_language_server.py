"""Route tests for HaxeLanguageServer construction, startup and its progress and diagnostics handlers, over a stand-in process."""

import logging
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast
from unittest.mock import Mock, patch

import pytest

from solidlsp.language_servers.haxe_language_server import HaxeLanguageServer
from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
from solidlsp.settings import SolidLSPSettings

_made: list[HaxeLanguageServer] = []
"""the servers the running test made, each stopped as the test ends"""


@pytest.fixture(autouse=True)
def _stop_servers() -> Iterator[None]:
    yield
    while _made:
        _made.pop().stop()


def _make_server(tmp_path: Path, custom: dict[str, Any] | None = None) -> HaxeLanguageServer:
    settings = SolidLSPSettings(
        solidlsp_dir=str(tmp_path / "global"),
        project_data_path=str(tmp_path / "project"),
        ls_specific_settings={LanguageServerId.HAXE: custom or {}},
    )
    with patch.object(HaxeLanguageServer, "_create_language_server_interface", return_value=Mock()):
        server = HaxeLanguageServer(LanguageServerConfig(ls_id=LanguageServerId.HAXE), str(tmp_path), settings)
    _made.append(server)
    return server


def _start(server: HaxeLanguageServer, ready: bool) -> dict[str, Any]:
    """Runs _start_server over a stand-in readiness event and returns the registered handlers."""
    handlers: dict[str, Any] = {}
    interface = cast(Any, server.server)
    interface.on_notification.side_effect = handlers.__setitem__
    interface.on_request.side_effect = handlers.__setitem__
    cast(Any, server)._server_ready = Mock(**{"wait.return_value": ready})
    with patch.object(HaxeLanguageServer, "_create_initialize_params", return_value={}):
        server._start_server()
    return handlers


def _settings_sent(server: HaxeLanguageServer) -> dict[str, Any]:
    return cast(Any, server.server).notify.workspace_did_change_configuration.call_args.args[0]


def test_constructed_server_is_ready_with_no_progress(tmp_path: Path) -> None:
    server = _make_server(tmp_path)

    assert server._server_ready.is_set()
    assert server._active_progress_tokens == set()


def test_configured_haxe_path_is_sent_and_compilation_completes(tmp_path: Path, caplog: Any) -> None:
    server = _make_server(tmp_path, {"haxePath": "/opt/haxe"})
    with caplog.at_level(logging.INFO):
        _start(server, ready=True)

    assert _settings_sent(server) == {"settings": {"haxePath": "/opt/haxe"}}
    assert "compilation completed, server ready" in caplog.text


def test_no_haxe_path_sends_empty_settings_and_timeout_warns(tmp_path: Path, caplog: Any) -> None:
    server = _make_server(tmp_path)
    with caplog.at_level(logging.WARNING):
        _start(server, ready=False)

    assert _settings_sent(server) == {"settings": {}}
    assert "did not signal compilation completion" in caplog.text


def _handlers(tmp_path: Path) -> tuple[HaxeLanguageServer, dict[str, Any]]:
    server = _make_server(tmp_path)
    handlers = _start(server, ready=True)
    cast(Any, server)._server_ready = threading.Event()
    return server, handlers


def test_work_done_progress_create_holds_readiness_for_its_token(tmp_path: Path) -> None:
    server, handlers = _handlers(tmp_path)
    server._server_ready.set()

    assert handlers["window/workDoneProgress/create"]({"token": 7}) == {}
    assert server._active_progress_tokens == {"7"}
    assert not server._server_ready.is_set()


def test_progress_kinds_track_tokens_until_the_last_ends(tmp_path: Path) -> None:
    server, handlers = _handlers(tmp_path)
    progress = handlers["$/progress"]

    progress({"token": "a", "value": {"kind": "begin", "title": "build"}})
    progress({"token": "b", "value": {"kind": "begin"}})
    progress({"token": "a", "value": {"kind": "report", "percentage": 50}})
    progress({"token": "a", "value": {"kind": "report", "message": "m"}})
    progress({"token": "a", "value": {"kind": "other"}})
    progress({"token": "a", "value": {"kind": "end"}})
    assert server._active_progress_tokens == {"b"} and not server._server_ready.is_set()
    progress({"token": "b", "value": {"kind": "end", "message": "done"}})

    assert server._server_ready.is_set()


def test_diagnostics_with_errors_and_no_progress_signal_ready(tmp_path: Path, caplog: Any) -> None:
    server, handlers = _handlers(tmp_path)
    with caplog.at_level(logging.WARNING):
        handlers["textDocument/publishDiagnostics"]({"uri": "file:///a.hx", "diagnostics": [{"severity": 1}]})

    assert "1 errors" in caplog.text
    assert server._server_ready.is_set()


def test_clean_diagnostics_defer_while_progress_is_active(tmp_path: Path, caplog: Any) -> None:
    server, handlers = _handlers(tmp_path)
    server._active_progress_tokens.add("a")
    with caplog.at_level(logging.INFO):
        handlers["textDocument/publishDiagnostics"]({"diagnostics": [{"severity": 2}]})

    assert "clean (1 total)" in caplog.text and "deferring" in caplog.text
    assert not server._server_ready.is_set()

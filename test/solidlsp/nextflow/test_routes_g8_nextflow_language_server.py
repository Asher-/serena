"""Route tests for NextflowLanguageServer construction, startup and its progress handlers, over a stand-in process."""

import logging
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast
from unittest.mock import Mock, patch

import pytest

from solidlsp.language_servers.nextflow_language_server import NextflowLanguageServer
from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
from solidlsp.settings import SolidLSPSettings

_CAPABILITIES = dict.fromkeys(
    (
        "textDocumentSync",
        "hoverProvider",
        "completionProvider",
        "definitionProvider",
        "referencesProvider",
        "documentSymbolProvider",
        "workspaceSymbolProvider",
    ),
    True,
)

_made: list[NextflowLanguageServer] = []
"""the servers the running test made, each stopped as the test ends"""


@pytest.fixture(autouse=True)
def _stop_servers() -> Iterator[None]:
    yield
    while _made:
        _made.pop().stop()


def _make_server(tmp_path: Path) -> NextflowLanguageServer:
    settings = SolidLSPSettings(solidlsp_dir=str(tmp_path / "global"), project_data_path=str(tmp_path / "project"))
    with patch.object(NextflowLanguageServer, "_create_language_server_interface", return_value=Mock()):
        server = NextflowLanguageServer(LanguageServerConfig(ls_id=LanguageServerId.NEXTFLOW), str(tmp_path), settings)
    _made.append(server)
    return server


def _start(server: NextflowLanguageServer, capabilities: dict[str, Any], ready: bool) -> dict[str, Any]:
    """Runs _start_server over a stand-in scan event and returns the registered handlers."""
    handlers: dict[str, Any] = {}
    interface = cast(Any, server.server)
    interface.on_notification.side_effect = handlers.__setitem__
    interface.on_request.side_effect = handlers.__setitem__
    interface.send.initialize.return_value = {"capabilities": capabilities}
    cast(Any, server)._scan_complete = Mock(**{"wait.return_value": ready})
    with patch.object(NextflowLanguageServer, "_create_initialize_params", return_value={}):
        server._start_server()
    return handlers


def test_constructed_server_has_no_scan_and_no_progress(tmp_path: Path) -> None:
    server = _make_server(tmp_path)

    assert not server._scan_complete.is_set()
    assert server._active_progress_tokens == set()
    assert server._workspace_scan_flushed is False


def test_completed_scan_reports_ready(tmp_path: Path, caplog: Any) -> None:
    server = _make_server(tmp_path)
    with caplog.at_level(logging.INFO):
        _start(server, _CAPABILITIES, ready=True)

    assert "Nextflow LS ready" in caplog.text
    cast(Any, server.server).notify.workspace_did_change_configuration.assert_called_once()


def test_scan_timeout_warns_and_proceeds(tmp_path: Path, caplog: Any) -> None:
    server = _make_server(tmp_path)
    with caplog.at_level(logging.WARNING):
        _start(server, _CAPABILITIES, ready=False)

    assert "did not signal scan completion" in caplog.text


def test_missing_capability_fails_before_initialized(tmp_path: Path) -> None:
    server = _make_server(tmp_path)
    with pytest.raises(AssertionError, match="hover"):
        _start(server, {"textDocumentSync": 1}, ready=True)

    cast(Any, server.server).notify.initialized.assert_not_called()


def _handlers(tmp_path: Path) -> tuple[NextflowLanguageServer, dict[str, Any]]:
    server = _make_server(tmp_path)
    handlers = _start(server, _CAPABILITIES, ready=True)
    cast(Any, server)._scan_complete = threading.Event()
    return server, handlers


def test_work_done_progress_create_holds_the_scan_for_its_token(tmp_path: Path) -> None:
    server, handlers = _handlers(tmp_path)
    server._scan_complete.set()

    assert handlers["window/workDoneProgress/create"]({"token": "initialize"}) == {}
    assert server._active_progress_tokens == {"initialize"}
    assert not server._scan_complete.is_set()


def test_progress_kinds_track_tokens_until_the_last_ends(tmp_path: Path) -> None:
    server, handlers = _handlers(tmp_path)
    progress = handlers["$/progress"]

    progress({"token": "a", "value": {"kind": "begin", "title": "scan"}})
    progress({"token": "b", "value": {"kind": "begin"}})
    progress({"token": "a", "value": {"kind": "report", "message": "m"}})
    progress({"token": "a", "value": {"kind": "other"}})
    progress({"token": "a", "value": {"kind": "end"}})
    assert server._active_progress_tokens == {"b"} and not server._scan_complete.is_set()
    progress({"token": "b", "value": {"kind": "end"}})

    assert server._scan_complete.is_set()

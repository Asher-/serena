"""Route tests for GleamLanguageServer construction, startup and its $/progress handler, over a stand-in process."""

import logging
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast
from unittest.mock import Mock, patch

import pytest

from solidlsp.language_servers.gleam_language_server import GleamLanguageServer
from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
from solidlsp.settings import SolidLSPSettings

_made: list[GleamLanguageServer] = []
"""the servers the running test made, each stopped as the test ends"""


@pytest.fixture(autouse=True)
def _stop_servers() -> Iterator[None]:
    yield
    while _made:
        _made.pop().stop()


def _make_server(tmp_path: Path) -> GleamLanguageServer:
    settings = SolidLSPSettings(solidlsp_dir=str(tmp_path / "global"), project_data_path=str(tmp_path / "project"))
    with patch.object(GleamLanguageServer, "_create_language_server_interface", return_value=Mock()):
        server = GleamLanguageServer(LanguageServerConfig(ls_id=LanguageServerId.GLEAM), str(tmp_path), settings)
    _made.append(server)
    return server


def _start(server: GleamLanguageServer, response: Any, first_seen: bool, idle: bool) -> dict[str, Any]:
    """Runs _start_server with no dependency download, stand-in readiness events, and returns the registered handlers."""
    handlers: dict[str, Any] = {}
    interface = cast(Any, server.server)
    interface.on_notification.side_effect = handlers.__setitem__
    interface.on_request.side_effect = handlers.__setitem__
    interface.send.initialize.return_value = response
    state = cast(Any, server)
    state._first_progress_seen = Mock(**{"wait.return_value": first_seen})
    state._idle = Mock(**{"wait.return_value": idle})
    with (
        patch.object(GleamLanguageServer, "_download_dependencies"),
        patch.object(GleamLanguageServer, "_create_initialize_params", return_value={}),
    ):
        server._start_server()
    return handlers


def test_constructed_server_starts_idle_with_no_progress(tmp_path: Path) -> None:
    server = _make_server(tmp_path)

    assert server._active_progress_tokens == set()
    assert server._idle.is_set()
    assert not server._first_progress_seen.is_set()


def test_no_progress_within_begin_timeout_assumes_ready(tmp_path: Path, caplog: Any) -> None:
    server = _make_server(tmp_path)
    with caplog.at_level(logging.INFO):
        _start(server, {"capabilities": {"hoverProvider": True}}, first_seen=False, idle=False)

    assert "assuming ready" in caplog.text
    cast(Any, server)._idle.wait.assert_not_called()


def test_progress_seen_then_idle_is_ready_without_warning(tmp_path: Path, caplog: Any) -> None:
    server = _make_server(tmp_path)
    with caplog.at_level(logging.WARNING):
        _start(server, None, first_seen=True, idle=True)

    assert "timed out" not in caplog.text
    cast(Any, server.server).notify.initialized.assert_called_once_with({})


def test_progress_never_idle_warns_and_proceeds(tmp_path: Path, caplog: Any) -> None:
    server = _make_server(tmp_path)
    with caplog.at_level(logging.WARNING):
        _start(server, {"capabilities": {}}, first_seen=True, idle=False)

    assert "timed out waiting for initial progress" in caplog.text


def _progress_handler(tmp_path: Path) -> tuple[GleamLanguageServer, Any]:
    server = _make_server(tmp_path)
    handler = _start(server, {}, first_seen=False, idle=True)["$/progress"]
    state = cast(Any, server)
    state._first_progress_seen = threading.Event()
    state._idle = threading.Event()
    state._idle.set()
    return server, handler


def test_progress_without_token_or_dict_value_is_ignored(tmp_path: Path) -> None:
    server, on_progress = _progress_handler(tmp_path)

    on_progress({"value": {"kind": "begin"}})
    on_progress({"token": "t", "value": "begin"})

    assert server._active_progress_tokens == set()
    assert server._idle.is_set()


def test_progress_begin_then_end_tracks_each_token_until_idle(tmp_path: Path) -> None:
    server, on_progress = _progress_handler(tmp_path)

    on_progress({"token": "a", "value": {"kind": "begin"}})
    on_progress({"token": "b", "value": {"kind": "begin"}})
    assert server._first_progress_seen.is_set() and not server._idle.is_set()
    on_progress({"token": "a", "value": {"kind": "report"}})
    on_progress({"token": "a", "value": {"kind": "end"}})
    assert server._active_progress_tokens == {"b"} and not server._idle.is_set()
    on_progress({"token": "b", "value": {"kind": "end"}})

    assert server._idle.is_set()

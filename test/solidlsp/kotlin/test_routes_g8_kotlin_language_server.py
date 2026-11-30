"""Route tests for KotlinLanguageServer construction, startup handlers and storage-claim release, over a stand-in process."""

import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast
from unittest.mock import Mock, patch

import pytest

from solidlsp.language_servers.kotlin_language_server import KotlinLanguageServer
from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
from solidlsp.settings import SolidLSPSettings

pytestmark = pytest.mark.kotlin

_CAPABILITIES = dict.fromkeys(
    (
        "textDocumentSync",
        "hoverProvider",
        "completionProvider",
        "signatureHelpProvider",
        "definitionProvider",
        "referencesProvider",
        "documentSymbolProvider",
        "workspaceSymbolProvider",
        "semanticTokensProvider",
    ),
    True,
)

_made: list[KotlinLanguageServer] = []
"""the servers the running test made, each stopped as the test ends"""


@pytest.fixture(autouse=True)
def _stop_servers() -> Iterator[None]:
    yield
    while _made:
        _made.pop().stop()


def _make_server(tmp_path: Path) -> KotlinLanguageServer:
    settings = SolidLSPSettings(
        solidlsp_dir=str(tmp_path / "global"),
        project_data_path=str(tmp_path / "project"),
        ls_specific_settings={LanguageServerId.KOTLIN: {}},
    )
    with patch.object(KotlinLanguageServer, "_create_language_server_interface", return_value=Mock()):
        server = KotlinLanguageServer(LanguageServerConfig(ls_id=LanguageServerId.KOTLIN), str(tmp_path), settings)
    _made.append(server)
    return server


def _start(server: KotlinLanguageServer, capabilities: dict[str, Any]) -> dict[str, Any]:
    """Runs _start_server over stand-in readiness events and returns the registered handlers."""
    handlers: dict[str, Any] = {}
    interface = cast(Any, server.server)
    interface.on_notification.side_effect = handlers.__setitem__
    interface.on_request.side_effect = handlers.__setitem__
    interface.send.initialize.return_value = {"capabilities": capabilities}
    state = cast(Any, server)
    state._indexing_complete = Mock(**{"wait.return_value": True})
    state._intellij_server_ready = Mock(**{"wait.return_value": True})
    with patch.object(KotlinLanguageServer, "_create_initialize_params", return_value={}):
        server._start_server()
    return handlers


def test_constructed_server_is_indexed_and_not_intellij_ready(tmp_path: Path) -> None:
    server = _make_server(tmp_path)

    assert server._indexing_complete.is_set()
    assert not server._intellij_server_ready.is_set()
    assert server._active_progress_tokens == set()


def test_missing_capability_fails_before_initialized(tmp_path: Path) -> None:
    server = _make_server(tmp_path)
    with pytest.raises(AssertionError, match="hover"):
        _start(server, {"textDocumentSync": 1})

    cast(Any, server.server).notify.initialized.assert_not_called()


def _handlers(tmp_path: Path) -> tuple[KotlinLanguageServer, dict[str, Any]]:
    server = _make_server(tmp_path)
    handlers = _start(server, _CAPABILITIES)
    cast(Any, server)._indexing_complete = threading.Event()
    return server, handlers


def test_work_done_progress_create_holds_indexing_for_its_token(tmp_path: Path) -> None:
    server, handlers = _handlers(tmp_path)
    server._indexing_complete.set()

    assert handlers["window/workDoneProgress/create"]({"token": 3}) == {}
    assert server._active_progress_tokens == {"3"}
    assert not server._indexing_complete.is_set()


def test_progress_kinds_track_tokens_until_the_last_ends(tmp_path: Path) -> None:
    server, handlers = _handlers(tmp_path)
    progress = handlers["$/progress"]

    progress({"token": "a", "value": {"kind": "begin", "title": "index"}})
    progress({"token": "b", "value": {"kind": "begin"}})
    progress({"token": "a", "value": {"kind": "report", "percentage": 10}})
    progress({"token": "a", "value": {"kind": "report", "message": "m"}})
    progress({"token": "a", "value": {"kind": "other"}})
    progress({"token": "a", "value": {"kind": "end"}})
    assert server._active_progress_tokens == {"b"} and not server._indexing_complete.is_set()
    progress({"token": "b", "value": {"kind": "end", "message": "done"}})

    assert server._indexing_complete.is_set()


def test_release_with_nothing_held_is_a_no_op(tmp_path: Path) -> None:
    provider = KotlinLanguageServer.DependencyProvider(SolidLSPSettings.CustomLSSettings({}), str(tmp_path), str(tmp_path / "cache"))
    provider.release_storage_lock()

    provider.release_storage_lock()

    assert provider._storage_claim is None and provider._is_fallback_storage_dir is False

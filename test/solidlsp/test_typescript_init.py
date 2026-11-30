"""
The state a TypeScriptLanguageServer starts with: no indexing expected, no progress running, no crash reported.

The base class's construction, which starts nothing of the server's own, is replaced so that no process or language server is needed.
"""

import threading
from unittest.mock import MagicMock, patch

from solidlsp.language_servers.typescript_language_server import TypeScriptLanguageServer
from solidlsp.ls import SolidLanguageServer


def _constructed_ts_server() -> TypeScriptLanguageServer:
    with patch.object(SolidLanguageServer, "__init__", lambda self, *args: None):
        return TypeScriptLanguageServer(MagicMock(), "/repo", MagicMock())


def test_indexing_progress_starts_with_no_indexing_expected_and_no_progress_running() -> None:
    server = object.__new__(TypeScriptLanguageServer)

    server._init_indexing_progress()

    assert server._active_progress_tokens == set()
    assert isinstance(server._indexing_complete, threading.Event) and server._indexing_complete.is_set()
    assert isinstance(server._indexing_began, threading.Event) and server._indexing_began.is_set()


def test_a_constructed_server_is_not_ready_has_no_crash_and_tracks_no_indexing() -> None:
    server = _constructed_ts_server()

    assert not server.server_ready.is_set()
    assert not server.initialize_searcher_command_available.is_set()
    assert server._published_diagnostics_timeout == 5.0
    assert server._crash_message is None
    assert server._active_progress_tokens == set()
    assert server._indexing_complete.is_set() and server._indexing_began.is_set()


def test_a_constructed_server_expecting_no_indexing_is_ready_at_once() -> None:
    server = _constructed_ts_server()

    assert server._wait_for_indexing_start_or_completion(timeout=1.0, start_grace=0.0) is True

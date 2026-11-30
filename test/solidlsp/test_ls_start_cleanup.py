from pathlib import Path
from unittest.mock import MagicMock

import pytest

from solidlsp.dependency_provider import LanguageServerDependencyProvider
from solidlsp.ls import SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
from solidlsp.settings import SolidLSPSettings
from solidlsp.util.serial_executor import SerialExecutor


class _RaisingLanguageServer(SolidLanguageServer):
    """Bypasses SolidLanguageServer.__init__ (like DummyLanguageServer in
    test_rename_didopen.py) so _start_server can be made to raise after the underlying
    process is already considered running, without spinning up a real language server.
    """

    def _start_server(self) -> None:
        raise RuntimeError("simulated: capability assertion failed after initialize()")

    def _create_base_initialize_params(self) -> dict:
        return {}


def _make_server(is_running: bool) -> _RaisingLanguageServer:
    server = object.__new__(_RaisingLanguageServer)
    server.ls_id = "python"
    server.repository_root_path = "/tmp/project"
    server.server_started = False
    server.server = MagicMock()
    server.server.is_running.return_value = is_running
    server.open_file_buffers = {}
    server._open_files = SerialExecutor("test-open-files", starts_on_first_work=True)
    server._open_files_ended = False
    server._raw_document_symbols_store = MagicMock()
    server._solidlsp_settings = MagicMock(document_symbols_cache_max_entries=1, document_symbols_cache_max_symbols=1)
    return server


class _UnlaunchableLanguageServer(_RaisingLanguageServer):
    """A server whose construction fails because what launches it is not installed."""

    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        raise FileNotFoundError("simulated: not installed")


def test_a_server_whose_construction_fails_leaves_no_owner_thread(tmp_path: Path) -> None:
    settings = SolidLSPSettings(solidlsp_dir=tmp_path, project_data_path=str(tmp_path))
    before = SerialExecutor.unretired()

    with pytest.raises(FileNotFoundError, match="not installed"):
        _UnlaunchableLanguageServer(LanguageServerConfig(ls_id=LanguageServerId.PYTHON), str(tmp_path), None, "python", settings)

    assert SerialExecutor.unretired() - before == frozenset()


def test_start_stops_process_when_start_server_raises_after_spawning():
    """_start_server() spawning the OS process and then raising (e.g. a capability
    assertion or an initialize() timeout firing post-spawn) must not leak that process:
    start() itself stops it before re-raising.
    """
    server = _make_server(is_running=True)

    with pytest.raises(RuntimeError, match="capability assertion"):
        server.start()

    server.server.stop.assert_called_once()  # type: ignore
    assert server.server_started is False


def test_start_does_not_call_stop_when_start_server_raises_before_spawning():
    """When _start_server() raises before any process was ever spawned (e.g. the language
    server binary is missing), there is nothing to stop.
    """
    server = _make_server(is_running=False)

    with pytest.raises(RuntimeError, match="capability assertion"):
        server.start()

    server.server.stop.assert_not_called()  # type: ignore
    assert server.server_started is False

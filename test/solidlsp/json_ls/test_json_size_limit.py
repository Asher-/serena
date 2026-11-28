"""
Tests of the size above which the JSON language server is not asked for a file's document symbols.
"""

import os
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

import pytest

from serena.config.serena_config import SerenaPaths
from serena.constants import SERENA_MANAGED_DIR_NAME
from solidlsp.ls import DocumentSymbols, SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
from solidlsp.settings import SolidLSPSettings
from test.conftest import get_repo_path

_FILE = "config.json"


@contextmanager
def _json_server(tmp_path: Path, max_bytes: int) -> Iterator[SolidLanguageServer]:
    """
    :param tmp_path: a directory the project is copied into
    :param max_bytes: the size above which the server is not asked for a json file's document symbols
    :return: a started JSON language server over a copy of the JSON fixture project, stopped on exit
    """
    root = tmp_path / "project"
    root.mkdir()
    shutil.copy(get_repo_path(LanguageServerId.JSON) / _FILE, root / _FILE)
    settings = SolidLSPSettings(
        solidlsp_dir=SerenaPaths().serena_user_home_dir,
        project_data_path=os.path.join(root, SERENA_MANAGED_DIR_NAME),
        document_symbols_json_max_bytes=max_bytes,
    )
    server = SolidLanguageServer.create(LanguageServerConfig(ls_id=LanguageServerId.JSON), str(root), solidlsp_settings=settings)
    server.start()
    try:
        yield server
    finally:
        server.stop()


def _requested(server: SolidLanguageServer) -> tuple[DocumentSymbols, int]:
    """
    :param server: a started server
    :return: the document symbols the server serves for the fixture file, and the number of documentSymbol requests
        it sent to its language server meanwhile
    """
    send = server.server.send
    with mock.patch.object(send, "document_symbol", wraps=send.document_symbol) as document_symbol:
        symbols = server.request_document_symbols(_FILE)
    return symbols, document_symbol.call_count


@pytest.mark.json
def test_a_json_file_larger_than_the_limit_is_not_asked_for_and_is_served_no_symbols_with_the_reason(tmp_path: Path) -> None:
    size = (get_repo_path(LanguageServerId.JSON) / _FILE).stat().st_size
    with _json_server(tmp_path, max_bytes=size - 1) as server:
        symbols, requests = _requested(server)

    assert requests == 0
    assert symbols.root_symbols == []
    assert symbols.omitted_reason is not None
    assert str(size) in symbols.omitted_reason
    assert "document_symbols_json_max_bytes" in symbols.omitted_reason


@pytest.mark.json
@pytest.mark.parametrize("bytes_over_size", [0, 1], ids=["at the limit", "under the limit"])
def test_a_json_file_within_the_limit_is_served_its_symbols_and_no_reason(tmp_path: Path, bytes_over_size: int) -> None:
    size = (get_repo_path(LanguageServerId.JSON) / _FILE).stat().st_size
    with _json_server(tmp_path, max_bytes=size + bytes_over_size) as server:
        symbols, requests = _requested(server)

    assert requests == 1
    assert "app" in [symbol["name"] for symbol in symbols.iter_symbols()]
    assert symbols.omitted_reason is None


@pytest.mark.json
def test_a_json_file_that_grows_past_the_limit_has_nothing_held_for_it(tmp_path: Path) -> None:
    size = (get_repo_path(LanguageServerId.JSON) / _FILE).stat().st_size
    with _json_server(tmp_path, max_bytes=size) as server:
        path = Path(server.repository_root_path) / _FILE
        content = path.read_bytes()
        build = server._build_document_symbols_from_raw_symbols
        with mock.patch.object(server, "_build_document_symbols_from_raw_symbols", wraps=build) as builds:
            server.request_document_symbols(_FILE)
            path.write_bytes(content + b"\n")
            grown = server.request_document_symbols(_FILE)
            path.write_bytes(content)
            server.request_document_symbols(_FILE)

    assert grown.omitted_reason is not None
    assert builds.call_count == 2

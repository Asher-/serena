"""
A language server's document symbols are cached in proportion to the symbols, never to the text of their files: what a
server served survives its stop and is served again without asking the language server, a cache left in the former
whole-file format is removed unread, serving or saving one file's symbols touches that file's entry only, and the
symbols held in memory are bounded by the configured number of files.

No language marker: the language server process is replaced by a double answering at the protocol seam.
"""

import logging
import os
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from fractions import Fraction
from pathlib import Path
from typing import Any, cast
from unittest import mock
from unittest.mock import MagicMock

import psutil
import pytest

from serena.config.serena_config import SerenaPaths
from serena.constants import SERENA_MANAGED_DIR_NAME
from serena.util.file_system import IgnoreSpecs
from solidlsp import ls_types
from solidlsp.ls import DocumentSymbols, LSPFileBuffer, SolidLanguageServer, _PerFileCache, _Weigher, _WeightBound
from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
from solidlsp.ls_process import LanguageServerInterface
from solidlsp.ls_utils import PathUtils
from solidlsp.lsp_protocol_handler.server import StringDict
from solidlsp.settings import SolidLSPSettings
from solidlsp.util.symbol_store import SymbolStore

# the files whose former whole-file caches a server removes when it is made
_LEGACY_CACHE_FILES = ("document_symbols.pkl", "raw_document_symbols.pkl")


class _ScriptedLanguageServer(SolidLanguageServer):
    """
    A language server whose process is replaced by a double, which answers a documentSymbol request with the function a
    file defines in its first two lines, and with nothing for a file of fewer lines.
    """

    def __init__(self, root: Path, settings: SolidLSPSettings, details: dict[str, object], store_factory: type[SymbolStore]) -> None:
        """
        :param root: the project directory
        :param settings: the settings of the server
        :param details: the detail of the symbols the double answers, by the relative path of their file
        :param store_factory: the store the server persists its raw document symbols in
        """
        self._details = details
        self._running = False
        self._requests = 0
        self.children: list[dict[str, Any]] = []
        """the children of every symbol the double answers"""
        config = LanguageServerConfig(
            ls_id=LanguageServerId.PYTHON, ignore_spec_of=IgnoreSpecs(str(root), [], read_gitignore_files=True).spec_of
        )
        super().__init__(config, str(root), None, "python", settings, symbol_store_factory=store_factory)

    def _create_language_server_interface(self, logging_fn: Callable[[str, str, StringDict | str], None] | None) -> LanguageServerInterface:
        server = MagicMock()
        server.send.document_symbol.side_effect = lambda params: self._answer(Path(PathUtils.uri_to_path(params["textDocument"]["uri"])))
        server.is_running.side_effect = lambda: self._running
        server.process_id.return_value = None
        server.stop.side_effect = lambda **_kwargs: self._set_running(False)
        return server

    def _answer(self, path: Path) -> list[dict[str, Any]]:
        self._requests += 1
        lines = path.read_text(encoding="utf-8").splitlines()
        if len(lines) < 2:
            return []
        definition, body = lines[:2]
        name = definition.removeprefix("def ").removesuffix("():")
        symbol: dict[str, Any] = {
            "name": name,
            "kind": ls_types.SymbolKind.Function.value,
            "range": {"start": {"line": 0, "character": 0}, "end": {"line": 1, "character": len(body)}},
            "selectionRange": {"start": {"line": 0, "character": 4}, "end": {"line": 0, "character": 4 + len(name)}},
            "children": self.children,
        }
        if path.name in self._details:
            symbol["detail"] = self._details[path.name]
        return [symbol]

    def _set_running(self, running: bool) -> None:
        self._running = running

    def _start_server(self) -> None:
        self._set_running(True)

    def _create_base_initialize_params(self) -> dict:
        return {}

    def requests(self) -> int:
        """
        :return: the number of documentSymbol requests the double was asked
        """
        return self._requests


def _project(root: Path, file_count: int, padding: str = "") -> Path:
    """
    Writes a project of python modules, each defining one function.

    :param root: the project directory to create
    :param file_count: the number of modules
    :param padding: text appended to every module, which defines no symbol
    :return: the project directory
    """
    root.mkdir(parents=True)
    for index in range(file_count):
        (root / f"module_{index}.py").write_text(f"def function_{index}():\n    return {index}\n{padding}", encoding="utf-8")
    return root


def _create(
    root: Path,
    max_cached_files: int | None = None,
    details: dict[str, object] | None = None,
    store_factory: type[SymbolStore] = SymbolStore,
    max_cached_symbols: int | None = None,
) -> _ScriptedLanguageServer:
    """
    :param root: the project directory
    :param max_cached_files: the number of files whose document symbols the server holds in memory, or None for the
        default
    :param details: the detail of the symbols the language server answers, by the relative path of their file
    :param store_factory: the store the server persists its raw document symbols in
    :param max_cached_symbols: the number of symbols the server holds in memory, or None for the default
    :return: a language server for the project, not yet started
    """
    limits = {"document_symbols_cache_max_entries": max_cached_files, "document_symbols_cache_max_symbols": max_cached_symbols}
    settings_kwargs = {name: limit for name, limit in limits.items() if limit is not None}
    settings = SolidLSPSettings(
        solidlsp_dir=SerenaPaths().serena_user_home_dir,
        project_data_path=os.path.join(root, SERENA_MANAGED_DIR_NAME),
        **settings_kwargs,
    )
    return _ScriptedLanguageServer(root, settings, details or {}, store_factory)


@contextmanager
def _running(
    root: Path, max_cached_files: int | None = None, details: dict[str, object] | None = None, max_cached_symbols: int | None = None
) -> Iterator[_ScriptedLanguageServer]:
    """
    :param root: the project directory
    :param max_cached_files: as for :func:`_create`
    :param details: as for :func:`_create`
    :param max_cached_symbols: as for :func:`_create`
    :return: a started language server for the project, whose symbols are saved and which is stopped on exit
    """
    server = _create(root, max_cached_files, details, max_cached_symbols=max_cached_symbols)
    server.start()
    try:
        yield server
    finally:
        server.save_cache()
        server.stop()


@contextmanager
def _counting(server: _ScriptedLanguageServer) -> Iterator[dict[str, int]]:
    """
    Counts how often the server asks its language server for a file's symbols and how often it builds a file's
    high-level symbols from the language server's ones.

    :param server: the server
    :return: the counts, keyed "requests" and "builds", which are set when the context ends
    """
    counts: dict[str, int] = {}
    requests_before = server.requests()
    build = type(server)._build_document_symbols_from_raw_symbols
    with mock.patch.object(type(server), "_build_document_symbols_from_raw_symbols", autospec=True, side_effect=build) as built:
        yield counts
    counts["requests"] = server.requests() - requests_before
    counts["builds"] = built.call_count


def _names(server: SolidLanguageServer, relative_path: str) -> list[str]:
    """
    :return: the names of the root symbols the server serves for the file
    """
    return [symbol["name"] for symbol in server.request_document_symbols(relative_path).root_symbols]


def _bytes_in(directory: Path) -> int:
    """
    :return: the total size of the files under the directory
    """
    return sum(path.stat().st_size for path in directory.rglob("*") if path.is_file())


def test_the_cache_of_a_file_holds_its_symbols_and_not_its_text(tmp_path: Path) -> None:
    # one function and 380 kB of comment, which defines no symbol
    root = _project(tmp_path / "project", 1, padding="# padding text that defines no symbol\n" * 10_000)

    with _running(root) as server:
        assert _names(server, "module_0.py") == ["function_0"]
        server.save_cache()
        cache_dir = server.cache_dir

    assert _bytes_in(cache_dir) < 64 * 1024 < (root / "module_0.py").stat().st_size


def test_symbols_served_before_a_stop_are_served_by_the_next_server_without_asking_the_language_server(tmp_path: Path) -> None:
    root = _project(tmp_path / "project", 3)
    with _running(root) as server:
        for index in range(3):
            _names(server, f"module_{index}.py")

    with _running(root) as server, _counting(server) as counts:
        assert [_names(server, f"module_{index}.py") for index in range(3)] == [["function_0"], ["function_1"], ["function_2"]]
    assert counts["requests"] == 0


def test_a_server_started_again_after_its_stop_saves_its_symbols_in_a_writer_for_the_next_server(tmp_path: Path) -> None:
    root = _project(tmp_path / "project", 1)
    writers_before = {thread for thread in threading.enumerate() if thread.name.startswith("SymbolStoreWriter")}
    server = _create(root)
    server.start()
    server.stop()
    server.start()
    try:
        _names(server, "module_0.py")
        server.save_cache()
        writers = [t for t in threading.enumerate() if t.name.startswith("SymbolStoreWriter") and t not in writers_before]
    finally:
        server.stop()

    assert len(writers) == 1
    with _running(root) as server, _counting(server) as counts:
        assert _names(server, "module_0.py") == ["function_0"]
    assert counts["requests"] == 0


def test_a_changed_file_is_asked_of_the_language_server_again(tmp_path: Path) -> None:
    root = _project(tmp_path / "project", 1)
    with _running(root) as server:
        _names(server, "module_0.py")
    (root / "module_0.py").write_text("def renamed():\n    return 0\n", encoding="utf-8")

    with _running(root) as server, _counting(server) as counts:
        assert _names(server, "module_0.py") == ["renamed"]
    assert counts["requests"] == 1


def test_a_file_the_language_server_answers_nothing_for_is_asked_again(tmp_path: Path) -> None:
    root = _project(tmp_path / "project", 1)
    (root / "module_0.py").write_text("# no symbol\n", encoding="utf-8")

    with _running(root) as server, _counting(server) as counts:
        assert _names(server, "module_0.py") == []
        assert _names(server, "module_0.py") == []
    assert counts == {"requests": 2, "builds": 2}


def test_a_file_changed_while_its_symbols_are_held_is_served_its_new_symbols(tmp_path: Path) -> None:
    root = _project(tmp_path / "project", 1)
    with _running(root) as server:
        assert _names(server, "module_0.py") == ["function_0"]
        (root / "module_0.py").write_text("def renamed():\n    return 0\n", encoding="utf-8")
        assert _names(server, "module_0.py") == ["renamed"]


def test_a_position_outside_every_symbol_has_no_containing_symbol(tmp_path: Path) -> None:
    root = _project(tmp_path / "project", 1)
    (root / "module_0.py").write_text("def function_0():\n    return 0\n# end\n", encoding="utf-8")
    with _running(root) as server:
        assert server.request_containing_symbol("module_0.py", 2, 0) is None


def test_an_empty_line_has_no_containing_symbol_and_its_request_is_logged(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    root = _project(tmp_path / "project", 1)
    (root / "module_0.py").write_text("def function_0():\n    return 0\n\n# end\n", encoding="utf-8")
    with _running(root) as server, caplog.at_level("ERROR", logger="solidlsp.ls"):
        assert server.request_containing_symbol("module_0.py", 2, 0) is None
    assert "empty lines" in caplog.text


class _UnclosableStore(SymbolStore):
    """
    A store whose close fails as it does when its directory is gone.
    """

    def close(self) -> None:
        raise OSError("the cache dir is gone")


def test_a_stop_whose_cache_store_fails_to_close_logs_the_failure_and_raises_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = _project(tmp_path / "project", 1)
    server = _create(root, None, None, _UnclosableStore)
    server.start()
    _names(server, "module_0.py")

    raised: Exception | None = None
    with caplog.at_level("ERROR", logger="solidlsp.ls"):
        try:
            server.stop()
        except Exception as error:
            raised = error

    assert raised is None
    assert "Failed to save the raw document symbols cache" in caplog.text


def test_a_files_persisted_symbols_are_served_while_another_files_persisted_entry_cannot_be_loaded(tmp_path: Path) -> None:
    root = _project(tmp_path / "project", 2)
    # a value of a class the cache's loader refuses, so that the entry holding it is saved and cannot be loaded
    with _running(root, details={"module_0.py": Fraction(1, 2)}) as server:
        _names(server, "module_0.py")
        _names(server, "module_1.py")

    with _running(root) as server:
        with _counting(server) as of_the_other_file:
            assert _names(server, "module_1.py") == ["function_1"]
        with _counting(server) as of_the_unloadable_entry:
            assert _names(server, "module_0.py") == ["function_0"]

    assert of_the_other_file["requests"] == 0
    assert of_the_unloadable_entry["requests"] == 1


def test_a_servers_save_leaves_the_entries_another_server_saved_in_the_same_cache(tmp_path: Path) -> None:
    root = _project(tmp_path / "project", 2)
    with _running(root) as first:
        with _running(root) as second:
            _names(second, "module_1.py")
        _names(first, "module_0.py")

    with _running(root) as server, _counting(server) as counts:
        assert _names(server, "module_0.py") == ["function_0"]
        assert _names(server, "module_1.py") == ["function_1"]
    assert counts["requests"] == 0


def test_a_cache_in_the_former_whole_file_format_is_removed_unread_and_its_removal_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = _project(tmp_path / "project", 1)
    cache_dir = Path(_create(root).cache_dir)
    # bytes no reader of the former format can load: a read of them would be logged as a failure
    for index, name in enumerate(_LEGACY_CACHE_FILES):
        (cache_dir / name).write_bytes(b"not a pickle" * (100 + index))

    with caplog.at_level(logging.INFO), _running(root) as server:
        assert _names(server, "module_0.py") == ["function_0"]

    for index, name in enumerate(_LEGACY_CACHE_FILES):
        assert not (cache_dir / name).exists()
        assert any(
            name in record.getMessage() and str(len(b"not a pickle") * (100 + index)) in record.getMessage() for record in caplog.records
        )
    assert "Failed to load" not in caplog.text


def test_a_cache_in_the_former_whole_file_format_that_cannot_be_removed_is_logged_and_left(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = _project(tmp_path / "project", 1)
    cache_dir = Path(_create(root).cache_dir)
    # a directory, which no removal of a file removes, where the first of the former files would be
    unremovable, removable = (cache_dir / name for name in _LEGACY_CACHE_FILES)
    unremovable.mkdir()
    removable.write_bytes(b"not a pickle")

    with caplog.at_level(logging.WARNING), _running(root) as server:
        assert _names(server, "module_0.py") == ["function_0"]

    assert unremovable.is_dir()
    assert not removable.exists()
    assert any("Failed to remove" in record.getMessage() and unremovable.name in record.getMessage() for record in caplog.records)


def test_a_file_whose_symbols_are_held_is_served_without_building_them_again(tmp_path: Path) -> None:
    root = _project(tmp_path / "project", 2)
    with _running(root, max_cached_files=2) as server:
        _names(server, "module_0.py")
        _names(server, "module_1.py")
        with _counting(server) as counts:
            assert _names(server, "module_0.py") == ["function_0"]
            assert _names(server, "module_1.py") == ["function_1"]
    assert counts == {"requests": 0, "builds": 0}


def test_a_file_whose_symbols_were_let_go_is_built_again_without_asking_the_language_server(tmp_path: Path) -> None:
    root = _project(tmp_path / "project", 3)
    with _running(root, max_cached_files=2) as server:
        for index in range(3):
            _names(server, f"module_{index}.py")
        with _counting(server) as counts:
            assert _names(server, "module_0.py") == ["function_0"]
    assert counts == {"requests": 0, "builds": 1}


def test_the_symbols_held_in_memory_never_exceed_the_configured_number_of_files(tmp_path: Path) -> None:
    root = _project(tmp_path / "project", 6)
    with _running(root, max_cached_files=2) as server:
        for index in range(6):
            _names(server, f"module_{index}.py")

        # each file requested again, most recent first: a file served without a build was held
        held = 0
        for index in reversed(range(6)):
            with _counting(server) as counts:
                _names(server, f"module_{index}.py")
            held += counts["builds"] == 0

    assert held == 2


def test_the_symbols_served_carry_the_text_and_paths_of_their_file(tmp_path: Path) -> None:
    root = _project(tmp_path / "project", 1)
    with _running(root) as server:
        _names(server, "module_0.py")
        [symbol] = server.request_document_symbols("module_0.py").root_symbols

    assert symbol["body"].get_text() == "def function_0():\n    return 0"
    assert symbol["location"]["relativePath"] == "module_0.py"
    assert Path(symbol["location"].get("absolutePath", "")).resolve() == (root / "module_0.py").resolve()
    assert Path(symbol["location"].get("uri", "").removeprefix("file://")).resolve() == (root / "module_0.py").resolve()


def test_a_stop_leaves_no_writer_and_no_connection_of_the_cache_behind(tmp_path: Path) -> None:
    root = _project(tmp_path / "project", 2)
    writers_before = {thread for thread in threading.enumerate() if thread.name.startswith("SymbolStoreWriter")}
    with _running(root) as server:
        _names(server, "module_0.py")
        server.save_cache()
        _names(server, "module_1.py")
        server.save_cache()
        cache_dir = Path(server.cache_dir).resolve()

    assert [t for t in threading.enumerate() if t.name.startswith("SymbolStoreWriter") and t not in writers_before] == []
    assert [opened.path for opened in psutil.Process().open_files() if Path(opened.path).resolve().is_relative_to(cache_dir)] == []


def test_a_change_one_caller_makes_to_the_document_symbols_it_was_served_is_not_served_to_the_next(tmp_path: Path) -> None:
    root = _project(tmp_path / "project", 1)
    with _running(root) as server:
        for _ in range(2):
            [served] = server.request_document_symbols("module_0.py").root_symbols
            changed: dict[str, Any] = cast(dict[str, Any], served)
            changed["name"] = "changed"
            changed["location"]["relativePath"] = "changed.py"
            changed["body"] = None

        [symbol] = server.request_document_symbols("module_0.py").root_symbols

    assert symbol["name"] == "function_0"
    assert symbol["location"]["relativePath"] == "module_0.py"
    assert symbol["body"] is not None
    assert symbol["body"].get_text() == "def function_0():\n    return 0"


def test_a_change_one_caller_makes_to_the_containing_symbol_it_was_served_is_not_served_to_the_next(tmp_path: Path) -> None:
    root = _project(tmp_path / "project", 1)
    with _running(root) as server:
        for _ in range(2):
            contained = server.request_containing_symbol("module_0.py", 1, 4)
            assert contained is not None
            contained["name"] = "changed"
            contained["location"]["relativePath"] = "changed.py"

        contained = server.request_containing_symbol("module_0.py", 1, 4)

    assert contained is not None
    assert contained["name"] == "function_0"
    assert contained["location"]["relativePath"] == "module_0.py"


def _displace(symbol: Any) -> None:
    """
    Changes every nested value of the symbol's ranges and locations in place, as a caller may.
    """
    for nested in (symbol["range"], symbol["selectionRange"], symbol["location"]["range"]):
        nested["start"]["line"] = 99


def _start_lines(symbol: Any) -> list[int]:
    return [nested["start"]["line"] for nested in (symbol["range"], symbol["selectionRange"], symbol["location"]["range"])]


def test_a_change_of_nested_ranges_a_caller_makes_is_not_served_to_the_next(tmp_path: Path) -> None:
    root = _project(tmp_path / "project", 1)
    with _running(root) as server:
        for _ in range(3):
            [served] = server.request_document_symbols("module_0.py").root_symbols
            assert _start_lines(served) == [0, 0, 0]
            _displace(served)


def test_a_change_of_a_list_in_a_symbol_a_caller_makes_is_not_served_to_the_next(tmp_path: Path) -> None:
    root = _project(tmp_path / "project", 1)
    inner_range = {"start": {"line": 1, "character": 4}, "end": {"line": 1, "character": 12}}
    with _running(root) as server:
        kind = ls_types.SymbolKind.Variable.value
        inner = {"name": "inner", "kind": kind, "range": inner_range, "selectionRange": inner_range, "tags": [1], "children": []}
        server.children = [inner]
        for _ in range(3):
            [served] = server.request_document_symbols("module_0.py").root_symbols
            [served_inner] = served["children"]
            assert served_inner["tags"] == [1]
            served_inner["tags"].append(2)


def test_a_change_of_a_contained_symbol_and_those_around_it_is_not_served_to_the_next(tmp_path: Path) -> None:
    root = _project(tmp_path / "project", 1)
    inner = {"start": {"line": 1, "character": 4}, "end": {"line": 1, "character": 12}}
    with _running(root) as server:
        kind = ls_types.SymbolKind.Function.value
        server.children = [{"name": "inner", "kind": kind, "range": inner, "selectionRange": inner, "children": []}]
        for _ in range(2):
            outer = server.request_containing_symbol("module_0.py", 0, 5)
            assert outer is not None
            assert _start_lines(outer) == [0, 0, 0]
            assert [(child["name"], child["parent"] is outer) for child in outer["children"]] == [("inner", True)]
            _displace(outer)
            outer["children"][0]["name"] = "changed"


def test_a_change_of_the_parent_of_a_contained_symbol_a_caller_makes_is_not_served_to_the_next(tmp_path: Path) -> None:
    root = _project(tmp_path / "project", 1)
    inner_range = {"start": {"line": 1, "character": 4}, "end": {"line": 1, "character": 12}}
    with _running(root) as server:
        # a variable, as a symbol of one line is a container of its position only if it is a variable or constant
        kind = ls_types.SymbolKind.Variable.value
        server.children = [{"name": "inner", "kind": kind, "range": inner_range, "selectionRange": inner_range, "children": []}]
        for _ in range(2):
            inner = server.request_containing_symbol("module_0.py", 1, 6)
            assert inner is not None
            assert inner["name"] == "inner"
            parent = inner["parent"]
            assert parent is not None
            assert (parent["name"], _start_lines(parent)) == ("function_0", [0, 0, 0])
            parent["name"] = "changed"
            _displace(parent)


def test_the_containing_symbol_of_a_build_that_leaves_parent_links_to_the_symbols_it_replaced_is_in_the_tree_it_was_found_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _project(tmp_path / "project", 1)
    inner_range = {"start": {"line": 1, "character": 4}, "end": {"line": 1, "character": 12}}
    with _running(root) as server:
        build = _replacing_children(server._build_document_symbols_from_raw_symbols)
        monkeypatch.setattr(server, "_build_document_symbols_from_raw_symbols", build)
        kind = ls_types.SymbolKind.Variable.value
        server.children = [{"name": "inner", "kind": kind, "range": inner_range, "selectionRange": inner_range, "children": []}]
        inner = server.request_containing_symbol("module_0.py", 1, 6)

    assert inner is not None
    assert inner["name"] == "inner_replaced"
    parent = inner["parent"]
    assert parent is not None
    assert parent["name"] == "function_0"
    assert [child is inner for child in parent["children"]] == [True]


def _replacing_children(build: Callable[[str, LSPFileBuffer], DocumentSymbols]) -> Callable[[str, LSPFileBuffer], DocumentSymbols]:
    """
    :param build: a server's build of a file's document symbols
    :return: the build changed as the TypeScript and Gopls servers change it: each child of a root is replaced by a
        changed copy, whose parent is still the symbol it was built under, while its new parent is a copy of that symbol
    """

    def build_replacing_children(relative_file_path: str, file_buffer: LSPFileBuffer) -> DocumentSymbols:
        replaced_roots = []
        for root_symbol in build(relative_file_path, file_buffer).root_symbols:
            replaced = root_symbol.copy()
            replaced["children"] = [
                cast(ls_types.UnifiedSymbolInformation, {**child, "name": child["name"] + "_replaced"}) for child in root_symbol["children"]
            ]
            replaced_roots.append(replaced)
        return DocumentSymbols(replaced_roots)

    return build_replacing_children


def test_a_function_on_one_line_inside_a_function_is_not_the_containing_symbol_of_a_position_on_that_line(tmp_path: Path) -> None:
    root = _project(tmp_path / "project", 1)
    one_line = {"start": {"line": 1, "character": 4}, "end": {"line": 1, "character": 12}}
    with _running(root) as server:
        kind = ls_types.SymbolKind.Function.value
        server.children = [{"name": "inner", "kind": kind, "range": one_line, "selectionRange": one_line, "children": []}]
        container = server.request_containing_symbol("module_0.py", 1, 6)

    assert container is not None
    assert container["name"] == "function_0"


def test_a_position_strictly_contained_is_one_below_the_first_line_of_its_symbol(tmp_path: Path) -> None:
    root = _project(tmp_path / "project", 1)
    with _running(root) as server:
        below_first_line = server.request_containing_symbol("module_0.py", 1, 2, strict=True)
        on_first_line = server.request_containing_symbol("module_0.py", 0, 6, strict=True)

    assert below_first_line is not None
    assert below_first_line["name"] == "function_0"
    assert on_first_line is None


def test_the_containing_symbol_of_a_build_that_leaves_its_symbols_without_a_location_is_located_in_its_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _project(tmp_path / "project", 1)
    with _running(root) as server:
        build = server._build_document_symbols_from_raw_symbols

        def build_without_locations(relative_file_path: str, file_buffer: LSPFileBuffer) -> DocumentSymbols:
            document_symbols = build(relative_file_path, file_buffer)
            for symbol in document_symbols.iter_symbols():
                cast(dict, symbol).pop("location", None)
            return document_symbols

        monkeypatch.setattr(server, "_build_document_symbols_from_raw_symbols", build_without_locations)
        container = server.request_containing_symbol("module_0.py", 1, 6)
        expected_path = str(Path(server.repository_root_path) / "module_0.py")

    assert container is not None
    assert (container["name"], container["location"]["relativePath"]) == ("function_0", "module_0.py")
    assert container["location"]["absolutePath"] == expected_path


class _EmptiedByAnotherThread(OrderedDict):
    """
    An ordered map that another thread empties each time just before it lets go of its least recently used value.
    """

    def popitem(self, last: bool = True) -> tuple[Any, Any]:
        self.clear()
        return super().popitem(last=last)


def test_a_put_into_a_full_cache_that_other_threads_empty_meanwhile_raises_nothing() -> None:
    cache: _PerFileCache[str] = _PerFileCache(1)
    cache.put("a.py", "hash-a", "a")
    cache._entries = _EmptiedByAnotherThread(cache._entries)

    cache.put("b.py", "hash-b", "b")

    assert [cache.get(f"{name}.py", f"hash-{name}") for name in "ab"] == [None, None]


class _LetGoByAnotherThread(OrderedDict):
    """
    An ordered map that another thread lets go of a value of each time just before it is marked as used most recently.
    """

    def move_to_end(self, key: Any, last: bool = True) -> None:
        del self[key]
        super().move_to_end(key, last=last)


def test_document_symbols_carry_no_reason_unless_one_is_given_and_then_carry_it() -> None:
    assert DocumentSymbols([]).omitted_reason is None
    assert DocumentSymbols([], "the file is too large").omitted_reason == "the file is too large"


def test_a_discarded_files_value_is_no_longer_served_and_the_others_still_are() -> None:
    cache: _PerFileCache[str] = _PerFileCache(2)
    cache.put("a.py", "hash-a", "a")
    cache.put("b.py", "hash-b", "b")

    cache.discard("a.py")
    cache.discard("c.py")

    assert cache.get("a.py", "hash-a") is None
    assert cache.get("b.py", "hash-b") == "b"


def test_a_held_value_another_thread_lets_go_of_while_it_is_served_is_still_served() -> None:
    cache: _PerFileCache[str] = _PerFileCache(2)
    cache.put("a.py", "hash-a", "a")
    cache._entries = _LetGoByAnotherThread(cache._entries)

    assert cache.get("a.py", "hash-a") == "a"


def test_a_put_whose_value_another_thread_lets_go_of_meanwhile_raises_nothing() -> None:
    cache: _PerFileCache[str] = _PerFileCache(2)
    cache._entries = _LetGoByAnotherThread()

    cache.put("a.py", "hash-a", "a")

    assert cache.get("a.py", "hash-a") is None


class _OvertakenByAnotherThreadsPut(OrderedDict):
    """
    An ordered map in which another thread, just before the map first holds a value, puts the value of another file into
    the cache owning the map and finishes that put.
    """

    def __init__(self, entries: OrderedDict, overtaking: Callable[[], None]) -> None:
        """
        :param entries: the values held, least recently used first
        :param overtaking: the put the other thread finishes
        """
        self._overtaking: Callable[[], None] | None = None
        super().__init__(entries)
        self._overtaking = overtaking

    def __setitem__(self, key: Any, value: Any) -> None:
        overtaking, self._overtaking = self._overtaking, None
        if overtaking is not None:
            other = threading.Thread(target=overtaking)
            other.start()
            other.join()
        super().__setitem__(key, value)


def test_two_puts_of_new_files_racing_into_a_cache_one_value_short_of_full_leave_it_holding_its_maximum() -> None:
    cache: _PerFileCache[str] = _PerFileCache(2)
    cache.put("a.py", "hash-a", "a")
    cache._entries = _OvertakenByAnotherThreadsPut(cache._entries, lambda: cache.put("c.py", "hash-c", "c"))

    cache.put("b.py", "hash-b", "b")

    assert [cache.get(f"{name}.py", f"hash-{name}") for name in "abc"] == [None, "b", "c"]


def test_a_cache_that_would_hold_the_value_of_no_file_is_refused() -> None:
    with pytest.raises(ValueError, match="at least one"):
        _PerFileCache(0)


def test_the_store_grows_with_the_number_of_files(tmp_path: Path) -> None:
    sizes = []
    for count in (1, 200):
        root = _project(tmp_path / f"project_{count}", count)
        with _running(root) as server:
            for index in range(count):
                _names(server, f"module_{index}.py")
            cache_dir = server.cache_dir
        sizes.append(_bytes_in(cache_dir))
    # each of the 199 further entries holds at least its symbol's name and ranges
    assert sizes[1] - sizes[0] > 199 * 100


class _LengthWeigher(_Weigher[str]):
    """
    Weighs a text by its number of characters.
    """

    def weigh(self, value: str) -> int:
        return len(value)


def _weighed_cache(max_weight: int) -> _PerFileCache[str]:
    """
    :param max_weight: the total weight of the values the cache holds at most
    :return: a cache of texts weighed by their length, holding up to 100 files' texts
    """
    return _PerFileCache(100, _WeightBound(_LengthWeigher(), max_weight))


def test_a_put_that_takes_a_cache_over_its_weight_lets_go_of_the_values_used_least_recently() -> None:
    cache = _weighed_cache(10)
    for name in "abc":
        cache.put(f"{name}.py", f"hash-{name}", name * 4)

    assert [cache.get(f"{name}.py", f"hash-{name}") for name in "abc"] == [None, "bbbb", "cccc"]


def test_a_value_heavier_than_the_whole_cache_is_not_held_and_a_lighter_one_for_its_file_is() -> None:
    cache = _weighed_cache(10)
    cache.put("d.py", "hash-d", "d" * 11)
    assert cache.get("d.py", "hash-d") is None

    cache.put("d.py", "hash-d", "d" * 3)
    assert cache.get("d.py", "hash-d") == "ddd"


def test_a_value_served_since_its_put_is_kept_over_one_not_served_when_the_weight_is_exceeded() -> None:
    cache = _weighed_cache(10)
    cache.put("a.py", "hash-a", "aaaa")
    cache.put("b.py", "hash-b", "bbbb")
    cache.get("a.py", "hash-a")

    cache.put("c.py", "hash-c", "cccc")

    assert [cache.get(f"{name}.py", f"hash-{name}") for name in "abc"] == ["aaaa", None, "cccc"]


def test_two_puts_of_one_file_racing_into_a_weighed_cache_leave_it_holding_its_bound_of_values() -> None:
    cache = _weighed_cache(10)
    cache.put("a.py", "hash-a", "aaaa")
    cache._entries = _OvertakenByAnotherThreadsPut(cache._entries, lambda: cache.put("a.py", "hash-a2", "aaaa"))
    cache.put("a.py", "hash-a", "aaaa")

    cache.put("b.py", "hash-b", "bbbb")

    assert [cache.get("a.py", "hash-a"), cache.get("b.py", "hash-b")] == ["aaaa", "bbbb"]


def test_two_puts_of_new_files_racing_into_a_weighed_cache_leave_it_holding_its_bound_of_values() -> None:
    cache = _weighed_cache(10)
    cache.put("a.py", "hash-a", "aaaa")
    cache._entries = _OvertakenByAnotherThreadsPut(cache._entries, lambda: cache.put("c.py", "hash-c", "cccc"))
    cache.put("b.py", "hash-b", "bbbb")

    cache.put("d.py", "hash-d", "dd")

    assert [cache.get(f"{name}.py", f"hash-{name}") for name in "abcd"] == [None, "bbbb", "cccc", "dd"]


def test_a_files_symbols_more_than_the_symbol_budget_are_served_alike_on_every_request_and_built_each_time(tmp_path: Path) -> None:
    root = _project(tmp_path / "project", 1)
    with _running(root, max_cached_symbols=1) as server:
        server.children = [
            {
                "name": "inner",
                "kind": ls_types.SymbolKind.Variable.value,
                "range": {"start": {"line": 1, "character": 4}, "end": {"line": 1, "character": 10}},
                "selectionRange": {"start": {"line": 1, "character": 4}, "end": {"line": 1, "character": 10}},
            }
        ]
        first = [symbol["name"] for symbol in server.request_document_symbols("module_0.py").iter_symbols()]
        with _counting(server) as counts:
            second = [symbol["name"] for symbol in server.request_document_symbols("module_0.py").iter_symbols()]

    assert first == second == ["function_0", "inner"]
    assert counts["builds"] == 1


def test_siblings_sharing_a_name_are_told_apart_by_overload_and_each_child_knows_its_position(tmp_path: Path) -> None:
    root = _project(tmp_path / "project", 1)

    def _child(name: str, line: int) -> dict[str, Any]:
        span = {"start": {"line": line, "character": 4}, "end": {"line": line, "character": 10}}
        return {"name": name, "kind": ls_types.SymbolKind.Variable.value, "range": span, "selectionRange": span}

    with _running(root) as server:
        server.children = [_child("shared", 1), _child("solo", 1), _child("shared", 1)]
        (function,) = server.request_document_symbols("module_0.py").root_symbols
        children = function["children"]

    assert [(child["name"], child.get("overload_idx")) for child in children] == [("shared", 0), ("solo", None), ("shared", 1)]
    assert [child["child_index"] for child in children] == [0, 1, 2]
    assert function["child_index"] == 0
    assert all(child["parent"] is function for child in children)


@pytest.mark.parametrize("setting", ["document_symbols_cache_max_symbols", "document_symbols_json_max_bytes"])
def test_a_symbol_limit_below_one_is_refused(setting: str, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=setting):
        SolidLSPSettings(solidlsp_dir=str(tmp_path / "home"), project_data_path=str(tmp_path / "data"), **{setting: 0})  # type: ignore[arg-type]


def test_a_cache_weight_bound_below_one_is_refused() -> None:
    with pytest.raises(ValueError, match="weight of at least 1"):
        _weighed_cache(0)


def _files_in(tree: list[ls_types.UnifiedSymbolInformation]) -> list[str]:
    """
    :return: the relative paths of the file symbols in a symbol tree, in order
    """
    files: list[str] = []
    for symbol in tree:
        if symbol["kind"] == ls_types.SymbolKind.File:
            files.append(symbol["location"]["relativePath"])
        else:
            files.extend(_files_in(symbol["children"]))
    return files


def _indexed_project(root: Path, file_count: int) -> Path:
    """
    :return: a project of :func:`_project` whose every file's symbols a server served and saved before
    """
    _project(root, file_count)
    with _running(root) as server:
        server.request_full_symbol_tree()
    return root


def test_a_walk_for_a_name_takes_only_the_files_whose_saved_symbols_have_it_without_asking_the_language_server(tmp_path: Path) -> None:
    root = _indexed_project(tmp_path / "project", 3)

    with _running(root) as server, _counting(server) as counts:
        assert _files_in(server.request_full_symbol_tree(named="function_1")) == ["module_1.py"]
    assert counts == {"requests": 0, "builds": 1}


def test_a_walk_for_a_name_takes_the_file_the_name_names(tmp_path: Path) -> None:
    root = _indexed_project(tmp_path / "project", 2)

    with _running(root) as server:
        # no symbol of module_0.py is named module_0, but its file symbol is
        assert _files_in(server.request_full_symbol_tree(named="module_0")) == ["module_0.py"]


def test_a_deleted_file_the_server_forgets_is_gone_from_its_saved_symbols_and_index(tmp_path: Path) -> None:
    root = _indexed_project(tmp_path / "project", 3)
    (root / "module_2.py").unlink()

    with _running(root) as server:
        server.forget_files(["module_2.py"])
    with _running(root) as server:
        assert set(server._raw_document_symbols_store.indexed_files()) == {"module_0.py", "module_1.py"}
        assert server._raw_document_symbols_store.get("module_2.py") is None


def test_a_walk_for_a_name_takes_a_file_changed_since_its_symbols_were_saved(tmp_path: Path) -> None:
    root = _indexed_project(tmp_path / "project", 3)
    (root / "module_0.py").write_text("def function_1():\n    return 0\n", encoding="utf-8")

    with _running(root) as server:
        assert _files_in(server.request_full_symbol_tree(named="function_1")) == ["module_0.py", "module_1.py"]


def test_a_walk_for_a_name_takes_a_file_whose_symbols_were_never_served(tmp_path: Path) -> None:
    root = _indexed_project(tmp_path / "project", 2)
    (root / "module_9.py").write_text("def function_1():\n    return 9\n", encoding="utf-8")

    with _running(root) as server:
        assert _files_in(server.request_full_symbol_tree(named="function_1")) == ["module_1.py", "module_9.py"]


def test_a_walk_for_a_name_takes_the_files_whose_symbols_were_served_since_the_last_save(tmp_path: Path) -> None:
    root = _project(tmp_path / "project", 3)

    with _running(root) as server:
        server.request_full_symbol_tree()
        with _counting(server) as counts:
            assert _files_in(server.request_full_symbol_tree(named="function_2")) == ["module_2.py"]
    assert counts == {"requests": 0, "builds": 0}


def test_a_walk_for_a_name_skips_a_file_the_language_server_answered_nothing_for_until_it_changes(tmp_path: Path) -> None:
    root = _project(tmp_path / "project", 2)
    (root / "empty.py").write_text("# no symbol\n", encoding="utf-8")
    with _running(root) as server:
        server.request_full_symbol_tree()

    with _running(root) as server, _counting(server) as counts:
        assert _files_in(server.request_full_symbol_tree(named="function_1")) == ["module_1.py"]
    assert counts["requests"] == 0

    (root / "empty.py").write_text("def function_1():\n    return 1\n", encoding="utf-8")
    with _running(root) as server:
        assert _files_in(server.request_full_symbol_tree(named="function_1")) == ["empty.py", "module_1.py"]


def test_a_walk_for_a_name_over_an_index_that_cannot_be_read_takes_every_file(tmp_path: Path) -> None:
    root = _indexed_project(tmp_path / "project", 2)
    with _running(root) as server:
        # the index's database replaced by a file that is no database
        (server.cache_dir / server.RAW_DOCUMENT_SYMBOL_STORE_FILENAME).write_bytes(b"no database")
        assert _files_in(server.request_full_symbol_tree(named="function_1")) == ["module_0.py", "module_1.py"]

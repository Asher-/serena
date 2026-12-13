"""Symbol discovery in a trusted project whose directory links lead back into the project, and the release of a stopped
server's symbols.

a trusted project's symbol tree holds each file once however its links loop or alias directories, so the symbols
cached for the project are bounded by its files; and a stopped server keeps none of the saved symbols it served alive.
"""

import contextvars
import gc
import logging
import os
import time
import weakref
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import psutil
import pytest

from solidlsp import ls_types
from solidlsp.language_servers.pyright_server import PyrightServer
from solidlsp.ls import SEARCH_DEADLINE, SearchDeadline
from solidlsp.ls_config import LanguageServerId
from test.conftest import _create_ls, start_ls_context
from test.solidlsp.util.scripted_process import function_symbol, scripted_process

pytestmark = pytest.mark.python


def _link(link: Path, target: Path) -> None:
    """
    Creates a symbolic link to a directory, skipping the test where the platform refuses one.

    :param link: the path of the link
    :param target: the directory the link points to
    """
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"Symbolic links are unavailable: {exc}")


def _answer(path: Path) -> list[dict[str, Any]]:
    """
    :return: the function the file defines in its first line, as a language server answers it
    """
    definition = path.read_text(encoding="utf-8").splitlines()[0]
    return [function_symbol(definition.removeprefix("def ").removesuffix("():"))]


def _file_paths(nodes: list[ls_types.UnifiedSymbolInformation]) -> list[str]:
    """
    :param nodes: symbols of a full symbol tree
    :return: the relative path of every file symbol in the tree, one entry per occurrence
    """
    paths = []
    for node in nodes:
        if node["kind"] == ls_types.SymbolKind.File:
            paths.append(Path(node["location"]["relativePath"]).as_posix())
        paths.extend(_file_paths(node.get("children", [])))
    return paths


def test_a_trusted_projects_symbol_tree_holds_each_file_once_over_looping_and_aliasing_links(tmp_path: Path) -> None:
    # a project whose package links back to the root and to itself, and two links to one outside directory
    root = tmp_path / "project"
    (root / "pkg").mkdir(parents=True)
    (root / "main.py").write_text("def ordinary():\n    return 1\n", encoding="utf-8")
    (root / "pkg" / "module.py").write_text("def nested():\n    return 2\n", encoding="utf-8")
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "linked.py").write_text("def linked():\n    return 3\n", encoding="utf-8")
    _link(root / "pkg" / "loop", root)
    _link(root / "pkg" / "self", root / "pkg")
    _link(root / "first", shared)
    _link(root / "second", shared)

    with scripted_process(PyrightServer, _answer) as requested, start_ls_context(ls_id=LanguageServerId.PYTHON, repo_path=str(root)) as ls:
        ls.config = replace(ls.config, is_project_trusted=True)
        paths = _file_paths(ls.request_full_symbol_tree())

    assert len(paths) == 3
    assert {"main.py", "pkg/module.py"} <= set(paths)
    assert len([p for p in paths if p.endswith("linked.py")]) == 1
    # the symbols cached are asked for at most once per distinct real file: main.py, pkg/module.py and the shared linked.py
    assert 0 < requested.call_count <= 3


@pytest.mark.parametrize("alias_inside_project", [False, True], ids=["alias_outside_the_project", "alias_inside_the_project"])
def test_a_symbol_tree_over_two_workspace_roots_with_one_real_directory_holds_each_file_once(
    tmp_path: Path, alias_inside_project: bool
) -> None:
    # a guard of the claim that a second root sharing the first's real directory adds no file: the outside alias is an
    # ignored path, and the inside alias is a link whose real directory, the root, is entered already
    root = tmp_path / "project"
    root.mkdir()
    (root / "main.py").write_text("def ordinary():\n    return 1\n", encoding="utf-8")
    alias = (root if alias_inside_project else tmp_path) / "alias"
    _link(alias, root)

    with start_ls_context(ls_id=LanguageServerId.PYTHON, repo_path=str(root)) as ls:
        ls.config = replace(ls.config, is_project_trusted=True, workspace_folders=[str(root), str(alias)])
        paths = _file_paths(ls.request_full_symbol_tree())

    assert paths == ["main.py"]


def test_a_stopped_server_keeps_none_of_the_saved_symbols_it_served_alive(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    (root / "main.py").write_text("def ordinary():\n    return 1\n", encoding="utf-8")

    with start_ls_context(ls_id=LanguageServerId.PYTHON, repo_path=str(root)) as ls:
        served = weakref.ref(ls.request_document_symbols("main.py"))
        ls.save_cache()
        ls.stop()
        gc.collect()

        assert served() is None


def test_a_save_after_a_stop_loses_none_of_the_symbols_the_server_served(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    (root / "main.py").write_text("def ordinary():\n    return 1\n", encoding="utf-8")

    with scripted_process(PyrightServer, _answer), start_ls_context(ls_id=LanguageServerId.PYTHON, repo_path=str(root)) as ls:
        ls.request_document_symbols("main.py")
        ls.stop()
        ls.save_cache()

    with scripted_process(PyrightServer, _answer) as requested, start_ls_context(ls_id=LanguageServerId.PYTHON, repo_path=str(root)) as ls:
        names = [symbol["name"] for symbol in ls.request_document_symbols("main.py").root_symbols]

    assert names == ["ordinary"]
    assert requested.call_count == 0


def test_a_save_whose_cache_file_cannot_be_written_logs_the_failure_and_raises_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    (root / "main.py").write_text("def ordinary():\n    return 1\n", encoding="utf-8")

    with caplog.at_level(logging.ERROR), scripted_process(PyrightServer, _answer):
        with start_ls_context(ls_id=LanguageServerId.PYTHON, repo_path=str(root)) as ls:
            ls.request_document_symbols("main.py")
            # a directory where the cache file would be written, so that no write can succeed
            (ls.cache_dir / ls.RAW_DOCUMENT_SYMBOL_STORE_FILENAME).mkdir(parents=True, exist_ok=True)
            ls.save_cache()

    assert "Failed to save" in caplog.text


def test_a_server_names_the_process_it_started_and_none_before_it_starts(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    (root / "main.py").write_text("def ordinary():\n    return 1\n", encoding="utf-8")

    assert _create_ls(LanguageServerId.PYTHON, repo_path=str(root)).process_id() is None
    with start_ls_context(ls_id=LanguageServerId.PYTHON, repo_path=str(root)) as ls:
        pid = ls.process_id()

        assert pid is not None
        assert psutil.pid_exists(pid)


def test_a_server_started_again_after_a_stop_serves_the_symbols_of_its_files(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    (root / "main.py").write_text("def ordinary():\n    return 1\n", encoding="utf-8")

    with start_ls_context(ls_id=LanguageServerId.PYTHON, repo_path=str(root)) as ls:
        ls.request_document_symbols("main.py")
        ls.save_cache()
        ls.stop()
        ls.start()
        names = [symbol["name"] for symbol in ls.request_document_symbols("main.py").root_symbols]

    assert names == ["ordinary"]


def test_a_symbol_tree_requested_within_a_missing_or_ignored_path_is_refused(tmp_path: Path) -> None:
    (tmp_path / "build").mkdir()
    ls = _create_ls(LanguageServerId.PYTHON, repo_path=str(tmp_path), ignored_paths=["build"])

    with pytest.raises(FileNotFoundError):
        ls.request_full_symbol_tree(within_relative_path="missing")
    with pytest.raises(ValueError, match="ignored"):
        ls.request_full_symbol_tree(within_relative_path="build")


def test_a_workspace_root_that_is_ignored_adds_no_symbol(tmp_path: Path) -> None:
    (tmp_path / "build").mkdir()
    (tmp_path / "build" / "out.py").write_text("def built():\n    return 1\n", encoding="utf-8")

    ls = _create_ls(LanguageServerId.PYTHON, repo_path=str(tmp_path), ignored_paths=["build"], workspace_folders=["build"])

    assert ls.request_full_symbol_tree() == []


def test_a_directory_that_cannot_be_listed_adds_no_symbol(tmp_path: Path) -> None:
    (tmp_path / "locked").mkdir()
    (tmp_path / "locked").chmod(0)
    try:
        ls = _create_ls(LanguageServerId.PYTHON, repo_path=str(tmp_path))
        # the root's package symbol holds nothing of the directory it cannot list
        assert ls.request_full_symbol_tree()[0]["children"] == []
    finally:
        (tmp_path / "locked").chmod(0o755)


def test_an_entry_with_no_path_relative_to_the_repository_adds_no_symbol(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "main.py").write_text("def main():\n    return 1\n", encoding="utf-8")
    ls = _create_ls(LanguageServerId.PYTHON, repo_path=str(tmp_path))
    relpath = os.path.relpath
    drive_mismatch = MagicMock(side_effect=ValueError("path is on mount 'D:', start on mount 'C:'"))
    # the file's entry is on another drive than the repository, as on Windows, so it has no path relative to it
    monkeypatch.setattr(
        os.path, "relpath", lambda path, start=os.curdir: drive_mismatch() if path.endswith("main.py") else relpath(path, start)
    )

    assert ls.request_full_symbol_tree()[0]["children"] == []


def test_a_walk_whose_deadline_has_passed_adds_no_symbol(tmp_path: Path) -> None:
    (tmp_path / "main.py").write_text("def main():\n    return 1\n", encoding="utf-8")
    ls = _create_ls(LanguageServerId.PYTHON, repo_path=str(tmp_path))
    deadline = SearchDeadline(time.monotonic())

    context = contextvars.copy_context()
    context.run(SEARCH_DEADLINE.set, deadline)
    symbols = context.run(ls.request_full_symbol_tree)

    # the root's package symbol holds nothing: the walk stopped at its first entry, and says it was cut short
    assert symbols[0]["children"] == []
    assert deadline.cut_short


def test_a_directory_overview_stops_at_its_deadline(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "main.py").write_text("def main():\n    return 1\n", encoding="utf-8")
    ls = _create_ls(LanguageServerId.PYTHON, repo_path=str(tmp_path))
    deadline = SearchDeadline(time.monotonic())

    context = contextvars.copy_context()
    context.run(SEARCH_DEADLINE.set, deadline)
    assert context.run(ls.request_dir_overview, "pkg") == {}
    assert deadline.cut_short

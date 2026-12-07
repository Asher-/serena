"""tests for the languages a newly configured project is given, and for its activation, neither of which lists a directory of the project tree."""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from serena.agent import SerenaAgent
from serena.config.serena_config import ProjectConfig, RegisteredProject, SerenaConfig
from serena.ls_manager import LanguageServerManager
from serena.project import Project
from solidlsp.ls_config import LanguageServerId
from test.serena.ends import config_closed_with_test


def _serena_config() -> SerenaConfig:
    config = config_closed_with_test(SerenaConfig(gui_log_window=False, web_dashboard=False, log_level=logging.ERROR))
    config.projects = []
    return config


@pytest.fixture(scope="module")
def git_layout(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """
    A directory holding ``main``, made by ``git init`` without template files, and ``worktree``, a linked worktree of
    it made by ``git worktree add --relative-paths``, so that the pair stays valid when copied elsewhere. Git runs once
    per module, during module setup, and pytest removes the directory with its other temporary directories.

    The git binary is resolved through ``git --exec-path``: where ``git`` on PATH is a launcher (as macOS's
    /usr/bin/git is), each call through it costs a tool lookup that would otherwise put the setup over its time bound.
    Without template files (sample hooks, ``info/exclude``, ``description``), each test's copy of the layout holds only
    the files git needs for the pair.
    """
    git = os.path.join(subprocess.run(["git", "--exec-path"], check=True, capture_output=True, text=True).stdout.strip(), "git")
    root = tmp_path_factory.mktemp("activation-git-layout")
    main = root / "main"
    subprocess.run([git, "init", "--quiet", "--template=", str(main)], check=True, capture_output=True)
    subprocess.run(
        [git, "-C", str(main), "worktree", "add", "--quiet", "--relative-paths", "--orphan", "-b", "worktree", str(root / "worktree")],
        check=True,
        capture_output=True,
    )
    return root


def _main_checkout_with_worktree(git_layout: Path, tmp_path: Path) -> tuple[Path, Path]:
    """
    :return: a main checkout and a linked worktree of it, copied from the layout git made (:func:`git_layout`): the
        worktree's ``.git`` file names its git directory under the main checkout's ``.git/worktrees``, whose
        ``commondir`` names the main ``.git``
    """
    shutil.copytree(git_layout, tmp_path, symlinks=True, dirs_exist_ok=True)
    main = tmp_path / "main"
    (main / "a.py").write_text("x = 1\n")
    return main, tmp_path / "worktree"


def _register(config: SerenaConfig, root: Path, language_servers: list[LanguageServerId]) -> None:
    project = Project(
        project_root=str(root),
        project_config=ProjectConfig(project_name=root.name, language_servers=language_servers),
        serena_config=config,
    )
    config.projects.append(RegisteredProject.from_project_instance(project))


def _worktree_with_a_memory(git_layout: Path, tmp_path: Path, config: SerenaConfig) -> Path:
    """
    :return: a linked worktree (:func:`_main_checkout_with_worktree`) holding one memory, whose main checkout is
        registered in ``config`` with the Python language server
    """
    main, worktree = _main_checkout_with_worktree(git_layout, tmp_path)
    _register(config, main, [LanguageServerId.PYTHON])
    memories = worktree / ".serena" / "memories"
    memories.mkdir(parents=True)
    (memories / "notes.md").write_text("notes\n")
    return worktree


@pytest.fixture
def no_tree_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """
    Records every directory listed through os.scandir, os.listdir or os.walk, from any thread, for the whole test;
    the test fails if any directory of its trees (under tmp_path) was listed.
    """
    listed: list[str] = []

    def recording(real: Callable[..., Any]) -> Callable[..., Any]:
        def record(path: Any = ".", *args: Any, **kwargs: Any) -> Any:
            if not isinstance(path, int):
                listed.append(os.path.realpath(os.fspath(path)))
            return real(path, *args, **kwargs)

        return record

    for name in ("scandir", "listdir", "walk"):
        monkeypatch.setattr(os, name, recording(getattr(os, name)))
    yield
    root = os.path.realpath(tmp_path)
    scanned = [path for path in listed if path == root or path.startswith(root + os.sep)]
    assert not scanned, f"directories of the project trees were listed: {scanned}"


@pytest.fixture
def no_server_start(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Builds every language server manager as a stand-in that starts no server and lists no directory, since the agent's
    shutdown lets a start of a project's servers that an activation decided end first.
    """

    def stand_in(*args: Any) -> LanguageServerManager:
        manager = MagicMock(spec=LanguageServerManager)
        manager.get_active_language_server_ids.return_value = []
        manager.get_unavailable_languages.return_value = {}
        return manager

    monkeypatch.setattr(LanguageServerManager, "from_languages", staticmethod(stand_in))


class TestLanguagesOfANewProject:
    def test_a_worktree_takes_the_languages_of_its_registered_main_checkout(
        self, git_layout: Path, tmp_path: Path, no_tree_scan: None
    ) -> None:
        config = _serena_config()
        main, worktree = _main_checkout_with_worktree(git_layout, tmp_path)
        _register(config, main, [LanguageServerId.PYTHON, LanguageServerId.GO])

        project_config = ProjectConfig.autogenerate(worktree, config, save_to_disk=False)

        assert project_config.language_servers == [LanguageServerId.PYTHON, LanguageServerId.GO]

    def test_a_worktree_whose_main_checkout_is_not_registered_has_no_languages(
        self, git_layout: Path, tmp_path: Path, no_tree_scan: None
    ) -> None:
        config = _serena_config()
        _, worktree = _main_checkout_with_worktree(git_layout, tmp_path)

        project_config = ProjectConfig.autogenerate(worktree, config, save_to_disk=False)

        assert project_config.language_servers == []

    def test_a_main_checkout_has_no_languages_without_a_scan(self, git_layout: Path, tmp_path: Path, no_tree_scan: None) -> None:
        config = _serena_config()
        main, _ = _main_checkout_with_worktree(git_layout, tmp_path)

        project_config = ProjectConfig.autogenerate(main, config, save_to_disk=False)

        assert project_config.language_servers == []

    def test_a_git_file_naming_no_git_directory_gives_no_languages(self, git_layout: Path, tmp_path: Path, no_tree_scan: None) -> None:
        config = _serena_config()
        main, worktree = _main_checkout_with_worktree(git_layout, tmp_path)
        _register(config, main, [LanguageServerId.PYTHON])
        (worktree / ".git").write_text("not a git pointer\n")

        project_config = ProjectConfig.autogenerate(worktree, config, save_to_disk=False)

        assert project_config.language_servers == []

    def test_a_git_directory_without_commondir_gives_no_languages(self, git_layout: Path, tmp_path: Path, no_tree_scan: None) -> None:
        config = _serena_config()
        main, worktree = _main_checkout_with_worktree(git_layout, tmp_path)
        _register(config, main, [LanguageServerId.PYTHON])
        (main / ".git" / "worktrees" / "worktree" / "commondir").unlink()

        project_config = ProjectConfig.autogenerate(worktree, config, save_to_disk=False)

        assert project_config.language_servers == []

    def test_a_worktree_of_a_bare_repository_gives_no_languages(self, git_layout: Path, tmp_path: Path, no_tree_scan: None) -> None:
        config = _serena_config()
        main, worktree = _main_checkout_with_worktree(git_layout, tmp_path)
        _register(config, main, [LanguageServerId.PYTHON])
        bare_worktree_git_dir = tmp_path / "repo.git" / "worktrees" / "worktree"
        bare_worktree_git_dir.mkdir(parents=True)
        (bare_worktree_git_dir / "commondir").write_text("../..\n")
        (worktree / ".git").write_text(f"gitdir: {bare_worktree_git_dir}\n")

        project_config = ProjectConfig.autogenerate(worktree, config, save_to_disk=False)

        assert project_config.language_servers == []

    def test_an_undecodable_git_file_gives_no_languages(self, git_layout: Path, tmp_path: Path, no_tree_scan: None) -> None:
        config = _serena_config()
        main, worktree = _main_checkout_with_worktree(git_layout, tmp_path)
        _register(config, main, [LanguageServerId.PYTHON])
        (worktree / ".git").write_bytes(b"gitdir: \xff\xfe\n")

        project_config = ProjectConfig.autogenerate(worktree, config, save_to_disk=False)

        assert project_config.language_servers == []

    def test_an_undecodable_commondir_gives_no_languages(self, git_layout: Path, tmp_path: Path, no_tree_scan: None) -> None:
        config = _serena_config()
        main, worktree = _main_checkout_with_worktree(git_layout, tmp_path)
        _register(config, main, [LanguageServerId.PYTHON])
        (main / ".git" / "worktrees" / "worktree" / "commondir").write_bytes(b"\xff\xfe\n")

        project_config = ProjectConfig.autogenerate(worktree, config, save_to_disk=False)

        assert project_config.language_servers == []


class TestActivationOfANewWorktree:
    def test_activation_returns_within_a_second_with_the_main_checkouts_languages(
        self, git_layout: Path, tmp_path: Path, no_tree_scan: None, no_server_start: None
    ) -> None:
        config = _serena_config()
        worktree = _worktree_with_a_memory(git_layout, tmp_path, config)
        agent = SerenaAgent(project=None, serena_config=config)

        try:
            started = time.monotonic()
            activated = agent.activate_project_from_path_or_name(str(worktree))
            elapsed = time.monotonic() - started
            active = agent.get_active_project()
            message = agent.get_project_activation_message(agent.get_calling_session_id())
        finally:
            agent.on_shutdown(timeout=5)

        assert activated
        assert elapsed <= 1.0
        assert active is not None
        assert active.project_config.language_servers == [LanguageServerId.PYTHON]
        assert str(active.project_root) in message


@dataclass
class _PointerCase:
    """
    An inactive agent, constructed during setup, and the root of the registered project it is to activate, which
    leaves the memory tools in ``excluded_tools`` inactive.
    """

    agent: SerenaAgent
    root: Path
    excluded_tools: list[str]


class TestActivationMessageMemoryPointers:
    """
    Covers the activation message's pointers to the memory tools, for each memory tool the activated project leaves
    inactive.
    """

    @pytest.fixture(
        params=[[], ["list_memories"], ["check_onboarding_performed"], ["read_memory"]],
        ids=["all-active", "without-list-memories", "without-onboarding-check", "without-read-memory"],
    )
    def pointer_case(self, request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[_PointerCase]:
        config = _serena_config()
        root = tmp_path / "project"
        root.mkdir()
        project = Project(
            project_root=str(root),
            project_config=ProjectConfig(project_name="project", language_servers=[], excluded_tools=request.param),
            serena_config=config,
        )
        config.projects.append(RegisteredProject.from_project_instance(project))
        agent = SerenaAgent(project=None, serena_config=config)
        yield _PointerCase(agent=agent, root=root, excluded_tools=request.param)
        agent.on_shutdown(timeout=5)

    def test_the_message_points_to_each_memory_tool_the_project_leaves_active(self, pointer_case: _PointerCase) -> None:
        agent = pointer_case.agent
        agent.activate_project_from_path_or_name(str(pointer_case.root))
        message = agent.get_project_activation_message(agent.get_calling_session_id())

        reads_memories = "read_memory" not in pointer_case.excluded_tools
        assert ("`read_memory`" in message) == reads_memories
        assert ("`list_memories`" in message) == (reads_memories and "list_memories" not in pointer_case.excluded_tools)
        assert ("`check_onboarding_performed`" in message) == (
            reads_memories and "check_onboarding_performed" not in pointer_case.excluded_tools
        )

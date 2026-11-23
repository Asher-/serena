"""
Looking up the projects of a Serena configuration's registry by the directory their root names.
"""

import time
from collections.abc import Callable
from pathlib import Path

from serena.config.serena_config import ProjectConfig, ProjectRegistry, RegisteredProject


def _registered(root: Path) -> RegisteredProject:
    root.mkdir()
    return RegisteredProject(project_root=str(root), project_config=ProjectConfig(project_name=root.name, language_servers=[]))


def test_a_path_naming_a_registered_root_finds_its_project(
    tmp_path: Path, new_registry: Callable[[list[RegisteredProject]], ProjectRegistry]
) -> None:
    project = _registered(tmp_path / "alpha")
    registry = new_registry([project])
    (tmp_path / "link").symlink_to(tmp_path / "alpha")

    assert registry.find_by_root(tmp_path / "alpha") is project
    assert registry.find_by_root(str(tmp_path / "link")) is project
    assert registry.find_by_root(tmp_path / "beta" / ".." / "alpha") is project


def test_a_path_naming_no_registered_root_finds_nothing(
    tmp_path: Path, new_registry: Callable[[list[RegisteredProject]], ProjectRegistry]
) -> None:
    registry = new_registry([_registered(tmp_path / "alpha")])
    (tmp_path / "beta").mkdir()

    assert registry.find_by_root(tmp_path / "beta") is None
    assert registry.find_by_root(tmp_path / "missing") is None


def _unborn(root: Path) -> RegisteredProject:
    """:return: a project registered at a root that names no directory"""
    return RegisteredProject(project_root=str(root), project_config=ProjectConfig(project_name=root.name, language_servers=[]))


def _fastest_lookup(registry: ProjectRegistry, project: RegisteredProject) -> float:
    """:return: the shortest of many lookups of the project by root and by name, in seconds"""
    root, name = Path(project.project_root), project.project_config.project_name
    fastest = float("inf")
    for _ in range(200):
        start = time.perf_counter()
        assert registry.find_by_root(root) is project
        assert registry.find_by_name(name) == [project]
        fastest = min(fastest, time.perf_counter() - start)
    return fastest


def test_a_lookup_takes_as_long_among_hundreds_of_projects_as_among_one(
    tmp_path: Path, new_registry: Callable[[list[RegisteredProject]], ProjectRegistry]
) -> None:
    """
    The shortest of many lookups is compared, so that a stalled file-system call in one of them does not decide the
    outcome; a lookup that went through the registered projects one by one would take about 256 times as long. The
    roots name no directory, so that the registrations create none.
    """
    alone = _unborn(tmp_path / "alone")
    many = [_unborn(tmp_path / f"p{i}") for i in range(256)]

    one = _fastest_lookup(new_registry([alone]), alone)
    hundreds = _fastest_lookup(new_registry(many), many[128])

    assert hundreds < 4 * one + 0.0001

"""
Looking up the projects of a Serena configuration's registry by the directory their root names.
"""

from pathlib import Path

from serena.config.serena_config import ProjectConfig, ProjectRegistry, RegisteredProject


def _registered(root: Path) -> RegisteredProject:
    root.mkdir()
    return RegisteredProject(project_root=str(root), project_config=ProjectConfig(project_name=root.name, language_servers=[]))


def test_a_path_naming_a_registered_root_finds_its_project(tmp_path: Path) -> None:
    project = _registered(tmp_path / "alpha")
    registry = ProjectRegistry([project])
    (tmp_path / "link").symlink_to(tmp_path / "alpha")

    assert registry.find_by_root(tmp_path / "alpha") is project
    assert registry.find_by_root(str(tmp_path / "link")) is project
    assert registry.find_by_root(tmp_path / "beta" / ".." / "alpha") is project


def test_a_path_naming_no_registered_root_finds_nothing(tmp_path: Path) -> None:
    registry = ProjectRegistry([_registered(tmp_path / "alpha")])
    (tmp_path / "beta").mkdir()

    assert registry.find_by_root(tmp_path / "beta") is None
    assert registry.find_by_root(tmp_path / "missing") is None

"""
The project registry of Serena's configuration: a lookup costs the same however many projects are registered,
and saves made at the same time each reach the configuration file.
"""

import os
import statistics
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from serena.config.serena_config import ProjectConfig, RegisteredProject, SerenaConfig, SerenaPaths
from serena.util.yaml import load_yaml

_LOOKUPS = 100
_SMALL_REGISTRY = 1
_LARGE_REGISTRY = 250
_SAVING_THREADS = 5


def _registered_config(directory: Path, count: int) -> tuple[SerenaConfig, Path]:
    """
    :return: a configuration with the given number of projects registered, and the root of the last one registered
    """
    config = SerenaConfig()
    directory.mkdir()
    root = directory
    for i in range(count):
        root = directory / f"{directory.name}_{i}"
        root.mkdir()
        project_config = ProjectConfig(project_name=root.name, language_servers=[])
        config.add_registered_project(RegisteredProject(project_root=str(root), project_config=project_config))
    return config, root


def _median_seconds(call: Callable[[], object]) -> float:
    durations = []
    for _ in range(_LOOKUPS):
        start = time.perf_counter()
        call()
        durations.append(time.perf_counter() - start)
    return statistics.median(durations)


@pytest.mark.parametrize("by_name", [False, True], ids=["by_root", "by_name"])
def test_a_lookup_takes_no_longer_with_many_registered_projects_than_with_one(work_dir: Path, by_name: bool) -> None:
    small_config, small_root = _registered_config(work_dir / "small", _SMALL_REGISTRY)
    large_config, large_root = _registered_config(work_dir / "large", _LARGE_REGISTRY)
    small_key = small_root.name if by_name else str(small_root)
    large_key = large_root.name if by_name else str(large_root)
    assert small_config.get_registered_project(small_key) is not None
    assert large_config.get_registered_project(large_key) is not None

    small = _median_seconds(lambda: small_config.get_registered_project(small_key))
    large = _median_seconds(lambda: large_config.get_registered_project(large_key))

    assert large < 3 * small + 20e-6, f"a lookup among {_LARGE_REGISTRY} projects took {large:.2e}s, among one {small:.2e}s"


def test_a_lookup_by_a_case_variant_of_the_root_finds_the_project_exactly_when_the_filesystem_names_the_same_directory(
    work_dir: Path,
) -> None:
    config, root = _registered_config(work_dir / "CaseProbe", _SMALL_REGISTRY)
    variant = root.parent / root.name.swapcase()
    names_same_directory = os.path.exists(variant) and os.path.samefile(root, variant)

    found = config.get_registered_project(str(variant))

    assert (found is not None and found.project_root == root.resolve()) == names_same_directory


def test_saves_made_at_the_same_time_each_reach_the_configuration_file(work_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = work_dir / "home"
    home.mkdir()
    monkeypatch.setattr(SerenaPaths(), "serena_user_home_dir", str(home))
    configs = [SerenaConfig.from_config_file() for _ in range(_SAVING_THREADS)]
    roots = []
    for i in range(_SAVING_THREADS):
        root = work_dir / f"saved_{i}"
        root.mkdir()
        roots.append(root)
    all_ready = threading.Barrier(_SAVING_THREADS, timeout=30)
    errors: list[BaseException] = []

    def register(config: SerenaConfig, root: Path) -> None:
        all_ready.wait()
        try:
            project_config = ProjectConfig.autogenerate(root, config, project_name=root.name, languages=[])
            config.add_registered_project(RegisteredProject(project_root=str(root), project_config=project_config))
        except BaseException as e:
            errors.append(e)

    threads = [threading.Thread(target=register, args=(config, root)) for config, root in zip(configs, roots, strict=True)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == []
    on_file = {str(Path(root).resolve()) for root in load_yaml(str(home / SerenaConfig.CONFIG_FILE))["projects"]}
    assert on_file == {str(root.resolve()) for root in roots}

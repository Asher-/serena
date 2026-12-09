"""
A pytest process makes its files under the scratch base it is given, and leaves nothing there when it ends
(bug://serena/test/repositories/residue, bug://serena/test/restart/root/residue).
"""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

import pytest

from solidlsp.util import supervise
from test.conftest import REPOSITORY_ROOT, SCRATCH_ROOT
from test.probe_session import probe_session_command

_PROBE = REPOSITORY_ROOT / "test" / "serena" / "scratch_probe.py"
"""the file of the probe tests"""


def _supervisor_found() -> bool:
    """:return: whether a brain-supervise program is found to run a language server under"""
    try:
        supervise.program()
    except FileNotFoundError:
        return False
    return True


def _run_probe(tmp_path: Path, pytestconfig: pytest.Config, tests: list[str], *options: str) -> tuple[Path, dict[str, Path]]:
    """
    Runs a pytest session on probe tests, given an empty scratch base of its own, and asserts that it passes.

    :param tmp_path: the directory to hold the probe tests' records
    :param pytestconfig: the configuration of this session, whose ini file the probe session uses
    :param tests: the names of the probe tests to run
    :param options: further options of the probe session
    :return: the scratch base and the path each probe test recorded, by its role
    """
    base, records = Path(tempfile.mkdtemp(prefix="b", dir=SCRATCH_ROOT)), tmp_path / "records"
    records.mkdir()
    environment = {**os.environ, "SERENA_TEST_SCRATCH_BASE": str(base), "SCRATCH_PROBE_RECORDS": str(records)}
    environment["PYTHONPATH"] = os.pathsep.join(filter(None, [str(REPOSITORY_ROOT), os.environ.get("PYTHONPATH")]))
    command = probe_session_command(pytestconfig, REPOSITORY_ROOT, *options, *(f"{_PROBE}::{test}" for test in tests))
    # run in the base, so that the session's socket paths, relative to its working directory, do not lengthen with this one's
    run = subprocess.run(command, cwd=base, env=environment, capture_output=True, text=True, timeout=600, check=False)
    assert run.returncode == 0, run.stdout + run.stderr
    return base, {record.name: Path(record.read_text()) for record in records.iterdir()}


def _assert_all_inside(recorded: dict[str, Path], base: Path) -> None:
    for path in recorded.values():
        assert path.resolve().is_relative_to(base.resolve()), path


def test_a_pytest_process_makes_its_files_under_the_scratch_base_it_is_given(tmp_path: Path, pytestconfig: pytest.Config) -> None:
    base, recorded = _run_probe(tmp_path, pytestconfig, ["test_home_and_temp_directory"])

    assert set(recorded) == {"home", "temp"}
    _assert_all_inside(recorded, base)


_RESIDUE_PROBES = ["temp_directory", "child_temp_file", "killed_child", "fixture_repository", "work_dir", "language_server"]
"""the roles of the paths the probe tests of a run make or take, each recorded by the probe test test_<role>"""


@pytest.mark.skipif(not _supervisor_found(), reason="no brain-supervise program is found to run a language server under")
def test_a_pytest_run_with_workers_and_a_language_server_leaves_nothing_under_its_scratch_base(
    tmp_path: Path, pytestconfig: pytest.Config
) -> None:
    base, recorded = _run_probe(tmp_path, pytestconfig, [f"test_{role}" for role in _RESIDUE_PROBES], "-n", "2")

    assert set(recorded) == set(_RESIDUE_PROBES)
    _assert_all_inside(recorded, base)
    assert list(base.iterdir()) == []


_SOCKET_TESTS = [
    "test/serena/test_launch_coordinator.py",
    "test/serena/test_pipe_transport.py",
    "test/serena/test_start_mcp_server.py",
    "test/serena/test_mcp_pipe_integration.py",
    "test/serena/test_routes_g3_launcher.py",
]
"""the launcher and pipe-socket test files, which bind their AF_UNIX sockets in socket directories"""


def test_a_pytest_run_of_the_socket_tests_leaves_nothing_under_its_scratch_base(tmp_path: Path, pytestconfig: pytest.Config) -> None:
    sockets = [str(REPOSITORY_ROOT / path) for path in _SOCKET_TESTS]
    base, recorded = _run_probe(tmp_path, pytestconfig, ["test_killed_socket_child"], "-n", "2", *sockets)

    assert set(recorded) == {"killed_socket_child", "killed_launcher_child"}
    _assert_all_inside(recorded, base)
    assert list(base.iterdir()) == []

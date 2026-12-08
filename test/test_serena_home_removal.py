"""
Each pytest process removes the serena home it made when its session ends (bug://serena/test/home/residue), and no other
process's home.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from test.conftest import SCRATCH_ROOT

_REPOSITORY_ROOT = SCRATCH_ROOT.parents[1]


def _start_probe(tmp_path: Path, name: str, pytestconfig: pytest.Config, *options: str) -> tuple[subprocess.Popen[str], Path]:
    """
    Starts a pytest process on one test that records the serena home of the process running that test.

    :param tmp_path: the directory holding the probe's test file and its record
    :param name: the name distinguishing this probe's files from those of another probe in the same directory
    :param pytestconfig: the configuration of this session, whose ini file the probe's session uses
    :param options: further command-line options of the probe's session
    :return: the probe's process and the file to which its test writes the path of its serena home
    """
    record = tmp_path / f"{name}.home"
    probe = tmp_path / f"test_{name}.py"
    probe.write_text(
        f'import os\nimport pathlib\n\n\ndef test_probe():\n    pathlib.Path({str(record)!r}).write_text(os.environ["SERENA_HOME"])\n'
    )
    process = subprocess.Popen(
        [sys.executable, "-m", "pytest", "-c", str(pytestconfig.inipath), "--rootdir", str(tmp_path), "-p", "no:cacheprovider"]
        + ["-p", "test.conftest", "-q", *options, str(probe)],
        cwd=_REPOSITORY_ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    return process, record


def test_a_pytest_process_removes_the_serena_home_it_made(tmp_path: Path, pytestconfig: pytest.Config) -> None:
    process, record = _start_probe(tmp_path, "single", pytestconfig)
    output, _ = process.communicate(timeout=300)

    assert process.returncode == 0, output
    assert not Path(record.read_text()).exists()


def test_two_concurrent_pytest_processes_each_remove_the_serena_home_it_made(tmp_path: Path, pytestconfig: pytest.Config) -> None:
    first, first_record = _start_probe(tmp_path, "first", pytestconfig)
    second, second_record = _start_probe(tmp_path, "second", pytestconfig)
    first_output, _ = first.communicate(timeout=300)
    second_output, _ = second.communicate(timeout=300)

    assert first.returncode == 0, first_output
    assert second.returncode == 0, second_output
    assert not Path(first_record.read_text()).exists()
    assert not Path(second_record.read_text()).exists()


def test_an_xdist_worker_removes_the_serena_home_it_made(tmp_path: Path, pytestconfig: pytest.Config) -> None:
    process, record = _start_probe(tmp_path, "worker", pytestconfig, "-n", "2")
    output, _ = process.communicate(timeout=300)

    assert process.returncode == 0, output
    assert not Path(record.read_text()).exists()

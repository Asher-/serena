"""
A pytest process makes its files under the scratch base it is given, and leaves nothing there when it ends
(bug://serena/test/repositories/residue, bug://serena/test/restart/root/residue).
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from solidlsp.util import supervise
from test.conftest import REPOSITORY_ROOT


def _run_probe(tmp_path: Path, pytestconfig: pytest.Config, probe_body: str, *options: str) -> tuple[Path, dict[str, Path]]:
    """
    Runs a pytest process, given an empty scratch base of its own, on a probe file, and asserts that it passes.

    :param tmp_path: the directory holding the probe's file, its scratch base and its records
    :param pytestconfig: the configuration of this session, whose ini file the probe's session uses
    :param probe_body: the probe's tests, each of which writes the paths it made or took with ``record(name, path)``
    :param options: further command-line options of the probe's session
    :return: the scratch base and the path each probe test recorded, by name
    """
    # the probe's scratch base, its records and its file
    base = tmp_path / "base"
    base.mkdir()
    records = tmp_path / "records"
    records.mkdir()
    probe = tmp_path / "test_probe.py"
    probe.write_text(
        "import os\nimport pathlib\nimport signal\nimport subprocess\nimport sys\nimport tempfile\n\nimport pytest\n\n\n"
        f"def record(name, path):\n    pathlib.Path({str(records)!r}, name).write_text(str(path))\n\n\n{probe_body}"
    )

    # the probe's session, run to its end
    process = subprocess.run(
        [sys.executable, "-m", "pytest", "-c", str(pytestconfig.inipath), "--rootdir", str(tmp_path), "-p", "no:cacheprovider"]
        + ["-p", "test.conftest", "-q", *options, str(probe)],
        cwd=REPOSITORY_ROOT,
        env={**os.environ, "SERENA_TEST_SCRATCH_BASE": str(base)},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=600,
        check=False,
    )
    assert process.returncode == 0, process.stdout

    return base, {record.name: Path(record.read_text()) for record in records.iterdir()}


def test_a_pytest_process_makes_its_files_under_the_scratch_base_it_is_given(tmp_path: Path, pytestconfig: pytest.Config) -> None:
    base, recorded = _run_probe(
        tmp_path,
        pytestconfig,
        "def test_probe():\n    record('home', os.environ['SERENA_HOME'])\n    record('temp', tempfile.gettempdir())\n",
    )

    assert set(recorded) == {"home", "temp"}
    for path in recorded.values():
        assert path.resolve().is_relative_to(base.resolve()), path


def test_a_pytest_run_with_workers_and_a_language_server_leaves_nothing_under_its_scratch_base(
    tmp_path: Path, pytestconfig: pytest.Config
) -> None:
    base, recorded = _run_probe(
        tmp_path,
        pytestconfig,
        "def test_temp_directory():\n"
        "    record('temp_directory', tempfile.mkdtemp())\n\n\n"
        "def test_child_temp_file():\n"
        "    program = 'import os, tempfile; handle, path = tempfile.mkstemp(); os.close(handle); print(path)'\n"
        "    child = subprocess.run([sys.executable, '-c', program], capture_output=True, text=True, check=True)\n"
        "    record('child_temp_file', child.stdout.strip())\n\n\n"
        "def test_killed_child():\n"
        "    program = 'import os, signal, tempfile, test.conftest; print(tempfile.gettempdir(), flush=True); os.kill(os.getpid(), signal.SIGKILL)'\n"
        "    child = subprocess.run([sys.executable, '-c', program], capture_output=True, text=True)\n"
        "    assert child.returncode == -signal.SIGKILL, child.stderr\n"
        "    record('killed_child', child.stdout.strip())\n\n\n"
        "def test_fixture_repository():\n"
        "    from solidlsp.ls_config import LanguageServerId\n"
        "    from test.conftest import get_repo_path\n\n"
        "    record('fixture_repository', get_repo_path(LanguageServerId.PYTHON))\n\n\n"
        "def test_language_server():\n"
        "    from solidlsp.ls_config import LanguageServerId\n"
        "    from solidlsp.util import supervise\n"
        "    from test.conftest import start_ls_context\n\n"
        "    if not os.environ.get(supervise.PROGRAM_ENV):\n"
        "        pytest.skip('BRAIN_SUPERVISE names no program')\n"
        "    with start_ls_context(LanguageServerId.PYTHON) as server:\n"
        "        record('language_server', server.repository_root_path)\n",
        "-n",
        "2",
    )

    # what the probe's tests made or took, the language server's only where a supervisor runs it
    expected = {"temp_directory", "child_temp_file", "killed_child", "fixture_repository"}
    if os.environ.get(supervise.PROGRAM_ENV):
        expected.add("language_server")
    assert set(recorded) == expected
    for path in recorded.values():
        assert path.resolve().is_relative_to(base.resolve()), path

    # nothing of it left
    assert list(base.iterdir()) == []

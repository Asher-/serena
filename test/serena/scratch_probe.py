"""
The probe tests of the sessions test/test_scratch_directory.py runs. Each records a path it made or took in a file named
after the path's role, in the directory SCRATCH_PROBE_RECORDS names.
"""

import os
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

from solidlsp.ls_config import LanguageServerId
from test.conftest import get_repo_path, start_ls_context


def _record(name: str, path: str | Path) -> None:
    Path(os.environ["SCRATCH_PROBE_RECORDS"], name).write_text(str(path))


def test_home_and_temp_directory() -> None:
    _record("home", os.environ["SERENA_HOME"])
    _record("temp", tempfile.gettempdir())


def test_temp_directory() -> None:
    _record("temp_directory", tempfile.mkdtemp())


def test_child_temp_file() -> None:
    program = "import os, tempfile; handle, path = tempfile.mkstemp(); os.close(handle); print(path)"
    child = subprocess.run([sys.executable, "-c", program], capture_output=True, text=True, check=True)
    _record("child_temp_file", child.stdout.strip())


def test_killed_child() -> None:
    program = "import os, signal, tempfile, test.conftest; print(tempfile.gettempdir(), flush=True); os.kill(os.getpid(), signal.SIGKILL)"
    child = subprocess.run([sys.executable, "-c", program], capture_output=True, text=True, check=False)
    assert child.returncode == -signal.SIGKILL, child.stderr
    _record("killed_child", child.stdout.strip())


def test_fixture_repository() -> None:
    _record("fixture_repository", get_repo_path(LanguageServerId.PYTHON))


def test_work_dir(work_dir: Path) -> None:
    _record("work_dir", work_dir)


def test_language_server() -> None:
    with start_ls_context(LanguageServerId.PYTHON) as server:
        _record("language_server", server.repository_root_path)


def test_killed_socket_child() -> None:
    program = (
        "import os, signal, socket, test.conftest; from test.socket_directory import socket_directory; "
        "directory = socket_directory(); listener = socket.socket(socket.AF_UNIX); listener.bind(str(directory / 'probe.sock')); "
        "print(directory.resolve(), flush=True); os.kill(os.getpid(), signal.SIGKILL)"
    )
    child = subprocess.run([sys.executable, "-c", program], capture_output=True, text=True, check=False)
    assert child.returncode == -signal.SIGKILL, child.stderr
    _record("killed_socket_child", child.stdout.strip())

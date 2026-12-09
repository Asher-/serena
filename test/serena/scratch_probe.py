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


_SOCKET_CHILD = """
import os, signal, socket, threading, time
import test.conftest
from serena.jetbrains import launcher
from serena.jetbrains.launcher import LaunchCommand, PluginServerLaunchers
from test.socket_directory import socket_directory


class Blocking(LaunchCommand):
    identity = "probe"

    def run(self, project_root: str) -> None:
        threading.Event().wait()


bound, launchers = socket_directory(), socket_directory()
listener = socket.socket(socket.AF_UNIX)
listener.bind(str(bound / "probe.sock"))
launcher._directory = lambda: launchers
threading.Thread(target=PluginServerLaunchers.launch, args=(Blocking(), os.getcwd()), daemon=True).start()
deadline = time.monotonic() + 30
while not list(launchers.glob("*.sock")):
    assert time.monotonic() < deadline, "the launcher never listened"
    time.sleep(0.05)
print(bound.resolve(), launchers.resolve(), sep="\\n", flush=True)
os.kill(os.getpid(), signal.SIGKILL)
"""
"""a child that binds a socket in one directory of the helper, starts a launcher whose command blocks in another, prints both
directories and is killed"""


def test_killed_socket_child() -> None:
    child = subprocess.run([sys.executable, "-c", _SOCKET_CHILD], capture_output=True, text=True, check=False)
    assert child.returncode == -signal.SIGKILL, child.stderr
    bound, launchers = child.stdout.split()
    _record("killed_socket_child", bound)
    _record("killed_launcher_child", launchers)

"""
Launches of the JetBrains IDE by one launch command, made by several Serena processes at once, run one after another,
and a project a launch already serves is not launched again.
"""

import os
import shlex
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from serena.jetbrains import launch_coordinator

_BOUND = 1.0
"""the seconds within which every wait in these tests ends"""


class _Ide:
    """
    A stand-in for the process of a launch command, run in the launching process, so that these tests measure the
    coordination of the launches and no start of a supervisor: it logs its start, reports it on a FIFO, ends once
    released through another, and logs its end. A project counts as served once a launch for it has ended.
    """

    def __init__(self, directory: Path) -> None:
        self.log = directory / "launches.log"
        self._started = directory / "started"
        self._release = directory / "release"
        os.mkfifo(self._started)
        os.mkfifo(self._release)
        self.command = str(directory / "ide")

    def start(self, command: str | list[str], **options: Any) -> SimpleNamespace:
        """
        :param command: the launch command, ending in the project's root
        :param options: the options of the process start, which the stand-in has no use for
        :return: the launch's process, whose ``communicate`` returns once the launch has ended
        """
        project_root = (shlex.split(command) if isinstance(command, str) else command)[-1]
        self._record(f"start {project_root}")

        def communicate() -> tuple[bytes, bytes]:
            with open(self._started, "w") as started:
                started.write(f"{project_root}\n")
            with open(self._release) as release:
                release.readline()
            self._record(f"end {project_root}")
            return b"", b""

        return SimpleNamespace(communicate=communicate, returncode=0)

    def _record(self, line: str) -> None:
        with open(self.log, "a") as launches:
            launches.write(f"{line}\n")

    def lines(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []

    def serves(self, project: SimpleNamespace) -> bool:
        return f"end {project.project_root}" in self.lines()

    def await_start(self) -> str:
        """:return: the project root of the launch that started next"""
        with open(self._started) as started:
            return started.readline().strip()

    def release(self) -> None:
        with open(self._release, "w") as release:
            release.write("x\n")


@pytest.mark.parametrize("same_project", [False, True], ids=["other-project", "same-project"])
def test_a_process_launching_while_another_launches_waits_for_that_launch_and_launches_only_an_unserved_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, same_project: bool
) -> None:
    ide = _Ide(tmp_path)
    first = SimpleNamespace(project_root=str(tmp_path / "first"), project_name="first")
    second = first if same_project else SimpleNamespace(project_root=str(tmp_path / "second"), project_name="second")
    checked_read, checked_write = os.pipe()

    # the plugin server serves the projects whose launch has ended; the second process reports its first check
    def find_plugin_server(project: SimpleNamespace) -> object | None:
        if os.getpid() != parent:
            os.write(checked_write, b"x")
        return object() if ide.serves(project) else None

    parent = os.getpid()
    monkeypatch.setattr(launch_coordinator, "find_plugin_server", find_plugin_server)
    monkeypatch.setattr(launch_coordinator.supervise, "Popen", ide.start)

    # a second process, forked before any launch of this process is under way, launches once told to
    go_read, go_write = os.pipe()
    pid = os.fork()
    if pid == 0:
        try:
            os.read(go_read, 1)
            launch_coordinator.launch_plugin_server(second, ide.command)
            os._exit(0)
        except BaseException:
            os._exit(1)
    os.close(go_read)

    # the first launch holds the claim while the stand-in has not been released
    first_launch = threading.Thread(target=launch_coordinator.launch_plugin_server, args=(first, ide.command), daemon=True)
    first_launch.start()
    try:
        assert ide.await_start() == first.project_root

        # the second process checks for the plugin server meanwhile, and then waits for the claim
        os.write(go_write, b"x")
        assert os.read(checked_read, 1) == b"x"
        ide.release()
        first_launch.join(_BOUND)
        assert not first_launch.is_alive()
        if not same_project:
            assert ide.await_start() == second.project_root
            ide.release()
    finally:
        os.close(go_write)
        assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 0
        os.close(checked_read)
        os.close(checked_write)

    expected = [f"start {first.project_root}", f"end {first.project_root}"]
    if not same_project:
        expected += [f"start {second.project_root}", f"end {second.project_root}"]
    assert ide.lines() == expected

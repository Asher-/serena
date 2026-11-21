"""
Coordinates the launching of JetBrains IDE instances triggered by Serena's own
`jetbrains_launch_command`, so that concurrent Serena sessions activating different
projects at (nearly) the same time do not race each other into the same IDE launch.
"""
# SPDX-License-Identifier: GPL-3.0-or-later

import hashlib
import logging
import subprocess
import tempfile
from concurrent.futures import Future
from pathlib import Path
from typing import ClassVar

from serena.jetbrains import jetbrains_plugin_client
from serena.project import Project
from solidlsp.util import subprocess_util, supervise
from solidlsp.util.claim_file import ClaimFile

log = logging.getLogger(__name__)


def _claim_path_for_launch_command(launch_command: str | list[str]) -> Path:
    """
    :param launch_command: the configured `jetbrains_launch_command`
    :return: a stable, cross-process claim file path for the given launch command, so that
        concurrent Serena sessions configured with the same launch command contend for the
        same file regardless of which project each of them is activating
    """
    digest = hashlib.sha256(str(launch_command).encode("utf-8")).hexdigest()[:16]
    return Path(tempfile.gettempdir()) / f"serena-jetbrains-launch-{digest}.claim"


def find_plugin_server(project: Project) -> "jetbrains_plugin_client.JetBrainsPluginClient | None":
    """
    :param project: the project to find a matching, already-running plugin server for
    :return: the matching plugin server client, or None if none is currently reachable
    """
    try:
        return jetbrains_plugin_client.JetBrainsPluginClient.from_project(project, log_warning=False)
    except jetbrains_plugin_client.ServerNotFoundError:
        return None


def launch_plugin_server(project: Project, launch_command: str | list[str]) -> None:
    """
    Launches the JetBrains IDE for `project` via `launch_command` unless a plugin server already serves the project,
    one launch at a time among all Serena sessions sharing the launch command (see :class:`_PluginServerLaunch`).

    :param project: the project being activated
    :param launch_command: the base command, to which the project directory is to be added, either as a string
        (e.g. "idea") or as a list of strings (e.g. ["idea", "--wait"])
    """
    _PluginServerLaunch(project, launch_command).run()


class _PluginServerLaunch:
    """
    The launch of the JetBrains IDE for a project by a launch command, one at a time among all Serena sessions sharing
    the command, returning once the launch command has exited.

    Without coordination, several sessions activating different projects at once each independently find no running
    plugin server and race the same launch command against the same IDE config directory; only one IDE process wins the
    JetBrains-side directory lock, and the others fail with a native modal dialog that never surfaces as a subprocess
    exit code. Within a process, the first caller for a command elects itself by one setdefault and every other one
    waits for its launch to end; across processes, the launcher is the process that claims the launch (see
    :class:`ClaimFile`), and the others wait for it to release the claim or end. Each caller whose wait has ended
    checks for the plugin server again, and launches for its own project only if none serves it.

    The plugin server announces its readiness by no observable event, so no caller waits for it; a caller's
    subsequent connection attempt finds it or reports it unreachable.
    """

    _launches: ClassVar[dict[Path, "Future[None]"]] = {}
    """the launches under way in this process, by claim path; each is removed once it has ended"""

    def __init__(self, project: Project, launch_command: str | list[str]) -> None:
        """
        :param project: the project being activated
        :param launch_command: the base command, to which the project directory is to be added
        """
        self._project = project
        self._launch_command = launch_command
        self._claim_path = _claim_path_for_launch_command(launch_command)

    def run(self) -> None:
        """
        Launches the IDE for the project unless a plugin server serves it, once every launch by the command under way
        has ended.
        """
        # one caller of this process launches by the command at a time; every other one waits for that launch to end
        launch: Future[None] = Future()
        while (elected := self._launches.setdefault(self._claim_path, launch)) is not launch:
            elected.result()
        try:
            self._launch_unless_served()
        finally:
            del self._launches[self._claim_path]
            launch.set_result(None)

    def _launch_unless_served(self) -> None:
        """
        Launches the IDE for the project if this process claims the launch while no plugin server serves the project,
        else awaits the release or end of the process holding the claim, and checks again.
        """
        claim = ClaimFile(self._claim_path, signalled=True)
        ended = None
        while find_plugin_server(self._project) is None:
            outcome = claim.claim(ended)
            if not outcome.took:
                log.info(
                    "Another Serena session is launching the JetBrains IDE; project %s waits for that launch", self._project.project_name
                )
                ended = claim.await_holder(outcome)
                continue
            try:
                if find_plugin_server(self._project) is None:
                    self._launch()
            finally:
                claim.release()
            return

    def _launch(self) -> None:
        """
        Runs the launch command for the project, returning once it has exited.
        """
        launch_command, project_root = self._launch_command, self._project.project_root
        cmd_list = launch_command + [project_root] if isinstance(launch_command, list) else [launch_command, project_root]
        cmd = subprocess_util.convert_shell_cmd(cmd_list)
        log.info("Launching IDE with command: %s", cmd)
        p = supervise.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=True)
        stdout, stderr = p.communicate()
        if p.returncode != 0:
            log.error("Failed to launch JetBrains IDE: %s", stderr.decode("utf-8"))

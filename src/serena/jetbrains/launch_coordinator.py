"""
Coordinates the launching of JetBrains IDE instances triggered by Serena's own
`jetbrains_launch_command` among concurrent Serena sessions.
"""
# SPDX-License-Identifier: GPL-3.0-or-later

import logging
import subprocess
from dataclasses import dataclass

from overrides import override

from serena.jetbrains import jetbrains_plugin_client
from serena.jetbrains.launcher import LaunchCommand, PluginServerLaunchers
from serena.project import Project
from solidlsp.util import subprocess_util, supervise

log = logging.getLogger(__name__)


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
    returning once the launch command has exited (see :class:`PluginServerLaunchers`).

    The plugin server announces its readiness by no observable event, so no caller waits for it; a caller's
    subsequent connection attempt finds it or reports it unreachable.

    :param project: the project being activated
    :param launch_command: the base command, to which the project directory is to be added, either as a string
        (e.g. "idea") or as a list of strings (e.g. ["idea", "--wait"])
    :raises LaunchError: when the launch failed or its outcome is not known
    """
    if find_plugin_server(project) is None:
        PluginServerLaunchers.launch(_IdeLaunchCommand(launch_command), project.project_root)


@dataclass(frozen=True)
class _IdeLaunchCommand(LaunchCommand):
    """
    A configured launch command of a JetBrains IDE.
    """

    command: str | list[str]
    """the base command, to which the project directory is added"""

    @property
    @override
    def identity(self) -> str:
        return str(self.command)

    @override
    def run(self, project_root: str) -> None:
        cmd_list = self.command + [project_root] if isinstance(self.command, list) else [self.command, project_root]
        cmd = subprocess_util.convert_shell_cmd(cmd_list)
        log.info("Launching IDE with command: %s", cmd)
        p = supervise.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=True)
        stdout, stderr = p.communicate()
        if p.returncode != 0:
            log.error("Failed to launch JetBrains IDE: %s", stderr.decode("utf-8"))

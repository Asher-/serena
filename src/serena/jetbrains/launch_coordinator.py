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
import time
from pathlib import Path

from serena.jetbrains import jetbrains_plugin_client
from serena.project import Project
from solidlsp.util import subprocess_util, supervise
from solidlsp.util.claim_file import ClaimFile

log = logging.getLogger(__name__)

LAUNCH_WAIT_TIMEOUT = 90.0
"""
How long a session waits for the plugin server of another session's IDE launch (for the same launch command) to
become reachable before giving up.
"""

PLUGIN_SERVER_WAIT_TIMEOUT = 60.0
"""How long to poll for the plugin server to become reachable after the launch command exits."""

PLUGIN_SERVER_POLL_INTERVAL = 1.0
"""The interval at which we poll for the plugin server while waiting for it to come up."""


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


def _wait_for_plugin_server(project: Project, timeout: float, poll_interval: float) -> bool:
    """
    :param project: the project whose plugin server to wait for
    :param timeout: how long to poll for the plugin server to become reachable
    :param poll_interval: the interval at which to poll
    :return: whether the plugin server became reachable within the timeout
    """
    deadline = time.monotonic() + timeout
    while True:
        if find_plugin_server(project) is not None:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(poll_interval)


def launch_and_wait_for_plugin_server(
    project: Project,
    launch_command: str | list[str],
    launch_wait_timeout: float = LAUNCH_WAIT_TIMEOUT,
    plugin_server_wait_timeout: float = PLUGIN_SERVER_WAIT_TIMEOUT,
    plugin_server_poll_interval: float = PLUGIN_SERVER_POLL_INTERVAL,
) -> None:
    """
    Launches the JetBrains IDE for `project` via `launch_command`, exclusively among concurrent
    Serena sessions that share the same launch command, and waits for the plugin server to
    become reachable before returning.

    Without coordination, several sessions activating different projects at once each
    independently find no running plugin server and race the same launch command against the
    same IDE config directory; only one IDE process wins the JetBrains-side directory lock, and
    the others fail with a native modal dialog that never surfaces as a subprocess exit code.
    The session holding the launch claim launches the IDE; every other session waits for the
    plugin server that launch brings up rather than launching a second instance. The claim holder
    re-checks for the plugin server after claiming, so it returns at once if another session's
    launch already serves it.

    :param project: the project being activated
    :param launch_command: the base command, to which the project directory is to be added, either as a string
        (e.g. "idea") or as a list of strings (e.g. ["idea", "--wait"])
    :param launch_wait_timeout: how long to wait for the plugin server of another session's launch to become reachable
    :param plugin_server_wait_timeout: how long to poll for the plugin server to become
        reachable after the launch command exits
    :param plugin_server_poll_interval: the interval at which to poll while waiting
    """
    # wait for another session's launch
    claim = ClaimFile(_claim_path_for_launch_command(launch_command))
    if not claim.try_claim():
        log.info("Another Serena session is launching the JetBrains IDE; waiting for its plugin server")
        if not _wait_for_plugin_server(project, launch_wait_timeout, plugin_server_poll_interval):
            log.warning(
                "Timed out after %.0fs waiting for another Serena session's JetBrains IDE launch to serve "
                "project %s; not launching a second instance.",
                launch_wait_timeout,
                project.project_name,
            )
        return

    # launch the IDE
    try:
        if find_plugin_server(project) is not None:
            # another session's launch already serves the project
            return

        if isinstance(launch_command, list):
            cmd_list = launch_command + [project.project_root]
        else:
            cmd_list = [launch_command, project.project_root]
        cmd = subprocess_util.convert_shell_cmd(cmd_list)
        log.info("Launching IDE with command: %s", cmd)
        p = supervise.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=True)
        stdout, stderr = p.communicate()
        if p.returncode != 0:
            log.error("Failed to launch JetBrains IDE: %s", stderr.decode("utf-8"))
            return

        if not _wait_for_plugin_server(project, plugin_server_wait_timeout, plugin_server_poll_interval):
            log.warning(
                "JetBrains IDE launch command exited but no Serena plugin server became reachable "
                "for project %s within %.0fs; the IDE may still be starting.",
                project.project_name,
                plugin_server_wait_timeout,
            )
    finally:
        claim.release()

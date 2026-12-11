# SPDX-License-Identifier: MIT

import contextlib
import logging
import os
import platform
import signal
import subprocess
import sys
from pathlib import Path
from time import monotonic
from typing import IO, Generic, TypeVar

import oslex
import psutil
from sensai.util.string import ToStringMixin

from solidlsp.util import supervise
from solidlsp.util.supervise.processes import listed_pids

log = logging.getLogger(__name__)
TStream = TypeVar("TStream", bound=str | bytes)

_PROC = Path("/proc")
"""Linux's process file system, under which each thread of a process lists its own children."""

_PROC_PPID_ONLY = 6
"""libproc's proc_listpids type that lists the children of one parent process (sys/proc_info.h)."""


def subprocess_kwargs() -> dict:
    """
    Returns a dictionary of keyword arguments for subprocess calls, adding platform-specific
    flags that we want to use consistently.
    """
    kwargs = {}
    if platform.system() == "Windows":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    return kwargs


def subprocess_run(
    cmd: list[str] | str, timeout: int | None = None, check: bool = False, capture_output: bool = True, text: bool = True, **kwargs
) -> subprocess.CompletedProcess:
    """
    Runs a command in a subprocess, applying safe default settings.

    The stdin of the subprocess is set to DEVNULL to avoid interference with the parent process' stdin;
    this cannot be overridden by passing a different value for stdin in kwargs.

    :param cmd: the command to run, specified as a list of arguments or a string
    :param timeout: the timeout in seconds for the command to complete; if None, no timeout is applied
    :param check: if True, raises CalledProcessError if the command exits with a non-zero status
    :param capture_output: if True, captures stdout and stderr; otherwise, they are not captured
    :param text: if True, captures output as text (str); otherwise, captures as bytes
    :return: a CompletedProcess instance containing information about the completed process
    """
    kwargs = dict(kwargs)
    kwargs.update(subprocess_kwargs())
    kwargs.update(
        {
            "timeout": timeout,
            "capture_output": capture_output,
            "text": text,
            "stdin": subprocess.DEVNULL,  # important to avoid interference with parent process' stdin
        }
    )
    return supervise.run(cmd, check=check, **kwargs)


def convert_shell_cmd(cmd: str | list[str]) -> str:
    """
    Converts a command (specified as a list or string) to a format supported by subprocess calls with shell=True on the current platform,
    applying necessary escaping and quoting if the command is specified as a list of arguments.

    :param cmd: the command to convert, specified as a list of arguments
    :return: a suitable representation of the command for subprocess calls on the current platform
    """
    return oslex.join(cmd) if isinstance(cmd, list) else cmd


class ManagedSubprocess(Generic[TStream], ToStringMixin):
    """
    Represents a subprocess.Popen instance with additional lifecycle management, including the ability to terminate the process
    and its children gracefully, with a fallback to forceful termination if necessary.
    """

    def __init__(self, popen: "subprocess.Popen[TStream]", name: str, start_new_session: bool) -> None:
        """
        :param popen: the subprocess.Popen instance representing the launched process
        :param name: the name of the process (used for logging purposes); should start with a capital letter
        :param start_new_session: whether the process was launched in its own session, i.e. whether it is the
            leader of its own process group
        """
        self._popen = popen
        self._name = name

        # a process launched with start_new_session=True is its own group leader, so its PGID is its PID
        self._process_group_id = popen.pid if (start_new_session and os.name == "posix") else None

    def _tostring_includes(self) -> list[str]:
        return ["_name"]

    @property
    def stdin(self) -> "IO[TStream] | None":
        return self._popen.stdin

    @property
    def stdout(self) -> "IO[TStream] | None":
        return self._popen.stdout

    @property
    def stderr(self) -> "IO[TStream] | None":
        return self._popen.stderr

    @property
    def returncode(self) -> int | None:
        """
        :return: the exit code of the process as of the most recent status check (see :meth:`poll`),
            or None if the process was not yet known to have terminated
        """
        return self._popen.returncode

    def poll(self) -> int | None:
        """
        Checks whether the process has terminated, updating :attr:`returncode` accordingly.

        :return: the exit code of the process or None if it is still running
        """
        return self._popen.poll()

    def terminate(self, timeout: float) -> None:
        """
        Terminates the process and its children, forcefully killing them if they do not exit in time.

        :param timeout: the time, in seconds, to wait for the process to terminate gracefully before killing it
        """
        terminate_process_tree_with_kill_fallback(
            self._popen,
            terminate_timeout=timeout,
            process_name=self._name,
            process_group_id=self._process_group_id,
        )


def _signal_process_tree(
    process: "subprocess.Popen[bytes]",
    terminate: bool = True,
    descendants: list[psutil.Process] | None = None,
    process_group_id: int | None = None,
) -> None:
    """
    Sends a signal (terminate or kill) to the process's group when it leads one, else to its descendants and then to it.

    :param terminate: if True, signal terminate, otherwise signal kill
    :param descendants: a snapshot of the descendants taken before the leader was signalled, signalled even once the leader
        is gone; None to walk the tree afresh
    :param process_group_id: the process group the process leads, signalled as a whole
    """
    if process_group_id is not None:
        _signal_process_group(process_group_id, terminate=terminate)
        return

    # the snapshot first, then the leader: the snapshot stays usable once the leader has exited
    for child in _get_process_descendants(process) if descendants is None else descendants:
        _signal(child, terminate)
    _signal(process, terminate)


def _signal(process: "subprocess.Popen | psutil.Process", terminate: bool) -> None:
    """
    :param process: a process, sent SIGTERM or SIGKILL; one already gone, or that may not be signalled, is passed over.
    :param terminate: if True, signal terminate, otherwise signal kill
    """
    try:
        if terminate:
            process.terminate()
        else:
            process.kill()
    except (psutil.Error, OSError):
        pass


def _signal_process_group(pgid: int, terminate: bool = True) -> None:
    """
    Sends a signal to every process in the given POSIX process group by group ID, without
    enumerating the system process table. Requires the caller to know the group already exists
    and is owned by us (see ``terminate_process_tree_with_kill_fallback``'s ``process_group_id``).

    :param pgid: the process group ID to signal
    :param terminate: if True, signal terminate (SIGTERM), otherwise signal kill (SIGKILL)
    """
    sig = signal.SIGTERM if terminate else signal.SIGKILL
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        # the group is already gone; nothing left to signal
        pass
    except PermissionError as e:
        log.warning(f"Permission denied signaling process group {pgid} with {sig.name}: {e}")
    except Exception as e:
        log.warning(f"Unexpected error signaling process group {pgid} with {sig.name}: {e}")


def _get_process_descendants(process: "subprocess.Popen") -> list[psutil.Process]:
    """
    :return: a snapshot of the process's descendants, each parent before its children, walked one parent at a time through
        :func:`_children_of`; on a host whose kernel lists no one parent's children, psutil's descendants of the process,
        read from the host's process table once for the whole tree; empty when the walk is refused.
    """
    descendants: list[psutil.Process] = []
    parents = [process.pid]
    try:
        while parents:
            if (children := _children_of(parents.pop())) is None:
                return psutil.Process(process.pid).children(recursive=True)
            for pid in children:
                # a child that ended since its listing is passed over
                with contextlib.suppress(psutil.NoSuchProcess):
                    descendants.append(psutil.Process(pid))
                    parents.append(pid)
    except (psutil.Error, OSError):
        return []
    return descendants


def _children_of(pid: int) -> list[int] | None:
    """
    :param pid: a process.
    :return: the pids of the process's direct children, as the kernel lists one parent's own children: libproc's
        per-parent listing on macOS, each thread's ``/proc/<pid>/task/*/children`` on Linux; empty for a process that is
        gone. None on a host whose kernel keeps no such listing: any but macOS, and a Linux whose own threads list none.
    """
    if sys.platform == "darwin":
        return listed_pids(_PROC_PPID_ONLY, pid)
    if not sys.platform.startswith("linux") or not any((_PROC / "self" / "task").glob("*/children")):
        return None
    children = []
    for listing in (_PROC / str(pid) / "task").glob("*/children"):
        # a thread that exited since the listing of the process's threads lists no child
        with contextlib.suppress(FileNotFoundError, ProcessLookupError):
            children.extend(int(child) for child in listing.read_text().split())
    return children


def _wait_for_processes_until(processes: list[psutil.Process], deadline: float) -> bool:
    """Wait for a process snapshot until an absolute monotonic deadline.

    Descendants are waited in reverse depth-first discovery order so that a child
    has a chance to exit before its parent is reaped. A process that disappears
    or cannot be waited by the current OS process is already clean for our
    purposes; a timeout is returned to trigger the caller's kill fallback.
    """
    for child in reversed(processes):
        remaining = deadline - monotonic()
        if remaining <= 0:
            return False
        try:
            child.wait(timeout=remaining)
        except psutil.TimeoutExpired:
            return False
        except (psutil.Error, OSError):
            continue
    return True


def _wait_for_processes(processes: list[psutil.Process], timeout: float) -> bool:
    """Wait for a process snapshot within one shared timeout budget."""
    return _wait_for_processes_until(processes, monotonic() + timeout)


def terminate_process_tree_with_kill_fallback(
    process: "subprocess.Popen",
    terminate_timeout: float,
    process_name: str = "Process",
    process_group_id: int | None = None,
) -> None:
    """
    Terminates the process and its descendants, killing those left once the timeout has passed; the outcome is logged.

    :param process: the process to terminate
    :param terminate_timeout: the time to wait for the process to terminate gracefully before killing it
    :param process_name: the name of the process, for logging; should start with a capital letter
    :param process_group_id: the process group the process leads, signalled as a whole; never one this process is in
    """
    log.debug(f"Terminating process {process.pid}, current status: {process.poll()}")
    descendants = _get_process_descendants(process)
    _signal_process_tree(process, process_group_id=process_group_id)
    try:
        exit_code = _await_termination(process, descendants, terminate_timeout)
        log.info(f"{process_name} terminated successfully with exit code {exit_code}.")
    except subprocess.TimeoutExpired:
        _kill_tree(process, descendants, process_name, process_group_id)
    except Exception as e:
        log.error(f"Error during process shutdown: {e}")


def _await_termination(process: "subprocess.Popen", descendants: list[psutil.Process], timeout: float) -> int:
    """
    :param process: a process sent SIGTERM.
    :param descendants: the snapshot of its descendants, waited on before it.
    :param timeout: the time, shared by every wait, they have to exit.
    :return: the process's exit code, once it and its descendants have exited within the timeout.
    :raises subprocess.TimeoutExpired: when one of them has not.
    """
    log.debug(f"Waiting for process {process.pid} to terminate...")
    deadline = monotonic() + timeout
    descendants_finished = _wait_for_processes_until(descendants, deadline)
    remaining = deadline - monotonic()
    if not descendants_finished or remaining <= 0:
        raise subprocess.TimeoutExpired(process.args, timeout)
    return process.wait(timeout=remaining)


def _kill_tree(process: "subprocess.Popen", descendants: list[psutil.Process], process_name: str, process_group_id: int | None) -> None:
    """
    Kills the process with its group, or with the snapshot of its descendants, and reaps it within 2 s; the outcome is logged.

    :param process: a process whose termination has timed out.
    :param descendants: the snapshot of its descendants taken before it was first signalled.
    :param process_name: the name of the process, for logging.
    :param process_group_id: the process group the process leads, if any.
    """
    log.warning(f"{process_name} (pid={process.pid}) termination timed out, killing process forcefully...")
    _signal_process_tree(process, terminate=False, descendants=descendants, process_group_id=process_group_id)
    kill_deadline = monotonic() + 2.0
    _wait_for_processes_until(descendants, kill_deadline)
    remaining = max(kill_deadline - monotonic(), 0.1)
    try:
        exit_code = process.wait(timeout=remaining)
        log.info(f"{process_name} killed successfully with exit code {exit_code}.")
    except subprocess.TimeoutExpired:
        log.error(f"{process_name} (pid={process.pid}) could not be killed within timeout.")

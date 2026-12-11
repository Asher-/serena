"""
The one-shot ending, at deploy, of every kept process serena's earlier code started
(decision://macos/zero_leak_sources/t6_deploy_ends_old_kept_processes): each kept process (a language server, bridge
or dashboard viewer) that a legacy record file under serena's own directory names, and each whose row's spec names no
holder, neither of which any supervisor ends once no instance holds it. Each such
process's group is ended and its record removed, and every kept state that names no row is removed, so a take-over
after deploy meets no record of the earlier form. A record whose process is not ended, or that cannot be read, is left
in place, and the migration then runs again at the next deploy. Its walk of the records is the migration itself.

Run once the earlier instance has stopped and before the new one starts: ``python -m solidlsp.util.supervise.end_old``.
"""

import contextlib
import ctypes
import json
import os
import select
import shutil
import signal
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import psutil

from solidlsp.ls_survival import KeptStates, LanguageServerStates
from solidlsp.structural.bridge_process import BridgeStates
from solidlsp.util import supervise
from solidlsp.util.supervise.processes import alive, restart_root
from solidlsp.util.supervise.record import _discard
from solidlsp.util.supervise.service import SERVICE

ENDED_MARKER = "old-kept-processes-ended"
"""
The name, under serena's directory of the restart root, of the record that no process the earlier code started is left:
written last, by rename, once every one is ended and what recorded it removed, and never while a record is left.
deploy-serena.sh runs this module only while the record is absent, so the migration runs until no record is left.
"""

KEPT_KINDS = ("solidlsp.language_server", "solidlsp.structural_bridge", "serena.dashboard_viewer")
"""The waiting kinds of the processes serena keeps for its next instance: the only ones this module ends."""

STOP_GRACE_SECONDS = 10.0
"""How long a group has to end after SIGTERM before what is left of it gets SIGKILL: plan://macos/zero_cleanup's "send SIGKILL
only to a PID still alive 10 seconds after its SIGTERM"."""

_PROC_PGRP_ONLY = 2
"""libproc's proc_listpids type that lists the members of one process group (sys/proc_info.h)."""


def end_group(pid: Any, start: Any) -> bool:
    """
    Ends the process group the process leads, once its pid and start time name a live process, or once that leader is
    gone and members of its group are left: SIGTERM, then SIGKILL to what is left of the group once the stop grace has
    passed. Each signal is sent only while no member of the group is one plan://macos/zero_cleanup protects, since the
    group's members can change between the two.

    :param pid: the group's leader, as its record states it.
    :param start: the leader's kernel start time, as its record states it.
    :return: whether no process of the group is left: False for a group left with a live member, a protected one or one
        that outlived SIGKILL's stop grace.
    """
    if not isinstance(pid, int) or pid <= 0 or not start or not _group_of(pid, start):
        return True
    if _signal_unprotected(pid, signal.SIGTERM) and not _await_group_exit(pid, STOP_GRACE_SECONDS):
        _signal_unprotected(pid, signal.SIGKILL)
        return _await_group_exit(pid, STOP_GRACE_SECONDS)
    return not _live_members(pid)


def _group_of(pid: int, start: str) -> bool:
    """
    :return: whether the process group of the leader's pid is the leader's and has a live member: the leader lives, or
        it is gone and no process has its pid, so the group's id cannot have been taken again and any member left is one
        of the leader's group.
    """
    return alive(pid, start) or (not psutil.pid_exists(pid) and bool(_live_members(pid)))


def _await_group_exit(pgid: int, seconds: float) -> bool:
    """
    Waits, for the seconds given at most, for every member of the process group to exit, woken by each exit the kernel
    reports.

    :return: whether no live member is left.
    """
    deadline = time.monotonic() + seconds
    while members := _live_members(pgid):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        _await_any_exit([member.pid for member in members], remaining)
    return True


def _signal_unprotected(pgid: int, signum: signal.Signals) -> bool:
    """
    Sends the signal to the process group unless a member of it is one plan://macos/zero_cleanup protects.

    :return: whether the signal was sent; a group left with no member, or none but its exited leader not yet reaped,
        refuses it, and nothing is then left to signal.
    """
    spared = _protected_member(pgid)
    if spared is not None:
        print(f"left the group of {pgid}: its member {spared} is a process plan://macos/zero_cleanup protects", flush=True)
        return False
    try:
        os.killpg(pgid, signum)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def _protected_member(pgid: int) -> int | None:
    """
    :return: the pid of a member of the process group that plan://macos/zero_cleanup's constraints forbid signalling: an
        ancestor of this process or this process, a loaded launchd job's current pid, or one :func:`_protected_program`
        names; None when no member is one.
    """
    this = psutil.Process()
    spared = {this.pid, *(ancestor.pid for ancestor in this.parents()), *_launchd_pids()}
    return next((member.pid for member in _group_members(pgid) if member.pid in spared or _protected_program(member)), None)


def _group_members(pgid: int) -> list[psutil.Process]:
    """:return: the processes of the process group."""
    members = []
    for pid in _darwin_group_pids(pgid) if sys.platform == "darwin" else _linux_group_pids(pgid):
        # a process that ended since the listing is passed over
        with contextlib.suppress(psutil.NoSuchProcess):
            members.append(psutil.Process(pid))
    return members


def _live_members(pgid: int) -> list[psutil.Process]:
    """:return: the processes of the process group that have not exited: an exited one not yet reaped is no member any signal ends."""
    live = []
    for member in _group_members(pgid):
        with contextlib.suppress(psutil.NoSuchProcess):
            if member.status() != psutil.STATUS_ZOMBIE:
                live.append(member)
    return live


def _darwin_group_pids(pgid: int) -> list[int]:
    """:return: the pids of the process group, as the kernel lists the group's own members through libproc."""
    libc = ctypes.CDLL(None, use_errno=True)  # libSystem, which holds libproc's calls
    libc.proc_listpids.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int]
    # the first call states a size the listing fits in, with room for members joining before the second
    size = libc.proc_listpids(_PROC_PGRP_ONLY, pgid, None, 0)
    if size < 0:
        raise OSError(ctypes.get_errno(), os.strerror(ctypes.get_errno()))
    pids = (ctypes.c_int * (size // ctypes.sizeof(ctypes.c_int) + 64))()
    filled = libc.proc_listpids(_PROC_PGRP_ONLY, pgid, pids, ctypes.sizeof(pids))
    if filled < 0:
        raise OSError(ctypes.get_errno(), os.strerror(ctypes.get_errno()))
    return [pid for pid in pids[: filled // ctypes.sizeof(ctypes.c_int)] if pid > 0]


def _linux_group_pids(pgid: int) -> list[int]:
    """:return: the pids of the process group. Linux keeps no index of a group's members to read, so every process is read."""
    pids = []
    for process in psutil.process_iter():
        with contextlib.suppress(psutil.NoSuchProcess, ProcessLookupError):
            if os.getpgid(process.pid) == pgid:
                pids.append(process.pid)
    return pids


def _protected_program(process: psutil.Process) -> bool:
    """
    :return: whether the process runs a program plan://macos/zero_cleanup's constraints protect: a Claude desktop or Claude
        Code session, an executable under ~/Projects/Deployment/<name>/bin/ (every brain-mcp-multiplexer backend among them), or
        postgres. A process whose program cannot be read counts as protected, unless it has ended.
    """
    try:
        executable, name = process.exe(), process.name()
    except psutil.NoSuchProcess:
        # one that ended, or exited and is not yet reaped, runs no program any signal could end
        return False
    except psutil.Error:
        return True
    deployment = str(Path.home() / "Projects" / "Deployment") + "/"
    return (
        "/Claude.app/" in executable
        or "/Application Support/Claude/" in executable
        or name == "claude"
        or (executable.startswith(deployment) and "/bin/" in executable[len(deployment) :])
        or name == "brain-mcp-multiplexer"
        or "postgres" in name
    )


def _launchd_pids() -> set[int]:
    """:return: the current pids of the loaded launchd jobs, as launchctl lists them; none where there is no launchctl."""
    if not shutil.which("launchctl"):
        return set()
    listed = supervise.check_output(["launchctl", "list"], text=True).splitlines()[1:]
    return {int(fields[0]) for fields in (line.split() for line in listed) if fields and fields[0].isdigit()}


def _await_any_exit(pids: list[int], seconds: float) -> None:
    """Waits for the exit of any of the processes, as the kernel reports it, for the seconds given at most; one already gone returns at once."""
    if hasattr(select, "kqueue"):
        queue = select.kqueue()
        try:
            exits = [select.kevent(pid, filter=select.KQ_FILTER_PROC, flags=select.KQ_EV_ADD, fflags=select.KQ_NOTE_EXIT) for pid in pids]
            # a process gone before its registration is reported at once, as an error event or as the call's error
            with contextlib.suppress(ProcessLookupError):
                queue.control(exits, 1, seconds)
        finally:
            queue.close()
        return
    with contextlib.ExitStack() as opened:
        pidfds = []
        for pid in pids:
            try:
                pidfds.append(os.pidfd_open(pid))
            except ProcessLookupError:
                return
            opened.callback(os.close, pidfds[-1])
        select.select(pidfds, [], [], seconds)


def end_legacy_records(owner: Path) -> list[str]:
    """
    Ends the group of each process an owner's legacy record files name, or what is left of it when its leader is gone
    whether or not the file holds its end, then removes those files, their streams and the owner's legacy live index. A
    file whose process's group is left, or that holds no whole record and so names no process to end, is left in place.

    :param owner: an owner's directory under the restart root.
    :return: the ids of the legacy records left.
    """
    left = []
    for record in sorted((owner / "process").glob("*.json")):
        if not _legacy_ended(record):
            left.append(record.stem)
            continue
        record.unlink(missing_ok=True)
        _discard(record.parent, record.stem)
    (owner / "live" / "process.json").unlink(missing_ok=True)
    shutil.rmtree(owner / "live" / "process", ignore_errors=True)
    return left


def _legacy_ended(record: Path) -> bool:
    """:return: whether the legacy record file is gone, names no kept process, or names one whose group is ended."""
    try:
        fields = json.loads(record.read_text())
    except FileNotFoundError:
        return True
    except ValueError:
        return False
    return not isinstance(fields, dict) or not _kept(fields) or end_group(fields.get("pid"), fields.get("start"))


def _kept(fields: dict[str, Any]) -> bool:
    """:return: whether a record's fields are those of a process serena kept for its next instance."""
    waiting = fields.get("waiting")
    return isinstance(waiting, dict) and waiting.get("kind") in KEPT_KINDS


def end_unheld_rows(root: Path, owner: str) -> list[str]:
    """
    Ends the group of each process whose unended row's spec names no holder, then forgets that row. A row whose
    process's group is left is kept.

    :param root: the restart root.
    :param owner: an owner of rows under it.
    :return: the ids of the rows kept with their groups left.
    """
    left = []
    for fields in SERVICE.list(root, owner):
        if fields.get("ended_at") or fields.get("holder_pid") or not _kept(fields):
            continue
        if not end_group(fields.get("pid"), fields.get("start")):
            left.append(str(fields["id"]))
            continue
        _discard(root / owner / "process", str(fields["id"]))
    return left


def remove_states_of_old_processes(kinds: tuple[type[KeptStates], ...] = (LanguageServerStates, BridgeStates)) -> int:
    """
    Removes every kept state, with its release FIFO's names, that names a record no row has (a legacy record file's, or
    one forgotten) or an unended row whose spec names no holder: the processes this module ends. It runs before their
    rows are forgotten, so a crash between leaves a row no state names, which a run again ends, never a state naming no row.
    Then removes every command directory of each kind that holds nothing, the earlier code's included, so the kind's
    directory starts within its bound of kept states and directories.

    :return: how many states were removed.
    """
    removed = 0
    for kind in kinds:
        for states in kind.everywhere():
            for state in [loaded for path in states.paths() if (loaded := states.load(path)) is not None]:
                if not _held_row(state.record):
                    states.remove(state)
                    removed += 1
        for path in kind.kind_directory().iterdir() if kind.kind_directory().is_dir() else []:
            with contextlib.suppress(OSError):
                path.rmdir()
    return removed


def _held_row(record: str) -> bool:
    """:return: whether a row has the record and either holds an end or names a holder in its spec."""
    try:
        fields = SERVICE.show(record)
    except FileNotFoundError:
        return False
    return bool(fields.get("ended_at") or fields.get("holder_pid"))


def main(root: Path | None = None) -> int:
    """
    Ends every kept process the earlier code started under the restart root and removes what recorded them.

    :param root: the restart root; None is the one :func:`restart_root` names.
    :return: the exit code, 0, whether or not a record is left; an error the program could not answer is raised.
    """
    root = root or restart_root()
    # the states go first, then the records they name, and the record that none is left last
    print(f"removed {remove_states_of_old_processes()} kept states of the earlier code's processes", flush=True)
    # serena's own records alone: the root is shared with every other owner's
    left = end_legacy_records(root / supervise.OWNER) + end_unheld_rows(root, supervise.OWNER)
    if left:
        print(f"left the records {left}, whose processes are not ended; the next deploy runs this again", flush=True)
    else:
        _mark_ended(root)
    return 0


def _mark_ended(root: Path) -> None:
    """Writes, by rename, the record under serena's directory of the root that no old-code process is left."""
    marker = root / supervise.OWNER / ENDED_MARKER
    marker.parent.mkdir(parents=True, exist_ok=True)
    descriptor, written = tempfile.mkstemp(prefix=f"{ENDED_MARKER}.", dir=marker.parent)
    with os.fdopen(descriptor, "w") as text:
        text.write("every kept process the earlier serena code started is ended, and what recorded it removed\n")
    os.replace(written, marker)


if __name__ == "__main__":
    sys.exit(main())

"""
The one-shot ending, at deploy, of every kept process serena's earlier code started
(decision://macos/zero_leak_sources/t6_deploy_ends_old_kept_processes): each process a legacy record file names and
each process whose row's spec names no holder, neither of which any supervisor ends once no instance holds it. Each such
process's group is ended and its record removed, and every kept state that names no row is removed, so a take-over
after deploy meets no record of the earlier form. Its walk of the records is the migration itself.

Run once the earlier instance has stopped and before the new one starts: ``python -m solidlsp.util.supervise.end_old``.
"""

import contextlib
import json
import os
import select
import shutil
import signal
import sys
import tempfile
from pathlib import Path
from typing import Any

from solidlsp.ls_survival import KeptStates, LanguageServerStates
from solidlsp.structural.bridge_process import BridgeStates
from solidlsp.util import supervise
from solidlsp.util.supervise.processes import alive, restart_root
from solidlsp.util.supervise.record import _discard
from solidlsp.util.supervise.service import SERVICE

ENDED_MARKER = "old-kept-processes-ended"
"""
The name, under serena's directory of the restart root, of the record that no process the earlier code started is left:
written last, by rename, once every one is ended and what recorded it removed. deploy-serena.sh runs this module only
while the record is absent, so the migration runs once.
"""

STOP_GRACE_SECONDS = 5.0
"""How long a group has to end after SIGTERM before what is left of it gets SIGKILL, as brain-supervise's endGroup gives it."""


def end_group(pid: Any, start: Any) -> None:
    """
    Ends the process group the process leads, once its pid and start time name a live process: SIGTERM, then SIGKILL
    once the leader has exited or the stop grace has passed, as brain-supervise's endGroup does.

    :param pid: the group's leader, as its record states it.
    :param start: the leader's kernel start time, as its record states it.
    """
    if not isinstance(pid, int) or pid <= 0 or not start or not alive(pid, start):
        return
    with contextlib.suppress(ProcessLookupError):
        os.killpg(pid, signal.SIGTERM)
        _await_exit(pid, STOP_GRACE_SECONDS)
    # a group left with no member, or none but its exited leader not yet reaped, refuses the signal: nothing is left
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, signal.SIGKILL)


def _await_exit(pid: int, seconds: float) -> None:
    """Waits for the exit of a process, as the kernel reports it, for the seconds given at most."""
    if hasattr(select, "kqueue"):
        queue = select.kqueue()
        try:
            exit_event = select.kevent(pid, filter=select.KQ_FILTER_PROC, flags=select.KQ_EV_ADD, fflags=select.KQ_NOTE_EXIT)
            queue.control([exit_event], 1, seconds)
        finally:
            queue.close()
        return
    pidfd = os.pidfd_open(pid)
    try:
        select.select([pidfd], [], [], seconds)
    finally:
        os.close(pidfd)


def end_legacy_records(owner: Path) -> list[str]:
    """
    Ends the group of each process an owner's legacy record files name and hold no end for, then removes those files,
    their streams and the owner's legacy live index.

    :param owner: an owner's directory under the restart root.
    :return: the ids of the legacy records removed.
    """
    removed = []
    for record in sorted((owner / "process").glob("*.json")):
        with contextlib.suppress(FileNotFoundError, ValueError):
            fields = json.loads(record.read_text())
            if isinstance(fields, dict) and not fields.get("ended_at"):
                end_group(fields.get("pid"), fields.get("start"))
        record.unlink(missing_ok=True)
        _discard(record.parent, record.stem)
        removed.append(record.stem)
    (owner / "live" / "process.json").unlink(missing_ok=True)
    shutil.rmtree(owner / "live" / "process", ignore_errors=True)
    return removed


def end_unheld_rows(root: Path, owner: str) -> list[str]:
    """
    Ends the group of each process whose unended row's spec names no holder, then forgets that row.

    :param root: the restart root.
    :param owner: an owner of rows under it.
    :return: the ids of the rows forgotten.
    """
    forgotten = []
    for fields in SERVICE.list(root, owner):
        if fields.get("ended_at") or fields.get("holder_pid"):
            continue
        end_group(fields.get("pid"), fields.get("start"))
        _discard(root / owner / "process", str(fields["id"]))
        forgotten.append(str(fields["id"]))
    return forgotten


def remove_states_of_old_processes(kinds: tuple[type[KeptStates], ...] = (LanguageServerStates, BridgeStates)) -> int:
    """
    Removes every kept state, with its release FIFO's names, that names a record no row has (a legacy record file's, or
    one forgotten) or an unended row whose spec names no holder: the processes this module ends. It runs before their
    rows are forgotten, so a crash between leaves a row no state names, which a run again ends, never a state naming no row.

    :return: how many states were removed.
    """
    removed = 0
    for kind in kinds:
        for states in kind.everywhere():
            for state in [loaded for path in states.paths() if (loaded := states.load(path)) is not None]:
                if not _held_row(state.record):
                    states.remove(state)
                    removed += 1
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
    :return: the exit code, 0; an error the program could not answer is raised.
    """
    root = root or restart_root()
    # the states go first, then the records they name, and the record that none is left last
    print(f"removed {remove_states_of_old_processes()} kept states of the earlier code's processes", flush=True)
    for owner in sorted(path for path in root.iterdir() if path.is_dir()) if root.is_dir() else []:
        print(f"{owner.name}: removed legacy records {end_legacy_records(owner)}", flush=True)
        print(f"{owner.name}: forgot unheld rows {end_unheld_rows(root, owner.name)}", flush=True)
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

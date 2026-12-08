"""
The deploy's ending of every kept process serena's earlier code started
(decision://macos/zero_leak_sources/t6_deploy_ends_old_kept_processes): what a legacy record file or an unheld row names
is ended by its group and its record removed, and every kept state naming no row is removed.
"""

import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import psutil
import pytest

import solidlsp
from solidlsp.ls_survival import LanguageServerState, LanguageServerStates
from solidlsp.util import supervise
from solidlsp.util.supervise import end_old
from solidlsp.util.supervise.service import SERVICE
from test.solidlsp.util.supervise_routes.support import has_row, states_left_at_forget, write_record

_DSN = os.environ.get("STRONGAI_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not os.environ.get(supervise.PROGRAM_ENV) or not _DSN or "/claude_brain" in _DSN,
    reason="BRAIN_SUPERVISE names no program, or STRONGAI_DATABASE_URL names no test database",
)


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "restart"
    (directory / supervise.OWNER / "process").mkdir(parents=True)
    monkeypatch.setenv(supervise.ROOT_ENV, str(directory))
    return directory


@pytest.fixture
def group(request: pytest.FixtureRequest) -> Iterator[tuple[subprocess.Popen[bytes], int]]:
    """A shell leading a group of its own with a child in it, and that child's pid; the test's cleanup kills the group."""
    leader = subprocess.Popen(["/bin/sh", "-c", "/bin/sleep 300 & echo $!; wait"], stdout=subprocess.PIPE, start_new_session=True)
    assert leader.stdout is not None
    child = int(leader.stdout.readline())
    yield leader, child
    # a group left with no member but its exited leader, not yet reaped, refuses the signal
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(leader.pid, signal.SIGKILL)
    leader.wait()
    leader.stdout.close()


def _named(pid: int, kind: str = "solidlsp.language_server", **fields: object) -> dict[str, object]:
    """:return: the fields of a record of the kind naming the process."""
    waiting = {"kind": kind, "state": None, "instance_pid": 0, "instance_start": ""}
    return {"pid": pid, "start": supervise.start_time(pid), "waiting": waiting, **fields}


def _legacy(root: Path, identifier: str, fields: dict[str, object]) -> Path:
    """:return: a legacy record file the earlier code wrote, with its streams beside it."""
    record = root / supervise.OWNER / "process" / f"{identifier}.json"
    record.write_text(json.dumps(fields))
    for suffix in (".in", ".out", ".err"):
        record.with_suffix(suffix).write_text("")
    return record


def _gone(pid: int) -> bool:
    listed = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False).stdout.split()
    return listed == [] or listed[0].startswith("Z")


def test_a_legacy_record_holding_no_end_has_its_group_ended_and_every_legacy_file_is_removed(root: Path, group: tuple) -> None:
    leader, child = group
    _legacy(root, "old", _named(leader.pid))
    (root / supervise.OWNER / "live" / "process").mkdir(parents=True)
    (root / supervise.OWNER / "live" / "process" / "old").write_text("")
    (root / supervise.OWNER / "live" / "process.json").write_text('["old"]')

    assert end_old.main(root) == 0

    assert leader.wait(10) == -signal.SIGTERM
    assert _gone(child)
    owner = root / supervise.OWNER
    assert sorted(owner.rglob("*")) == [owner / "live", owner / end_old.ENDED_MARKER, owner / "process"]


@pytest.mark.parametrize("named", ["an end", "another start"])
def test_a_legacy_record_holding_an_end_or_naming_another_process_signals_nothing_and_is_removed(
    root: Path, group: tuple, named: str
) -> None:
    leader, _ = group
    fields = _named(leader.pid, ended_at="2026-12-01T00:00:00Z") if named == "an end" else {**_named(leader.pid), "start": "1.000000"}
    record = _legacy(root, "old", fields)

    end_old.main(root)

    assert leader.poll() is None
    assert not record.exists()


@pytest.mark.parametrize("held", [False, True])
def test_an_unheld_unended_row_has_its_group_ended_and_is_forgotten_and_a_held_one_is_left(root: Path, group: tuple, held: bool) -> None:
    leader, _ = group
    record = root / supervise.OWNER / "process" / "row.json"
    write_record(record, _named(leader.pid, **({"holder_pid": os.getpid(), "holder_start": supervise.own_start_time()} if held else {})))

    end_old.main(root)

    assert (leader.wait(10) == -signal.SIGTERM) if not held else leader.poll() is None
    assert has_row(record) == held
    if held:
        SERVICE.forget(record)


def test_a_kept_state_naming_no_row_is_removed_and_one_naming_a_row_is_left(root: Path, group: tuple) -> None:
    leader, _ = group
    held = root / supervise.OWNER / "process" / "held.json"
    write_record(held, _named(leader.pid, holder_pid=os.getpid(), holder_start=supervise.own_start_time()))
    states = LanguageServerStates(["kept"], str(root))
    for record in (held, root / supervise.OWNER / "process" / "gone.json"):
        states.save(LanguageServerState(record=str(record), instance_pid=0))

    end_old.main(root)

    assert [states.load(path).record for path in states.paths()] == [str(held)]  # type: ignore[union-attr]
    SERVICE.forget(held)


def test_the_entry_point_run_as_a_module_ends_what_a_legacy_record_names(root: Path, group: tuple) -> None:
    leader, child = group
    _legacy(root, "old", _named(leader.pid))
    environment = {**os.environ, supervise.ROOT_ENV: str(root), "PYTHONPATH": str(Path(solidlsp.__file__).parents[1])}

    ran = subprocess.run(
        [sys.executable, "-m", "solidlsp.util.supervise.end_old"], env=environment, capture_output=True, text=True, check=False
    )

    assert ran.returncode == 0, ran.stderr
    assert leader.wait(10) == -signal.SIGTERM and _gone(child)


def test_the_state_of_an_unheld_row_is_removed_before_the_row_is_forgotten(
    root: Path, group: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    leader, _ = group
    record = root / supervise.OWNER / "process" / "row.json"
    write_record(record, _named(leader.pid))
    states = LanguageServerStates(["kept"], str(root))
    states.save(LanguageServerState(record=str(record), instance_pid=0))
    # the reading of launchd's jobs is a supervised process of its own, whose row is forgotten too
    monkeypatch.setattr(end_old, "_launchd_pids", set)
    forgets = states_left_at_forget(monkeypatch, lambda: bool(states.paths()))

    end_old.main(root)

    assert forgets == [False]
    assert not has_row(record)


def test_the_record_that_none_is_left_is_written_once_every_old_process_is_ended_and_its_files_removed(root: Path, group: tuple) -> None:
    leader, child = group
    _legacy(root, "old", _named(leader.pid))
    marker = root / supervise.OWNER / end_old.ENDED_MARKER

    end_old.main(root)

    assert marker.exists()
    assert leader.wait(10) == -signal.SIGTERM and _gone(child)
    assert list((root / supervise.OWNER / "process").iterdir()) == []


def test_no_record_that_none_is_left_is_written_when_ending_an_old_process_fails(
    root: Path, group: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    leader, _ = group
    record = _legacy(root, "old", _named(leader.pid))

    def refused(pid: object, start: object) -> None:
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(end_old, "end_group", refused)
    with pytest.raises(PermissionError):
        end_old.main(root)

    assert not (root / supervise.OWNER / end_old.ENDED_MARKER).exists()
    assert record.exists()


@pytest.mark.parametrize("whose", ["another owner's", "a call's"])
def test_an_unheld_row_of_another_owner_or_of_no_kept_process_is_left(root: Path, group: tuple, whose: str) -> None:
    # the restart root is shared with every other owner, and only kept processes are the migration's
    leader, _ = group
    owner, kind = ("brain", "solidlsp.language_server") if whose == "another owner's" else (supervise.OWNER, "inline")
    record = root / owner / "process" / "row.json"
    write_record(record, _named(leader.pid, kind=kind))

    end_old.main(root)

    assert leader.poll() is None
    assert has_row(record)
    SERVICE.forget(record)


@pytest.fixture
def deployed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A sleep program under ~/Projects/Deployment/<name>/bin/, a place plan://macos/zero_cleanup protects, with home moved."""
    home = tmp_path / "home"
    program = home / "Projects" / "Deployment" / "tool" / "bin" / "sleep"
    program.parent.mkdir(parents=True)
    shutil.copy("/bin/sleep", program)
    # a copied platform binary runs only once signed anew
    subprocess.run(["codesign", "--force", "--sign", "-", str(program)], capture_output=True, check=True)
    monkeypatch.setenv("HOME", str(home))
    return program


def _ended_with_test(request: pytest.FixtureRequest, leader: subprocess.Popen[bytes]) -> None:
    """Ends, at the test's end, the group the test started, which the leader leads."""

    def end() -> None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(leader.pid, signal.SIGKILL)
        leader.wait()

    request.addfinalizer(end)


def test_a_group_holding_a_process_zero_cleanup_protects_is_never_signalled(
    root: Path, deployed: Path, request: pytest.FixtureRequest
) -> None:
    leader = subprocess.Popen([str(deployed), "300"], start_new_session=True)
    _ended_with_test(request, leader)
    _legacy(root, "deployed", _named(leader.pid))

    end_old.main(root)

    assert leader.poll() is None


def test_a_group_a_protected_process_joins_after_sigterm_gets_no_sigkill(
    root: Path, deployed: Path, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    # the check before SIGTERM finds no protected member; the leader, outliving SIGTERM, starts one before the SIGKILL
    monkeypatch.setattr(end_old, "STOP_GRACE_SECONDS", 1.0)
    script = f"trap '{deployed} 300 &' TERM; echo ready; while :; do /bin/sleep 0.1; done"
    leader = subprocess.Popen(["/bin/sh", "-c", script], stdout=subprocess.PIPE, start_new_session=True)
    _ended_with_test(request, leader)
    assert leader.stdout is not None and leader.stdout.readline() == b"ready\n"
    leader.stdout.close()
    _legacy(root, "joined", _named(leader.pid))

    end_old.main(root)

    assert leader.poll() is None


class _Program:
    """A process whose program is read as the executable and name given, or cannot be read when the executable is None."""

    def __init__(self, executable: str | None, name: str = "") -> None:
        self._executable, self._name = executable, name

    def exe(self) -> str:
        if self._executable is None:
            raise psutil.AccessDenied(0)
        if self._executable == "ended":
            raise psutil.ZombieProcess(0)
        return self._executable

    def name(self) -> str:
        return self._name


@pytest.mark.parametrize(
    ("executable", "name", "protected"),
    [
        ("/Applications/Claude.app/Contents/MacOS/Claude", "Claude", True),
        ("/Users/u/Library/Application Support/Claude/claude-code/2/claude.app/Contents/MacOS/claude", "x", True),
        ("/Users/u/.local/bin/" + "cl" + "aude", "cl" + "aude", True),
        ("/opt/homebrew/bin/brain-mcp-multiplexer", "brain-mcp-multiplexer", True),
        ("/opt/homebrew/opt/postgresql@17/bin/postgres", "postgres", True),
        (None, "", True),
        ("ended", "", False),
        ("/usr/local/bin/node", "node", False),
    ],
)
def test_a_program_zero_cleanup_protects_is_named_protected(executable: str | None, name: str, protected: bool) -> None:
    assert end_old._protected_program(_Program(executable, name)) is protected  # type: ignore[arg-type]


def test_a_program_under_a_deployment_bin_is_protected_and_one_elsewhere_under_it_is_not(deployed: Path) -> None:
    assert end_old._protected_program(_Program(str(deployed), "sleep")) is True  # type: ignore[arg-type]
    assert end_old._protected_program(_Program(str(deployed.parents[1] / "lib" / "sleep"), "sleep")) is False  # type: ignore[arg-type]


def test_the_group_of_this_process_or_of_a_loaded_launchd_job_has_a_protected_member(group: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
    leader, _ = group
    assert end_old._protected_member(os.getpgid(0)) is not None
    assert end_old._protected_member(leader.pid) is None
    monkeypatch.setattr(end_old, "_launchd_pids", lambda: {leader.pid})
    assert end_old._protected_member(leader.pid) == leader.pid


def test_the_loaded_launchd_jobs_are_read_with_their_current_pids() -> None:
    # launchd itself is no job launchctl lists, but a loaded job running now is
    assert all(pid > 1 for pid in end_old._launchd_pids())
    assert end_old._launchd_pids()


def test_no_launchd_job_is_read_where_there_is_no_launchctl(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(end_old.shutil, "which", lambda name: None)

    assert end_old._launchd_pids() == set()


def test_a_leader_gone_before_its_exit_is_awaited_still_has_its_group_sent_sigkill(group: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
    # a leader reaped between the SIGTERM and the wait names no process to wait on; what is left of its group is ended
    leader, child = group
    monkeypatch.setattr(end_old, "_launchd_pids", set)

    def reaped(pid: int, seconds: float) -> None:
        raise ProcessLookupError(pid)

    monkeypatch.setattr(end_old, "_await_exit", reaped)
    signals: list[int] = []
    killpg = os.killpg
    monkeypatch.setattr(end_old.os, "killpg", lambda pgid, signum: (signals.append(signum), killpg(pgid, signum)))

    end_old.end_group(leader.pid, supervise.start_time(leader.pid))

    assert signals == [signal.SIGTERM, signal.SIGKILL]

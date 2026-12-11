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
import time
import types
from collections.abc import Iterator
from pathlib import Path

import psutil
import pytest

import solidlsp
from solidlsp.ls_survival import LanguageServerState, LanguageServerStates
from solidlsp.structural.bridge_process import BridgeStates
from solidlsp.util import supervise
from solidlsp.util.supervise import end_old
from solidlsp.util.supervise import processes as supervise_processes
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


def test_a_legacy_record_naming_another_process_at_its_pid_signals_nothing_and_is_removed(root: Path, group: tuple) -> None:
    # the pid names a live process of another start: the group is that process's, not the recorded leader's
    leader, _ = group
    record = _legacy(root, "old", {**_named(leader.pid), "start": "1.000000"})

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
    record = _legacy(root, "deployed", _named(leader.pid))

    end_old.main(root)

    assert leader.poll() is None
    # the group is left, so what records it stays and the migration is not marked done
    assert record.exists()
    assert not (root / supervise.OWNER / end_old.ENDED_MARKER).exists()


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
    record = _legacy(root, "joined", _named(leader.pid))

    end_old.main(root)

    assert leader.poll() is None
    assert record.exists()
    assert not (root / supervise.OWNER / end_old.ENDED_MARKER).exists()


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


def _orphaned_group(request: pytest.FixtureRequest) -> tuple[int, int]:
    """:return: the id of a group whose leader has exited and been reaped, and the pid of the sleep left in it."""
    leader = subprocess.Popen(["/bin/sh", "-c", "/bin/sleep 300 & echo $!"], stdout=subprocess.PIPE, start_new_session=True)
    assert leader.stdout is not None
    member = int(leader.stdout.readline())
    leader.stdout.close()
    leader.wait()

    def end() -> None:
        with contextlib.suppress(ProcessLookupError):
            os.kill(member, signal.SIGKILL)

    request.addfinalizer(end)
    return leader.pid, member


def _ends_within(pid: int, seconds: float) -> bool:
    """:return: whether the process, which need not be this one's child, has ended within the seconds given."""
    try:
        psutil.Process(pid).wait(seconds)
    except psutil.NoSuchProcess:
        return True
    except psutil.TimeoutExpired:
        return False
    return True


@pytest.mark.parametrize("ended", [False, True])
def test_a_legacy_record_whose_leader_is_gone_has_what_is_left_of_its_group_ended(
    root: Path, request: pytest.FixtureRequest, ended: bool
) -> None:
    # the PPID 1 orphan of bug://serena/supervise/language/server/orphan: a member outliving its leader, whatever the record says
    pgid, member = _orphaned_group(request)
    fields = {**_named(member), "pid": pgid, "start": "1.000000", **({"ended_at": "2026-12-01T00:00:00Z"} if ended else {})}
    _legacy(root, "orphaned", fields)

    end_old.main(root)

    assert _ends_within(member, 5)


@pytest.fixture
def ignoring_term(request: pytest.FixtureRequest) -> tuple[subprocess.Popen[bytes], int]:
    """A shell leading a group of its own, which SIGTERM ends, with a member that ignores SIGTERM, and that member's pid."""
    script = "(trap '' TERM; exec /bin/sleep 300) & echo $!; wait"
    leader = subprocess.Popen(["/bin/sh", "-c", script], stdout=subprocess.PIPE, start_new_session=True)
    _ended_with_test(request, leader)
    assert leader.stdout is not None
    member = int(leader.stdout.readline())
    leader.stdout.close()
    return leader, member


def test_what_is_left_of_a_group_gets_sigkill_no_sooner_than_ten_seconds_after_sigterm(
    ignoring_term: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    # plan://macos/zero_cleanup: SIGKILL only to a PID still alive 10 seconds after its SIGTERM, though its leader exits at once
    leader, member = ignoring_term
    monkeypatch.setattr(end_old, "_launchd_pids", set)
    sent: list[tuple[int, float]] = []
    killpg = os.killpg

    def recorded(pgid: int, signum: int) -> None:
        sent.append((signum, time.monotonic()))
        killpg(pgid, signum)

    monkeypatch.setattr(end_old.os, "killpg", recorded)
    end_old.end_group(leader.pid, supervise.start_time(leader.pid))

    [(term, termed), (kill, killed)] = sent
    assert (term, kill) == (signal.SIGTERM, signal.SIGKILL)
    assert killed - termed >= 10
    assert _ends_within(member, 5)


def _no_walk() -> None:
    raise AssertionError("the process table was walked")


def test_the_members_of_a_group_are_its_own_and_none_else(group: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
    leader, child = group
    # the walk Linux reads them by, which runs on any platform with getpgid
    assert sorted(end_old._linux_group_pids(leader.pid)) == sorted([leader.pid, child])
    if sys.platform == "darwin":
        # read from the group itself, not by walking every process
        monkeypatch.setattr(end_old.psutil, "process_iter", _no_walk)

    members = [member.pid for member in end_old._group_members(leader.pid)]

    assert sorted(members) == sorted([leader.pid, child])
    assert os.getpid() not in members


def test_off_darwin_the_members_of_a_group_are_read_by_the_walk(group: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
    leader, child = group
    monkeypatch.setattr(end_old.sys, "platform", "linux")
    monkeypatch.setattr(end_old, "_darwin_group_pids", _no_walk)

    assert sorted(member.pid for member in end_old._group_members(leader.pid)) == sorted([leader.pid, child])


def test_a_group_with_no_member_lists_none() -> None:
    gone = subprocess.Popen(["/usr/bin/true"], start_new_session=True)
    gone.wait()

    assert end_old._group_members(gone.pid) == []


def _gone_since_listed() -> psutil.Process:
    """:return: a process read while it lived, which has since exited and been reaped."""
    ended = subprocess.Popen(["/bin/sleep", "300"])
    listed = psutil.Process(ended.pid)
    ended.kill()
    ended.wait()
    return listed


def test_a_process_gone_since_its_listing_is_passed_over(monkeypatch: pytest.MonkeyPatch) -> None:
    gone = _gone_since_listed()
    monkeypatch.setattr(end_old.psutil, "process_iter", lambda: iter([gone]))
    monkeypatch.setattr(end_old, "_darwin_group_pids", lambda pgid: [gone.pid])

    assert end_old._linux_group_pids(gone.pid) == []
    assert end_old._group_members(gone.pid) == []
    monkeypatch.setattr(end_old, "_group_members", lambda pgid: [gone])
    assert end_old._live_members(gone.pid) == []


def test_a_group_listing_libproc_refuses_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def refused(*arguments: object) -> int:
        return -1

    monkeypatch.setattr(supervise_processes, "_load_libc", lambda: types.SimpleNamespace(proc_listpids=refused))

    with pytest.raises(OSError):
        end_old._darwin_group_pids(1)


def test_an_exit_awaited_of_a_process_already_gone_returns_at_once() -> None:
    gone = subprocess.Popen(["/usr/bin/true"])
    gone.wait()
    started = time.monotonic()

    end_old._await_any_exit([gone.pid], 5)

    assert time.monotonic() - started < 1


def test_where_there_is_no_kqueue_the_exit_is_awaited_on_a_pidfd_of_each_process_which_is_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    # the Linux route, its kernel calls stood in for by pipes, since darwin has no pidfd
    opened: dict[int, int] = {}

    def pidfd_open(pid: int) -> int:
        read, write = os.pipe()
        os.close(write)  # a closed write end reads as ready, as an exited process's pidfd does
        opened[pid] = read
        return read

    waited: list[list[int]] = []
    monkeypatch.setattr(end_old.os, "pidfd_open", pidfd_open, raising=False)
    monkeypatch.setattr(end_old, "select", types.SimpleNamespace(select=lambda r, w, x, t: waited.append(list(r)) or (r, [], [])))

    end_old._await_any_exit([11, 12], 5)

    assert waited == [[opened[11], opened[12]]]
    assert all(_closed(descriptor) for descriptor in opened.values())


def _closed(descriptor: int) -> bool:
    try:
        os.fstat(descriptor)
    except OSError:
        return True
    return False


def _ends_recorded(monkeypatch: pytest.MonkeyPatch) -> list[tuple[object, object]]:
    """:return: the pid and start of each group end_group is asked to end, which ends none."""
    ended: list[tuple[object, object]] = []
    monkeypatch.setattr(end_old, "end_group", lambda pid, start: ended.append((pid, start)) or True)
    return ended


def test_the_legacy_records_are_removed_and_the_group_of_a_kept_one_alone_is_ended(
    root: Path, group: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    leader, _ = group
    ended = _ends_recorded(monkeypatch)
    kept = _named(leader.pid)
    _legacy(root, "a-kept", kept)
    _legacy(root, "b-call", _named(leader.pid, kind="serena.shell_command"))
    _legacy(root, "c-torn", {}).write_text('{"pid": ')
    owner = root / supervise.OWNER
    (owner / "live" / "process").mkdir(parents=True)
    (owner / "live" / "process.json").write_text("[]")

    left = end_old.end_legacy_records(owner)

    # a record holding no whole record names no process to end, so it is left
    assert left == ["c-torn"]
    assert ended == [(kept["pid"], kept["start"])]
    torn = owner / "process" / "c-torn"
    assert sorted(owner.rglob("*")) == [owner / "live", owner / "process", *(torn.with_suffix(s) for s in (".err", ".in", ".json", ".out"))]


def test_the_group_of_an_unended_unheld_kept_row_alone_is_ended_and_its_row_forgotten(
    root: Path, group: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    leader, _ = group
    ended = _ends_recorded(monkeypatch)
    process = root / supervise.OWNER / "process"
    holder = {"holder_pid": os.getpid(), "holder_start": supervise.own_start_time()}
    rows = {
        "ended": _named(leader.pid, ended_at="2026-12-08T00:00:00Z", exit_code=0),
        "held": _named(leader.pid, **holder),
        "call": _named(leader.pid, kind="serena.shell_command"),
        "unheld": _named(leader.pid),
    }
    for identifier, fields in rows.items():
        write_record(process / f"{identifier}.json", fields)

    left = end_old.end_unheld_rows(root, supervise.OWNER)

    assert left == []
    assert ended == [(rows["unheld"]["pid"], rows["unheld"]["start"])]
    assert [identifier for identifier in rows if not has_row(process / f"{identifier}.json")] == ["unheld"]
    for identifier in ("ended", "held", "call"):
        SERVICE.forget(process / f"{identifier}.json")


def test_the_kept_states_naming_no_row_or_an_unheld_unended_one_are_removed_and_the_rest_left(root: Path, group: tuple) -> None:
    leader, _ = group
    process = root / supervise.OWNER / "process"
    write_record(process / "held.json", _named(leader.pid, holder_pid=os.getpid(), holder_start=supervise.own_start_time()))
    write_record(process / "ended.json", _named(leader.pid, ended_at="2026-12-08T00:00:00Z", exit_code=0))
    write_record(process / "unheld.json", _named(leader.pid))
    states = LanguageServerStates(["kept"], str(root))
    for identifier in ("held", "ended", "unheld", "gone"):
        states.save(LanguageServerState(record=str(process / f"{identifier}.json"), instance_pid=0))
    torn = states.paths()[0].with_name("torn.json")
    torn.write_text('{"record": ')

    removed = end_old.remove_states_of_old_processes((LanguageServerStates,))

    assert removed == 2
    left = [states.load(path) for path in states.paths()]
    assert sorted(state.record for state in left if state is not None) == [str(process / "ended.json"), str(process / "held.json")]
    assert torn.exists()
    for identifier in ("held", "ended", "unheld"):
        SERVICE.forget(process / f"{identifier}.json")


def test_the_command_directories_the_earlier_code_left_empty_are_removed_and_the_rest_left(root: Path, group: tuple) -> None:
    leader, _ = group
    process = root / supervise.OWNER / "process"
    write_record(process / "held.json", _named(leader.pid, holder_pid=os.getpid(), holder_start=supervise.own_start_time()))
    states = LanguageServerStates(["kept"], str(root))
    states.save(LanguageServerState(record=str(process / "held.json"), instance_pid=0))
    (LanguageServerStates.kind_directory() / "left-empty").mkdir()

    end_old.remove_states_of_old_processes((LanguageServerStates,))

    assert not (LanguageServerStates.kind_directory() / "left-empty").exists()
    assert [state.record for path in states.paths() if (state := states.load(path)) is not None] == [str(process / "held.json")]
    SERVICE.forget(process / "held.json")


def test_the_migration_leaves_no_empty_command_directory_of_either_kind_before_it_marks_itself_done(root: Path, group: tuple) -> None:
    leader, _ = group
    process = root / supervise.OWNER / "process"
    write_record(process / "held.json", _named(leader.pid, holder_pid=os.getpid(), holder_start=supervise.own_start_time()))
    states = LanguageServerStates(["kept"], str(root))
    states.save(LanguageServerState(record=str(process / "held.json"), instance_pid=0))
    for kind in (LanguageServerStates, BridgeStates):
        (kind.kind_directory() / "left-empty").mkdir(parents=True, exist_ok=True)

    end_old.main(root)

    assert list(BridgeStates.kind_directory().iterdir()) == []
    assert list(LanguageServerStates.kind_directory().iterdir()) == [Path(states.key)]
    assert (root / supervise.OWNER / end_old.ENDED_MARKER).exists()
    SERVICE.forget(process / "held.json")


def test_a_row_is_held_when_it_holds_an_end_or_names_a_holder_and_not_when_it_is_gone_or_unheld(root: Path, group: tuple) -> None:
    leader, _ = group
    process = root / supervise.OWNER / "process"
    write_record(process / "held.json", _named(leader.pid, holder_pid=os.getpid(), holder_start=supervise.own_start_time()))
    write_record(process / "ended.json", _named(leader.pid, ended_at="2026-12-08T00:00:00Z", exit_code=0))
    write_record(process / "unheld.json", _named(leader.pid))

    held = {identifier: end_old._held_row(str(process / f"{identifier}.json")) for identifier in ("held", "ended", "unheld", "gone")}

    assert held == {"held": True, "ended": True, "unheld": False, "gone": False}
    for identifier in ("held", "ended", "unheld"):
        SERVICE.forget(process / f"{identifier}.json")


def test_the_record_that_none_is_left_is_written_whole_where_no_directory_of_serena_s_was(tmp_path: Path) -> None:
    end_old._mark_ended(tmp_path)
    end_old._mark_ended(tmp_path)

    owner = tmp_path / supervise.OWNER
    assert list(owner.iterdir()) == [owner / end_old.ENDED_MARKER]
    assert "every kept process the earlier serena code started is ended" in (owner / end_old.ENDED_MARKER).read_text()


def test_a_legacy_record_or_unheld_row_whose_group_is_left_is_kept_and_the_migration_not_marked_done(
    root: Path, group: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    leader, _ = group
    monkeypatch.setattr(end_old, "end_group", lambda pid, start: False)
    legacy = _legacy(root, "legacy", _named(leader.pid))
    row = root / supervise.OWNER / "process" / "row.json"
    write_record(row, _named(leader.pid))

    end_old.main(root)

    assert legacy.exists() and has_row(row)
    assert not (root / supervise.OWNER / end_old.ENDED_MARKER).exists()
    SERVICE.forget(row)


def test_a_group_ended_is_answered_ended_and_one_left_or_outliving_sigkill_is_not(
    group: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    leader, _ = group
    start = supervise.start_time(leader.pid)
    monkeypatch.setattr(end_old, "_launchd_pids", set)
    # the signals reach no process and no exit is awaited: the group outlives SIGKILL's grace
    monkeypatch.setattr(end_old.os, "killpg", lambda pgid, signum: None)
    monkeypatch.setattr(end_old, "_await_group_exit", lambda pgid, seconds: False)
    outlived = end_old.end_group(leader.pid, start)
    monkeypatch.setattr(end_old, "_protected_member", lambda pgid: leader.pid)
    protected = end_old.end_group(leader.pid, start)
    monkeypatch.undo()

    ended = end_old.end_group(leader.pid, start)

    assert (outlived, protected, ended, end_old.end_group(0, "")) == (False, False, True, True)


def test_a_legacy_record_gone_once_listed_is_ended_and_one_holding_no_whole_record_is_not(root: Path) -> None:
    torn = _legacy(root, "torn", {})
    torn.write_text('{"pid": ')

    assert end_old._legacy_ended(root / supervise.OWNER / "process" / "gone.json") is True
    assert end_old._legacy_ended(torn) is False

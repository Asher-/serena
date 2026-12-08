"""
The deploy's ending of every kept process serena's earlier code started
(decision://macos/zero_leak_sources/t6_deploy_ends_old_kept_processes): what a legacy record file or an unheld row names
is ended by its group and its record removed, and every kept state naming no row is removed.
"""

import contextlib
import json
import os
import signal
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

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


def _named(pid: int, **fields: object) -> dict[str, object]:
    return {"pid": pid, "start": supervise.start_time(pid), **fields}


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
    fields = _named(leader.pid, ended_at="2026-12-01T00:00:00Z") if named == "an end" else {"pid": leader.pid, "start": "1.000000"}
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
    SERVICE.forget(record) if held else None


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

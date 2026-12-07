"""The record service: one ``brain-supervise serve`` per process, through which serena reads and changes record rows."""

import json
import os
import signal
import subprocess
import time
from pathlib import Path

import pytest

from solidlsp.util import supervise
from solidlsp.util.supervise.processes import program
from solidlsp.util.supervise.service import RecordService

_DSN = os.environ.get("STRONGAI_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not os.environ.get("BRAIN_SUPERVISE") or not _DSN or "/claude_brain" in _DSN,
    reason="BRAIN_SUPERVISE names no program, or STRONGAI_DATABASE_URL names no test database",
)


def _run(root: Path, args: list[str]) -> Path:
    """
    :return: the record of args, started under brain-supervise run with its records under root, read from the one
        report line the supervisor writes once the process runs: it holds its output open while it supervises.
    """
    spec = {"owner": "test", "root": str(root), "path": args[0], "args": args, "env": None, "dsn": _DSN}
    supervisor = subprocess.Popen([program(), "run"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    assert supervisor.stdin is not None and supervisor.stdout is not None
    supervisor.stdin.write(json.dumps(spec).encode())
    supervisor.stdin.close()
    report = supervisor.stdout.readline()
    supervisor.stdout.close()
    return Path(json.loads(report)["record"])


def _ended(service: RecordService, record: Path) -> dict:
    """:return: the record's fields once it holds an end."""
    deadline = time.monotonic() + 10
    while not (fields := service.show(record)).get("ended_at"):
        assert time.monotonic() < deadline, f"{record} holds no end after 10 s"
        time.sleep(0.05)
    return fields


def test_the_service_shows_lists_holds_stops_consumes_and_forgets_a_record(tmp_path: Path) -> None:
    service = RecordService()
    ended = _run(tmp_path, ["/bin/sh", "-c", "exit 3"])
    running = _run(tmp_path, ["/bin/sleep", "60"])
    try:
        assert _ended(service, ended)["exit_code"] == 3
        assert sorted(fields["id"] for fields in service.list(tmp_path, "test")) == sorted([ended.stem, running.stem])
        service.hold(running, 1, "1.000000")
        service.stop(running, signal.SIGKILL)
        assert _ended(service, running)["signal"] == "killed"
        service.consume(ended)
        assert service.show(ended)["consumed"] is True
        service.forget(ended)
        with pytest.raises(FileNotFoundError):
            service.show(ended)
    finally:
        service.stop(running, signal.SIGKILL)


def test_a_record_no_row_holds_is_not_found(tmp_path: Path) -> None:
    service = RecordService()
    missing = tmp_path / "test" / "process" / "missing.json"
    for ask in (service.show, service.consume, service.forget):
        with pytest.raises(FileNotFoundError):
            ask(missing)


def test_a_service_whose_program_ended_is_started_again(tmp_path: Path) -> None:
    service = RecordService()
    with pytest.raises(FileNotFoundError):
        service.show(tmp_path / "test" / "process" / "missing.json")
    assert service._process is not None
    service._process.kill()
    service._process.wait()
    with pytest.raises(FileNotFoundError):
        service.show(tmp_path / "test" / "process" / "missing.json")


def test_a_program_that_answers_nothing_is_an_error() -> None:
    with pytest.raises(OSError, match="ended without answering"):
        RecordService(["/usr/bin/true"]).show("/r/o/process/x.json")


def test_a_reply_cut_short_by_the_programs_end_is_an_os_error() -> None:
    service = RecordService(["/bin/sh", "-c", 'read _; printf \'{"ok": tr\''])

    with pytest.raises(OSError):
        service.show("/nowhere/test/process/a.json")


@pytest.mark.parametrize(("returncode", "raised"), [(0, None), (3, FileNotFoundError), (1, OSError)])
def test_name_holder_answers_each_way_the_program_exits(returncode: int, raised: type[BaseException] | None) -> None:
    calls: list[list[str]] = []

    def run(args: list[str], **_: object) -> subprocess.CompletedProcess[bytes]:
        calls.append(args)
        return subprocess.CompletedProcess(args, returncode, b"", b"told")

    if raised is None:
        supervise.name_holder("/r/o/process/x.json", 7, "1.000000", run=run)
    else:
        with pytest.raises(raised):
            supervise.name_holder("/r/o/process/x.json", 7, "1.000000", run=run)

    assert calls[0][1:] == ["hold", "-pid", "7", "-start", "1.000000", "/r/o/process/x.json"]

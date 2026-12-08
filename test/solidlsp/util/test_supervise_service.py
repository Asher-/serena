"""The record service: a ``brain-supervise serve`` per thread, through which serena reads and changes record rows."""

import concurrent.futures
import contextlib
import fcntl
import json
import os
import signal
import subprocess
import threading
from pathlib import Path

import pytest

from solidlsp.util import supervise
from solidlsp.util.supervise.service import RecordService, program
from test.solidlsp.util.supervise_routes.support import ROW_STATES, write_record

_DSN = os.environ.get("STRONGAI_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not os.environ.get("BRAIN_SUPERVISE") or not _DSN or "/claude_brain" in _DSN,
    reason="BRAIN_SUPERVISE names no program, or STRONGAI_DATABASE_URL names no test database",
)


def _run(root: Path, args: list[str]) -> tuple[Path, subprocess.Popen[bytes]]:
    """
    :return: the record of args, started under brain-supervise run with its records under root, read from the one
        report line the supervisor writes once the process runs: it holds its output open while it supervises; and
        the supervisor, which exits once it has written the process's end.
    """
    # held by this process, so that a hold may name another holder of it
    holder = {"holder_pid": os.getpid(), "holder_start": supervise.own_start_time()}
    spec = {"owner": "test", "root": str(root), "path": args[0], "args": args, "env": None, "dsn": _DSN, **holder}
    supervisor = subprocess.Popen([program(), "run"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    assert supervisor.stdin is not None and supervisor.stdout is not None
    supervisor.stdin.write(json.dumps(spec).encode())
    supervisor.stdin.close()
    report = supervisor.stdout.readline()
    supervisor.stdout.close()
    return Path(json.loads(report)["record"]), supervisor


def _ended(service: RecordService, record: Path, supervisor: subprocess.Popen[bytes]) -> dict:
    """:return: the record's fields once its supervisor, which writes the end before it exits, has exited."""
    supervisor.wait(timeout=10)
    fields = service.show(record)
    assert fields.get("ended_at"), f"{record} holds no end after its supervisor exited"
    return fields


def test_the_service_shows_lists_holds_stops_consumes_and_forgets_a_record(tmp_path: Path) -> None:
    service = RecordService()
    ended, ended_supervisor = _run(tmp_path, ["/bin/sh", "-c", "exit 3"])
    running, running_supervisor = _run(tmp_path, ["/bin/sleep", "60"])
    try:
        assert _ended(service, ended, ended_supervisor)["exit_code"] == 3
        assert sorted(fields["id"] for fields in service.list(tmp_path, "test")) == sorted([ended.stem, running.stem])
        service.hold(running, 1, "1.000000")
        held = ROW_STATES.of(running)
        assert held is not None and (held["holder_pid"], held["holder_start"]) == (1, "1.000000")
        service.stop(running, signal.SIGKILL)
        assert _ended(service, running, running_supervisor)["signal"] == "killed"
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


def test_a_hold_of_a_process_whose_spec_names_no_holder_is_refused_as_not_held(tmp_path: Path) -> None:
    # no supervisor watches a holder of a process its spec names none for, so naming one would hold nothing
    record = tmp_path / "test" / "process" / "unheld.json"
    write_record(record, {"pid": 0, "start": ""})

    with pytest.raises(supervise.NotHeld):
        supervise.name_holder(record, os.getpid(), supervise.own_start_time())

    state = ROW_STATES.of(record)
    assert state is not None and "holder_pid" not in state


def test_a_request_the_program_refuses_is_an_os_error_and_no_missing_record(tmp_path: Path) -> None:
    # a holder is a pid and its start time, so the program refuses a hold naming neither, whatever row the path names
    with pytest.raises(OSError) as refused:
        RecordService().hold(tmp_path / "test" / "process" / "any.json", 0, "")

    assert not isinstance(refused.value, FileNotFoundError)


def test_a_service_whose_program_ended_is_started_again(tmp_path: Path) -> None:
    service = RecordService()
    with pytest.raises(FileNotFoundError):
        service.show(tmp_path / "test" / "process" / "missing.json")
    served = service._served().process
    assert served is not None
    served.kill()
    served.wait()
    with pytest.raises(FileNotFoundError):
        service.show(tmp_path / "test" / "process" / "missing.json")


def _served_in_a_thread(service: RecordService, record: Path) -> subprocess.Popen[bytes]:
    """:return: the program a thread of its own asked the record's fields through, once that thread has ended."""
    served: list[subprocess.Popen[bytes]] = []

    def ask() -> None:
        with pytest.raises(FileNotFoundError):
            service.show(record)
        process = service._served().process
        assert process is not None
        served.append(process)

    thread = threading.Thread(target=ask)
    thread.start()
    thread.join()
    assert len(served) == 1, "the thread asked nothing"
    return served[0]


def test_each_thread_asks_through_a_program_of_its_own_that_ends_with_the_thread(tmp_path: Path) -> None:
    service = RecordService()
    missing = tmp_path / "test" / "process" / "missing.json"
    with pytest.raises(FileNotFoundError):
        service.show(missing)
    own = service._served().process
    assert own is not None

    first = _served_in_a_thread(service, missing)
    second = _served_in_a_thread(service, missing)

    assert len({own.pid, first.pid, second.pid}) == 3
    # the ended thread's program, its input closed as the thread's locals were dropped, ends and is reaped by a thread
    # of the service's, so no zombie of it is left to this process
    for reaper in [thread for thread in threading.enumerate() if thread.name == "record-service-reaper"]:
        reaper.join(10)
    assert first.returncode == 0 and second.returncode == 0
    assert own.poll() is None


def test_a_thread_is_answered_while_another_threads_request_is_unanswered(tmp_path: Path) -> None:
    # the program holds a request naming "stall" unanswered until a line reaches the FIFO
    fifo = tmp_path / "release"
    os.mkfifo(fifo)
    answer = 'printf \'{"ok": true, "record": {"asked": "%s"}}\\n\' "$asked"'
    script = f'while read line; do case "$line" in *stall*) asked=stall; read _ < {fifo};; *) asked=other;; esac; {answer}; done'
    service = RecordService(["/bin/sh", "-c", script])
    stalled, other = concurrent.futures.ThreadPoolExecutor(1), concurrent.futures.ThreadPoolExecutor(1)
    held = stalled.submit(service.show, "/r/o/process/stall.json")

    with open(fifo, "w") as release:  # opens once the stalled request's program reads the FIFO
        answered = other.submit(service.show, "/r/o/process/other.json").result(timeout=10)
        assert answered == {"asked": "other"}
        assert not held.done()
        release.write("go\n")
    assert held.result(timeout=10) == {"asked": "stall"}
    stalled.shutdown()
    other.shutdown()


def test_a_threads_program_is_held_on_descriptors_no_process_started_after_it_inherits(tmp_path: Path) -> None:
    service = RecordService()
    with pytest.raises(FileNotFoundError):
        service.show(tmp_path / "test" / "process" / "missing.json")
    served = service._served().process
    assert served is not None and served.stdin is not None and served.stdout is not None

    held = [served.stdin.fileno(), served.stdout.fileno()]

    # closed at every exec, so no program serena starts holds the program's input open past this process
    assert all(fcntl.fcntl(fd, fcntl.F_GETFD) & fcntl.FD_CLOEXEC for fd in held)


def test_a_program_that_answers_nothing_is_an_error() -> None:
    with pytest.raises(OSError, match="ended without answering"):
        RecordService(["/usr/bin/true"]).show("/r/o/process/x.json")


def test_a_reply_cut_short_by_the_programs_end_is_an_os_error() -> None:
    service = RecordService(["/bin/sh", "-c", "read _; printf '{\"ok\": tr'"])

    with pytest.raises(OSError):
        service.show("/nowhere/test/process/a.json")


class _Holds:
    """Holds asked of a record service, each recorded, then refused with the error given, if any."""

    def __init__(self, refusal: OSError | None) -> None:
        self.asked: list[tuple[Path | str, int, str]] = []
        self._refusal = refusal

    def hold(self, record: Path | str, pid: int, start: str) -> None:
        self.asked.append((record, pid, start))
        if self._refusal is not None:
            raise self._refusal


@pytest.mark.parametrize(
    "refusal",
    [None, FileNotFoundError(2, "no row"), supervise.NotHeld(1, "no holder in the spec"), OSError(5, "not recorded")],
    ids=["named", "no record", "unheld", "not recorded"],
)
def test_name_holder_asks_the_hold_of_the_service_given_and_raises_its_refusal(refusal: OSError | None) -> None:
    holds = _Holds(refusal)

    with pytest.raises(type(refusal)) if refusal is not None else contextlib.nullcontext():
        supervise.name_holder("/r/o/process/x.json", 7, "1.000000", holds)

    assert holds.asked == [("/r/o/process/x.json", 7, "1.000000")]


def test_a_program_that_cannot_be_found_is_an_os_error_and_no_missing_record(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # a missing program is no record's absence: a caller reading FileNotFoundError as "no row" must not see one
    monkeypatch.setenv("BRAIN_SUPERVISE", "")
    monkeypatch.setenv("PATH", str(tmp_path))

    with pytest.raises(OSError) as raised:
        RecordService().show("/r/o/process/x.json")

    assert not isinstance(raised.value, FileNotFoundError)

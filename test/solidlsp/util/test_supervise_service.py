"""The record service: the one ``brain-supervise serve`` of a serena process, through which it reads and changes record rows."""

import concurrent.futures
import contextlib
import fcntl
import gc
import json
import os
import queue
import select
import signal
import subprocess
import weakref
from pathlib import Path

import pytest

from solidlsp.util import supervise
from solidlsp.util.supervise.service import RecordService, _asked_alone, _call_if_alive, _Origin, _Served, _succeed, _write, program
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
    served = service._serving().process
    served.kill()
    served.wait()
    with pytest.raises(FileNotFoundError):
        service.show(tmp_path / "test" / "process" / "missing.json")


def _refused_as_missing(service: RecordService, record: Path) -> None:
    """Asks the record's fields, which no row holds."""
    with pytest.raises(FileNotFoundError):
        service.show(record)


def test_every_thread_asks_through_the_one_program_of_this_process(tmp_path: Path) -> None:
    started = tmp_path / "started"
    service = RecordService(["/bin/sh", "-c", f'echo $$ >> {started}; exec "{program()}" serve'])
    missing = tmp_path / "test" / "process" / "missing.json"

    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        for asked in [pool.submit(_refused_as_missing, service, missing) for _ in range(8)]:
            asked.result(timeout=30)

    assert len(started.read_text().split()) == 1


def _stalling_service(tmp_path: Path) -> tuple[RecordService, Path]:
    """
    :return: a service whose program answers a request naming "stall" once a line reaches the returned FIFO, and every
        other at once; and that FIFO.
    """
    fifo = tmp_path / "release"
    os.mkfifo(fifo)
    answer = 'printf \'{"id": %s, "ok": true, "record": {"asked": "%s"}}\\n\' "$id"'
    take_id = "id=${line##*'\"id\": '}; id=${id%'}'}"
    script = (
        f'while read line; do {take_id}; case "$line" in *stall*) (read _ < {fifo}; {answer} stall) & ;; *) {answer} other;; esac; done'
    )
    return RecordService(["/bin/sh", "-c", script]), fifo


def test_a_thread_is_answered_while_another_threads_request_is_unanswered(tmp_path: Path) -> None:
    service, fifo = _stalling_service(tmp_path)
    stalled, other = concurrent.futures.ThreadPoolExecutor(1), concurrent.futures.ThreadPoolExecutor(1)
    held = stalled.submit(service.show, "/r/o/process/stall.json")

    with open(fifo, "w") as release:  # opens once the stalled request's answer reads the FIFO
        assert other.submit(service.show, "/r/o/process/other.json").result(timeout=10) == {"asked": "other"}
        assert not held.done()
        release.write("go\n")
    assert held.result(timeout=10) == {"asked": "stall"}
    stalled.shutdown()
    other.shutdown()


def test_the_program_holds_one_waiter_and_line_per_thread_asking_and_none_once_each_is_answered(tmp_path: Path) -> None:
    service, fifo = _stalling_service(tmp_path)
    stalled = concurrent.futures.ThreadPoolExecutor(1)
    held = stalled.submit(service.show, "/r/o/process/stall.json")

    with open(fifo, "w") as release:  # opens once the stalled request's answer reads the FIFO
        assert service.show("/r/o/process/other.json") == {"asked": "other"}
        served = service._serving()
        assert list(served._waiting) == [1] and served._lines.empty()
        release.write("go\n")
    assert held.result(timeout=10) == {"asked": "stall"}
    assert served._waiting == {} and served._lines.empty()
    stalled.shutdown()


def _missing_message(service: RecordService, record: Path) -> str:
    """:return: the message of the refusal of a show of the record, which no row holds."""
    with pytest.raises(FileNotFoundError) as refused:
        service.show(record)
    return str(refused.value)


def test_requests_longer_than_one_atomic_pipe_write_are_each_answered_to_their_asker(tmp_path: Path) -> None:
    service = RecordService()
    long = "/".join(["x" * 100] * (select.PIPE_BUF // 50))
    records = [tmp_path / long / "test" / "process" / f"{n}.json" for n in range(8)]

    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        refusals = list(pool.map(_missing_message, [service] * len(records), records))

    for record, refusal in zip(records, refusals, strict=True):
        assert str(record) in refusal


def test_every_request_a_program_ends_without_answering_is_an_os_error() -> None:
    # the program reads two requests, then ends answering neither, so each request waits on its end
    service = RecordService(["/bin/sh", "-c", "read _; read _"])
    pool = concurrent.futures.ThreadPoolExecutor(2)
    asked = [pool.submit(service.show, f"/r/o/process/{n}.json") for n in range(2)]

    for each in asked:
        with pytest.raises(OSError, match="ended without answering"):
            each.result(timeout=10)
    pool.shutdown()


def _asked_in_a_child(service: RecordService, record: Path) -> bytes:
    """:return: what a show of the record, which no row holds, raised in this forked child; it dies unanswered."""
    signal.alarm(20)
    try:
        service.show(record)
    except FileNotFoundError:
        return b"missing"
    except Exception as raised:
        return repr(raised).encode()
    return b"shown"


@pytest.mark.filterwarnings("ignore::DeprecationWarning")  # a fork of this process, which runs threads
def test_a_forked_child_is_answered_and_its_parent_still_is(tmp_path: Path) -> None:
    service = RecordService()
    missing = tmp_path / "test" / "process" / "missing.json"
    _refused_as_missing(service, missing)
    read, write = os.pipe()
    child = os.fork()
    if child == 0:
        os.close(read)
        os.write(write, _asked_in_a_child(service, missing))
        os._exit(0)
    os.close(write)
    with os.fdopen(read, "rb") as answered:
        assert answered.read() == b"missing"
    assert os.waitpid(child, 0)[1] == 0
    _refused_as_missing(service, missing)


def test_a_service_made_where_python_has_no_fork_answers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(os, "register_at_fork")
    service = RecordService()

    _refused_as_missing(service, tmp_path / "test" / "process" / "missing.json")


@pytest.mark.filterwarnings("ignore::DeprecationWarning")  # a fork of this process, which runs threads
def test_a_dropped_services_program_ends_though_a_child_forked_after_it_lives(tmp_path: Path) -> None:
    service = RecordService()
    _refused_as_missing(service, tmp_path / "test" / "process" / "missing.json")
    served = service._serving().process
    held, hold = os.pipe()
    child = os.fork()
    if child == 0:
        os.close(hold)
        os.read(held, 1)
        os._exit(0)
    os.close(held)
    del service
    gc.collect()
    try:
        assert served.wait(timeout=10) == 0
    finally:
        os.close(hold)
        os.waitpid(child, 0)


def test_the_program_is_held_on_descriptors_no_process_started_after_it_inherits(tmp_path: Path) -> None:
    service = RecordService()
    _refused_as_missing(service, tmp_path / "test" / "process" / "missing.json")
    served = service._serving().process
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


def test_a_request_put_to_a_program_already_ended_is_unanswered() -> None:
    served = _Served()
    served.ended.set()

    assert served.ask({"op": "show", "record": "/r/o/process/x.json"}) is None


def test_a_succession_another_thread_named_first_is_the_one_returned() -> None:
    ended, named = _Origin(), _Served()
    ended.successor["next"] = named

    assert _succeed(ended, ["/usr/bin/true"]) is named
    assert named.process is None  # started by the thread that named it, never by this one


def test_the_program_a_succession_named_after_the_current_one_is_served(tmp_path: Path) -> None:
    service = RecordService()
    _refused_as_missing(service, tmp_path / "test" / "process" / "missing.json")
    later = _succeed(service._serving(), None)  # as another thread that found it ended would

    assert service._serving() is later


def test_an_unstarted_program_abandons_no_pipe() -> None:
    _Served().abandon()


def test_a_fork_handler_of_a_dropped_service_calls_nothing() -> None:
    called: list[bool] = []

    class _Owner:
        def forked(self) -> None:
            called.append(True)

    owner = _Owner()
    method = weakref.WeakMethod(owner.forked)
    _call_if_alive(method)
    del owner
    _call_if_alive(method)

    assert called == [True]


def test_the_writer_stops_at_a_write_the_program_end_broke_and_closes_its_input() -> None:
    read, write = os.pipe()
    os.close(read)
    lines: queue.SimpleQueue[bytes | None] = queue.SimpleQueue()
    lines.put(b"{}\n")
    with open(write, "wb", buffering=0) as stdin:
        _write(stdin, lines)

        assert stdin.closed


def test_a_request_asked_alone_is_answered_by_a_program_started_for_it() -> None:
    answering = ["/bin/sh", "-c", 'read line; printf \'{"ok": true, "asked": %s}\\n\' "$line"']

    assert _asked_alone(answering, {"op": "show"}) == {"ok": True, "asked": {"op": "show"}}


@pytest.mark.parametrize(
    ("command", "refusal"),
    [(["/nonexistent/brain-supervise"], "could not be started"), (["/usr/bin/true"], "ended without answering")],
    ids=["not started", "unanswered"],
)
def test_a_request_asked_alone_of_no_answering_program_is_an_os_error_and_no_missing_record(command: list[str], refusal: str) -> None:
    with pytest.raises(OSError, match=refusal) as raised:
        _asked_alone(command, {"op": "show"})

    assert not isinstance(raised.value, FileNotFoundError)


def test_what_the_program_says_on_its_stderr_reaches_this_processs_stderr(tmp_path: Path, capfd: pytest.CaptureFixture[str]) -> None:
    speaking = ["/bin/sh", "-c", f'echo "the program speaks" >&2; exec "{program()}" serve']
    answering = ["/bin/sh", "-c", 'echo "the lone program speaks" >&2; read line; echo \'{"ok": true}\'']

    _refused_as_missing(RecordService(speaking), tmp_path / "test" / "process" / "missing.json")
    _asked_alone(answering, {"op": "show"})

    said = capfd.readouterr().err
    assert "the program speaks" in said and "the lone program speaks" in said

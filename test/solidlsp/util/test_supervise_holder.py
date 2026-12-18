"""
A held process: its spec names the serena instance that started it as its holder, and brain-supervise ends its group
once no holder of it has been alive for the holder grace (task://zero_leak_sources.20).
"""

import contextlib
import json
import logging
import os
import select
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

import solidlsp
from solidlsp.util import supervise
from solidlsp.util.supervise import record as record_module
from solidlsp.util.supervise.service import SERVICE

_DSN = os.environ.get("STRONGAI_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not os.environ.get(supervise.PROGRAM_ENV) or not _DSN or "/claude_brain" in _DSN,
    reason="BRAIN_SUPERVISE names no program, or STRONGAI_DATABASE_URL names no test database",
)

_GRACE_SECONDS = 1
"""
The holder grace the test's stand-in program names in a held process's spec: serena names none, so a supervisor waits
the default 10 min.
"""

_SURVIVAL_SECONDS = 5
"""How long after its holder ends no descendant of a held process may survive (plan://macos/zero_leak_sources)."""

_GRACING_PROGRAM = textwrap.dedent(
    """\
    #!{python} -I -S
    import json, os, sys
    # brain-supervise, as BRAIN_SUPERVISE names it to serena, handed each run's spec with a short holder grace in it
    program, grace, spec_file = {program!r}, {grace}, {spec_file!r}
    if sys.argv[1:2] == ["run"]:
        spec = json.loads(sys.stdin.buffer.read())
        spec["holder_grace"] = grace
        with open(spec_file, "w") as written:
            json.dump(spec, written)
        reading = os.open(spec_file, os.O_RDONLY)
        os.dup2(reading, 0)
        os.close(reading)
    os.execv(program, [program, *sys.argv[1:]])
    """
)
"""
A stand-in for the brain-supervise program, found where serena finds it (BRAIN_SUPERVISE): it runs the real program,
handing each run the spec serena wrote with a holder grace added, the one field of the spec serena never writes.
"""

_HOLDING_INSTANCE = textwrap.dedent(
    """
    import json, logging, subprocess, sys, time
    from solidlsp.util import supervise

    ending, kind = sys.argv[1], sys.argv[2]
    if kind == "server":
        from solidlsp.ls_config import LanguageServerId
        from solidlsp.ls_process import ProcessLaunchInfo, StdioLanguageServer
        launch = ProcessLaunchInfo(cmd=json.loads(sys.argv[3]), cwd=sys.argv[4])
        server = StdioLanguageServer(launch, LanguageServerId.PYTHON, lambda _: logging.INFO)
        server.start()
        print(server.process.record, flush=True)
    else:
        if kind == "call":
            supervise.CALL_ID.set("a-call")
        options = {"call_id": "", "keep": True} if kind == "process" else {}
        process = supervise.Popen(["/bin/sh", "-c", "/bin/sleep 300 & echo $!; wait"], stdout=subprocess.PIPE, **options)
        print(process.record, process.stdout.readline().decode().strip(), flush=True)
    # the test lists the held process's descendants while this instance, their holder, lives, then lets it end
    sys.stdin.readline()
    if ending == "raised":
        raise RuntimeError("the instance fails")
    if ending == "killed":
        time.sleep(300)
    """
)
"""
An instance that starts a process, a shell leading a group with a child of its own (whose pid it names), kept or run
inline for the call the instance serves, or a stand-in language server through serena's StdioLanguageServer, names its
record, waits for a line on its input, and then ends as the ending says: by
returning, by an uncaught error, or by running on until the test kills it.
"""

_SERVER = textwrap.dedent(
    """
    import subprocess, sys
    child = subprocess.Popen(["/bin/sleep", "300"])
    with open(sys.argv[1], "w") as named:
        named.write(str(child.pid))
    sys.stdin.read()
    """
)
"""A stand-in language server that starts a child of its own, names it on the FIFO given, and reads its input."""


@pytest.mark.parametrize(
    ("options", "held"),
    [
        ({"call_id": "", "keep": True}, True),
        ({"call_id": "a-call"}, True),
        ({"call_id": ""}, True),
        ({"call_id": "", "held": False}, False),
    ],
    ids=["kept", "inline for a call", "waited on by none", "not held"],
)
def test_the_spec_of_a_process_names_this_instance_its_holder_unless_it_is_not_held(options: dict, held: bool) -> None:
    process = supervise.Popen(["/bin/sleep", "300"], **options)
    try:
        named = SERVICE.show(process.record)
    finally:
        process.release()

    holder = (os.getpid(), supervise.own_start_time()) if held else (None, None)
    assert (named.get("holder_pid"), named.get("holder_start")) == holder


class _Holds:
    """Holds asked of a record service, each recorded, then refused with the error given, if any."""

    def __init__(self, refusal: OSError | None) -> None:
        self.asked: list[tuple[str, int, str]] = []
        self._refusal = refusal

    def hold(self, record: str, pid: int, start: str) -> None:
        self.asked.append((record, pid, start))
        if self._refusal is not None:
            raise self._refusal


@pytest.mark.parametrize(
    ("refusal", "raised", "logged"),
    [
        (None, None, ""),
        (FileNotFoundError(2, "no row"), None, ""),
        (supervise.NotHeld(1, "no holder in the spec"), supervise.NotHeld, ""),
        (OSError(5, "not recorded"), OSError, ""),
    ],
    ids=["named", "no record", "unheld", "refused"],
)
def test_a_holder_is_named_where_its_record_is_stored_and_every_other_refusal_raised(
    refusal: OSError | None, raised: type[BaseException] | None, logged: str, caplog: pytest.LogCaptureFixture
) -> None:
    holds = _Holds(refusal)

    with caplog.at_level(logging.INFO, logger=record_module.__name__), pytest.raises(raised) if raised else contextlib.nullcontext():
        supervise.name_holder_where_watched("/r/o/process/x.json", 7, "1.000000", holds)

    assert holds.asked == [("/r/o/process/x.json", 7, "1.000000")]
    assert logged in " ".join(caplog.messages)


def _gracing_program(directory: Path) -> Path:
    """:return: the stand-in program, written under the directory, that hands each run the test's holder grace."""
    program = directory / "brain-supervise"
    spec_file = str(directory / "spec.json")
    grace = _GRACE_SECONDS * 1_000_000_000
    program.write_text(_GRACING_PROGRAM.format(python=sys.executable, program=supervise.program(), grace=grace, spec_file=spec_file))
    program.chmod(0o755)
    return program


def _holding_instance(root: Path, kind: str, ending: str) -> tuple[subprocess.Popen, Path]:
    """
    :return: an instance, started under the root, holding a process of the kind and waiting on its input to end as the
        ending says, and the FIFO on which a server names its child
    """
    environment = {**os.environ, supervise.PROGRAM_ENV: str(_gracing_program(root)), supervise.ROOT_ENV: str(root)}
    environment["PYTHONPATH"] = str(Path(solidlsp.__file__).parents[1])
    server, child_fifo = root / "server.py", root / "child"
    server.write_text(_SERVER)
    os.mkfifo(child_fifo)
    arguments = [ending, kind, json.dumps([sys.executable, str(server), str(child_fifo)]), str(root)]
    instance = subprocess.Popen(
        [sys.executable, "-c", _HOLDING_INSTANCE, *arguments], env=environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    )
    return instance, child_fifo


def _end(instance: subprocess.Popen, ending: str) -> float:
    """:return: the time.monotonic() at which the instance, waiting on its input, ended as the ending says"""
    assert instance.stdin is not None
    if ending == "killed":
        instance.kill()
    else:
        instance.stdin.write("\n")
        instance.stdin.flush()
    assert instance.wait(60) == {"returned": 0, "raised": 1, "killed": -signal.SIGKILL}[ending]
    return time.monotonic()


def _held_by_an_ended_instance(root: Path, kind: str, ending: str) -> tuple[str, int, list[int], float]:
    """
    :return: the record of the held process an instance started under the root, the child that process started, the
        held process and its descendants as listed while the instance, their holder, lived, and the time.monotonic() at
        which the instance ended as the ending says. The list is taken before the instance ends, so that the
        supervisor's holder grace, which runs from that end, never bounds it.
    """
    instance, child_fifo = _holding_instance(root, kind, ending)
    assert instance.stdin is not None and instance.stdout is not None
    with instance.stdin:
        record, *named = instance.stdout.readline().split()
        # a server names its child on the FIFO, whose read waits for the server's write
        child = int(named[0]) if named else int(child_fifo.read_text())
        descendants = _descendants(SERVICE.show(record)["pid"])
        ended = _end(instance, ending)
    return record, child, descendants, ended


def _await_ended_at(record: str, deadline: float) -> str | None:
    """
    :return: the end the record holds once its supervisor, which writes the end before it exits, has exited, its exit
        awaited until the deadline
    """
    assert _await_exits([SERVICE.show(record)["supervisor_pid"]], deadline) == []
    return SERVICE.show(record).get("ended_at")


def _descendants(pid: int) -> list[int]:
    """:return: the process and every live descendant of it, as ps lists them now."""
    listed = subprocess.run(["ps", "-axo", "pid=,ppid="], capture_output=True, text=True, check=True).stdout.split()
    parents = {int(child): int(parent) for child, parent in zip(listed[::2], listed[1::2], strict=True)}
    found, frontier = {pid}, [pid]
    while frontier:
        parent = frontier.pop()
        for child in [child for child, of in parents.items() if of == parent and child not in found]:
            found.add(child)
            frontier.append(child)
    return sorted(pid for pid in found if pid in parents)


def _alive(pids: list[int]) -> list[int]:
    """:return: those of the pids ps lists now as a process that has not exited (a zombie has)."""
    listed = subprocess.run(["ps", "-o", "pid=,stat=", "-p", ",".join(map(str, pids))], capture_output=True, text=True, check=False)
    return [int(pid) for pid, stat in zip(listed.stdout.split()[::2], listed.stdout.split()[1::2], strict=True) if not stat.startswith("Z")]


def _await_exits(pids: list[int], deadline: float) -> list[int]:
    """:return: those of the pids whose exit the kernel had not reported by the deadline, waited on as it reports them."""
    queue = select.kqueue()
    try:
        pending = set()
        for pid in pids:
            with contextlib.suppress(ProcessLookupError):
                queue.control([select.kevent(pid, filter=select.KQ_FILTER_PROC, flags=select.KQ_EV_ADD, fflags=select.KQ_NOTE_EXIT)], 0)
                pending.add(pid)
        while pending and (remaining := deadline - time.monotonic()) > 0:
            for event in queue.control(None, len(pending), remaining):
                pending.discard(event.ident)
        return sorted(pending)
    finally:
        queue.close()


@pytest.mark.skipif(not hasattr(select, "kqueue"), reason="the exits are waited on through kqueue")
@pytest.mark.parametrize("kind", ["process", "call", "server"])
@pytest.mark.parametrize("ending", ["returned", "raised", "killed"])
def test_no_descendant_of_a_held_process_survives_5_seconds_after_its_holder_ends(tmp_path: Path, kind: str, ending: str) -> None:
    record, child, descendants, ended = _held_by_an_ended_instance(tmp_path, kind, ending)
    try:
        assert child in descendants, f"the held process's own child {child} is not among its descendants {descendants}"
        # each descendant's exit is reported within 5 s of the holder's end; ps, asked after, lists none of them
        assert _await_exits(descendants, ended + _SURVIVAL_SECONDS) == []
        assert _alive(descendants) == []
        assert _await_ended_at(record, ended + _SURVIVAL_SECONDS)
    finally:
        # what this test started, should the supervisor have left it
        SERVICE.stop(record, signal.SIGKILL)


_PARKING_INSTANCE = textwrap.dedent(
    """
    import sys
    from solidlsp.util import supervise

    process = supervise.Popen(["/bin/sleep", "300"], call_id="", keep=True)
    print(process.record, flush=True)
    sys.stdin.read()
    """
)
"""An instance that starts a held process, names its record, and ends once its input does."""


@pytest.mark.skipif(not hasattr(select, "kqueue"), reason="the writes to the instance's stderr are waited on through kqueue")
def test_a_parked_holder_watch_says_so_on_the_stderr_of_the_instance_that_started_its_process(tmp_path: Path) -> None:
    environment = {**os.environ, supervise.PROGRAM_ENV: str(_gracing_program(tmp_path)), supervise.ROOT_ENV: str(tmp_path)}
    environment["PYTHONPATH"] = str(Path(solidlsp.__file__).parents[1])
    said = tmp_path / "stderr"
    with open(said, "wb") as stderr:
        instance = subprocess.Popen(
            [sys.executable, "-c", _PARKING_INSTANCE], env=environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr
        )
    assert instance.stdin is not None and instance.stdout is not None
    fields = SERVICE.show(instance.stdout.readline().decode().strip())
    try:
        # the holder each read of the row names is no pid, before the instance, its holder, ends
        _unreadable_holder(fields)
        instance.stdin.close()
        assert instance.wait(60) == 0

        assert "parked after 6 failed reads" in _await_said(said, "parked after", 60)
    finally:
        os.killpg(fields["pid"], signal.SIGKILL)


def _unreadable_holder(fields: dict) -> None:
    """Makes the holder the row of the record with the fields names unreadable: a pid that is no integer."""
    update = """UPDATE supervise_records SET state = state || '{"holder_pid": "unreadable"}'
        WHERE root = :'root' AND owner = :'owner' AND id = :'id'"""
    variables = [f"--set={name}={fields[name]}" for name in ("root", "owner", "id")]
    subprocess.run(["psql", _DSN, "--quiet", "--set=ON_ERROR_STOP=1", *variables], input=update, text=True, check=True)


def _await_said(path: Path, words: str, bound: float) -> str:
    """:return: what the file at the path holds once it holds the words, or once the bound in seconds has passed."""
    deadline = time.monotonic() + bound
    with open(path, "rb") as said:
        queue = select.kqueue()
        try:
            written = select.KQ_NOTE_WRITE | select.KQ_NOTE_EXTEND
            queue.control([select.kevent(said, select.KQ_FILTER_VNODE, select.KQ_EV_ADD | select.KQ_EV_CLEAR, written)], 0)
            while words not in (held := path.read_text()) and (remaining := deadline - time.monotonic()) > 0:
                queue.control(None, 1, remaining)
            return held
        finally:
            queue.close()


def test_a_supervisor_keeps_no_pipe_this_instances_stderr_is(tmp_path: Path) -> None:
    # this process's record service, started now so it holds the stderr the test ran with
    with pytest.raises(FileNotFoundError):
        SERVICE.show(tmp_path / "test" / "process" / "missing.json")
    reading, writing = os.pipe()
    kept = os.dup(2)
    os.dup2(writing, 2)
    os.close(writing)
    try:
        process = supervise.Popen(["/bin/sleep", "300"], call_id="")
    finally:
        os.dup2(kept, 2)
        os.close(kept)
    try:
        assert select.select([reading], [], [], 30)[0] == [reading] and os.read(reading, 1) == b""
    finally:
        os.close(reading)
        SERVICE.stop(process.record, signal.SIGKILL)

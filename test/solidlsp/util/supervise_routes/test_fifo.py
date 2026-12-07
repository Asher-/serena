"""
The routes of :mod:`solidlsp.util.supervise.fifo` no other test takes, each against the real brain-supervise program named
by BRAIN_SUPERVISE: a FIFO an adopter or a fresh start finds gone, unread or ended, the writes to it, and the readers of a
process's output.
"""

import contextlib
import errno
import fcntl
import json
import os
import resource
import signal
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import psutil
import pytest

from solidlsp.util import supervise
from solidlsp.util.supervise.service import SERVICE
from test.solidlsp.util.supervise_routes.support import (
    _counting,
    _ExitObserver,
    _Flag,
    _Go,
    _naming,
    _readable,
    _record_gone_while_it_runs,
    _replace_holding,
    _Signalling,
    _SilentChild,
    _started_daemons,
    _supervised_by,
    _Trace,
    _Wakeups,
    write_record,
)

pytestmark = pytest.mark.skipif(not os.environ.get(supervise.PROGRAM_ENV), reason="BRAIN_SUPERVISE names no program")


def test_adopting_a_process_whose_fifo_is_gone_raises() -> None:
    process = supervise.Popen(["/bin/sleep", "300"], stdin=subprocess.PIPE, keep=True)
    with supervise.Record.load(process.record) as record:
        Path(record.path.with_suffix(".in")).unlink()
    entries = set(process.record.parent.iterdir())

    with pytest.raises(FileNotFoundError):
        supervise.Popen.adopt(process.record)
    left = set(process.record.parent.iterdir())
    process.kill()
    process.wait()

    # the failed adoption leaves nothing in the record's directory
    assert left == entries


def _readerless(go: _Go) -> supervise.Popen:
    """
    :return: a kept process that closes its stdin once its starter has written to it, so no reader of its FIFO is left,
        and runs until the test lets it on.
    """
    script = f"read line; exec 0<&-; echo closed; {go.wait}"
    # bash itself rather than the /bin/sh that execs it, after which macOS can report a reader of the FIFO for some
    # milliseconds once the process closed it (fact://serena/supervise/test/adopter/unlinked/timeout/cause)
    process = supervise.Popen(["/bin/bash", "-c", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE, keep=True)
    assert process.stdin is not None and process.stdout is not None
    process.stdin.write(b"written\n")
    process.stdin.flush()
    assert process.stdout.readline() == b"closed\n"
    process.close_streams()
    return process


def _finding_no_reader(fifo: Path) -> Callable[[str, int], int]:
    """
    :param fifo: a process's FIFO.
    :return: the opener an adopter is given: its non-blocking open of the FIFO for writing finds no reader, as the
        kernel answers it once the process closed its stdin, and every other open is the kernel's. The kernel can still
        report a reader for some time after the process closed it, and no event marks when it stops
        (fact://serena/supervise/test/adopter/unlinked/timeout/bash_residual), so a test of what follows that answer
        gives it.
    """

    def opener(path: str, flags: int) -> int:
        if Path(path) == fifo and flags & os.O_WRONLY and flags & os.O_NONBLOCK:
            raise OSError(errno.ENXIO, os.strerror(errno.ENXIO), path)
        return os.open(path, flags)

    return opener


def test_an_end_wait_asked_of_an_adopter_whose_open_found_a_reader_fails_at_once_naming_it(wakeups: _Wakeups) -> None:
    process = supervise.Popen(["/bin/bash", "-c", "while read line; do :; done"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, keep=True)
    process.close_streams()
    adopted = supervise.Popen.adopt(process.record, seams=supervise.Seams(watching=wakeups.watching))

    with pytest.raises(AssertionError, match="the adopter's open found a reader"):
        wakeups.end_wait()
    adopted.close_streams()
    adopted.release()


def _adopt_on_a_thread(adopted: list[supervise.Popen], record: Path, seams: supervise.Seams) -> threading.Thread:
    """:return: the started thread that adopts the record's process with the seams, appending it to the list once adopted."""
    adopter = threading.Thread(target=lambda: adopted.append(supervise.Popen.adopt(record, seams=seams)))
    adopter.start()
    return adopter


def _stdin_and_its_file_then_closed(process: supervise.Popen) -> tuple[Any, os.stat_result]:
    """:return: the process's stdin and the status of the file it writes to, read before the process's streams are closed."""
    stdin = process.stdin
    assert stdin is not None
    writing_to = os.fstat(stdin.fileno())
    process.close_streams()
    return stdin, writing_to


def test_an_adopter_whose_fifo_is_unlinked_while_it_waits_returns_once_the_process_ends_leaving_no_descriptor_or_name_of_it(
    go: _Go, wakeups: _Wakeups
) -> None:
    process = _readerless(go)
    fifo = process.record.with_suffix(".in")
    unlinked = fifo.stat()
    adopted: list[supervise.Popen] = []
    seams = supervise.Seams(watching=wakeups.watching, opener=_finding_no_reader(fifo))
    adopter = _adopt_on_a_thread(adopted, process.record, seams)
    wakeups.end_wait().await_blocked()

    fifo.unlink()
    go.fire()
    adopter.join(5)
    assert adopted
    stdin, writing_to = _stdin_and_its_file_then_closed(adopted[0])

    assert adopted[0].poll() == 0
    # the adopter's one descriptor is not on the unlinked FIFO and is closed with its streams, and the FIFO's name is gone
    assert (writing_to.st_dev, writing_to.st_ino) != (unlinked.st_dev, unlinked.st_ino)
    assert stdin.closed
    assert not fifo.exists()
    adopted[0].release()


def test_an_adopter_of_a_process_that_reads_its_fifo_returns_at_once_and_writes_to_it() -> None:
    script = 'while read line; do echo "got $line"; done'
    process = supervise.Popen(["/bin/bash", "-c", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE, keep=True)
    process.close_streams()

    adopted = supervise.Popen.adopt(process.record)
    running_when_adopted = adopted.poll() is None
    assert adopted.stdin is not None and adopted.stdout is not None
    adopted.stdin.write(b"written\n")
    adopted.stdin.flush()
    echoed = adopted.stdout.readline()
    adopted.close_streams()
    adopted.release()

    assert running_when_adopted
    assert echoed == b"got written\n"


def _write_within(stream: Any, data: bytes, seconds: float) -> BaseException | None:
    """
    :return: what the write and flush raised, or None; the test fails when they have not returned within the seconds.
    """
    raised: list[BaseException | None] = []

    def write() -> None:
        try:
            stream.write(data)
            stream.flush()
            raised.append(None)
        except BaseException as error:
            raised.append(error)

    writer = threading.Thread(target=write, daemon=True)
    writer.start()
    writer.join(seconds)
    assert raised, f"the write of {len(data)} bytes did not return within {seconds} s"
    return raised[0]


@contextlib.contextmanager
def _sigpipes() -> Iterator[list[int]]:
    """:return: the SIGPIPEs delivered while the context runs, to a handler installed for it and then replaced by the previous one."""
    signals: list[int] = []
    previous = signal.signal(signal.SIGPIPE, lambda signum, frame: signals.append(signum))
    try:
        yield signals
    finally:
        signal.signal(signal.SIGPIPE, previous)


def _close_refused_and_release(process: supervise.Popen) -> None:
    """Closes the process's stdin, suppressing the broken pipe a refused flush raises, then its streams, and releases it."""
    assert process.stdin is not None
    with contextlib.suppress(BrokenPipeError):
        process.stdin.close()
    process.close_streams()
    process.release()


def test_a_write_to_an_adopted_process_that_closed_its_stdin_after_the_adoption_raises_a_broken_pipe_at_once_and_no_signal(
    go: _Go,
) -> None:
    script = f"{go.wait}; exec 0<&-; echo closed; {go.wait}"
    process = supervise.Popen(["/bin/bash", "-c", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE, keep=True)
    process.close_streams()
    adopted = supervise.Popen.adopt(process.record)
    assert adopted.stdin is not None and adopted.stdout is not None

    # the process closes the FIFO the adoption found it reading, and the adopter then writes to it
    with _sigpipes() as signals:
        go.fire()
        assert adopted.stdout.readline() == b"closed\n"
        raised = _write_within(adopted.stdin, b"written\n", 0.5)
    go.fire()
    adopted.wait(5)
    # the close flushes the written line again, which the closed FIFO refuses as the write did
    _close_refused_and_release(adopted)

    assert isinstance(raised, BrokenPipeError)
    # where nothing withholds SIGPIPE from the write, the installed handler receives it
    # (decision://serena/supervise_reader_wakeup/sigpipe_capability_owned_by_supervise)
    if supervise.WITHHOLDS_SIGPIPE:
        assert signals == []


def test_a_write_to_an_adopted_process_that_had_ended_raises_a_broken_pipe_and_no_signal() -> None:
    process = supervise.Popen(["/bin/bash", "-c", "exec 0<&-"], stdin=subprocess.PIPE, keep=True)
    process.wait(5)
    process.close_streams()
    adopted = supervise.Popen.adopt(process.record)
    assert adopted.stdin is not None

    signals: list[int] = []
    previous = signal.signal(signal.SIGPIPE, lambda signum, frame: signals.append(signum))
    try:
        raised = _write_within(adopted.stdin, b"written\n", 0.5)
    finally:
        signal.signal(signal.SIGPIPE, previous)
    # the close flushes the written line again, which the fallback refuses as the write did
    with contextlib.suppress(BrokenPipeError):
        adopted.stdin.close()
    adopted.close_streams()
    adopted.release()

    assert isinstance(raised, BrokenPipeError)
    # where nothing withholds SIGPIPE from the write, the installed handler receives it
    if supervise.WITHHOLDS_SIGPIPE:
        assert signals == []


class _AskedStarts(supervise.Processes):
    """The kernel's reports of processes, marking each read of a start time, as every liveness check makes one."""

    def __init__(self) -> None:
        super().__init__()
        self.asked = _Flag()

    def start_time(self, pid: int) -> str | None:
        self.asked.set()
        return supervise.PROCESSES.start_time(pid)


def _writing(stream: Any, data: bytes) -> tuple[threading.Thread, list[BaseException]]:
    """:return: the thread writing the data to the stream, started, and what the write raised once it has returned."""
    raised: list[BaseException] = []

    def write() -> None:
        try:
            stream.write(data)
        except BaseException as error:
            raised.append(error)

    writer = threading.Thread(target=write, daemon=True)
    writer.start()
    return writer, raised


def test_a_write_waiting_for_room_in_the_fifo_asks_nothing_of_the_process_and_raises_a_broken_pipe_soon_after_it_ends() -> None:
    trace, processes, wakeups = _Trace(), _AskedStarts(), _Wakeups()
    # a process holding its FIFO that never reads it, so a write larger than the FIFO holds waits for room
    seams = supervise.Seams(watching=trace.watching(wakeups.watching), processes=processes)
    process = supervise.Popen(["/bin/sleep", "300"], stdin=subprocess.PIPE, bufsize=0, keep=True, seams=seams)
    # the start's wait on its supervisor makes the first wakeup, the write waiting for room the next
    wakeups.next()
    writer, raised = _writing(process.stdin, b"x" * (1 << 20))
    wakeups.next().await_blocked()
    processes.asked.clear()
    asked_while_waiting = processes.asked.wait(0.5)
    child = _ExitObserver(process.pid)
    process.kill()
    ended = time.monotonic()
    writer.join(5)
    returned = time.monotonic()
    trace.mark(f"joined {returned - ended:.3f} s after the kill returned; exit seen outside {child.exited_at() - ended:.3f} s after")
    process.wait(5)
    process.close_streams()

    assert not asked_while_waiting
    assert not writer.is_alive() and returned - ended <= 0.5, str(trace)
    assert len(raised) == 1 and isinstance(raised[0], BrokenPipeError)


def test_a_write_whose_fifo_outlives_its_process_waits_for_room_while_it_runs_and_raises_a_broken_pipe_once_it_ends(
    silent_child: "_SilentChild",
) -> None:
    # the test holds the reading end and never reads, so the write fills the pipe, and the pipe still has room for none
    # once the process ends: only the end tells the write to stop waiting
    read_end, write_end = os.pipe()
    waking = lambda: supervise.Wakeup.watching(None, silent_child.record, supervise.PROCESSES)
    fifo = supervise._FifoWriter(write_end, lambda: False, waking)
    try:
        writer, raised = _writing(fifo, b"x" * (1 << 20))
        writer.join(0.2)
        waited = writer.is_alive()
        silent_child.end(signal.SIGKILL)
        writer.join(5)
    finally:
        fifo.close()
        os.close(read_end)

    assert waited and not writer.is_alive()
    assert len(raised) == 1 and isinstance(raised[0], BrokenPipeError)


def test_a_write_to_an_adopted_process_that_had_ended_raises_a_broken_pipe_where_no_descriptor_withholds_the_signal() -> None:
    process = supervise.Popen(["/bin/bash", "-c", "exec 0<&-"], stdin=subprocess.PIPE, keep=True)
    process.wait(5)
    process.close_streams()
    # a platform with no descriptor flag to withhold SIGPIPE, where the process's disposition of it, ignored here, decides it
    adopted = supervise.Popen.adopt(process.record, seams=supervise.Seams(withholds_sigpipe=False))
    assert adopted.stdin is not None

    raised = _write_within(adopted.stdin, b"written\n", 0.5)
    with contextlib.suppress(BrokenPipeError):
        adopted.stdin.close()
    adopted.close_streams()
    adopted.release()

    assert isinstance(raised, BrokenPipeError)


class _HeldOpen:
    """
    The opener a test hands a fresh start, holding its open of the process's FIFO until the test lets it on: the open
    then comes after whatever the test waited for, such as the process closing its own reader of the FIFO. Once let on,
    it is the kernel's own open, of the FIFO's path or of an alias of the test's own.
    """

    def __init__(self, alias: Path | None = None) -> None:
        """
        :param alias: a name the opener links to the FIFO when asked, and opens by in place of the process's own name, so
            the open reaches the FIFO and waits there whenever the test unlinks the process's name; None opens the path.
        """
        # the hand-offs are pipes, each turned readable by one byte that no one reads, so it stays readable for every open
        # from then on: the open's ask writes the ask pipe's, and the test's release the go pipe's
        self._go, self._let_on = os.pipe()
        self._asked, self._ask = os.pipe()
        self._path: str | None = None
        self._alias = alias
        self.thread: threading.Thread | None = None
        """the thread the open runs on, once it is asked for."""

    def __call__(self, path: str, flags: int) -> int:
        if self._alias is not None:
            os.link(path, self._alias)
        self._path = path
        self.thread = threading.current_thread()
        os.write(self._ask, b"\0")
        assert _readable(self._go, 60), "the test never let the open on"
        return os.open(path if self._alias is None else self._alias, flags)

    def path(self) -> str:
        """:return: the path of the FIFO whose open is held, once the open is asked for."""
        assert _readable(self._asked, 60), "no open of a FIFO for writing was asked for"
        assert self._path is not None
        return self._path

    def release(self) -> None:
        """Lets the held open on, and every later one."""
        os.write(self._let_on, b"\0")


def _start_on_a_thread(starts: list[supervise.Popen], *args: Any, **kwargs: Any) -> threading.Thread:
    """:return: the started thread that starts the process with the arguments, appending it to the list once started."""
    starter = threading.Thread(target=lambda: starts.append(supervise.Popen(*args, **kwargs)), daemon=True)
    starter.start()
    return starter


def _await_writer(fifo: Path) -> None:
    """Waits until a process has opened the FIFO for writing and closed it, having first done what precedes that."""
    fd = os.open(fifo, os.O_RDONLY)
    try:
        while os.read(fd, 64):
            pass
    finally:
        os.close(fd)


def test_a_fresh_start_whose_process_ends_before_it_reads_its_fifo_gives_a_writer_that_raises_a_broken_pipe_at_once(tmp_path: Path) -> None:
    closed, held = tmp_path / "closed", _HeldOpen()
    os.mkfifo(closed)
    started: list[supervise.Popen] = []
    try:
        # the process closes its only reader of its FIFO and ends, and only then does the start open the FIFO
        starter = _start_on_a_thread(
            started,
            ["/bin/bash", "-c", f'exec 0<&-; echo > "{closed}"'],
            stdin=subprocess.PIPE,
            keep=True,
            seams=supervise.Seams(opener=held),
        )
        _await_writer(closed)
    finally:
        held.release()
    starter.join(60)
    [process] = started
    assert process.stdin is not None

    raised = _write_within(process.stdin, b"written\n", 0.5)
    _close_refused_and_release(process)

    assert isinstance(raised, BrokenPipeError)


def _fresh_start_on_a_thread(held: _HeldOpen, script: str, **streams: Any) -> tuple[threading.Thread, list[supervise.Popen]]:
    """
    :return: the started thread that makes a kept fresh start of the bash script with the streams given, its open of the
        process's FIFO held by the opener given, and the list it appends the process to once started.
    """
    started: list[supervise.Popen] = []
    starter = _start_on_a_thread(started, ["/bin/bash", "-c", script], keep=True, seams=supervise.Seams(opener=held), **streams)
    return starter, started


def _write_and_close(descriptor: int, data: bytes) -> None:
    """Writes the data to the descriptor, then closes the descriptor whether or not the write raised."""
    try:
        os.write(descriptor, data)
    finally:
        os.close(descriptor)


def _echo_of(process: supervise.Popen, line: bytes) -> bytes:
    """:return: what the process writes back to the line written to it; it is then waited on, its streams closed, released."""
    assert process.stdin is not None and process.stdout is not None
    process.stdin.write(line)
    process.stdin.flush()
    echoed = process.stdout.readline()
    process.wait(5)
    process.close_streams()
    process.release()
    return echoed


def test_a_fresh_start_whose_process_opens_its_fifo_late_receives_what_is_written_after_it_opens(tmp_path: Path) -> None:
    named = tmp_path / "named"
    os.mkfifo(named)
    held = _HeldOpen()
    # the process closes its reader of its FIFO, then opens the FIFO again once the test names it
    script = f'exec 0<&-; read path < "{named}"; exec 0< "$path"; read line; echo "got $line"'
    try:
        starter, started = _fresh_start_on_a_thread(held, script, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        fifo = held.path()
        # the open of the named FIFO for writing returns once the process reads it, which it does after closing its reader
        fd = os.open(named, os.O_WRONLY)
    finally:
        held.release()
    _write_and_close(fd, f"{fifo}\n".encode())
    starter.join(60)
    assert started
    process = started[0]

    echoed = _echo_of(process, b"written\n")

    assert echoed == b"got written\n"


@contextlib.contextmanager
def _low_descriptors_taken(below: int) -> Iterator[None]:
    """Holds every descriptor number under the one given, so the next descriptor opened is numbered at or above it."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (max(soft, below + 256), hard))
    # the descriptor duplicated is held too, so no number under the one given is free until the block ends
    taken = [os.open(os.devnull, os.O_RDONLY)]
    try:
        while (fd := os.dup(taken[0])) < below:
            taken.append(fd)
        os.close(fd)
        yield
    finally:
        for fd in taken:
            os.close(fd)


def test_a_write_larger_than_the_fifo_holds_through_a_descriptor_numbered_above_1024_reaches_the_process(tmp_path: Path) -> None:
    named = tmp_path / "named"
    os.mkfifo(named)
    size = 1 << 20
    # the process reads its stdin only once the test names it, so the write fills the FIFO and waits for room
    script = f'read line < "{named}"; exec head -c {size} > /dev/null'
    with _low_descriptors_taken(1100):
        process = supervise.Popen(["/bin/sh", "-c", script], stdin=subprocess.PIPE, keep=True)
    assert process.stdin is not None
    stdin = process.stdin
    written: list[int] = []
    writer = threading.Thread(target=lambda: written.append(stdin.write(b"\0" * size)))
    writer.start()
    with open(named, "wb", buffering=0) as go:
        go.write(b"go\n")
    writer.join(60)

    returncode = process.wait(60)
    process.close_streams()
    process.release()

    assert written == [size]
    assert returncode == 0


def test_a_fresh_start_whose_fifo_is_unlinked_before_it_opens_raises_the_open_s_error_leaving_no_name_of_it() -> None:
    held = _HeldOpen()
    started: list[supervise.Popen] = []
    raised: list[BaseException] = []

    def start() -> None:
        try:
            started.append(supervise.Popen(["/bin/sleep", "300"], stdin=subprocess.PIPE, keep=True, seams=supervise.Seams(opener=held)))
        except BaseException as error:
            raised.append(error)

    starter = threading.Thread(target=start, daemon=True)
    starter.start()
    fifo = Path(held.path())
    try:
        fifo.unlink()
    finally:
        held.release()
    starter.join(60)

    # the name the open was held by, beside the process's own
    assert not Path(f"{fifo}.held").exists()
    assert started == []
    assert len(raised) == 1 and isinstance(raised[0], FileNotFoundError)


def _open_let_on_once_its_reader_closed(tmp_path: Path, go: _Go, held: _HeldOpen) -> tuple[threading.Thread, list[supervise.Popen], Path]:
    """
    :return: the thread of a fresh start whose process closes its only reader of its FIFO and then waits on the go FIFO,
        the held open let on only once that reader is closed; the list the thread appends the process to; and the FIFO.
    """
    closed = tmp_path / "closed"
    os.mkfifo(closed)
    script = f'exec 0<&-; echo > "{closed}"; {go.wait}'
    try:
        starter, started = _fresh_start_on_a_thread(held, script, stdin=subprocess.PIPE)
        fifo = Path(held.path())
        # the process has closed its only reader of the FIFO, so the open waits, and the FIFO's own name is then unlinked
        _await_writer(closed)
    finally:
        held.release()
    return starter, started, fifo


def test_a_fresh_start_whose_fifo_is_unlinked_while_its_open_waits_ends_the_open_once_the_process_ends_leaving_no_thread_descriptor_or_name(
    tmp_path: Path, go: _Go
) -> None:
    # the open waits on the FIFO by an alias of the test's, so it waits there whenever the process's own name goes
    alias = tmp_path / "alias"
    held = _HeldOpen(alias)
    descriptors = psutil.Process().num_fds()
    starter, started, fifo = _open_let_on_once_its_reader_closed(tmp_path, go, held)
    fifo.unlink()
    go.fire()
    starter.join(60)
    alias.unlink()
    assert started
    process = started[0]
    opener = held.thread
    process.close_streams()
    process.release()

    # the open ended once the process did, and left no descriptor of this process open and no name of the FIFO
    assert opener is not None and not opener.is_alive()
    assert psutil.Process().num_fds() == descriptors
    assert not Path(f"{fifo}.held").exists()


_F_GETNOSIGPIPE = 74
"""The fcntl command that reports whether a descriptor withholds SIGPIPE from its writes on macOS, from <sys/fcntl.h>."""


@pytest.mark.skipif(sys.platform != "darwin", reason="F_GETNOSIGPIPE is a macOS fcntl command")
def test_on_macos_an_adopted_writer_withholds_sigpipe_from_its_writes() -> None:
    script = 'while read line; do echo "got $line"; done'
    process = supervise.Popen(["/bin/bash", "-c", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE, keep=True)
    process.close_streams()
    adopted = supervise.Popen.adopt(process.record)
    assert adopted.stdin is not None

    withheld = fcntl.fcntl(adopted.stdin.fileno(), _F_GETNOSIGPIPE)
    adopted.close_streams()
    adopted.release()

    assert supervise.WITHHOLDS_SIGPIPE is True
    assert withheld == 1


def test_two_adopters_waiting_on_one_fifo_both_return_once_the_process_ends_leaving_no_name_of_it_but_its_own(
    go: _Go, wakeups: _Wakeups
) -> None:
    process = _readerless(go)
    fifo = process.record.with_suffix(".in")
    own = fifo.stat()
    adopted: list[supervise.Popen] = []
    adopters = [_adopt_on_a_thread(adopted, process.record, supervise.Seams(watching=wakeups.watching)) for _ in range(2)]
    # each adopter's wait on the process's end while its FIFO has no reader
    for _ in adopters:
        wakeups.end_wait().await_blocked()

    go.fire()
    for adopter in adopters:
        adopter.join(5)
    left = fifo.lstat()
    for each in adopted:
        each.close_streams()

    assert len(adopted) == 2 and [each.poll() for each in adopted] == [0, 0]
    # the process's own name still names its FIFO, and no adopter linked another name to it
    assert stat.S_ISFIFO(left.st_mode) and (left.st_dev, left.st_ino) == (own.st_dev, own.st_ino)
    assert left.st_nlink == 1
    adopted[0].release()


def test_an_adopter_waits_for_a_reader_of_the_fifo_while_the_process_runs_and_not_once_it_has_ended(go: _Go, wakeups: _Wakeups) -> None:
    process = _readerless(go)
    adopted: list[supervise.Popen] = []
    adopter = threading.Thread(
        target=lambda: adopted.append(supervise.Popen.adopt(process.record, seams=supervise.Seams(watching=wakeups.watching)))
    )
    adopter.start()

    # the adopter's wait on the process's end while its FIFO has no reader
    wakeups.end_wait().await_blocked()
    waiting_while_it_runs = adopter.is_alive() and not adopted
    go.fire()
    adopter.join(60)

    assert waiting_while_it_runs
    assert adopted and adopted[0].poll() == 0
    adopted[0].close_streams()
    adopted[0].release()


def _reading(wakeups: _Wakeups, *readers: Any) -> list[tuple[threading.Thread, list[float]]]:
    """
    :param wakeups: the factory each reader was made with, in the order the readers were made.
    :return: for each reader, a started thread reading it to its end, waiting for output once this returns, and the
        list that thread appends the end's time to.
    """
    signalling = [wakeups.next() for _ in readers]
    started = [_read_to_the_end_on_a_thread(reader, wakeup) for reader, wakeup in zip(readers, signalling, strict=False)]
    for wakeup in signalling:
        wakeup.await_blocked()
    return started


def _read_to_the_end_on_a_thread(reader: Any, wakeup: _Signalling) -> tuple[threading.Thread, list[float]]:
    """:return: a started thread reading the reader to its end, then finishing the wakeup, and the list of the end's time."""
    ended_at: list[float] = []

    def read() -> None:
        try:
            while reader.read(1 << 16):
                pass
            ended_at.append(time.monotonic())
        finally:
            wakeup.finish()

    thread = threading.Thread(target=read, daemon=True)
    thread.start()
    return thread, ended_at


def _marking_asks(asked: _Flag, answer: Callable[[], bool]) -> Callable[[], bool]:
    """:return: the answer to whether the process has ended, setting the event each time it is asked."""

    def ended() -> bool:
        asked.set()
        return answer()

    return ended


def test_readers_of_a_silent_process_ask_nothing_while_they_wait(tmp_path: Path, wakeups: _Wakeups) -> None:
    # 10 readers of a file no process writes, whose record names this live process: nothing they wait on happens
    record = tmp_path / "test" / "process" / "silent.json"
    write_record(record, {"pid": os.getpid(), "start": supervise.start_time(os.getpid())})
    output = tmp_path / "silent.out"
    output.write_bytes(b"")
    stop = _Flag()
    asked = _Flag()
    ended = _marking_asks(asked, stop.is_set)
    readers = _reading(wakeups, *(supervise._Follow(output, record, ended, watching=wakeups.watching) for _ in range(10)))

    # whether any reader asks whether the process ended across a window in which nothing they wait on happens
    asked.clear()
    asked_while_waiting = asked.wait(0.1)

    # a byte wakes every reader, which then reads the end the stop answers
    stop.set()
    with output.open("ab") as appending:
        appending.write(b"\n")
    for thread, _ in readers:
        thread.join(5)
    assert not asked_while_waiting


def test_a_reader_of_a_live_process_asks_nothing_while_its_supervisor_rewrites_the_record(
    silent_child: _SilentChild, wakeups: _Wakeups
) -> None:
    asked = _Flag()

    def ended() -> bool:
        asked.set()
        return supervise.read_outcome(silent_child.record).ended

    [(thread, ended_at)] = _reading(wakeups, supervise._Follow(silent_child.output, silent_child.record, ended, watching=wakeups.watching))

    # the record rewritten in place, as a supervisor does, while the process it names lives
    asked.clear()
    fields = SERVICE.show(silent_child.record)
    write_record(silent_child.record, {**fields, "rewritten": 1})
    write_record(silent_child.record, {**fields, "rewritten": 2})
    asked_while_rewritten = asked.wait(0.1)

    silent_child.end(signal.SIGKILL)
    thread.join(5)
    assert not asked_while_rewritten
    assert ended_at


@pytest.mark.parametrize("signal_number", [signal.SIGTERM, signal.SIGKILL])
def test_a_reader_of_a_silent_process_reads_its_end_soon_after_the_process_ends(
    silent_child: _SilentChild, signal_number: int, wakeups: _Wakeups
) -> None:
    [(thread, ended_at)] = _reading(wakeups, silent_child.reader(wakeups.watching))

    silent_child.end(signal_number)
    ended = time.monotonic()
    thread.join(5)

    assert ended_at and ended_at[0] - ended <= 0.5


def _holds_end(record: Path) -> bool:
    try:
        return "ended_at" in SERVICE.show(record)
    except (OSError, ValueError):
        return False


def test_a_reader_reads_its_end_once_the_process_exits_whatever_the_answer_to_whether_it_ended(
    silent_child: _SilentChild, wakeups: _Wakeups
) -> None:
    ended, asked = _counting(lambda: False)
    [(thread, ended_at)] = _reading(wakeups, supervise._Follow(silent_child.output, silent_child.record, ended, watching=wakeups.watching))

    silent_child.end(signal.SIGKILL)
    killed = time.monotonic()
    thread.join(5)

    assert ended_at and ended_at[0] - killed <= 0.5
    assert asked[0] <= 4


def test_a_reader_whose_record_directory_is_gone_reads_its_end_once_the_record_appears_naming_a_live_process_and_then_holds_its_end(
    tmp_path: Path, wakeups: _Wakeups
) -> None:
    output = tmp_path / "silent.out"
    output.write_bytes(b"")
    directory = tmp_path / "restart" / "process"
    record = directory / "test" / "process" / "silent.json"
    ended, asked = _counting(lambda: _holds_end(record))
    [(thread, ended_at)] = _reading(wakeups, supervise._Follow(output, record, ended, watching=wakeups.watching))

    thread.join(0.2)
    asked_while_nothing_changed = asked[0]
    directory.mkdir(parents=True)
    named = {"pid": os.getpid(), "start": supervise.start_time(os.getpid())}
    write_record(record, named)
    thread.join(0.1)
    ended_before_the_end = bool(ended_at)
    write_record(record, {**named, "ended_at": "2026-12-07T00:00:00Z"})
    written = time.monotonic()
    thread.join(5)

    assert asked_while_nothing_changed <= 2
    assert not ended_before_the_end
    assert ended_at and ended_at[0] - written <= 0.5


def test_a_reader_whose_record_names_no_process_waits_for_the_record_to_hold_its_end(tmp_path: Path, wakeups: _Wakeups) -> None:
    output = tmp_path / "silent.out"
    output.write_bytes(b"")
    record = tmp_path / "test" / "process" / "silent.json"
    write_record(record, {"pid": "not a pid"})
    ended, asked = _counting(lambda: _holds_end(record))
    [(thread, ended_at)] = _reading(wakeups, supervise._Follow(output, record, ended, watching=wakeups.watching))

    thread.join(0.2)
    ended_before_the_end = bool(ended_at)
    asked_while_nothing_changed = asked[0]
    write_record(record, {"pid": "not a pid", "ended_at": "2026-12-07T00:00:00Z"})
    written = time.monotonic()
    thread.join(5)

    assert not ended_before_the_end
    assert asked_while_nothing_changed <= 2
    assert ended_at and ended_at[0] - written <= 0.5


def _named_reader(wakeups: _Wakeups, directory: Path, fields: dict[str, Any]) -> tuple[threading.Thread, list[float]]:
    """:return: a started reader of a silent file whose record holds the fields and never an end, waiting for output."""
    output = directory / "named.out"
    output.write_bytes(b"")
    record = directory / "test" / "process" / "named.json"
    write_record(record, fields)
    [(thread, ended_at)] = _reading(wakeups, supervise._Follow(output, record, lambda: False, watching=wakeups.watching))
    return thread, ended_at


def test_a_reader_whose_record_names_a_process_already_gone_reads_its_end_at_once(tmp_path: Path) -> None:
    gone = _SilentChild(tmp_path)
    start = supervise.start_time(gone.pid)
    gone.end(signal.SIGKILL)

    output = tmp_path / "named.out"
    output.write_bytes(b"")
    record = tmp_path / "test" / "process" / "named.json"
    write_record(record, _naming(gone.pid, start))
    # timed from the reader's start: the fixture's file writes are not what the bound is about
    started = time.monotonic()
    reader = supervise._Follow(output, record, lambda: False)

    assert reader.read(1) == b""
    assert time.monotonic() - started <= 0.5


def test_a_reader_whose_record_names_a_pid_now_started_at_another_time_reads_its_end_at_once(tmp_path: Path) -> None:
    output = tmp_path / "named.out"
    output.write_bytes(b"")
    record = tmp_path / "test" / "process" / "named.json"
    write_record(record, _naming(os.getpid(), "1.000000"))
    # timed from the reader's start: the fixture's file writes are not what the bound is about
    started = time.monotonic()
    reader = supervise._Follow(output, record, lambda: False)

    assert reader.read(1) == b""
    assert time.monotonic() - started <= 0.5


def test_a_reader_waits_for_the_supervisor_that_outlives_its_process(tmp_path: Path, wakeups: _Wakeups) -> None:
    (tmp_path / "process").mkdir()
    (tmp_path / "supervisor").mkdir()
    process, supervisor = _SilentChild(tmp_path / "process"), _SilentChild(tmp_path / "supervisor")
    try:
        thread, ended_at = _named_reader(wakeups, tmp_path, _supervised_by(process.pid, supervisor.pid))

        process.end(signal.SIGKILL)
        thread.join(0.2)
        ended_while_the_supervisor_ran = bool(ended_at)
        supervisor.end(signal.SIGKILL)
        killed = time.monotonic()
        thread.join(5)
    finally:
        process.end(signal.SIGKILL)
        supervisor.end(signal.SIGKILL)

    assert not ended_while_the_supervisor_ran
    assert ended_at and ended_at[0] - killed <= 0.5


def test_a_reader_whose_record_stops_naming_a_process_reads_its_end_once_the_processes_it_names_exit(
    silent_child: _SilentChild, tmp_path: Path, wakeups: _Wakeups
) -> None:
    (tmp_path / "supervisor").mkdir()
    supervisor = _SilentChild(tmp_path / "supervisor")
    try:
        named = {"supervisor_pid": supervisor.pid, "supervisor_start": supervise.start_time(supervisor.pid)}
        process = {"pid": silent_child.pid, "start": supervise.start_time(silent_child.pid)}
        thread, ended_at = _named_reader(wakeups, tmp_path, {**process, **named})

        # the record replaced to name the supervisor alone, as both the process and its supervisor
        replacement = tmp_path / "test" / "process" / ".named.json"
        replacement.write_text(json.dumps({"pid": supervisor.pid, "start": named["supervisor_start"], **named}))
        os.replace(replacement, tmp_path / "test" / "process" / "named.json")
        supervisor.end(signal.SIGKILL)
        killed = time.monotonic()
        thread.join(5)
    finally:
        supervisor.end(signal.SIGKILL)

    assert ended_at and ended_at[0] - killed <= 0.5


def _supervised_reader(
    wakeups: _Wakeups, directory: Path, process: dict[str, Any], supervisor: _SilentChild
) -> tuple[Path, threading.Thread, list[float]]:
    """
    :return: a record naming the process fields as supervised by the supervisor, and the started thread of a reader of a
        silent file, ending once the record holds its end and waiting for output, with the list of the end's time.
    """
    supervised = {**process, "supervisor_pid": supervisor.pid, "supervisor_start": supervise.start_time(supervisor.pid)}
    output = directory / "named.out"
    output.write_bytes(b"")
    record = directory / "test" / "process" / "named.json"
    write_record(record, supervised)
    reader = supervise._Follow(output, record, lambda: _holds_end(record), watching=wakeups.watching)
    [(thread, ended_at)] = _reading(wakeups, reader)
    return record, thread, ended_at


def _naming_no_supervisor(unsupervised: str, process: dict[str, Any], pid: int, supervisor_pid: int) -> dict[str, Any]:
    """:return: the fields of a record that, in the way named, names no supervisor of the process or of the pids given."""
    fields: dict[str, dict[str, Any]] = {
        "the process alone": process,
        "no process": {"pid": "not a pid"},
        "a pid of the wrong type": {"pid": [pid]},
        "a supervisor pid of the wrong type": {**process, "supervisor_pid": {"pid": supervisor_pid}},
    }
    return fields[unsupervised]


@pytest.mark.parametrize(
    "unsupervised", ["the process alone", "no process", "a pid of the wrong type", "a supervisor pid of the wrong type"]
)
def test_a_reader_whose_record_stops_naming_a_supervisor_waits_for_the_record_to_hold_its_end(
    unsupervised: str, silent_child: _SilentChild, silent_supervisor: _SilentChild, tmp_path: Path, wakeups: _Wakeups
) -> None:
    process = {"pid": silent_child.pid, "start": supervise.start_time(silent_child.pid)}
    record, thread, ended_at = _supervised_reader(wakeups, tmp_path, process, silent_supervisor)

    # the record replaced by one that names no supervisor
    fields = _naming_no_supervisor(unsupervised, process, silent_child.pid, silent_supervisor.pid)
    _replace_holding(record, fields)
    # every process the first record named exits, the supervisor it no longer names among them: no exit now stands
    # for the record's end, which a record naming no supervisor states alone
    silent_child.end(signal.SIGKILL)
    silent_supervisor.end(signal.SIGKILL)
    thread.join(0.2)
    ended_before_the_end = bool(ended_at)

    _replace_holding(record, {**fields, "ended_at": "2026-12-07T00:00:00Z"})
    written = time.monotonic()
    thread.join(5)

    assert not ended_before_the_end
    assert ended_at and ended_at[0] - written <= 0.5


def _read_once_on_a_thread(reader: Any, wakeup: _Signalling) -> tuple[threading.Thread, list[bytes]]:
    """:return: a started thread making one read of the reader and then finishing the wakeup, and the list of what it read."""
    read: list[bytes] = []

    def read_to_the_end() -> None:
        try:
            read.append(reader.read(1))
        finally:
            wakeup.finish()

    thread = threading.Thread(target=read_to_the_end, daemon=True)
    thread.start()
    return thread, read


def _blocked_again_after(wakeup: _Signalling, change: Callable[[], object]) -> None:
    """Makes the change, then waits until the waiter is in a wait entered after the one the change's event brings."""
    entries = wakeup.entries
    change()
    # past the immediate re-read the event brings: the reader has asked its end again after the event
    wakeup.await_blocked_after(entries + 1)


class _ReusedPidReading:
    """
    A reader, on a thread of its own and blocked in its wait, of a silent file whose record names the silent child as its
    process and this process's pid as its supervisor.
    """

    def __init__(self, silent_child: _SilentChild, directory: Path, wakeups: _Wakeups) -> None:
        # the supervisor is first named by this process's pid with a start that pid no longer has, an exited supervisor
        self._record = directory / "test" / "process" / "reused.json"
        self._fields = {"pid": silent_child.pid, "start": supervise.start_time(silent_child.pid), "supervisor_pid": os.getpid()}
        write_record(self._record, {**self._fields, "supervisor_start": "1.000000"})
        self._output = directory / "reused.out"
        self._output.write_bytes(b"")
        self._stop = _Flag()
        self._reader = supervise._Follow(self._output, self._record, self._stop.is_set, watching=wakeups.watching)
        self.wakeup = wakeups.next()
        self._thread, self.read = _read_once_on_a_thread(self._reader, self.wakeup)
        self.wakeup.await_blocked()

    def replace(self, **changed: Any) -> None:
        """Replaces the record by a rename of one holding its first fields as changed, and waits until the reader waits again."""
        replacement = self._record.with_name(f".{self._record.name}")
        replacement.write_text(json.dumps({**self._fields, **changed}))
        _blocked_again_after(self.wakeup, lambda: os.replace(replacement, self._record))

    def finish(self) -> None:
        """Lets the reader read a byte written to the file, then its end, and closes it."""
        # the byte is written before the end is set, so a wake between the two finds the byte and not the end
        with self._output.open("ab") as appending:
            appending.write(b"\n")
        self._stop.set()
        self._thread.join(5)
        self._reader.close()


def test_a_reader_whose_record_comes_to_name_a_reused_supervisor_pid_waits_for_the_process_that_pid_now_names(
    silent_child: _SilentChild, tmp_path: Path, wakeups: _Wakeups
) -> None:
    reading = _ReusedPidReading(silent_child, tmp_path, wakeups)

    # the record replaced to name the process that pid now names: this live process, with its own start
    reading.replace(supervisor_start=supervise.start_time(os.getpid()))
    _blocked_again_after(reading.wakeup, lambda: silent_child.end(signal.SIGKILL))
    ended_while_the_supervisor_runs = reading.wakeup.done

    # the exited process's pid named again with another start, whose exit was already read
    reading.replace(start="2.000000", supervisor_start=supervise.start_time(os.getpid()))
    ended_once_the_process_pid_is_named_again = reading.wakeup.done

    reading.finish()
    assert not ended_while_the_supervisor_runs
    assert not ended_once_the_process_pid_is_named_again
    assert reading.read == [b"\n"]


def test_a_reader_reads_what_is_written_and_then_the_end_its_ended_answer_gives(tmp_path: Path) -> None:
    output = tmp_path / "named.out"
    output.write_bytes(b"")
    record = tmp_path / "test" / "process" / "named.json"
    write_record(record, _naming(os.getpid()))
    stop = _Flag()
    reader = supervise._Follow(output, record, stop.is_set)
    try:
        with output.open("ab") as appending:
            appending.write(b"written")
        written = reader.read(16)
        stop.set()
        after_the_end = reader.read(16)
    finally:
        reader.close()

    assert (written, after_the_end) == (b"written", b"")


def _signalling_outputs(outputs: list[_Signalling]) -> Callable[..., Any]:
    """
    :param outputs: where each wakeup of an output's growth is appended, wrapped to signal its waits.
    :return: the wakeup factory of the kernel's wakeups, those of an output's growth wrapped and appended.
    """

    def watching(descriptor: int | None, record: Path, processes: supervise.Processes) -> Any:
        wakeup = supervise.Wakeup.watching(descriptor, record, processes)
        if descriptor is None:
            return wakeup
        outputs.append(_Signalling(wakeup))
        return outputs[-1]

    return watching


def test_a_reader_that_read_the_end_from_the_exits_leaves_a_wait_after_it_nothing_to_wait_for() -> None:
    outputs: list[_Signalling] = []
    process, fields = _record_gone_while_it_runs(_signalling_outputs(outputs))
    ended: list[Any] = []
    [reader] = _started_daemons(lambda: ended.extend([process.stdout.read(), process.wait(timeout=10)]))  # type: ignore[union-attr]
    outputs[0].await_blocked()

    os.kill(fields["pid"], signal.SIGKILL)
    reader.join(5)
    process.close_streams()

    assert ended == [b"", -1]


class _AwaitingExits:
    """
    A wakeup whose wait returns only once every process its record names has exited, so its reader reads the end from
    the exits and asks no other question of the end after its first.
    """

    def __init__(self, wakeup: Any) -> None:
        self._wakeup = wakeup

    def wait(self, timeout: float | None = None) -> None:
        self._wakeup.wait(timeout)
        while not self._wakeup.processes_ended:
            self._wakeup.wait(timeout)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._wakeup, name)


def test_a_reader_that_read_the_end_from_the_exits_keeps_the_end_its_record_holds() -> None:
    def watching(descriptor: int | None, record: Path, processes: supervise.Processes) -> Any:
        outputs.append(_Signalling(_AwaitingExits(supervise.Wakeup.watching(descriptor, record, processes))))
        return outputs[-1]

    outputs: list[_Signalling] = []
    process = supervise.Popen(["/bin/sleep", "300"], stdout=subprocess.PIPE, keep=True, seams=supervise.Seams(watching=watching))
    [reader] = _started_daemons(process.stdout.read)  # type: ignore[union-attr]
    outputs[0].await_blocked_after(0)

    os.kill(supervise._fields(process.record)["pid"], signal.SIGTERM)
    reader.join(5)
    kept = process.returncode
    recorded = supervise._recorded_end(supervise._fields(process.record))
    process.close_streams()

    assert recorded is not None and kept == recorded.returncode


def test_a_reader_whose_first_wait_comes_after_the_record_is_removed_reads_end_of_file_once_the_process_exits() -> None:
    outputs: list[_Signalling] = []
    seams = supervise.Seams(watching=_signalling_outputs(outputs))
    process = supervise.Popen(["/bin/sleep", "300"], stdout=subprocess.PIPE, keep=True, seams=seams)
    assert process.stdout is not None
    fields = supervise._fields(process.record)
    # the supervisor ends before it can write the end and the record goes before the reader first waits, the process running on
    os.kill(fields["supervisor_pid"], signal.SIGKILL)
    SERVICE.forget(process.record)
    read: list[bytes] = []
    [reader] = _started_daemons(lambda: read.append(process.stdout.read()))  # type: ignore[union-attr]
    outputs[0].await_blocked()

    os.kill(fields["pid"], signal.SIGKILL)
    reader.join(5)

    assert not reader.is_alive() and read == [b""]
    process.close_streams()

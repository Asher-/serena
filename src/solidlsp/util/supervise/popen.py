"""
A supervised process with the interface of ``subprocess.Popen``, and :func:`run` and :func:`check_output` over it.
"""

import errno
import io
import json
import os
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from secrets import token_hex
from typing import IO, Any, TypedDict, Unpack

from solidlsp.util import supervise
from solidlsp.util.supervise.fifo import _FifoOpen, _FifoWriter, _Follow
from solidlsp.util.supervise.processes import (
    _READ_ONLY_STDIN,
    CALL_ID,
    INLINE_KIND,
    PROCESSES,
    WITHHOLDS_SIGPIPE,
    Outcome,
    Processes,
    _CheckedStarts,
    _fields,
    _Opener,
    _recorded_end,
    own_start_time,
    read_outcome,
    restart_root,
)
from solidlsp.util.supervise.record import Record, Waiting, _discard, _signal, reclaim
from solidlsp.util.supervise.service import program
from solidlsp.util.supervise.wakeup import Wakeup, _refusing_writer, _Watching, await_end


@dataclass(frozen=True)
class Seams:
    """
    What a supervised process's waits, reads and FIFO writes go through, which a caller hands it in place of the
    kernel's own (convention://global/testing/fake/seam).
    """

    watching: _Watching = Wakeup.watching
    """the factory of the wakeups the process's waits, stops and readers wait on."""
    processes: Processes = PROCESSES
    """the reader of the process and its supervisor, and of this instance's start time."""
    opener: _Opener = os.open
    """opens the process's FIFO for writing, given its path and the flags, as :func:`os.open` does."""
    withholds_sigpipe: bool = WITHHOLDS_SIGPIPE
    """whether the writer of the process's FIFO withholds SIGPIPE from its writes through a descriptor flag, as
    :data:`WITHHOLDS_SIGPIPE` says the platform allows."""


class PopenOptions(TypedDict, total=False):
    """What a :class:`Popen` takes beside its command, each as for ``subprocess.Popen`` unless said otherwise."""

    stdin: Any
    stdout: Any
    stderr: Any
    shell: bool
    cwd: str | os.PathLike | None
    env: Mapping[str, str] | None
    text: bool | None
    encoding: str | None
    errors: str | None
    universal_newlines: bool | None
    bufsize: int
    """0 leaves the process's streams unbuffered here."""
    start_new_session: bool
    """accepted for ``subprocess.Popen``'s callers; every supervised process is already out of serena's session."""
    creationflags: int
    """accepted for ``subprocess.Popen``'s callers, and unused where serena runs."""
    call_id: str | None
    """the call waiting on the process's outcome; None names the call :data:`CALL_ID` names, and "" names none, for a
    process that outlives the call that started it or that no call waits on."""
    waiting: Waiting | None
    """what consumes the outcome, for serena's next instance; None is :data:`INLINE_KIND` for a process a call waits on,
    and nothing otherwise."""
    keep: bool
    """whether the record and its streams stay once the process's outcome has been read, for a process serena's next
    instance takes over: :meth:`Popen.release` removes them."""
    held: bool
    """whether this instance holds the process, True when not given: its supervisor ends it once no holder of it has been
    alive for brain-supervise's holder grace, and a next instance that takes it over names itself its holder
    (:func:`name_holder`). False is for a process that bounds its own life and serves every instance, as the dashboard
    tray manager does."""
    input_bytes: bytes | None
    """the bytes the process reads as its standard input, to their end."""
    read_only_stdin: bool
    """whether the process's descriptor 0 is its FIFO opened read-only, for a program that sizes its reads with FIONREAD:
    see :data:`_READ_ONLY_STDIN`."""
    seams: "Seams | None"
    """what the process's waits, reads and FIFO writes go through; None is :class:`Seams`' defaults."""


class Popen:
    """
    A supervised process, with the interface of ``subprocess.Popen``. Stdin is /dev/null unless it is
    ``PIPE``, a FIFO the process holds open read-write so it never reads end of file, or a file. Stdout
    and stderr given as ``PIPE`` are files the process appends to and :attr:`stdout` and :attr:`stderr`
    follow; stderr may be ``STDOUT``. An inherited stream is this process's own at the start.
    """

    stdin: IO[Any] | None = None
    stdout: IO[Any] | None = None
    stderr: IO[Any] | None = None
    returncode: int | None = None
    _checked: "_CheckedStarts | None" = None
    _text = False
    _encoding: str | None = None
    _errors: str | None = None
    _bufsize = -1
    _stdout_path: Path | None = None

    def __init__(self, args: str | Sequence[str], **options: Unpack[PopenOptions]) -> None:
        """
        :param args: as for ``subprocess.Popen``.
        :param options: what :class:`PopenOptions` names.
        """
        self.args = args
        self._use(options.get("seams") or Seams())
        self._take_stream_options(options)
        self._kept = options.get("keep", False)
        self.identifier = time.strftime("%Y%m%dT%H%M%S", time.gmtime()) + "-" + token_hex(6)
        self._place_record()
        spec = self._spec(*self._command(args, options), options)
        stdin, stdout, stderr = options.get("stdin"), options.get("stdout"), options.get("stderr")
        self.pid: int = self._start_supervised(spec, stdin, options.get("input_bytes"), stdout, stderr)
        self._open_ends(spec, stdin, stdout, stderr)

    def _take_stream_options(self, options: Mapping[str, Any]) -> None:
        """Takes how the process's streams read and write here: as text, in which encoding, and how buffered."""
        self.returncode = None
        self._text = bool(options.get("text") or options.get("encoding") or options.get("errors") or options.get("universal_newlines"))
        self._encoding = options.get("encoding")
        self._errors = options.get("errors")
        self._bufsize = options.get("bufsize", -1)
        self._stdout_path = None

    def _place_record(self) -> None:
        """Names the record of the process, in the directory of the records serena owns, made when it is missing."""
        directory = restart_root() / supervise.OWNER / "process"
        directory.mkdir(parents=True, exist_ok=True)
        self.record = directory / f"{self.identifier}.json"
        self._directory = directory

    def _command(self, args: str | Sequence[str], options: Mapping[str, Any]) -> tuple[list[str], str]:
        """
        :return: the command as the program takes it, and the path of the program it runs.
        :raises OSError: as exec raises it when no runnable program has the command's name, or the directory is missing.
        """
        argv = _argv(args, options.get("shell", False))
        env, cwd = options.get("env"), options.get("cwd")
        path_var = (env if env is not None else os.environ).get("PATH")
        resolved = shutil.which(argv[0], path=path_var)
        if resolved is None:
            raise _not_runnable(argv[0], path_var)
        if cwd is not None and not os.path.isdir(cwd):
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), os.fspath(cwd))
        if options.get("read_only_stdin", False):
            argv = ["/bin/sh", "-c", _READ_ONLY_STDIN, str(self._directory / f"{self.identifier}.in"), *argv]
            resolved = argv[0]
        return argv, resolved

    def _spec(self, argv: list[str], resolved: str, options: Mapping[str, Any]) -> dict[str, Any]:
        """:return: what the supervisor starts: the command, the call waiting on it, what consumes its outcome, its holder."""
        call_id = options.get("call_id")
        if call_id is None:
            call_id = CALL_ID.get() or ""
        waiting = options.get("waiting")
        if waiting is None:
            waiting = Waiting.of(INLINE_KIND if call_id else "", processes=self._processes)
        env, cwd = options.get("env"), options.get("cwd")
        spec: dict[str, Any] = {
            "owner": supervise.OWNER,
            "id": self.identifier,
            "root": str(restart_root()),
            "call_id": call_id,
            "waiting": asdict(waiting),
            "path": resolved,
            "args": argv,
            "dir": os.fspath(cwd) if cwd is not None else "",
            "env": None if env is None else [f"{key}={value}" for key, value in env.items()],
        }
        return spec | self._holder(options.get("held", True))

    def _holder(self, held: bool) -> dict[str, Any]:
        """:return: the spec's naming of this instance as the holder of the process, when it holds it."""
        return {"holder_pid": os.getpid(), "holder_start": own_start_time(self._processes)} if held else {}

    def _start_supervised(self, spec: dict[str, Any], stdin: Any, input_bytes: bytes | None, stdout: Any, stderr: Any) -> int:
        """
        Starts the supervisor with the process's streams placed in ``spec``.

        :return: the process's pid
        :raises OSError: the supervisor's failure, as the OS error it met when it names one
        """
        handed = list[int]()
        try:
            self._place_stdin(spec, stdin, input_bytes, handed)
            self._place_output(spec, "stdout", stdout, handed)
            self._place_output(spec, "stderr", stderr, handed)
            self._place_diagnostics(spec, handed)
            report = self._start(spec, handed)
            if report.get("errno") or report.get("error"):
                raise OSError(report["errno"], report["error"]) if report.get("errno") else OSError(report["error"])
        finally:
            for fd in handed:
                os.close(fd)
        return report["pid"]

    @classmethod
    def adopt(
        cls,
        record: Path,
        stdout_offset: int = 0,
        seams: "Seams | None" = None,
    ) -> "Popen":
        """
        :param record: the record of a process an ended instance started.
        :param stdout_offset: the first offset of stdout that instance did not consume.
        :param seams: what the process's waits, reads and FIFO writes go through; None is :class:`Seams`' defaults.
            An adopter's open of the FIFO does not wait for a reader
            (decision://serena/supervise_reader_wakeup/unlinked_adopter_test_injected_enxio).
        :return: the process, its FIFO open for writing and its output followed from the offsets given.
        """
        fields = _fields(record)
        self = cls.__new__(cls)
        self.args = fields.get("args")
        self._use(seams or Seams())
        # the processes the record names are checked once, as the record is first read, and never again by a wait
        self._checked = _CheckedStarts(self._processes, record)
        self._kept, self.identifier, self.pid = True, fields["id"], fields.get("pid", 0)
        self.record, self._directory = record, record.parent
        self._attach(fields, stdout_offset)
        return self

    def _use(self, seams: "Seams") -> None:
        """:param seams: what the process's waits, reads and FIFO writes go through."""
        self._watching = seams.watching
        self._processes = seams.processes
        self._opener = seams.opener
        self._withholds_sigpipe = seams.withholds_sigpipe

    def _place_stdin(self, spec: dict, stdin: Any, input_bytes: bytes | None, handed: list[int]) -> None:
        if input_bytes is not None:
            with tempfile.TemporaryFile() as file:
                file.write(input_bytes)
                file.seek(0)
                spec["stdin_fd"] = self._hand(file.fileno(), handed)
        elif stdin == subprocess.PIPE:
            spec["stdin"] = str(self._directory / f"{self.identifier}.in")
        elif stdin not in (None, subprocess.DEVNULL):
            spec["stdin_fd"] = self._hand(stdin if isinstance(stdin, int) else stdin.fileno(), handed)

    def _place_output(self, spec: dict, name: str, target: Any, handed: list[int]) -> None:
        if target == subprocess.DEVNULL:
            return
        if target == subprocess.STDOUT:
            if "stdout" in spec:
                spec[name] = spec["stdout"]
            elif "stdout_fd" in spec:
                spec["stderr_fd"] = spec["stdout_fd"]
        elif target == subprocess.PIPE:
            spec[name] = str(self._directory / f"{self.identifier}.{name[3:]}")
        else:
            own = {"stdout": 1, "stderr": 2}[name]
            descriptor = own if target is None else _descriptor(target)

            # a stream this process inherited that is a pipe or a socket, which brain-supervise refuses since a started
            # process must outlive the other end: its output goes to the record's file
            if target is None and _is_pipe_or_socket(descriptor):
                spec[name] = str(self._directory / f"{self.identifier}.{name[3:]}")
            else:
                spec[f"{name}_fd"] = self._hand(descriptor, handed)

    def _place_diagnostics(self, spec: dict, handed: list[int]) -> None:
        """
        Hands the supervisor this instance's stderr for what it says once it has reported the start (a parked holder
        watch, a holder exit it cannot wait on), unless that is a pipe or a socket: a supervisor outliving this instance
        must not keep the other end's reader waiting.
        """
        if not _is_pipe_or_socket(2):
            spec["diagnostic_fd"] = self._hand(2, handed)

    @staticmethod
    def _hand(fd: int, handed: list[int]) -> int:
        duplicate = os.dup(fd)
        handed.append(duplicate)
        return duplicate

    @staticmethod
    def _start(spec: dict, handed: list[int]) -> dict:
        # new process group, as the supervisor leads a session of its own once it runs
        supervisor = subprocess.Popen(
            [program(), "run"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            pass_fds=tuple(handed),
        )
        assert supervisor.stdin is not None and supervisor.stdout is not None
        # what to start, which a supervisor that ended at once never reads
        _give_spec(supervisor.stdin, spec)
        line = supervisor.stdout.readline()
        supervisor.stdout.close()

        # the supervisor runs on after its report, and nothing else reaps it while this instance runs
        threading.Thread(target=supervisor.wait, name="supervisor-reaper", daemon=True).start()
        if not line:
            raise OSError("brain-supervise reported nothing")
        return json.loads(line)

    def _open_ends(self, spec: dict, stdin: Any, stdout: Any, stderr: Any) -> None:
        # the processes the record names are read while it exists, so a wait after another removed it knows them
        self._checked_starts()
        if stdin == subprocess.PIPE:
            self.stdin = self._wrap_writer(self._open_fifo(spec["stdin"]))
        if stdout == subprocess.PIPE:
            self._stdout_path = Path(spec["stdout"])
            self.stdout = self._wrap_reader(self._stdout_path, 0)
        if stderr == subprocess.PIPE:
            self.stderr = self._wrap_reader(Path(spec["stderr"]), 0)

    def _attach(self, fields: dict, stdout_offset: int) -> None:
        if fields.get("stdin"):
            self.stdin = self._wrap_writer(self._open_adopted_fifo(fields["stdin"]))
        if fields.get("stdout"):
            self._stdout_path = Path(fields["stdout"])
            self.stdout = self._wrap_reader(self._stdout_path, stdout_offset)
        if fields.get("stderr") and fields.get("stderr") != fields.get("stdout"):
            self.stderr = self._wrap_reader(Path(fields["stderr"]), os.path.getsize(fields["stderr"]))

    def _open_fifo(self, path: str) -> int:
        """
        :param path: the process's FIFO.
        :return: a descriptor writing to it, for a process this instance started. The open waits on a thread of its own
            while this waits on the process's end; an end that comes first releases the open, and the descriptor is then
            the writing end of a pipe whose reading end is closed, which refuses every write as a FIFO with no reader does
            (decision://serena/supervise_reader_wakeup/fresh_start_fifo_no_rdwr_fallback).
        :raises FileNotFoundError: when the FIFO is gone.
        :raises OSError: what the open for writing raised.
        """
        fifo = _FifoOpen(path, str(self.record.with_suffix(".in.held")), self._opener, f"fifo-open-{self.identifier}")
        still_opening = True
        try:
            # the open's return or the process's end, whichever comes first
            await_end(self.record, lambda: fifo.returned or self.poll() is not None, None, self._watching, self._processes, fifo.released)
            still_opening = not fifo.returned
        finally:
            fifo.close(still_opening)
        if fifo.failed:
            raise fifo.failed[0]
        if still_opening:
            return _refusing_writer("refusing writes to a supervised process that ended before it read its FIFO")
        return fifo.opened[0]

    def _open_adopted_fifo(self, path: str) -> int:
        """
        :param path: the FIFO of a process this instance took over, which opened it for reading when it started.
        :return: a descriptor writing to it. A process that still reads its FIFO is a reader the open finds at once;
            one that closed it never reads it again, so the open waits on the process's end and then gives the writing
            end of a pipe whose reading end is closed, which refuses every write as a FIFO with no reader does, and
            returns once the process has ended. No open waits for a reader, so none can be stranded
            (decision://serena/supervise_reader_wakeup/adopt_nonblocking_open,
            decision://serena/supervise_reader_wakeup/readerless_fallback_broken_pipe).
        :raises FileNotFoundError: when the FIFO is gone.
        :raises OSError: what the open for writing raised.
        """
        try:
            fd = self._opener(path, os.O_WRONLY | os.O_NONBLOCK)
        except OSError as error:
            if error.errno != errno.ENXIO:
                raise
        else:
            # writes block as a pipe's do, the open alone having been asked not to wait
            os.set_blocking(fd, True)
            return fd
        return self._readerless_writer()

    def _readerless_writer(self) -> int:
        """
        :return: for an adopted process that no longer reads its FIFO, and never will again, a writer that refuses every
            write, once the process has ended. The FIFO is not held, since a descriptor that can read it would pass for a
            reader to another instance opening it.
        """
        await_end(self.record, lambda: self.poll() is not None, None, self._watching, self._processes)
        return _refusing_writer("refusing writes to a supervised process that no longer reads its FIFO")

    def _wrap_writer(self, fd: int) -> IO[Any]:
        # the processes the record names are read while it exists, so a wait for room after another removed it knows them
        starts = self._checked_starts()
        fifo = _FifoWriter(fd, lambda: self.poll() is not None, lambda: self._watching(None, self.record, starts), self._withholds_sigpipe)
        writer: IO[Any] = fifo if self._bufsize == 0 else io.BufferedWriter(fifo)  # type: ignore[assignment]
        if self._text:
            return io.TextIOWrapper(writer, encoding=self._encoding, errors=self._errors, write_through=True)
        return writer

    def _wrap_reader(self, path: Path, offset: int) -> IO[Any]:
        # the processes the record names are read while it exists, so a read after another removed it knows their ends
        self._checked_starts()
        follow = _Follow(
            path,
            self.record,
            lambda: self.poll() is not None,
            offset,
            watching=self._watching,
            processes=self._processes,
            exited=self._ended_by_exits,
        )
        if self._bufsize == 0 and not self._text:
            return follow  # type: ignore[return-value]
        reader = io.BufferedReader(follow)
        if self._text:
            return io.TextIOWrapper(reader, encoding=self._encoding, errors=self._errors)
        return reader

    def poll(self) -> int | None:
        """
        :return: the return code once the process has ended, and otherwise None. A record another removed holds no end:
            -1 is read once no process it named when first read lives, and None while any of them may.
        """
        if self.returncode is None:
            try:
                outcome = read_outcome(self.record, self._processes)
            except FileNotFoundError:
                # a record another removed holds no end: the processes it named when first read decide, once none lives
                return self._gone_record_end()
            except ValueError:
                # a record read while it is rewritten in place: the write that completes it is read on its change
                return self.returncode
            if outcome.ended:
                self.returncode = outcome.returncode
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        """
        :param timeout: how long to wait, in seconds; None waits for as long as the process runs.
        :return: the return code.
        :raises subprocess.TimeoutExpired: when the process runs past the timeout.
        """
        # the end comes from the record's written end, the exits of the processes it names (as this process first read
        # them, once another removed it), or the deadline: the wait reads no start time, so no slow read holds it past
        # its deadline
        # (decision://serena/supervise_reader_wakeup/deadline_wait_reads_no_liveness)
        if not await_end(self.record, self._recorded, timeout, self._watching, self._checked_starts()):
            raise subprocess.TimeoutExpired(self.args, timeout or 0)
        # an end seen by the exits alone is read from the record the supervisor wrote it to before it exited
        if not self._recorded():
            self.returncode = -1
        assert self.returncode is not None
        return self.returncode

    def _ended_by_exits(self) -> None:
        """
        Keeps the end a reader read from the exits of every process the record named: the end the record holds, or -1
        for a record that holds none, as one another removed does, so a wait after it has nothing to wait for.
        """
        if not self._recorded():
            self.returncode = -1

    def _gone_record_end(self) -> int | None:
        """
        :return: -1 once no process the record named when this process first read it lives, the end of a record another
            removed being one no one can read; otherwise the return code kept, None while any of them may run.
        """
        if self._checked is not None and self._checked.none_lives(self._processes):
            self.returncode = -1
        return self.returncode

    def _checked_starts(self) -> "_CheckedStarts":
        """
        :return: the start times of the processes the record named when this process first read it, read then once.
        """
        if self._checked is None:
            self._checked = _CheckedStarts(self._processes, self.record)
        return self._checked

    def _recorded(self) -> bool:
        """
        :return: whether the process's end is known: kept from before, or written in its record, read with no read of
            any process's liveness. A record that is gone holds no end: the end a release of this process read is kept
            before it removes the record, a reader that read end of file from the exits keeps -1, and a wait reads its
            end from the exits of the processes the record named when this process first read it.
        """
        if self.returncode is None:
            try:
                recorded: Outcome | None = _recorded_end(_fields(self.record))
            except FileNotFoundError:
                # a record another removed is no end: its process may run on, and its exits decide
                return False
            except ValueError:
                # a record rewritten in place is read again on its change
                return False
            if recorded is not None:
                self.returncode = recorded.returncode
        return self.returncode is not None

    def communicate(self, input: bytes | str | None = None, timeout: float | None = None) -> tuple[Any, Any]:
        """
        :param input: what to write to the process's FIFO.
        :param timeout: how long to wait, in seconds.
        :return: the process's stdout and stderr, each None unless it was ``PIPE``.
        :raises subprocess.TimeoutExpired: when the process runs past the timeout.
        """
        if input and self.stdin is not None:
            self.stdin.write(input)  # type: ignore[arg-type]
            self.stdin.flush()
        self.wait(timeout)
        stdout = self.stdout.read() if self.stdout is not None else None
        stderr = self.stderr.read() if self.stderr is not None else None
        self._discard()
        return stdout, stderr

    def send_signal(self, sig: int) -> None:
        """
        :param sig: the signal to send to the process's whole group, one of the program's named signals.
        """
        if self.poll() is None:
            _signal(self.record, sig)

    def terminate(self) -> None:
        """Sends SIGTERM to the process's whole group."""
        self.send_signal(signal.SIGTERM)

    def kill(self) -> None:
        """Sends SIGKILL to the process's whole group."""
        self.send_signal(signal.SIGKILL)

    def _discard(self) -> None:
        """Removes the record and its streams, once nothing will read them; open readers keep their bytes."""
        if self._kept:
            return
        _discard(self._directory, self.identifier)

    def reclaim_stdout(self, consumed: int) -> None:
        """
        :param consumed: the first offset of the process's stdout file that its reader has not consumed, which a
            next instance taking the process over reads on from: the blocks below it are freed, see :func:`reclaim`.
        """
        if self._stdout_path is not None:
            reclaim(self._stdout_path, consumed)

    def release(self) -> None:
        """
        Removes a kept record and its streams: nothing will read them again. A process that has not ended is stopped first,
        so no supervisor runs on without the record that is the only way any instance can reach it.
        """
        try:
            record = Record.load(self.record, self._watching, self._processes)
        except FileNotFoundError:
            record = None
        if record is not None:
            with record:
                outcome = record.outcome() if record.outcome().ended else record.stop()
            # the end this release read is kept, for the record it removes then holds no end anyone can read
            self.returncode = outcome.returncode
        self._kept = False
        self._discard()

    def close_streams(self) -> None:
        """Closes this instance's ends of the process's streams."""
        for stream in (self.stdin, self.stdout, self.stderr):
            if stream is not None:
                stream.close()

    def __enter__(self) -> "Popen":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close_streams()


def _not_runnable(name: str, path_var: str | None) -> OSError:
    """
    :param name: the program a start could not resolve.
    :param path_var: the PATH it searched.
    :return: what exec answers: a :class:`PermissionError` where something of that name exists, as a file without its
        execute bit or a directory does, and a :class:`FileNotFoundError` where nothing does.
    """
    directories = [""] if os.path.dirname(name) else (path_var if path_var is not None else os.defpath).split(os.pathsep)
    code = errno.EACCES if any(os.path.exists(os.path.join(directory, name)) for directory in directories) else errno.ENOENT
    return OSError(code, os.strerror(code), name)


def _argv(args: str | Sequence[str], shell: bool) -> list[str]:
    command = [args] if isinstance(args, str | os.PathLike) else [os.fspath(arg) for arg in args]
    if shell:
        return ["/bin/sh", "-c", *command]
    return [os.fspath(command[0]), *command[1:]]


def _descriptor(target: Any) -> int:
    return target if isinstance(target, int) else target.fileno()


def _is_pipe_or_socket(fd: int) -> bool:
    """
    :param fd: an open descriptor.
    :return: whether it is a pipe or a socket.
    """
    mode = os.fstat(fd).st_mode
    return stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode)


def run(
    args: str | Sequence[str],
    *,
    input: bytes | str | None = None,
    capture_output: bool = False,
    timeout: float | None = None,
    check: bool = False,
    **kwargs: Any,
) -> subprocess.CompletedProcess:
    """
    :param args: as for ``subprocess.run``.
    :param input: as for ``subprocess.run``.
    :param capture_output: as for ``subprocess.run``.
    :param timeout: as for ``subprocess.run``.
    :param check: as for ``subprocess.run``.
    :param kwargs: as for :class:`Popen`.
    :return: the completed process.
    :raises subprocess.TimeoutExpired: when the process runs past the timeout; it is killed first.
    :raises subprocess.CalledProcessError: when check is set and the process failed.
    """
    if capture_output:
        kwargs["stdout"] = subprocess.PIPE
        kwargs["stderr"] = subprocess.PIPE
    if input is not None:
        encoding = kwargs.get("encoding") or "utf-8"
        kwargs["input_bytes"] = input.encode(encoding) if isinstance(input, str) else input

    with Popen(args, **kwargs) as process:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            # killed, and its record and streams removed as communicate removes those of a process that ended
            process.kill()
            process.wait()
            process._discard()
            raise
    code = process.returncode
    assert code is not None
    if check and code:
        raise subprocess.CalledProcessError(code, args, output=stdout, stderr=stderr)
    return subprocess.CompletedProcess(args, code, stdout, stderr)


def check_output(args: str | Sequence[str], *, timeout: float | None = None, **kwargs: Any) -> Any:
    """
    :param args: as for ``subprocess.check_output``.
    :param timeout: as for ``subprocess.check_output``.
    :param kwargs: as for :class:`Popen`.
    :return: the process's stdout.
    :raises subprocess.CalledProcessError: when the process failed.
    """
    kwargs["stdout"] = subprocess.PIPE
    return supervise.run(args, timeout=timeout, check=True, **kwargs).stdout


def _give_spec(stdin: Any, spec: dict) -> None:
    """
    Hands the supervisor what to start. A supervisor that ended before reading it reports nothing, which
    :meth:`Popen._start` raises as such, so the broken pipe is no error of its own.

    :param stdin: the supervisor's stdin, closed here.
    :param spec: what to start.
    """
    try:
        stdin.write(json.dumps(spec).encode())
        stdin.close()
    except BrokenPipeError:
        pass

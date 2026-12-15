"""
The record service: the one ``brain-supervise serve`` of a serena process, through which every thread of it reads and
changes the records brain-supervise keeps as rows of supervise_records (task://zero_leak_sources.32), rather than a
program run per read.
"""

import errno
import functools
import io
import itertools
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import weakref
from pathlib import Path
from typing import IO, Any, Protocol

PROGRAM_ENV = "BRAIN_SUPERVISE"
"""The environment variable naming the brain-supervise program; PATH is searched without it."""


def program() -> str:
    """
    :return: the path of the brain-supervise program.
    :raises FileNotFoundError: when it is neither named by :data:`PROGRAM_ENV` nor on PATH.
    """
    found = os.environ.get(PROGRAM_ENV) or shutil.which("brain-supervise")
    if not found:
        raise FileNotFoundError(errno.ENOENT, f"brain-supervise not found: set {PROGRAM_ENV} or put it on PATH")
    return found


class NotHeld(OSError):
    """A hold refused because the process's spec names no holder: its supervisor watches none, so a holder named for it
    would hold nothing.
    """


class RecordStops(Protocol):
    """What a stop of a record's process goes through: the record service, or a test's stand-in for it."""

    def stop(self, record: Path | str, signal_number: int) -> None: ...


class RecordHolds(Protocol):
    """What naming a holder goes through: the record service, or a test's stand-in for it."""

    def hold(self, record: Path | str, pid: int, start: str) -> None: ...


class RecordService:
    """
    The one ``brain-supervise serve`` of this process, through which every thread asks: started at the first request
    and again once it has ended. Each request carries an id and each reply the id of the request it answers, so the
    program answers requests in any order and no thread's request waits on another's reply. A child forked from this
    process asks through a program of its own. The program ends once its input closes, so it ends with this process.
    """

    def __init__(self, command: list[str] | None = None) -> None:
        """
        :param command: the command that serves; None is :func:`program` with ``serve``.
        """
        self._command = command
        self._current: _Served | _Origin = _Origin()
        # a platform with no fork, as Windows is, has no forked child to answer
        if hasattr(os, "register_at_fork"):
            os.register_at_fork(after_in_child=functools.partial(_call_if_alive, weakref.WeakMethod(self._forked)))

    def show(self, record: Path | str) -> dict[str, Any]:
        """
        :param record: a record's path.
        :return: the record's fields.
        :raises FileNotFoundError: when no record has the path.
        :raises OSError: when it could not be read.
        """
        fields = self._ask({"op": "show", "record": str(record)}, record).get("record")
        if not isinstance(fields, dict):
            raise OSError(errno.EIO, f"brain-supervise serve showed {record} as no record")
        return fields

    def list(self, root: Path | str, owner: str) -> list[dict[str, Any]]:
        """
        :param root: the records' root.
        :param owner: their owner.
        :return: the fields of each record the owner holds under the root whose outcome is not consumed.
        :raises OSError: when they could not be read.
        """
        return list(self._ask({"op": "list", "root": str(root), "owner": owner}, root).get("records") or [])

    def consume(self, record: Path | str) -> None:
        """
        Marks the outcome the record holds consumed.

        :raises FileNotFoundError: when no record has the path.
        :raises OSError: when it could not be marked.
        """
        self._ask({"op": "consume", "record": str(record)}, record)

    def forget(self, record: Path | str) -> None:
        """
        Deletes the record.

        :raises FileNotFoundError: when no record has the path.
        :raises OSError: when it could not be deleted.
        """
        self._ask({"op": "forget", "record": str(record)}, record)

    def hold(self, record: Path | str, pid: int, start: str) -> None:
        """
        Names the process pid, started at start, as the holder of the record's process.

        :raises FileNotFoundError: when no record has the path.
        :raises NotHeld: when the process's spec names no holder, so its supervisor watches none.
        :raises OSError: when the holder could not be recorded.
        """
        self._ask({"op": "hold", "record": str(record), "pid": pid, "start": start}, record)

    def stop(self, record: Path | str, signal_number: int) -> None:
        """
        Sends the signal to the record's process group, once its pid and start time match.

        :raises FileNotFoundError: when no record has the path.
        :raises OSError: when it could not be sent.
        """
        self._ask({"op": "stop", "record": str(record), "signal": signal_number}, record)

    def save(self, fields: dict[str, Any]) -> None:
        """
        Writes the record the fields state as its row, in place of any row its root, owner and id name.

        :raises OSError: when it could not be written.
        """
        self._ask({"op": "save", "save": fields}, f"{fields.get('root')}/{fields.get('owner')}/process/{fields.get('id')}.json")

    def _ask(self, request: dict[str, Any], subject: Path | str) -> dict[str, Any]:
        """
        :param request: the request.
        :param subject: what the request acts on, named by an error.
        :return: the reply to a request that was done.
        :raises FileNotFoundError: when no record has the path the request names.
        :raises NotHeld: when a hold names a process whose spec names no holder.
        :raises OSError: when the request was not done, or the program could not be asked.
        """
        reply = self._exchange(request)
        if reply.get("ok"):
            return reply
        message = str(reply.get("error", "no reply"))
        if reply.get("missing"):
            raise FileNotFoundError(errno.ENOENT, message, str(subject))
        if reply.get("unheld"):
            raise NotHeld(errno.EPERM, message, str(subject))
        raise OSError(errno.EIO, message)

    def _exchange(self, request: dict[str, Any]) -> dict[str, Any]:
        """
        :return: the reply to the request, asked of the program, and once more of the one started after it when it ended
            without answering.
        :raises OSError: when the program could not be started, or neither answered.
        """
        if sys.is_finalizing():
            return _asked_alone(self._command, request)
        for _ in range(2):
            reply = self._serving().ask(request)
            if reply is not None:
                return reply
        raise OSError(errno.EIO, "brain-supervise serve ended without answering")

    def _serving(self) -> "_Served":
        """
        :return: the program this process asks through: the newest started, or one started now when that has ended.
        :raises OSError: when it could not be started.
        """
        served = self._current
        while (newer := served.successor.get("next")) is not None:
            served = newer
        if served.ended.is_set():
            served = _succeed(served, self._command)
        assert isinstance(served, _Served)
        self._current = served
        return served

    def _forked(self) -> None:
        """
        Run in a child forked from this process, while it runs one thread: abandons each program the parent started,
        closing the child's copies of their pipes so that each still ends with the parent, and has the child's first
        request start a program of its own.
        """
        served: _Served | _Origin | None = self._current
        while served is not None:
            served.abandon()
            served = served.successor.get("next")
        self._current = _Origin()


def _call_if_alive(method: "weakref.WeakMethod[Any]") -> None:
    """Calls the method, unless its object has been dropped."""
    alive = method()
    if alive is not None:
        alive()


def _succeed(ended: "_Served | _Origin", command: list[str] | None) -> "_Served":
    """
    :return: the program that succeeds the ended one: one this thread starts now, unless another thread named its own
        first, in which case that one is returned whether or not it has started yet, since a request put to it before
        its start is written once it starts. No thread waits on another's start.
    :raises OSError: when this thread's could not be started.
    """
    named = _Served()
    succeeding = ended.successor.setdefault("next", named)
    if succeeding is named:
        named.start(command)
    return succeeding


class _Origin:
    """What precedes the first program a process starts: a program that has ended, so the first request succeeds it."""

    def __init__(self) -> None:
        self.successor: dict[str, _Served] = {}
        self.ended = threading.Event()
        self.ended.set()

    def abandon(self) -> None:
        """Holds no pipe, so closes none."""


class _Served:
    """
    One ``brain-supervise serve``: a writer thread writes each request line on its input, from a queue every asking
    thread puts its line on, so that no two lines interleave at any length; a reader thread hands each reply line to
    the thread waiting on its id, and, once the program's output ends, wakes every thread still waiting with no reply.
    Neither thread holds this object, so dropping it ends the program.

    Its stores are bounded by the threads asking at once, as each asking thread blocks until its reply: ``_waiting`` holds
    one entry per such thread, put by :meth:`ask` and removed by the reply to it or by the program's end; ``_lines``
    holds at most one line per such thread, removed as the writer writes it, and the end :meth:`end` puts; ``successor``
    holds at most the one program that succeeds this one.
    """

    def __init__(self) -> None:
        self.successor: dict[str, _Served] = {}
        self.ended = threading.Event()
        self.process: subprocess.Popen[bytes] | None = None
        self._waiting: dict[int, queue.SimpleQueue[dict[str, Any] | None]] = {}
        self._ids = itertools.count(1)
        self._lines: queue.SimpleQueue[bytes | None] = queue.SimpleQueue()

    def start(self, command: list[str] | None) -> None:
        """
        Starts the program, and its writer and reader.

        :param command: the command that serves; None is :func:`program` with ``serve``.
        :raises OSError: when it could not be started; it is ended, and every request put to it is woken with no reply.
        """
        try:
            # what the program says on stderr (a request it could not read) goes to this process's, as it ends with this process
            self.process = subprocess.Popen(_serve_command(command), stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)
        except OSError as failed:
            self.ended.set()
            _wake_all(self._waiting)
            # not the FileNotFoundError that means no row has a record's path
            raise OSError(errno.EIO, f"brain-supervise serve could not be started: {failed}") from failed
        assert self.process.stdin is not None
        threading.Thread(target=_write, args=(self.process.stdin, self._lines), name="record-service-writer", daemon=True).start()
        reading = (self.process, self._waiting, self.ended, self._lines)
        threading.Thread(target=_read, args=reading, name="record-service-reader", daemon=True).start()

    def ask(self, request: dict[str, Any]) -> dict[str, Any] | None:
        """:return: the program's reply to the request; None when the program ended without answering it."""
        identifier = next(self._ids)
        answered = self._waiting[identifier] = queue.SimpleQueue()
        if self.ended.is_set():  # ended before the reader could wake this request, which it would otherwise
            self._waiting.pop(identifier, None)
            return None
        self._lines.put(json.dumps({**request, "id": identifier}).encode() + b"\n")
        return answered.get()

    def end(self) -> None:
        """Has the writer close the program's input once the lines put before this are written, so the program ends."""
        self._lines.put(None)

    def abandon(self) -> None:
        """Closes this process's copies of the program's pipes, which a child forked from the process holds."""
        if self.process is not None and self.process.stdin is not None and self.process.stdout is not None:
            self.process.stdin.close()
            self.process.stdout.close()

    def __del__(self) -> None:
        self.end()


def _asked_alone(command: list[str] | None, request: dict[str, Any]) -> dict[str, Any]:
    """
    :return: the reply to the request of a program started for it alone, its input closed once the request is written:
        while the interpreter finalizes, the threads that write to and read from this process's program run no more.
    :raises OSError: when it could not be started, or ended without answering.
    """
    try:
        line = json.dumps(request).encode() + b"\n"
        with subprocess.Popen(_serve_command(command), stdin=subprocess.PIPE, stdout=subprocess.PIPE) as alone:
            answered, _ = alone.communicate(line)
    except OSError as failed:
        # not the FileNotFoundError that means no row has a record's path
        raise OSError(errno.EIO, f"brain-supervise serve could not be started: {failed}") from failed
    reply = _reply(answered)
    if reply is None:
        raise OSError(errno.EIO, "brain-supervise serve ended without answering")
    return reply


def _serve_command(command: list[str] | None) -> list[str]:
    """:return: the command that serves; :func:`program` with ``serve`` when none is given."""
    return command or [program(), "serve"]


def _write(stdin: IO[bytes], lines: "queue.SimpleQueue[bytes | None]") -> None:
    """Writes each line on stdin whole until a line is None or a write fails, then closes stdin."""
    for line in iter(lines.get, None):
        try:
            while line:
                line = line[stdin.write(line) or 0 :]
        except OSError:
            break
    stdin.close()


def _read(process: "subprocess.Popen[bytes]", waiting: dict[Any, Any], ended: threading.Event, lines: Any) -> None:
    """
    Hands each reply line the program writes to the thread waiting on its id, until its output ends; then marks it ended,
    has the writer close its input, wakes every thread still waiting with None, and reaps it.
    """
    assert process.stdout is not None
    for line in io.BufferedReader(process.stdout):  # type: ignore[type-var]
        reply = _reply(line)
        asker = waiting.pop(reply.get("id"), None) if reply is not None else None
        if asker is not None:
            asker.put(reply)
    ended.set()
    lines.put(None)
    _wake_all(waiting)
    process.wait()


def _wake_all(waiting: dict[int, Any]) -> None:
    """Wakes every thread waiting on a reply with None, its program having ended without answering it."""
    while True:
        try:
            _, unanswered = waiting.popitem()
        except KeyError:
            return
        unanswered.put(None)


def _reply(line: bytes) -> dict[str, Any] | None:
    """:return: the reply the line holds; None when it holds none, as a line cut short by the program's end does."""
    try:
        reply = json.loads(line)
    except ValueError:
        return None
    return reply if isinstance(reply, dict) else None


SERVICE = RecordService()
"""This process's record service."""

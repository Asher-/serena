"""
The record service: the ``brain-supervise serve`` each thread of a serena process holds, through which it reads and
changes the records brain-supervise keeps as rows of supervise_records (task://zero_leak_sources.32), rather than a
program run per read.
"""

import contextlib
import errno
import json
import os
import shutil
import subprocess
import sys
import threading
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
    A ``brain-supervise serve`` for each thread that asks, started at the thread's first request and held until the
    thread ends: the program reads one request a line on its standard input and answers each with one line, and ends
    once that input closes, so it ends with its thread or with this process. No thread's request waits on another's.
    """

    def __init__(self, command: list[str] | None = None) -> None:
        """
        :param command: the command that serves; None is :func:`program` with ``serve``.
        """
        self._command = command
        self._local = threading.local()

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
        reply = self._served().exchange(json.dumps(request).encode() + b"\n")
        if reply.get("ok"):
            return reply
        message = str(reply.get("error", "no reply"))
        if reply.get("missing"):
            raise FileNotFoundError(errno.ENOENT, message, str(subject))
        if reply.get("unheld"):
            raise NotHeld(errno.EPERM, message, str(subject))
        raise OSError(errno.EIO, message)

    def _served(self) -> "_Served":
        """:return: the calling thread's program, which it holds alone."""
        served = getattr(self._local, "served", None)
        if served is None:
            served = self._local.served = _Served(self._command)
        return served


class _Served:
    """
    One thread's ``brain-supervise serve``: started at its first exchange and again once it has ended, and ended when
    the thread drops it, as a thread's locals are dropped when it ends.
    """

    def __init__(self, command: list[str] | None) -> None:
        """
        :param command: the command that serves; None is :func:`program` with ``serve``.
        """
        self._command = command
        self.process: subprocess.Popen[bytes] | None = None
        self._pid = 0

    def exchange(self, line: bytes) -> dict[str, Any]:
        """
        Writes the request line and reads its reply, starting the program first when the thread holds none, and once
        more when the one it held has ended.

        :raises OSError: when the program could not be started, or answered nothing or no reply.
        """
        for _ in range(2):
            answered = self._answer(line)
            if answered:
                return self._reply(answered)
            self.end()
        raise OSError(errno.EIO, "brain-supervise serve ended without answering")

    def _answer(self, line: bytes) -> bytes:
        """:return: the line the program answered the request line with; empty when it ended before answering."""
        stdin, stdout = self._started()
        try:
            stdin.write(line)
            stdin.flush()
            return stdout.readline()
        except OSError:
            return b""

    def _reply(self, answered: bytes) -> dict[str, Any]:
        """
        :return: the reply the answered line holds.
        :raises OSError: when it holds none, as a reply cut short by the program's end does; the program is ended.
        """
        try:
            reply = json.loads(answered)
        except ValueError:
            reply = None
        if isinstance(reply, dict):
            return reply
        self.end()
        raise OSError(errno.EIO, f"brain-supervise serve answered {answered!r}")

    def _started(self) -> tuple[IO[bytes], IO[bytes]]:
        """:return: the standard input and output of the program, started now when none runs for this process."""
        if self.process is None or self._pid != os.getpid() or self.process.poll() is not None:
            try:
                command = self._command or [program(), "serve"]
            except FileNotFoundError as missing:
                # not the FileNotFoundError that means no row has a record's path
                raise OSError(errno.EIO, str(missing)) from missing
            self.process = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            self._pid = os.getpid()
        assert self.process.stdin is not None and self.process.stdout is not None
        return self.process.stdin, self.process.stdout

    def end(self) -> None:
        """
        Closes the program's input, so it ends, when this process started one, and reaps its exit on a thread of its own,
        so neither the caller nor a finalizer that ends it waits on it. A program ended while the interpreter finalizes is
        reaped with this process.
        """
        process, self.process = self.process, None
        if process is None or self._pid != os.getpid():
            return
        for stream in (process.stdin, process.stdout):
            # a close flushes what a write the program's end broke left buffered, and that flush breaks too
            if stream is not None:
                with contextlib.suppress(BrokenPipeError):
                    stream.close()
        if not sys.is_finalizing():
            threading.Thread(target=process.wait, name="record-service-reaper", daemon=True).start()

    def __del__(self) -> None:
        self.end()


SERVICE = RecordService()
"""This process's record service."""

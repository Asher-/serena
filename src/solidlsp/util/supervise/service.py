"""
The record service: the one ``brain-supervise serve`` a serena process holds, through which it reads and changes the
records brain-supervise keeps as rows of supervise_records, over that program's one pool of database connections rather
than a program run per read (decision://macos/zero_leak_sources/t6_serena_reads_record_rows).
"""

import errno
import json
import os
import subprocess
import threading
from pathlib import Path
from typing import IO, Any


class RecordService:
    """
    A ``brain-supervise serve`` this process starts at its first request and holds until it ends: the program reads one
    request a line on its standard input and answers each with one line, and ends once that input closes, so it ends
    with this process. A request is answered in the order it was made; one thread asks at a time.
    """

    def __init__(self, command: list[str] | None = None) -> None:
        """
        :param command: the command that serves; None is :func:`program` with ``serve``.
        """
        self._command = command
        self._lock = threading.Lock()
        self._process: subprocess.Popen[bytes] | None = None
        self._pid = 0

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
        :raises OSError: when the request was not done, or the program could not be asked.
        """
        line = json.dumps(request).encode() + b"\n"
        with self._lock:
            reply = self._exchange(line)
        if reply.get("ok"):
            return reply
        message = str(reply.get("error", "no reply"))
        if reply.get("missing"):
            raise FileNotFoundError(errno.ENOENT, message, str(subject))
        raise OSError(errno.EIO, message)

    def _exchange(self, line: bytes) -> dict[str, Any]:
        """
        Writes the request line and reads its reply, starting the program first when this process holds none, and once
        more when the one it held has ended.

        :raises OSError: when the program could not be started or answered nothing.
        """
        for attempt in range(2):
            stdin, stdout = self._started()
            try:
                stdin.write(line)
                stdin.flush()
                answered = stdout.readline()
            except OSError:
                answered = b""
            if answered:
                try:
                    reply = json.loads(answered)
                except ValueError:
                    # a reply cut short by the program's end
                    reply = None
                if isinstance(reply, dict):
                    return reply
                self._end()
                raise OSError(errno.EIO, f"brain-supervise serve answered {answered!r}")
            self._end()
            if attempt == 1:
                raise OSError(errno.EIO, "brain-supervise serve ended without answering")
        raise AssertionError("unreachable")

    def _started(self) -> tuple[IO[bytes], IO[bytes]]:
        """:return: the standard input and output of this process's program, started now when it holds none."""
        if self._process is None or self._pid != os.getpid() or self._process.poll() is not None:
            # imported here: processes reads every record through this service
            from solidlsp.util.supervise.processes import program

            self._process = subprocess.Popen(
                self._command or [program(), "serve"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            self._pid = os.getpid()
        assert self._process.stdin is not None and self._process.stdout is not None
        return self._process.stdin, self._process.stdout

    def _end(self) -> None:
        """Ends this process's program, when it holds one it started, and waits for it."""
        process, self._process = self._process, None
        if process is None or self._pid != os.getpid():
            return
        for stream in (process.stdin, process.stdout):
            if stream is not None:
                stream.close()
        process.wait()


SERVICE = RecordService()
"""This process's record service."""

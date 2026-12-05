# SPDX-License-Identifier: GPL-3.0-or-later

import itertools
import os
import queue
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, TextIO

from sensai.util import logging

from serena.constants import LOG_MESSAGES_BUFFER_SIZE, SERENA_LOG_FORMAT

lg = logging


@dataclass
class LogMessages:
    messages: list[str]
    """
    the list of log messages, ordered from oldest to newest
    """
    max_idx: int
    """
    the 0-based index of the last message in `messages` (in the full log history)
    """


class MemoryLogHandler(logging.Handler):
    def __init__(self, level: int = logging.NOTSET, max_messages: int | None = LOG_MESSAGES_BUFFER_SIZE) -> None:
        super().__init__(level=level)
        self.setFormatter(logging.Formatter(SERENA_LOG_FORMAT))
        self._log_buffer = LogBuffer(max_messages=max_messages)
        # the worker thread's input: a message with its emission number, or None to stop
        self._log_queue: queue.Queue[tuple[int, str] | None] = queue.Queue()
        self._stop_event = threading.Event()
        self._emit_callbacks: list[Callable[[str], None]] = []

        # start background thread to process logs
        self.worker_thread = threading.Thread(target=self._process_queue, daemon=True)
        self.worker_thread.start()

    def add_emit_callback(self, callback: Callable[[str], None]) -> None:
        """
        Adds a callback that will be called with each log message.
        The callback should accept a single string argument (the log message).
        """
        self._emit_callbacks.append(callback)

    def emit(self, record: logging.LogRecord) -> None:
        msg = self.format(record)
        if not self._stop_event.is_set():
            self._log_queue.put_nowait((self._log_buffer.number_emission(), msg))

    def close(self) -> None:
        if not self._stop_event.is_set():
            self._stop_event.set()
            self._log_queue.put_nowait(None)
        super().close()

    def _process_queue(self) -> None:
        while True:
            item = self._log_queue.get()
            try:
                if item is None:  # None is explicitly inserted in close() to signal the thread to exit
                    return
                emission, msg = item
                self._log_buffer.append(emission, msg)
                for callback in self._emit_callbacks:
                    try:
                        callback(msg)
                    except:
                        pass
            finally:
                self._log_queue.task_done()

    def get_log_messages(self, from_idx: int = 0) -> LogMessages:
        return self._log_buffer.get_log_messages(from_idx=from_idx)

    def clear_log_messages(self) -> None:
        """
        Clears the buffered log messages: no message emitted before the call is reported afterwards.
        The call never waits, neither on the worker thread nor on :meth:`close`.
        """
        self._log_buffer.clear()


class AppendingLogHandler(logging.Handler):
    """
    A handler writing each record, formatted, to a file descriptor with a single ``os.write``.

    A log file's descriptor is opened with ``O_APPEND``, so each record lands whole at the file's end, whatever other
    writers append meanwhile. A log call takes no handler lock and queues nothing: the record is written once the call
    returns, so a crash loses no record logged before it.
    """

    def __init__(self, descriptor: int, owns_descriptor: bool) -> None:
        """
        :param descriptor: the file descriptor each record is written to
        :param owns_descriptor: whether :meth:`close` closes the descriptor
        """
        super().__init__()
        self._descriptor = descriptor
        self._owns_descriptor = owns_descriptor

    @classmethod
    def to_file(cls, path: Path, truncate: bool = False) -> "AppendingLogHandler":
        """
        :param path: the log file, created if absent
        :param truncate: whether the file is emptied as it is opened
        :return: a handler appending to the file
        """
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | (os.O_TRUNC if truncate else 0)
        return cls(os.open(path, flags, 0o644), owns_descriptor=True)

    @classmethod
    def to_stderr(cls, stderr: TextIO, log_path: Path | None = None) -> list["AppendingLogHandler"]:
        """
        :param stderr: the stderr stream; the handler does not close its descriptor
        :param log_path: the log file the process also writes, if any
        :return: a handler writing to the stream's descriptor; none when the stream has no descriptor (as under a runner
            capturing it) or writes to the file at ``log_path`` itself (as when a service manager captures stderr into it),
            so that no record is written twice
        """
        try:
            descriptor = stderr.fileno()
        except (OSError, ValueError, AttributeError):
            return []
        if log_path is not None and cls._writes_to(stderr, log_path):
            return []
        return [cls(descriptor, owns_descriptor=False)]

    @classmethod
    def to_operator_log(cls, formatter: logging.Formatter, stderr: TextIO, log_path: Path) -> list["AppendingLogHandler"]:
        """
        :return: the handlers of a server's operator log, each with ``formatter``: the log file at ``log_path``, and the
            stderr stream (see :meth:`to_stderr`)
        """
        handlers = [cls.to_file(log_path), *cls.to_stderr(stderr, log_path)]
        for handler in handlers:
            handler.setFormatter(formatter)
        return handlers

    @staticmethod
    def _writes_to(stream: TextIO, path: Path) -> bool:
        """
        :param stream: a stream
        :param path: a file path
        :return: whether the stream writes to the file at the path
        """
        try:
            stream_stat = os.fstat(stream.fileno())
            path_stat = os.stat(path)
        except (OSError, ValueError, AttributeError):
            return False
        return (stream_stat.st_dev, stream_stat.st_ino) == (path_stat.st_dev, path_stat.st_ino)

    def handle(self, record: logging.LogRecord) -> logging.LogRecord | bool:
        """
        Writes the record unless a filter rejects it, taking no handler lock.
        """
        accepted = self.filter(record)
        if isinstance(accepted, logging.LogRecord):
            record = accepted
        if accepted:
            self.emit(record)
        return accepted

    def emit(self, record: logging.LogRecord) -> None:
        try:
            os.write(self._descriptor, (self.format(record) + "\n").encode("utf-8", "backslashreplace"))
        except Exception:
            self.handleError(record)

    def close(self) -> None:
        if self._owns_descriptor:
            descriptor, self._descriptor = self._descriptor, -1
            if descriptor >= 0:
                os.close(descriptor)
        super().close()


class LogBuffer:
    """
    A buffer storing (an optionally limited number of) log messages.

    Messages are appended by a single writing thread; any thread may number emissions, clear and read.
    Each message carries the number of its emission, and a clear only raises the floor below which emissions are
    no longer reported, so clearing never touches the entries the writer owns.
    """

    @dataclass(frozen=True)
    class _Entry:
        """
        A buffered log message.
        """

        emission: int
        """the number of the message's emission"""
        position: int
        """the 0-based position at which the writer appended the message"""
        msg: str
        """the log message"""

    @dataclass(frozen=True)
    class _Origin:
        """
        The start of the reported history: the first entry appended after the clear that raised the floor to ``floor``.
        """

        floor: int
        """the emission floor this origin belongs to"""
        position: int
        """the position of the first entry reported under that floor; reported indices count from it"""

    def __init__(self, max_messages: int | None = None) -> None:
        self._entries: deque[LogBuffer._Entry] = deque(maxlen=max_messages)
        self._emissions = itertools.count()
        self._clears: list[int] = [0]
        """the emission number each clear took, appended in any order; the highest is the lowest number still reported"""
        self._origin = LogBuffer._Origin(floor=0, position=0)
        """the start of the reported history, maintained by the writing thread"""
        self._next_position = 0

    @property
    def _floor(self) -> int:
        """
        :return: the lowest emission number still reported, which only rises, however the clears interleave
        """
        return max(self._clears)

    def number_emission(self) -> int:
        """
        :return: the number of an emission made now; numbers increase with the order of the calls
        """
        return next(self._emissions)

    def append(self, emission: int, msg: str) -> None:
        """
        Adds a message; to be called only by the buffer's writing thread.

        :param emission: the number of the message's emission, as returned by :meth:`number_emission`
        :param msg: the log message
        """
        position = self._next_position
        self._next_position += 1
        self._entries.append(self._Entry(emission=emission, position=position, msg=msg))

        # the first message reported after a clear starts the reported history; earlier entries are dropped
        floor = self._floor
        if floor != self._origin.floor and emission >= floor:
            self._origin = LogBuffer._Origin(floor=floor, position=position)
            while self._entries[0].position < position:
                self._entries.popleft()

    def clear(self) -> None:
        """
        Stops reporting every message emitted before the call, and restarts the reported index count.
        """
        self._clears.append(self.number_emission())

    def get_log_messages(self, from_idx: int = 0) -> LogMessages:
        """
        :param from_idx: the 0-based index of the first log message to return.
            If from_idx is less than or equal to the index of the oldest message in the buffer,
            then all messages in the buffer will be returned.
        :return: the list of messages
        """
        floor = self._floor
        origin = self._origin
        if origin.floor != floor:
            return LogMessages(messages=[], max_idx=-1)

        reported = [entry for entry in tuple(self._entries) if entry.position >= origin.position and entry.emission >= floor]
        messages = [entry.msg for entry in reported if entry.position - origin.position >= from_idx]
        max_idx = reported[-1].position - origin.position if reported else -1
        return LogMessages(messages=messages, max_idx=max_idx)


class SuspendedLoggersContext:
    """A context manager that provides an isolated logging environment.

    Temporarily removes all root log handlers upon entry, providing a clean slate
    for defining new log handlers within the context. Upon exit, restores the original
    logging configuration. This is useful when you need to temporarily configure
    an isolated logging setup with well-defined log handlers.

    The context manager:
        - Removes all existing (root) log handlers on entry
        - Allows defining new temporary handlers within the context
        - Restores the original configuration (handlers and root log level) on exit

    Example:
        >>> with SuspendedLoggersContext():
        ...     # No handlers are active here (configure your own and set desired log level)
        ...     pass
        >>> # Original log handlers are restored here

    """

    def __init__(self) -> None:
        self.saved_root_handlers: list = []
        self.saved_root_level: Optional[int] = None

    def __enter__(self) -> "SuspendedLoggersContext":
        root_logger = lg.getLogger()
        self.saved_root_handlers = root_logger.handlers.copy()
        self.saved_root_level = root_logger.level
        root_logger.handlers.clear()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        root_logger = lg.getLogger()
        root_logger.handlers = self.saved_root_handlers
        if self.saved_root_level is not None:
            root_logger.setLevel(self.saved_root_level)

"""
The streams between serena and a supervised process: the reader of an output file the process appends to, the writer
of the FIFO the process reads, and a fresh start's open of that FIFO.
"""

import errno
import io
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from solidlsp.util.descriptor_exhaustion import DescriptorExhaustion
from solidlsp.util.supervise.processes import _F_SETNOSIGPIPE, _FCNTL, PROCESSES, WITHHOLDS_SIGPIPE, Processes, _Opener
from solidlsp.util.supervise.wakeup import Wakeup, _Watching


class _Follow(io.RawIOBase):
    """
    The reader of a file a process appends to. A read waits for bytes as a read of a pipe does, and
    reads end of file once the process has ended and every byte has been read.
    """

    def __init__(
        self,
        path: Path,
        record: Path,
        ended: Callable[[], bool],
        offset: int = 0,
        *,
        watching: _Watching = Wakeup.watching,
        processes: Processes = PROCESSES,
        exited: Callable[[], None] = lambda: None,
    ) -> None:
        """
        :param path: the file the process appends to.
        :param record: the record of the process.
        :param ended: answers whether the process has ended.
        :param offset: the offset to read from, for an instance taking over a reader that ended.
        :param watching: the factory of the wakeup a read waits on.
        :param processes: the reader of the processes the record names.
        :param exited: told the end once end of file is read on the exits of every process the record named.
        """
        super().__init__()
        self._ended, self._exited = ended, exited
        self._fd, self._growth = self._opened(path, offset, lambda descriptor: watching(descriptor, record, processes))

    @staticmethod
    def _opened(path: Path, offset: int, watching: Callable[[int], Wakeup]) -> tuple[int, Wakeup]:
        """
        :param path: the file the process appends to.
        :param offset: the offset to read from.
        :param watching: makes the wakeup on the growth of the file open at the descriptor given.
        :return: a descriptor reading the file from the offset, and the wakeup on its growth; a descriptor whose wakeup
            could not be made is closed.
        """
        with DescriptorExhaustion.watched("following the output file of a supervised process"):
            fd = os.open(path, os.O_RDONLY)
        os.lseek(fd, offset, os.SEEK_SET)
        try:
            return fd, watching(fd)
        except OSError:
            os.close(fd)
            raise

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        while True:
            # the end is read before the bytes: bytes written before the end are read after this check
            exited = self._growth.processes_ended
            ended = exited or self._ended()
            count = os.readv(self._fd, [buffer])
            if exited and not count:
                self._exited()
            if count or ended:
                return count
            self._growth.wait()

    def close(self) -> None:
        if not self.closed:
            self._growth.close()
            os.close(self._fd)
        super().close()


class _FifoWriter(io.RawIOBase):
    """
    The writer of a process's FIFO. A write is made in pieces no larger than the FIFO holds, since on macOS a process
    waiting on its FIFO through kqueue, as node does, is never woken by a single write larger than that. A write waits
    for room in the FIFO while the process runs, and raises :class:`BrokenPipeError` once it has ended, since the FIFO
    of an ended process may be held read-write by its writer alone and then takes nothing more. The wait for room is on
    the kernel's event queue alone, with the process's exit and its record's changes, so a waiting write asks nothing of
    the process until one of them wakes it (bug://serena/supervise/poll/residue). A write that finds no reader raises
    :class:`BrokenPipeError` at once, and, where :data:`WITHHOLDS_SIGPIPE`, raises no SIGPIPE in this process
    (decision://serena/supervise_reader_wakeup/readerless_fallback_broken_pipe).
    """

    _PIECE_BYTES = 8192
    """the most a FIFO holds on macOS."""

    def __init__(
        self, descriptor: int, ended: Callable[[], bool], waking: Callable[[], Wakeup], withholds_sigpipe: bool = WITHHOLDS_SIGPIPE
    ) -> None:
        """
        :param descriptor: a descriptor writing to the FIFO, which this writer owns.
        :param ended: answers whether the process has ended.
        :param waking: makes the wakeup on the process's end that a write waiting for room waits on.
        :param withholds_sigpipe: whether the descriptor is set to withhold SIGPIPE from its writes, as
            :data:`WITHHOLDS_SIGPIPE` says the platform allows.
        :raises OSError: what setting the descriptor to withhold SIGPIPE raised.
        """
        super().__init__()
        self._fd = descriptor
        os.set_blocking(descriptor, False)
        if withholds_sigpipe:
            assert _FCNTL is not None and _F_SETNOSIGPIPE is not None
            _FCNTL.fcntl(descriptor, _F_SETNOSIGPIPE, 1)
        self._ended = ended
        self._waking = waking
        self._room: Wakeup | None = None

    def writable(self) -> bool:
        return True

    def fileno(self) -> int:
        return self._fd

    def write(self, data: Any) -> int:
        if self.closed:
            raise ValueError("write to a closed FIFO writer")
        view = memoryview(data).cast("B")
        written = 0
        while written < len(view):
            try:
                written += os.write(self._fd, view[written : written + self._PIECE_BYTES])
            except BlockingIOError:
                self._await_room()
        return written

    def _await_room(self) -> None:
        """
        Waits, with no timeout, until the FIFO has room, the process exits or its record changes. The wakeup is made at
        the first write that finds no room, and kept until the writer closes.

        :raises BrokenPipeError: once the process has ended.
        """
        if self._room is None:
            self._room = self._waking()
            self._room.release_on_room(self._fd)
        if self._room.processes_ended or self._ended():
            raise BrokenPipeError(errno.EPIPE, "the process reading the FIFO has ended")
        self._room.wait()

    def close(self) -> None:
        if not self.closed:
            if self._room is not None:
                self._room.close()
            os.close(self._fd)
        super().close()


class _FifoOpen:
    """
    An open for writing of a fresh start's FIFO, made on a thread of its own: it waits for a reader, which a process that
    ended before it opened its FIFO never becomes. Its return makes :attr:`released` readable, and a reader opened by
    the FIFO's second name releases one still waiting; that name stays beside the record while the open waits, so the
    release reaches it though the process's own name is unlinked
    (decision://serena/supervise_reader_wakeup/fresh_start_fifo_no_rdwr_fallback,
    decision://serena/supervise_reader_wakeup/audit_f4b9e230_auditor_389_rulings).
    """

    def __init__(self, path: str, held: str, opener: _Opener, name: str) -> None:
        """
        :param path: the FIFO.
        :param held: the second name the FIFO is held by while the open waits.
        :param opener: opens the FIFO for writing, as :func:`os.open` does.
        :param name: the name of the open's thread.
        :raises OSError: what making the pipe or the second name raised.
        """
        with DescriptorExhaustion.watched("waiting for a reader of the FIFO of a supervised process"):
            self.released, self._release = os.pipe()
        try:
            os.link(path, held)
        except OSError:
            os.close(self.released)
            os.close(self._release)
            raise
        self._path, self._held, self._opener = path, held, opener
        self.opened: list[int] = []
        self.failed: list[OSError] = []
        self._thread = threading.Thread(target=self._open, name=name, daemon=True)
        self._thread.start()

    def _open(self) -> None:
        """Opens the FIFO for writing, keeping the descriptor or the error, then writes :attr:`released`'s other end."""
        try:
            self.opened.append(self._opener(self._path, os.O_WRONLY))
        except OSError as error:
            self.failed.append(error)
        finally:
            os.write(self._release, b"\0")

    @property
    def returned(self) -> bool:
        """Whether the open has returned a descriptor or raised."""
        return bool(self.opened or self.failed)

    def close(self, still_opening: bool) -> None:
        """
        Waits for the open's thread, then closes the pipe and removes the second name.

        :param still_opening: whether the open was left waiting, by an end that came first or a failed wait: a reader
            held until it returns releases it, opened by the second name, which no unlink of the process's own name
            removes, and what it opened is closed.
        """
        try:
            if still_opening:
                reader = os.open(self._held, os.O_RDONLY | os.O_NONBLOCK)
                self._thread.join()
                os.close(reader)
                for fd in self.opened:
                    os.close(fd)
            self._thread.join()
        finally:
            os.close(self.released)
            os.close(self._release)
            os.unlink(self._held)

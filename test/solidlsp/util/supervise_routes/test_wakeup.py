"""
The routes of :mod:`solidlsp.util.supervise.wakeup` no other test takes, each against the real brain-supervise program named
by BRAIN_SUPERVISE: the kernel's event queue a wait or a reader wakes on: an exit it saw, a record it reports replaced, a kernel
with no event queue, and descriptors run out.
"""

import ctypes
import errno
import os
import select
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from solidlsp.util import supervise
from solidlsp.util.descriptor_exhaustion import DescriptorExhaustion
from test.solidlsp.util.supervise_routes.support import (
    _Flag,
    _naming,
    _SilentChild,
    _Wakeups,
    write_record,
)

pytestmark = pytest.mark.skipif(not os.environ.get(supervise.PROGRAM_ENV), reason="BRAIN_SUPERVISE names no program")


def _read_within(reader: Any, seconds: float) -> bytes | None:
    """:return: what one read of the reader returns, or None when it has not returned within the seconds."""
    read: list[bytes] = []
    thread = threading.Thread(target=lambda: read.append(reader.read(1)), daemon=True)
    thread.start()
    thread.join(seconds)
    return read[0] if read else None


def test_an_exit_seen_by_a_wakeup_read_or_not_yet_read_ends_a_read_of_the_live_process_s_output(silent_child: "_SilentChild") -> None:
    checked = supervise._CheckedStarts(supervise.PROCESSES, silent_child.record)
    unread = supervise.Wakeup.watching(None, silent_child.record, checked)
    read = supervise.Wakeup.watching(None, silent_child.record, checked)
    # the read wakeup has read the record and waits on the live child's exit; the unread one has read nothing
    read.wait(0)
    unread.exit_seen(silent_child.pid)
    read.exit_seen(silent_child.pid)

    # the child lives on and its reader's own check reads no end: only the exit applied to each wakeup ends its read
    readers = [
        supervise._Follow(silent_child.output, silent_child.record, lambda: False, watching=lambda *_, w=w: w) for w in (unread, read)
    ]
    reads = [_read_within(reader, 5) for reader in readers]
    for reader in readers:
        reader.close()

    assert reads == [b"", b""]


class _CountingResponder(DescriptorExhaustion.Responder):
    """A responder that counts its calls instead of ending the process."""

    def __init__(self) -> None:
        self.calls = 0

    def respond(self) -> None:
        self.calls += 1


def _exhausted_watching(record: Path) -> Callable[[int | None, Path, supervise.Processes], Any]:
    """:return: a wakeup factory whose wakeups find no descriptor free for a pidfd."""

    def no_pidfd(pid: int) -> int:
        raise OSError(errno.EMFILE, "Too many open files")

    # a record is a row, which takes no descriptor to watch; the descriptor a wait takes is the pidfd of its process,
    # where the wait is on epoll
    def watching(descriptor: int | None, path: Path, processes: supervise.Processes) -> Any:
        return supervise.Wakeup.watching(descriptor, path, processes, pidfd_open=no_pidfd)

    return watching


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="kqueue takes no descriptor per process watched")
def test_a_reader_that_cannot_watch_its_process_for_want_of_descriptors_reports_the_exhaustion(tmp_path: Path) -> None:
    output = tmp_path / "silent.out"
    output.write_bytes(b"")
    record = tmp_path / "test" / "process" / "silent.json"
    write_record(record, {"pid": os.getpid(), "start": supervise.start_time(os.getpid())})
    responder = _CountingResponder()
    reader = supervise._Follow(output, record, lambda: False, watching=_exhausted_watching(record))
    DescriptorExhaustion.install(responder)
    try:
        with pytest.raises(OSError):
            reader.read(1)
    finally:
        DescriptorExhaustion.uninstall(responder)
        reader.close()

    assert responder.calls == 1


def test_a_reader_where_the_kernel_has_no_event_queue_refuses_to_wait_and_names_the_platform(tmp_path: Path) -> None:
    output = tmp_path / "named.out"
    output.write_bytes(b"")
    record = tmp_path / "test" / "process" / "named.json"
    write_record(record, _naming(os.getpid()))

    # a kernel with neither kqueue nor epoll with pidfds
    def watching(descriptor: int | None, path: Path, processes: supervise.Processes) -> Any:
        return supervise.Wakeup.watching(descriptor, path, processes, event_queues=())

    with pytest.raises(OSError, match=sys.platform):
        supervise._Follow(output, record, lambda: True, watching=watching)


class _ExhaustedLibc:
    """A libc whose inotify_init1 fails as it does when the process has no descriptor left."""

    @staticmethod
    def inotify_init1(flags: int) -> int:
        ctypes.set_errno(errno.EMFILE)
        return -1


@pytest.mark.skipif(hasattr(select, "kqueue") or not hasattr(select, "epoll"), reason="inotify is waited on only without kqueue")
def test_a_reader_that_cannot_open_its_inotify_instance_for_want_of_descriptors_reports_the_exhaustion_and_raises(
    tmp_path: Path,
) -> None:
    output = tmp_path / "named.out"
    output.write_bytes(b"")
    record = tmp_path / "test" / "process" / "named.json"
    write_record(record, _naming(os.getpid()))
    responder = _CountingResponder()

    def watching(descriptor: int | None, path: Path, processes: supervise.Processes) -> Any:
        return supervise.Wakeup.watching(descriptor, path, processes, libc=_ExhaustedLibc)

    DescriptorExhaustion.install(responder)
    try:
        with pytest.raises(OSError) as raised:
            supervise._Follow(output, record, lambda: False, watching=watching)
    finally:
        DescriptorExhaustion.uninstall(responder)

    assert raised.value.errno == errno.EMFILE
    assert responder.calls == 1


def test_a_wait_on_a_live_process_returns_once_its_release_descriptor_turns_readable(silent_child: _SilentChild, wakeups: _Wakeups) -> None:
    released, release = os.pipe()
    done = _Flag()
    returned: list[bool] = []
    waiter = threading.Thread(
        target=lambda: returned.append(
            supervise.await_end(silent_child.record, done.is_set, None, wakeups.watching, supervise.PROCESSES, released)
        ),
        daemon=True,
    )
    try:
        waiter.start()
        wakeups.next().await_blocked()

        done.set()
        os.write(release, b"\0")
        written = time.monotonic()
        waiter.join(5)
    finally:
        os.close(released)
        os.close(release)

    assert returned == [True]
    assert time.monotonic() - written <= 0.5

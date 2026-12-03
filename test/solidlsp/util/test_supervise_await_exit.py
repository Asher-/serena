import contextlib
import errno
import os
import signal
import sys
import threading
import time

import psutil
import pytest

from solidlsp.util import supervise
from solidlsp.util.supervise import processes

pytestmark = pytest.mark.skipif(not hasattr(os, "posix_spawn"), reason="the tests start their children with os.posix_spawn")


def _sleeper() -> int:
    """:return: the pid of a child that sleeps for an hour unless killed."""
    return os.posix_spawn("/bin/sleep", ["/bin/sleep", "3600"], os.environ)


def test_await_exit_returns_once_a_running_process_is_killed() -> None:
    pid = _sleeper()
    process = psutil.Process(pid)
    returned = threading.Event()
    waiter = threading.Thread(target=lambda: (supervise.await_exit(process), returned.set()), daemon=True)
    try:
        waiter.start()
        assert not returned.wait(0.1)

        killed_at = time.monotonic()
        os.kill(pid, signal.SIGKILL)

        assert returned.wait(0.5)
        assert time.monotonic() - killed_at < 0.5
    finally:
        if not returned.is_set():
            os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)


def test_await_exit_returns_at_once_for_a_process_already_gone() -> None:
    pid = _sleeper()
    process = psutil.Process(pid)
    os.kill(pid, signal.SIGKILL)
    os.waitpid(pid, 0)

    started_at = time.monotonic()
    supervise.await_exit(process)

    assert time.monotonic() - started_at < 0.1


def test_await_exit_on_windows_returns_once_the_process_handle_reports_the_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    pid = _sleeper()
    process = psutil.Process(pid)
    monkeypatch.setattr(sys, "platform", "win32")
    returned = threading.Event()
    waiter = threading.Thread(target=lambda: (supervise.await_exit(process), returned.set()), daemon=True)
    try:
        waiter.start()
        assert not returned.wait(0.1)

        os.kill(pid, signal.SIGKILL)

        assert returned.wait(0.5)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)
        with contextlib.suppress(ChildProcessError):
            os.waitpid(pid, 0)


def test_await_exit_without_a_kernel_event_queue_refuses_with_enosys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "sunos5")
    monkeypatch.setattr(processes, "EVENT_QUEUES", frozenset())

    with pytest.raises(OSError) as refused:
        supervise.await_exit(psutil.Process(os.getpid()))

    assert refused.value.errno == errno.ENOSYS

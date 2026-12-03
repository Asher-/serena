import errno
import os
import signal
import subprocess
import sys
import threading
import time

import psutil
import pytest

from solidlsp.util import supervise

_posix_spawn = pytest.mark.skipif(not hasattr(os, "posix_spawn"), reason="the test starts its children with os.posix_spawn")


def _sleeper() -> int:
    """:return: the pid of a child that sleeps for an hour unless killed."""
    return os.posix_spawn("/bin/sleep", ["/bin/sleep", "3600"], os.environ)


@_posix_spawn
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


@_posix_spawn
def test_await_exit_returns_at_once_for_a_process_already_gone() -> None:
    pid = _sleeper()
    process = psutil.Process(pid)
    os.kill(pid, signal.SIGKILL)
    os.waitpid(pid, 0)

    started_at = time.monotonic()
    supervise.await_exit(process)

    assert time.monotonic() - started_at < 0.1


@pytest.mark.skipif(sys.platform != "win32", reason="the process handle route is Windows's")
def test_await_exit_on_windows_returns_once_the_process_handle_reports_the_exit() -> None:
    # a child that runs until killed: it reads a stdin that never ends
    child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
    process = psutil.Process(child.pid)
    returned = threading.Event()
    waiter = threading.Thread(target=lambda: (supervise.await_exit(process), returned.set()), daemon=True)
    try:
        waiter.start()
        assert not returned.wait(0.1)

        child.kill()

        assert returned.wait(0.5)
    finally:
        child.kill()
        child.wait()


@pytest.mark.skipif(
    sys.platform == "win32" or bool(supervise.EVENT_QUEUES), reason="the kernel here has a route to wait on a process's exit"
)
def test_await_exit_without_a_kernel_event_queue_refuses_with_enosys() -> None:
    with pytest.raises(OSError) as refused:
        supervise.await_exit(psutil.Process(os.getpid()))

    assert refused.value.errno == errno.ENOSYS

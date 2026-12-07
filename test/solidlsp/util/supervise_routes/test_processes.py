"""
The routes of :mod:`solidlsp.util.supervise.processes` no other test takes, each against the real brain-supervise program named
by BRAIN_SUPERVISE: the start times that tell a process from a later one given its pid, the program named or found on the
path, and the exits a record's first read registers.
"""

import errno
import os
import signal
import subprocess
import sys
import textwrap
import threading
from pathlib import Path

import psutil
import pytest

from solidlsp.util import supervise
from test.solidlsp.util.supervise_routes.support import (
    _await_zombie,
    _naming,
    _open_descriptors,
    _returns_within,
    _SilentChild,
    write_record,
)

pytestmark = pytest.mark.skipif(not os.environ.get(supervise.PROGRAM_ENV), reason="BRAIN_SUPERVISE names no program")


def test_a_child_awaited_as_a_zombie_is_left_for_its_parent_to_reap_with_its_exit_status() -> None:
    child = subprocess.Popen(["/bin/sh", "-c", "exit 7"])
    _await_zombie(child.pid)

    reaped, status = os.waitpid(child.pid, 0)

    assert reaped == child.pid
    assert os.waitstatus_to_exitcode(status) == 7


def test_no_pid_a_pid_no_process_has_and_a_zombie_have_no_start_time() -> None:
    zombie = subprocess.Popen(["/usr/bin/true"])
    _await_zombie(zombie.pid)
    ended = subprocess.Popen(["/usr/bin/true"])
    ended.wait()

    assert (supervise.start_time(0), supervise.start_time(ended.pid), supervise.start_time(zombie.pid)) == ("", "", "")
    zombie.wait()


class _Created:
    """psutil's view of a live process that is not a zombie, created at the time given."""

    def __init__(self, created: float) -> None:
        self._created = created

    def status(self) -> str:
        return psutil.STATUS_RUNNING

    def create_time(self) -> float:
        return self._created


def test_a_start_time_whose_microseconds_round_up_carries_into_the_seconds() -> None:
    # the reader of psutil's create time on any host, the one brain-supervise's records match where /proc is not read
    processes = supervise.Processes(process=lambda pid: _Created(1793499747.9999997), linux=False)

    assert supervise.start_time(os.getpid(), processes) == "1793499748.000000"


def test_on_linux_a_start_time_is_the_field_of_stat_after_a_command_name_with_spaces_and_a_zombie_or_no_process_has_none() -> None:
    # the kernel's own text in the format proc(5) gives, read by the reader of Linux's /proc on any host: the 22nd field
    # is the start time
    fields = "1 101 101 0 -1 4194304 1 0 0 0 0 0 0 0 20 0 1 0 987654 1000 1"
    stats = {"/proc/101/stat": f"101 (a b) c) S {fields}\n", "/proc/102/stat": f"102 (zombie) Z {fields}\n"}

    def read_stat(path: Path) -> str:
        if str(path) == "/proc/104/stat":
            # the process ended between the open of its stat and the read
            raise ProcessLookupError(errno.ESRCH, "No such process", str(path))
        if str(path) not in stats:
            raise FileNotFoundError(path)
        return stats[str(path)]

    processes = supervise.Processes(read_stat=read_stat, linux=True)

    assert [processes.start_time(pid) for pid in (101, 102, 103, 104)] == ["987654", "", "", ""]


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="the start times read are those of /proc, which this host does not have")
def test_on_linux_a_start_time_of_a_gone_process_is_none_and_one_whose_read_of_proc_fails_for_want_of_descriptors_is_unknown() -> None:
    gone = subprocess.Popen(["/bin/true"])
    gone.wait()
    # a process that reads its own start time once it has no descriptor left to open /proc with
    exhausted = textwrap.dedent(
        """
        import os, resource
        from solidlsp.util import supervise
        resource.setrlimit(resource.RLIMIT_NOFILE, (64, resource.getrlimit(resource.RLIMIT_NOFILE)[1]))
        held = []
        try:
            while True:
                held.append(os.open(os.devnull, os.O_RDONLY))
        except OSError:
            pass
        print(repr(supervise.PROCESSES.start_time(os.getpid())))
        """
    )

    read = subprocess.run([sys.executable, "-c", exhausted], capture_output=True, text=True, check=True).stdout

    assert supervise.PROCESSES.start_time(gone.pid) == ""
    assert read.strip() == "None"


def test_a_start_time_psutil_refuses_to_read_is_unknown() -> None:
    def refused(pid: int) -> psutil.Process:
        raise psutil.AccessDenied(pid)

    assert supervise.Processes(process=refused, linux=False).start_time(os.getpid()) is None


_PSUTIL_OUT_OF_DESCRIPTORS = textwrap.dedent(
    """
    import os, resource
    import psutil
    resource.setrlimit(resource.RLIMIT_NOFILE, (64, resource.getrlimit(resource.RLIMIT_NOFILE)[1]))
    held = []
    try:
        while True:
            held.append(os.open(os.devnull, os.O_RDONLY))
    except OSError:
        pass
    for read in ("status", "create_time"):
        try:
            getattr(psutil.Process(os.getpid()), read)()
            print(read, "read")
        except psutil.Error as error:
            print(read, "psutil.Error", type(error).__name__)
        except OSError as error:
            print(read, "OSError", error.errno)
    """
)
"""A process that fills every descriptor it may open, then reads its own status and start time through psutil."""


@pytest.mark.skipif(sys.platform.startswith("linux"), reason="on Linux start times are read from /proc, not through psutil")
def test_psutils_reads_of_a_process_with_no_descriptor_left_succeed() -> None:
    # what psutil does when descriptors run out, read from psutil itself rather than presumed
    # (decision://serena/supervise_reader_wakeup/deadline_wait_reads_no_liveness)
    read = subprocess.run([sys.executable, "-c", _PSUTIL_OUT_OF_DESCRIPTORS], capture_output=True, text=True, check=True).stdout

    assert read.splitlines() == ["status read", "create_time read"]


class _Exhausted:
    """psutil's view of a process whose reads raise an OSError that is no psutil.Error."""

    def status(self) -> str:
        raise OSError(errno.EMFILE, "Too many open files")

    def create_time(self) -> float:
        raise OSError(errno.EMFILE, "Too many open files")


def test_a_start_time_psutil_cannot_read_for_want_of_descriptors_raises_the_os_error() -> None:
    # an OSError a read raises that is no psutil.Error reaches the caller as it was raised
    # (decision://serena/supervise_reader_wakeup/audit_f4b9e230_auditor_388_rulings)
    processes = supervise.Processes(process=lambda pid: _Exhausted(), linux=False)

    with pytest.raises(OSError) as raised:
        processes.start_time(os.getpid())
    assert raised.value.errno == errno.EMFILE
    with pytest.raises(OSError):
        supervise.alive(os.getpid(), "5.000000", processes)


class _Reads(supervise.Processes):
    """The reader of processes a test hands supervise, reading each pid's start time from the test's table."""

    def __init__(self, starts: dict[int, str | None]) -> None:
        super().__init__()
        self._starts = starts

    def start_time(self, pid: int) -> str | None:
        return self._starts[pid]


def test_a_process_lives_while_its_start_time_reads_the_same_or_cannot_be_read_and_has_ended_once_none_or_another_reads() -> None:
    processes = _Reads({1: "5.000000", 2: None, 3: "", 4: "6.000000"})

    assert [supervise.alive(pid, "5.000000", processes) for pid in (1, 2, 3, 4)] == [True, True, False, False]
    # a start time recorded as none names no process
    assert not supervise.alive(1, "", processes)


def test_a_start_time_that_cannot_be_read_is_none_and_this_instance_s_raises() -> None:
    readable = _Reads({1: "5.000000", 2: None, os.getpid(): "7.000000"})
    unreadable = _Reads({os.getpid(): None})

    assert [supervise.start_time(1, readable), supervise.start_time(2, readable)] == ["5.000000", ""]
    assert supervise.own_start_time(readable) == "7.000000"
    with pytest.raises(OSError):
        supervise.own_start_time(unreadable)


def test_no_program_named_and_none_on_the_path_is_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(supervise.PROGRAM_ENV)
    monkeypatch.setenv("PATH", str(tmp_path))

    with pytest.raises(FileNotFoundError, match=supervise.PROGRAM_ENV):
        supervise.program()


def test_a_program_on_the_path_is_found_where_none_is_named(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    found = tmp_path / "brain-supervise"
    found.write_text("#!/bin/sh\n")
    found.chmod(0o755)
    monkeypatch.delenv(supervise.PROGRAM_ENV)
    monkeypatch.setenv("PATH", str(tmp_path))

    assert supervise.program() == str(found)


@pytest.mark.parametrize("queues", sorted(supervise.EVENT_QUEUES), ids=lambda queue: f"on {queue}")
def test_an_await_of_a_first_read_exit_returns_once_the_process_exits(silent_child: "_SilentChild", queues: str) -> None:
    exits = supervise._FirstReadExits(event_queues=(queues,))
    try:
        exits.register(silent_child.pid)
        awaiter = threading.Thread(target=exits.await_exit, args=(silent_child.pid,), daemon=True)
        awaiter.start()
        awaiter.join(0.1)
        waited = awaiter.is_alive()
        silent_child.end(signal.SIGKILL)
        awaiter.join(5)
    finally:
        exits.close()

    assert waited
    assert not awaiter.is_alive()


@pytest.mark.parametrize("queues", sorted(supervise.EVENT_QUEUES), ids=lambda queue: f"on {queue}")
def test_a_first_read_exit_registered_while_its_process_lives_reports_its_exit_once_it_exits(
    silent_child: "_SilentChild", queues: str
) -> None:
    exits = supervise._FirstReadExits(event_queues=(queues,))
    try:
        exits.register(silent_child.pid)
        silent_child.end(signal.SIGKILL)
        # the exit, made after the registration, is reported: its await returns at once, and again after
        awaits = [_returns_within(lambda: exits.await_exit(silent_child.pid), 5) for _ in range(2)]
        baseline = _open_descriptors()
    finally:
        exits.close()

    assert awaits == [True, True]
    # the registration held a descriptor until the close
    assert _open_descriptors() == baseline - 1


def test_a_first_read_exit_of_a_process_gone_or_on_a_kernel_with_no_event_queue_is_not_registered(silent_child: "_SilentChild") -> None:
    gone = subprocess.Popen(["/usr/bin/true"])
    gone.wait()
    before = _open_descriptors()
    exits = supervise._FirstReadExits()
    unqueued = supervise._FirstReadExits(event_queues=())
    baseline = _open_descriptors()
    try:
        exits.register(gone.pid)
        unqueued.register(silent_child.pid)
        # a release of a pid never registered drops nothing
        exits.release(gone.pid)
        registered = _open_descriptors() - baseline
    finally:
        exits.close()
        unqueued.close()

    # neither registration holds a descriptor: nothing is registered for either
    assert registered == 0
    assert _open_descriptors() == before


def test_first_read_starts_whose_start_is_not_the_records_release_that_registration_at_once(silent_child: "_SilentChild") -> None:
    # the registration names a process that is not the record's, so it is released as soon as the start read shows it
    # (decision://serena/supervise_reader_wakeup/stop_gate_linux_pidfd_poll)
    write_record(silent_child.record, _naming(silent_child.pid, "not-its-start-time"))
    exits = supervise._FirstReadExits()
    baseline = _open_descriptors()

    supervise._CheckedStarts(supervise.PROCESSES, silent_child.record, exits)
    try:
        assert _open_descriptors() == baseline
    finally:
        exits.close()


def test_first_read_starts_with_no_exits_hold_none() -> None:
    baseline = _open_descriptors()
    supervise._CheckedStarts(supervise.PROCESSES, Path("/nonexistent/record.json"))

    assert _open_descriptors() == baseline
    assert _open_descriptors() == baseline

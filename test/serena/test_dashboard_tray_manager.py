import os
import signal
import sys
import threading
import time
from collections.abc import Iterator

import psutil
import pytest

from serena.dashboard.dashboard_tray_manager import TrayInstances, TrayManagedInstance, TrayManagerReadiness

_REPORTING_MANAGER = (
    "import os, sys; from serena.dashboard.dashboard_tray_manager import TrayManagerReadiness as R; "
    "reporter = R.Reporter(int(sys.argv[1])); os.write(1, b'connected\\n'); os.read(0, 1); reporter.ready()"
)
"""a stand-in manager that connects, says so on stdout, and reports ready once its stdin closes"""


@pytest.mark.skipif(not hasattr(os, "posix_spawn"), reason="the tests start their children with os.posix_spawn")
class TestTrayManagerReadiness:
    @staticmethod
    def _connected_manager(port: int) -> tuple[int, int]:
        """:return: the pid of a stand-in manager connected to the port, and the descriptor whose closing makes it report."""
        stdin_reader, stdin_writer = os.pipe()
        stdout_reader, stdout_writer = os.pipe()
        actions = [
            (os.POSIX_SPAWN_DUP2, stdin_reader, 0),
            (os.POSIX_SPAWN_DUP2, stdout_writer, 1),
            (os.POSIX_SPAWN_CLOSE, stdin_writer),
            (os.POSIX_SPAWN_CLOSE, stdout_reader),
        ]
        pid = os.posix_spawn(sys.executable, [sys.executable, "-c", _REPORTING_MANAGER, str(port)], os.environ, file_actions=actions)
        os.close(stdin_reader)
        os.close(stdout_writer)
        assert os.read(stdout_reader, 64) == b"connected\n"
        os.close(stdout_reader)
        return pid, stdin_writer

    def test_a_ready_report_from_a_manager_process_ends_the_wait_at_once(self) -> None:
        with TrayManagerReadiness() as readiness:
            pid, trigger = self._connected_manager(readiness.port)

            reported_at = time.monotonic()
            os.close(trigger)

            assert readiness.await_ready(3)
            assert time.monotonic() - reported_at < 0.5
            os.waitpid(pid, 0)

    def test_a_manager_process_gone_before_reporting_ends_the_wait_without_waiting_out_the_bound(self) -> None:
        with TrayManagerReadiness() as readiness:
            pid, trigger = self._connected_manager(readiness.port)

            killed_at = time.monotonic()
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)

            assert not readiness.await_ready(3)
            assert time.monotonic() - killed_at < 0.5
            os.close(trigger)

    def test_no_manager_ends_the_wait_at_the_bound(self) -> None:
        with TrayManagerReadiness() as readiness:
            started_at = time.monotonic()
            assert not readiness.await_ready(0.2)
            assert 0.2 <= time.monotonic() - started_at < 0.5


@pytest.mark.skipif(not hasattr(os, "posix_spawn"), reason="the tests start their children with os.posix_spawn")
class TestTrayInstances:
    @pytest.fixture
    def children(self) -> Iterator[list[int]]:
        """:return: the pids of the children a test starts, each killed and reaped when the test ends."""
        pids: list[int] = []
        yield pids
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            os.waitpid(pid, 0)

    @staticmethod
    def _child(children: list[int]) -> int:
        pid = os.posix_spawn("/bin/sleep", ["/bin/sleep", "3600"], os.environ)
        children.append(pid)
        return pid

    @staticmethod
    def _instance(port: int, pid: int) -> TrayManagedInstance:
        return TrayManagedInstance(
            port=port, parent_process=psutil.Process(pid), dashboard_url=f"http://127.0.0.1:{port}/dashboard/", project=None, started_at="t"
        )

    def test_an_instance_whose_process_ends_is_dropped_and_ends_the_manager(self, children: list[int]) -> None:
        empty = threading.Event()
        instances = TrayInstances(on_empty=empty.set)
        pid = self._child(children)
        instances.add(self._instance(24282, pid))
        assert [instance.port for instance in instances.list()] == [24282]

        os.kill(pid, signal.SIGKILL)

        assert empty.wait(0.5)
        assert instances.list() == []

    def test_the_end_of_one_of_two_instances_keeps_the_other(self, children: list[int]) -> None:
        empty = threading.Event()
        dropped = threading.Event()
        instances = TrayInstances(on_empty=empty.set, on_change=dropped.set)
        first, second = self._child(children), self._child(children)
        instances.add(self._instance(24282, first))
        instances.add(self._instance(24283, second))
        dropped.clear()

        os.kill(first, signal.SIGKILL)

        assert dropped.wait(0.5)
        assert [instance.port for instance in instances.list()] == [24283]
        assert not empty.is_set()

    def test_removing_the_last_instance_ends_the_manager(self, children: list[int]) -> None:
        empty = threading.Event()
        instances = TrayInstances(on_empty=empty.set)
        instances.add(self._instance(24282, self._child(children)))

        instances.remove(24282)

        assert empty.is_set()
        assert instances.list() == []

    def test_removing_a_port_that_holds_no_instance_keeps_the_manager(self, children: list[int]) -> None:
        empty = threading.Event()
        instances = TrayInstances(on_empty=empty.set)
        instances.add(self._instance(24282, self._child(children)))
        instances.remove(24282)
        empty.clear()

        instances.remove(24282)

        assert not empty.is_set()

    def test_the_end_of_the_spawner_before_any_registration_ends_the_manager(self, children: list[int]) -> None:
        empty = threading.Event()
        instances = TrayInstances(on_empty=empty.set)
        spawner = self._child(children)
        instances.hold_for(spawner)
        assert not empty.wait(0.1)

        os.kill(spawner, signal.SIGKILL)

        assert empty.wait(0.5)

    def test_the_end_of_the_spawner_after_a_registration_keeps_the_manager(self, children: list[int]) -> None:
        empty = threading.Event()
        instances = TrayInstances(on_empty=empty.set)
        spawner = self._child(children)
        instances.hold_for(spawner)
        instances.add(self._instance(24282, self._child(children)))

        os.kill(spawner, signal.SIGKILL)

        assert not empty.wait(0.3)
        assert [instance.port for instance in instances.list()] == [24282]

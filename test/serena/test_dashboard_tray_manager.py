import os
import signal
import threading
import time
from collections.abc import Iterator

import psutil
import pytest

from serena.dashboard.dashboard_tray_manager import TrayInstances, TrayManagedInstance, TrayManagerReadiness


class TestTrayManagerReadiness:
    def test_a_ready_report_ends_the_wait_at_once(self) -> None:
        with TrayManagerReadiness() as readiness:
            reporter = TrayManagerReadiness.Reporter(readiness.port)
            threading.Timer(0.05, reporter.ready).start()

            started_at = time.monotonic()
            assert readiness.await_ready(3)
            assert time.monotonic() - started_at < 0.5

    def test_a_manager_gone_before_reporting_ends_the_wait_without_waiting_out_the_bound(self) -> None:
        with TrayManagerReadiness() as readiness:
            reporter = TrayManagerReadiness.Reporter(readiness.port)
            threading.Timer(0.05, reporter.close).start()

            started_at = time.monotonic()
            assert not readiness.await_ready(3)
            assert time.monotonic() - started_at < 0.5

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

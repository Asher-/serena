import contextlib
import http.server
import json
import linecache
import logging
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from pathlib import Path
from types import FrameType
from typing import Any

import psutil
import pytest

from serena.constants import SERENA_DASHBOARD_DIR
from serena.dashboard.dashboard_tray_manager import (
    SerenaDashboardTrayManager,
    TrayInstances,
    TrayManagedInstance,
    TrayManagerReadiness,
    status_item_image,
)
from solidlsp.util import supervise

_REPORTING_MANAGER = (
    "import os, socket, sys; connection = socket.create_connection(('127.0.0.1', int(sys.argv[1]))); "
    "os.write(1, b'connected\\n'); os.read(0, 1); connection.sendall(b'ready\\n'); connection.close()"
)
"""a stand-in manager that connects, says so on stdout, and sends the ready line once its stdin closes"""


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

    def test_a_report_to_a_starter_that_no_longer_waits_is_dropped(self) -> None:
        readiness = TrayManagerReadiness()
        reporter = TrayManagerReadiness.Reporter(readiness.port)
        readiness.close()

        reporter.ready()

    def test_no_manager_ends_the_wait_at_the_bound(self) -> None:
        with TrayManagerReadiness() as readiness:
            started_at = time.monotonic()
            assert not readiness.await_ready(0.2)
            assert 0.2 <= time.monotonic() - started_at < 0.5

    def test_a_manager_that_connects_and_does_not_report_ends_the_wait_at_the_bound(self) -> None:
        with TrayManagerReadiness() as readiness:
            pid, trigger = self._connected_manager(readiness.port)

            started_at = time.monotonic()
            assert not readiness.await_ready(0.2)
            assert 0.2 <= time.monotonic() - started_at < 0.5

            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
            os.close(trigger)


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

    def test_an_instance_offered_after_the_end_is_refused(self, children: list[int]) -> None:
        empty = threading.Event()
        instances = TrayInstances(on_empty=empty.set)
        instances.add(self._instance(24282, self._child(children)))
        instances.remove(24282)
        assert empty.is_set()

        assert not instances.add(self._instance(24283, self._child(children)))
        assert instances.list() == []

    def test_an_instance_offered_on_a_held_port_replaces_the_one_held_there(self, children: list[int]) -> None:
        empty = threading.Event()
        instances = TrayInstances(on_empty=empty.set)
        first, second = self._child(children), self._child(children)
        instances.add(self._instance(24282, first))
        replacement = self._instance(24282, second)
        assert instances.add(replacement)

        os.kill(first, signal.SIGKILL)

        assert not empty.wait(0.3)
        assert instances.list() == [replacement]

    def test_a_starter_gone_before_the_hold_ends_the_manager(self) -> None:
        empty = threading.Event()
        instances = TrayInstances(on_empty=empty.set)
        spawner = os.posix_spawn("/bin/sleep", ["/bin/sleep", "3600"], os.environ)
        start = supervise.start_time(spawner)
        os.kill(spawner, signal.SIGKILL)
        os.waitpid(spawner, 0)

        instances.hold_for(spawner, start)

        assert empty.is_set()

    def test_a_starter_pid_the_kernel_gave_another_process_ends_the_manager(self, children: list[int]) -> None:
        empty = threading.Event()
        instances = TrayInstances(on_empty=empty.set)

        # a running process holds the pid, but its start time is not the starter's
        instances.hold_for(self._child(children), "1.000000")

        assert empty.is_set()

    def test_a_project_change_shows_in_the_instance_held(self, children: list[int]) -> None:
        instances = TrayInstances(on_empty=lambda: None)
        instances.add(self._instance(24282, self._child(children)))

        instances.set_project(24282, "p")

        assert [instance.project for instance in instances.list()] == ["p"]

    def test_the_end_of_the_spawner_before_any_registration_ends_the_manager(self, children: list[int]) -> None:
        empty = threading.Event()
        instances = TrayInstances(on_empty=empty.set)
        spawner = self._child(children)
        instances.hold_for(spawner, supervise.start_time(spawner))
        assert not empty.wait(0.1)

        os.kill(spawner, signal.SIGKILL)

        assert empty.wait(0.5)

    def test_the_end_of_the_spawner_after_a_registration_keeps_the_manager(self, children: list[int]) -> None:
        empty = threading.Event()
        instances = TrayInstances(on_empty=empty.set)
        spawner = self._child(children)
        instances.hold_for(spawner, supervise.start_time(spawner))
        instances.add(self._instance(24282, self._child(children)))

        os.kill(spawner, signal.SIGKILL)

        assert not empty.wait(0.3)
        assert [instance.port for instance in instances.list()] == [24282]

    def test_simultaneous_ends_of_the_last_instances_end_the_manager_once(self, children: list[int]) -> None:
        ends: list[None] = []
        ended, ended_again = threading.Event(), threading.Event()

        def on_empty() -> None:
            ends.append(None)
            (ended_again if len(ends) > 1 else ended).set()

        instances = TrayInstances(on_empty=on_empty)
        pids = [self._child(children) for _ in range(2)]
        for offset, pid in enumerate(pids):
            instances.add(self._instance(24282 + offset, pid))

        for pid in pids:
            os.kill(pid, signal.SIGKILL)

        assert ended.wait(0.5)
        assert not ended_again.wait(0.2)

    def test_of_two_instances_offered_at_once_on_one_port_the_later_is_held(self, children: list[int]) -> None:
        pid = self._child(children)
        instances = TrayInstances(on_empty=lambda: None)
        earlier, later = self._instance(24282, pid), self._instance(24282, pid)

        # the earlier offer holds its instance and stops before it drops older ones on its port
        paused, go = threading.Event(), threading.Event()
        take = "self._take(lambda held: held.port == instance.port, keep_newest=True)"
        offer = _traced(_paused_at("add", take, paused, go), lambda: instances.add(earlier))
        assert paused.wait(1)

        # the later offer holds its instance and drops the earlier; the earlier, resumed, keeps the later
        instances.add(later)
        go.set()
        offer.join()

        assert [held is later for held in instances.list()] == [True]

    def test_instances_offered_as_the_last_is_removed_are_all_held_by_a_running_manager_or_all_refused(self, children: list[int]) -> None:
        pid = self._child(children)
        offered = [24283, 24284, 24285]
        for _ in range(20):
            ends: list[None] = []
            instances = TrayInstances(on_empty=lambda ends=ends: ends.append(None))
            instances.add(self._instance(24282, pid))

            accepted = self._offer_while_removing(instances, pid, removed=24282, offered=offered)

            # a refusal comes only from a manager that ends, and a manager that ends holds no instance
            assert (sorted(accepted), len(ends)) in [(offered, 0), ([], 1)]
            assert sorted(instance.port for instance in instances.list()) == sorted(accepted)

    def test_an_instance_offered_as_an_end_finds_another_instance_and_reopens_is_held(self, children: list[int]) -> None:
        pid = self._child(children)
        ends: list[None] = []
        instances = TrayInstances(on_empty=lambda: ends.append(None))
        instances.add(self._instance(24282, pid))

        held = self._offered_as_an_end_reopens(instances, pid, removed=24282)

        assert held == {24283: True, 24284: True}
        assert sorted(instance.port for instance in instances.list()) == [24283, 24284]
        assert ends == []

    def _offered_as_an_end_reopens(self, instances: TrayInstances, pid: int, removed: int) -> dict[int, bool]:
        """:return: whether the instances hold each of two offers, one made as the removal's end closes the gate, one after."""
        held: dict[int, bool] = {}

        # the removal of the last instance closes the gate and stops before its second look
        end_paused, end_go = threading.Event(), threading.Event()
        end = _traced(_paused_at_second_look(end_paused, end_go), lambda: instances.remove(removed))
        assert end_paused.wait(1)

        # an offer reads the closing gate, then stops before dropping its registration, or waits on the end's outcome
        offer_paused, offer_go = threading.Event(), threading.Event()
        offer = _traced(_paused_offer(offer_paused, offer_go), lambda: held.__setitem__(24283, instances.add(self._instance(24283, pid))))
        assert offer_paused.wait(1)

        # the end's second look sees the offer and reopens the gate, which another offer finds open
        end_go.set()
        end.join()
        held[24284] = instances.add(self._instance(24284, pid))
        offer_go.set()
        offer.join()
        return held

    def _offer_while_removing(self, instances: TrayInstances, pid: int, removed: int, offered: list[int]) -> list[int]:
        """:return: the offered ports the instances accept, each offered at the same moment as the removed port's removal."""
        start = threading.Barrier(len(offered) + 1)
        accepted: list[int] = []

        def offer(port: int) -> None:
            start.wait()
            if instances.add(self._instance(port, pid)):
                accepted.append(port)

        def remove() -> None:
            start.wait()
            instances.remove(removed)

        threads = [threading.Thread(target=offer, args=(port,)) for port in offered] + [threading.Thread(target=remove)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        return accepted


def _source_line(frame: FrameType) -> str:
    """:return: the source line the frame is about to run, stripped."""
    return linecache.getline(frame.f_code.co_filename, frame.f_lineno).strip()


def _paused_at(function: str, line: str, reached: threading.Event, go: threading.Event) -> Callable[..., Any]:
    """
    :return: a trace function for a thread: the first time the thread is about to run the source line in the function,
        it sets reached and waits for go.
    """
    pending = [True]

    def trace(frame: FrameType, event: str, _arg: object) -> Callable[..., Any] | None:
        if event == "call":
            return trace if frame.f_code.co_name == function else None
        if pending[0] and event == "line" and _source_line(frame) == line:
            pending[0] = False
            reached.set()
            go.wait()
        return trace

    return trace


def _paused_at_second_look(reached: threading.Event, go: threading.Event) -> Callable[..., Any]:
    """:return: a trace function for the thread of an end, which stops before the end's second look at the instances."""
    return _paused_at("_end_if_empty", "if not self._instances:", reached, go)


def _paused_offer(reached: threading.Event, go: threading.Event) -> Callable[..., Any]:
    """
    :return: a trace function for the thread of an offer: the first time the offer is about to drop its own registration,
        it sets reached and waits for go; if it first waits on an end's outcome instead, it sets reached and goes on waiting.
    """
    pending = [True]

    def trace(frame: FrameType, event: str, _arg: object) -> Callable[..., Any] | None:
        if event == "call":
            if pending[0] and frame.f_code.co_name == "wait" and frame.f_back is not None and frame.f_back.f_code.co_name == "add":
                pending[0] = False
                reached.set()
                return None
            return trace if frame.f_code.co_name == "add" else None
        if pending[0] and event == "line" and _source_line(frame) == "self._instances.pop(token, None)":
            pending[0] = False
            reached.set()
            go.wait()
        return trace

    return trace


def _traced(trace: Callable[..., Any], target: Callable[[], None]) -> threading.Thread:
    """:return: a thread, started, that runs the target under the trace function."""

    def run() -> None:
        sys.settrace(trace)
        try:
            target()
        finally:
            sys.settrace(None)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


def _free_port() -> int:
    """:return: a loopback port no socket listens on."""
    with socket.create_server(("127.0.0.1", 0)) as probe:
        return probe.getsockname()[1]


def _manager_process(port: int) -> psutil.Process:
    """:return: the tray manager process that serves on the port, as its health report, which says it is alive, names it."""
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as response:
        health = json.loads(response.read())
    assert health["status"] == "alive"
    return psutil.Process(health["pid"])


def _unregister(port: int, instance_port: int = 25000) -> None:
    """Unregisters the instance on the instance port from the manager serving on the port, sparing this process's own."""
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/unregister",
        data=json.dumps({"port": instance_port}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=2):
        pass


def _register(port: int, agent_pid: int, start: str | None = None, instance_port: int = 25000) -> int:
    """
    Registers an instance on the instance port whose agent is the given process with the manager serving on the port.

    :param start: the agent's start time the registration names; None names the agent's own.
    :return: the status the manager answers.
    """
    start = supervise.start_time(agent_pid) if start is None else start
    dashboard_url = f"http://127.0.0.1:{instance_port}/dashboard/"
    payload = {"port": instance_port, "pid": agent_pid, "start": start, "dashboard_url": dashboard_url, "project": None, "started_at": "t"}
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/register", data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=2) as response:
            return response.status
    except urllib.error.HTTPError as e:
        return e.code


def _exits(process: psutil.Process, timeout: float) -> bool:
    """:return: whether the process exits within the timeout, as supervise.await_exit observes on a thread of its own."""
    exited = threading.Event()
    threading.Thread(target=lambda: (supervise.await_exit(process), exited.set()), daemon=True).start()
    return exited.wait(timeout)


def _status(answer: bytes) -> int:
    """:return: the status code of an HTTP answer."""
    return int(answer.split(b"\r\n", 1)[0].split()[1])


def _partial_request(port: int, head: str) -> socket.socket:
    """:return: a connection to the port that has sent the start of a request and holds back its end."""
    connection = socket.create_connection(("127.0.0.1", port))
    connection.sendall(head.encode())
    return connection


def _complete(connection: socket.socket, rest: str) -> bytes:
    """:return: the answer to the request the connection sent once it sends the rest, read until the server closes it."""
    with connection:
        connection.sendall(rest.encode())
        connection.shutdown(socket.SHUT_WR)
        return b"".join(iter(lambda: connection.recv(4096), b""))


@contextlib.contextmanager
def _started_manager(monkeypatch: pytest.MonkeyPatch, ready_seconds: float = 60) -> Iterator[tuple[int, psutil.Process, int]]:
    """
    :param ready_seconds: the longest the start waits for the manager's readiness report; by default far past the
        production bound, for tests of the composition rather than of that bound.
    :return: the port a manager started for the test serves on, its process, and the pid of an agent registered with it;
        the agent is killed and reaped, and the manager killed unless it exited, when the block ends.
    """
    port = _free_port()
    monkeypatch.setattr(SerenaDashboardTrayManager, "PORT", port)
    monkeypatch.setattr(SerenaDashboardTrayManager, "READY_SECONDS", ready_seconds)
    SerenaDashboardTrayManager.ensure_running()
    manager = _manager_process(port)
    agent = os.posix_spawn("/bin/sleep", ["/bin/sleep", "3600"], os.environ)
    try:
        _register(port, agent)
        yield port, manager, agent
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(agent, signal.SIGKILL)
        os.waitpid(agent, 0)
        with contextlib.suppress(psutil.NoSuchProcess):
            manager.kill()


@pytest.mark.skipif(sys.platform != "darwin", reason="a real manager's tray icon needs the macOS menu bar")
@pytest.mark.skipif(not os.environ.get(supervise.PROGRAM_ENV), reason="BRAIN_SUPERVISE names no program")
class TestRealTrayManager:
    def test_a_started_manager_serves_an_agent_until_the_agent_exits(self, monkeypatch: pytest.MonkeyPatch) -> None:
        with _started_manager(monkeypatch) as (_port, manager, agent):
            exited = threading.Event()
            threading.Thread(target=lambda: (supervise.await_exit(manager), exited.set()), daemon=True).start()
            assert not exited.wait(0.1)

            os.kill(agent, signal.SIGKILL)

            # a manager reported ready runs its tray icon, which stops at once
            assert exited.wait(0.2)

    def test_a_manager_started_through_ensure_running_reports_ready_and_ends_on_its_agents_exit(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.INFO)
        # no manager answers a health check, so only the started manager's readiness report makes its start succeed
        monkeypatch.setattr(SerenaDashboardTrayManager, "is_running", classmethod(lambda cls: False))

        with _started_manager(monkeypatch, ready_seconds=SerenaDashboardTrayManager.READY_SECONDS) as (_port, manager, agent):
            assert "started successfully" in caplog.text
            assert not _exits(manager, 0.1)
            os.kill(agent, signal.SIGKILL)

            assert _exits(manager, 0.5)

    def test_a_registration_whose_pid_the_kernel_gave_another_process_is_not_held(self, monkeypatch: pytest.MonkeyPatch) -> None:
        with _started_manager(monkeypatch) as (port, manager, agent):
            other = os.posix_spawn("/bin/sleep", ["/bin/sleep", "3600"], os.environ)
            try:
                # a running process holds the pid, but its start time is not the agent's
                assert _register(port, other, start="1.000000", instance_port=25001) == 410
                os.kill(agent, signal.SIGKILL)

                # the manager holds only the agent's instance, so the agent's exit ends it
                assert _exits(manager, 0.5)
            finally:
                os.kill(other, signal.SIGKILL)
                os.waitpid(other, 0)

    def test_a_registration_that_names_no_start_time_is_answered_as_gone(self, monkeypatch: pytest.MonkeyPatch) -> None:
        with _started_manager(monkeypatch) as (port, manager, agent):
            # an agent of an earlier release names its pid without its start time
            payload = {"port": 25001, "pid": agent, "dashboard_url": "u", "project": None, "started_at": "t"}
            request = urllib.request.Request(
                f"http://127.0.0.1:{port}/register", data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"}
            )
            with pytest.raises(urllib.error.HTTPError) as answer:
                urllib.request.urlopen(request, timeout=2)

            assert answer.value.code == 410
            assert not _exits(manager, 0.1)

    def test_a_manager_whose_last_instance_unregisters_frees_its_port_before_it_answers(self, monkeypatch: pytest.MonkeyPatch) -> None:
        with _started_manager(monkeypatch) as (port, manager, _agent):
            _unregister(port)

            # a manager started next can listen on the port at once
            socket.create_server(("127.0.0.1", port)).close()
            assert _exits(manager, 0.5)

    def test_a_registration_no_manager_answers_is_made_once_more_with_a_manager_made_to_run(
        self, monkeypatch: pytest.MonkeyPatch, instance_port: int
    ) -> None:
        port = _free_port()
        monkeypatch.setattr(SerenaDashboardTrayManager, "PORT", port)
        monkeypatch.setattr(SerenaDashboardTrayManager, "READY_SECONDS", 60)

        SerenaDashboardTrayManager.register_instance(port=instance_port, dashboard_url="u", project=None, started_at="t")

        manager = _manager_process(port)
        try:
            # the registration is held: its removal, as the last instance, ends the manager
            SerenaDashboardTrayManager.unregister_instance(instance_port)
            assert _exits(manager, 0.5)
        finally:
            with contextlib.suppress(psutil.NoSuchProcess):
                manager.kill()

    def test_requests_a_manager_accepted_before_its_end_and_completes_after_it_are_answered_as_ending(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with _started_manager(monkeypatch) as (port, manager, agent):
            start = supervise.start_time(agent)
            registration = json.dumps(
                {"port": 25001, "pid": agent, "start": start, "dashboard_url": "u", "project": None, "started_at": "t"}
            )
            health = _partial_request(port, f"GET /health HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n")
            register = _partial_request(
                port,
                f"POST /register HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(registration)}\r\n",
            )

            # accepted after the two, so it ends the manager while their handlers wait for the rest
            _unregister(port)

            assert _status(_complete(health, "\r\n")) == 503
            assert _status(_complete(register, "\r\n" + registration)) == 503
            assert _exits(manager, 0.5)

    def test_an_idle_connection_holds_an_ended_manager_no_longer_than_its_clients_wait(self, monkeypatch: pytest.MonkeyPatch) -> None:
        with _started_manager(monkeypatch) as (port, manager, _agent):
            with socket.create_connection(("127.0.0.1", port)):
                _unregister(port)

                # its handler gives the connection up after the 2 s every client of the manager waits for an answer
                assert _exits(manager, 2.5)

    def test_a_request_left_unfinished_holds_an_ended_manager_no_longer_than_its_clients_wait(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with _started_manager(monkeypatch) as (port, manager, _agent):
            with _partial_request(port, f"GET /health HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"):
                _unregister(port)

                # its handler gives the request up after the 2 s every client of the manager waits for an answer
                assert _exits(manager, 2.5)


class _AnsweringHealth(http.server.BaseHTTPRequestHandler):
    """Answers requests with the statuses its server's ``statuses`` lists in turn, the last one from then on."""

    def do_GET(self) -> None:
        statuses: list[int] = self.server.statuses  # type: ignore[attr-defined]
        self.send_response(statuses.pop(0) if len(statuses) > 1 else statuses[0])
        self.end_headers()

    def log_message(self, format: str, *args: Any) -> None:
        pass


def _serve_until(server: http.server.HTTPServer, ended: threading.Event) -> None:
    """Answers the server's requests one accept at a time until the event is set and a connection wakes the server."""
    while not ended.is_set():
        server.handle_request()


@contextlib.contextmanager
def _stand_in_manager(handler: type[http.server.BaseHTTPRequestHandler], **state: Any) -> Iterator[http.server.HTTPServer]:
    """
    :param handler: answers the requests.
    :param state: attributes set on the server, which the handler reads.
    :return: a loopback server answering each request on a thread of its own as it arrives, until the block ends.
    """
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.__dict__.update(state)
    ended = threading.Event()
    thread = threading.Thread(target=_serve_until, args=(server, ended), daemon=True)
    thread.start()
    try:
        yield server
    finally:
        ended.set()
        # the connection that wakes the server to see the end
        socket.create_connection(server.server_address).close()
        thread.join()
        server.server_close()


@pytest.mark.skipif(sys.platform != "darwin", reason="a real manager's tray icon needs the macOS menu bar")
def test_a_manager_whose_starter_is_gone_before_it_serves_ends_without_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(SerenaDashboardTrayManager, "PORT", _free_port())
    with TrayManagerReadiness() as readiness:
        # the starter named is this process, but by a start time not its own: a starter gone before the manager serves
        command = SerenaDashboardTrayManager.command(readiness.port, (os.getpid(), "1.000000"))
        manager = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            assert not readiness.await_ready(3)
            # the manager's exit, however long its start takes; its stderr is read meanwhile, so a full pipe cannot hold it
            _, errors = manager.communicate()
        finally:
            manager.kill()
            manager.wait()

    assert b"Traceback" not in errors


@pytest.mark.skipif(not os.environ.get(supervise.PROGRAM_ENV), reason="BRAIN_SUPERVISE names no program")
class TestEnsureRunning:
    @pytest.fixture
    def occupied_port(self, monkeypatch: pytest.MonkeyPatch) -> Iterator[http.server.HTTPServer]:
        """:return: a server holding the manager's port, so a manager started on it cannot listen."""
        with _stand_in_manager(_AnsweringHealth, statuses=[200]) as server:
            monkeypatch.setattr(SerenaDashboardTrayManager, "PORT", server.server_port)
            monkeypatch.setattr(SerenaDashboardTrayManager, "READY_SECONDS", 60)
            yield server

    def test_a_manager_that_cannot_listen_and_no_manager_running_is_warned_of(
        self, occupied_port: http.server.HTTPServer, caplog: pytest.LogCaptureFixture
    ) -> None:
        occupied_port.statuses = [500]  # type: ignore[attr-defined]

        SerenaDashboardTrayManager.ensure_running()

        assert "did not start within the expected time" in caplog.text

    def test_a_manager_that_cannot_listen_beside_one_found_running_counts_as_started(
        self, occupied_port: http.server.HTTPServer, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.INFO)
        occupied_port.statuses = [500, 200]  # type: ignore[attr-defined]

        SerenaDashboardTrayManager.ensure_running()

        assert "started successfully" in caplog.text
        assert "did not start within the expected time" not in caplog.text

    def test_a_manager_already_answering_is_not_started_again(
        self, occupied_port: http.server.HTTPServer, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.INFO)
        occupied_port.statuses = [200]  # type: ignore[attr-defined]

        SerenaDashboardTrayManager.ensure_running()

        assert "already running" in caplog.text
        assert "Starting new dashboard tray manager process" not in caplog.text


class _RefusingOnce(http.server.BaseHTTPRequestHandler):
    """
    A manager that refuses the first registration as one that ends does, naming the process that ends (the server's
    ``ending`` pid and ``start`` time), holds the next, and answers /health.
    """

    def _answer(self, status: int, body: bytes = b"") -> None:
        self.server.requests.append(f"{self.command} {self.path}")  # type: ignore[attr-defined]
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        self._answer(200)

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers["Content-Length"]))
        if self.server.requests.count("POST /register") == 0:  # type: ignore[attr-defined]
            self._answer(503, json.dumps({"status": "ending", "pid": self.server.ending, "start": self.server.start}).encode())  # type: ignore[attr-defined]
        else:
            self._answer(200)

    def log_message(self, format: str, *args: Any) -> None:
        pass


@pytest.fixture
def instance_port(monkeypatch: pytest.MonkeyPatch) -> Iterator[int]:
    """
    :return: a port no other test registers an instance on, whose registration is withdrawn when the test ends, while the
        manager's port the test patched is still patched.
    """
    port = _free_port()
    yield port
    SerenaDashboardTrayManager.unregister_instance(port)


@pytest.mark.skipif(not hasattr(os, "posix_spawn"), reason="the test starts its child with os.posix_spawn")
def test_a_registration_an_ending_manager_refuses_is_made_once_more_once_that_manager_exits(
    monkeypatch: pytest.MonkeyPatch, instance_port: int
) -> None:
    ending = os.posix_spawn("/bin/sleep", ["/bin/sleep", "3600"], os.environ)
    with _stand_in_manager(_RefusingOnce, requests=[], ending=ending, start=supervise.start_time(ending)) as server:
        monkeypatch.setattr(SerenaDashboardTrayManager, "PORT", server.server_port)
        registered = threading.Event()
        register = lambda: SerenaDashboardTrayManager.register_instance(port=instance_port, dashboard_url="u", project=None, started_at="t")
        threading.Thread(target=lambda: (register(), registered.set()), daemon=True).start()
        try:
            # the refusing manager still runs: no manager is made sure of yet
            assert not registered.wait(0.2)
            assert server.requests == ["POST /register"]  # type: ignore[attr-defined]
        finally:
            os.kill(ending, signal.SIGKILL)
            os.waitpid(ending, 0)

        assert registered.wait(0.5)
        assert server.requests == ["POST /register", "GET /health", "POST /register"]  # type: ignore[attr-defined]


class _DroppingOnce(_RefusingOnce):
    """
    A manager that closes the connection of the first registration unanswered, as an end that closes the server resets a
    connection it had not yet accepted, then holds the next registration and answers /health.
    """

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers["Content-Length"]))
        if self.server.requests.count("POST /register") == 0:  # type: ignore[attr-defined]
            self.server.requests.append(f"{self.command} {self.path}")  # type: ignore[attr-defined]
            self.close_connection = True
        else:
            self._answer(200)


def test_a_registration_whose_connection_breaks_unanswered_is_made_once_more_with_a_manager_made_to_run(
    monkeypatch: pytest.MonkeyPatch,
    instance_port: int,
) -> None:
    with _stand_in_manager(_DroppingOnce, requests=[]) as server:
        monkeypatch.setattr(SerenaDashboardTrayManager, "PORT", server.server_port)

        SerenaDashboardTrayManager.register_instance(port=instance_port, dashboard_url="u", project=None, started_at="t")

        assert server.requests == ["POST /register", "GET /health", "POST /register"]  # type: ignore[attr-defined]


class _RefusingUnreadably(_RefusingOnce):
    """A server on the manager's port that refuses the first registration with a 503 whose body names no pid."""

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers["Content-Length"]))
        self._answer(503 if self.server.requests.count("POST /register") == 0 else 200, b"unavailable")  # type: ignore[attr-defined]


def test_a_registration_refused_without_a_pid_is_made_once_more_with_a_manager_made_to_run(
    monkeypatch: pytest.MonkeyPatch, instance_port: int
) -> None:
    with _stand_in_manager(_RefusingUnreadably, requests=[]) as server:
        monkeypatch.setattr(SerenaDashboardTrayManager, "PORT", server.server_port)

        SerenaDashboardTrayManager.register_instance(port=instance_port, dashboard_url="u", project=None, started_at="t")

        assert server.requests == ["POST /register", "GET /health", "POST /register"]  # type: ignore[attr-defined]


class _Failing(_RefusingOnce):
    """A manager that answers every registration with an error other than the refusal of one that ends."""

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers["Content-Length"]))
        self._answer(500)


def test_a_registration_a_manager_fails_with_another_error_is_not_made_again(monkeypatch: pytest.MonkeyPatch, instance_port: int) -> None:
    with _stand_in_manager(_Failing, requests=[]) as server:
        monkeypatch.setattr(SerenaDashboardTrayManager, "PORT", server.server_port)

        SerenaDashboardTrayManager.register_instance(port=instance_port, dashboard_url="u", project=None, started_at="t")

        assert server.requests == ["POST /register"]  # type: ignore[attr-defined]


@pytest.mark.skipif(not hasattr(os, "posix_spawn"), reason="the test starts its child with os.posix_spawn")
def test_a_registration_refused_by_a_manager_already_gone_is_made_once_more_at_once(
    monkeypatch: pytest.MonkeyPatch, instance_port: int
) -> None:
    gone = os.posix_spawn("/usr/bin/true", ["/usr/bin/true"], os.environ)
    os.waitpid(gone, 0)
    with _stand_in_manager(_RefusingOnce, requests=[], ending=gone, start="1.000000") as server:
        monkeypatch.setattr(SerenaDashboardTrayManager, "PORT", server.server_port)

        SerenaDashboardTrayManager.register_instance(port=instance_port, dashboard_url="u", project=None, started_at="t")

        assert server.requests == ["POST /register", "GET /health", "POST /register"]  # type: ignore[attr-defined]


@pytest.mark.skipif(not hasattr(os, "posix_spawn"), reason="the test starts its child with os.posix_spawn")
def test_a_registration_refused_by_a_manager_whose_pid_the_kernel_gave_another_process_is_made_once_more_at_once(
    monkeypatch: pytest.MonkeyPatch,
    instance_port: int,
) -> None:
    other = os.posix_spawn("/bin/sleep", ["/bin/sleep", "3600"], os.environ)
    # a running process holds the refusing manager's pid, but its start time is not the manager's
    with _stand_in_manager(_RefusingOnce, requests=[], ending=other, start="1.000000") as server:
        monkeypatch.setattr(SerenaDashboardTrayManager, "PORT", server.server_port)
        registered = threading.Event()
        register = lambda: SerenaDashboardTrayManager.register_instance(port=instance_port, dashboard_url="u", project=None, started_at="t")
        threading.Thread(target=lambda: (register(), registered.set()), daemon=True).start()
        try:
            assert registered.wait(0.5)
            assert server.requests == ["POST /register", "GET /health", "POST /register"]  # type: ignore[attr-defined]
        finally:
            os.kill(other, signal.SIGKILL)
            os.waitpid(other, 0)


class _HoldingAs(_RefusingOnce):
    """
    A manager that holds every registration, answering the n-th as the manager the n-th pid of the server's ``managers``
    names (the last for any later one), with its start time, recording the project it names in the server's ``projects`` and releasing the server's ``registered`` semaphore,
    and answers /health and /unregister.
    """

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/register":
            self.server.projects.append(body["project"])  # type: ignore[attr-defined]
        managers: list[int] = self.server.managers  # type: ignore[attr-defined]
        manager = managers[min(len(self.server.projects), len(managers)) - 1]  # type: ignore[attr-defined]
        answer = {"status": "registered", "pid": manager, "start": supervise.start_time(manager)}
        self._answer(200, json.dumps(answer).encode())
        if self.path == "/register":
            self.server.registered.release()  # type: ignore[attr-defined]


@pytest.mark.skipif(not hasattr(os, "posix_spawn"), reason="the test starts its child with os.posix_spawn")
def test_a_registration_whose_manager_exits_is_made_again_as_last_stated(monkeypatch: pytest.MonkeyPatch, instance_port: int) -> None:
    managers = [os.posix_spawn("/bin/sleep", ["/bin/sleep", "3600"], os.environ) for _ in range(2)]
    state = {"requests": [], "projects": [], "registered": threading.Semaphore(0)}
    with _stand_in_manager(_HoldingAs, **state, managers=managers) as server:
        monkeypatch.setattr(SerenaDashboardTrayManager, "PORT", server.server_port)
        try:
            SerenaDashboardTrayManager.register_instance(port=instance_port, dashboard_url="u", project=None, started_at="t")
            SerenaDashboardTrayManager.update_project(instance_port, "p")
            os.kill(managers[0], signal.SIGKILL)

            # the second registration is held by the second manager
            assert server.registered.acquire(timeout=0.5)  # type: ignore[attr-defined]
            assert server.registered.acquire(timeout=0.5)  # type: ignore[attr-defined]
            assert server.requests == ["POST /register", "POST /update_project", "POST /register"]  # type: ignore[attr-defined]
            assert server.projects == [None, "p"]  # type: ignore[attr-defined]
        finally:
            SerenaDashboardTrayManager.unregister_instance(instance_port)
            for manager in managers:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(manager, signal.SIGKILL)
                os.waitpid(manager, 0)


@pytest.mark.skipif(not hasattr(os, "posix_spawn"), reason="the test starts its child with os.posix_spawn")
def test_an_unregistered_instance_whose_manager_exits_is_not_registered_again(monkeypatch: pytest.MonkeyPatch, instance_port: int) -> None:
    manager = os.posix_spawn("/bin/sleep", ["/bin/sleep", "3600"], os.environ)
    state = {"requests": [], "projects": [], "registered": threading.Semaphore(0)}
    with _stand_in_manager(_HoldingAs, **state, managers=[manager]) as server:
        monkeypatch.setattr(SerenaDashboardTrayManager, "PORT", server.server_port)
        try:
            SerenaDashboardTrayManager.register_instance(port=instance_port, dashboard_url="u", project=None, started_at="t")
            SerenaDashboardTrayManager.unregister_instance(instance_port)
        finally:
            os.kill(manager, signal.SIGKILL)
            os.waitpid(manager, 0)

        assert server.registered.acquire(timeout=0.5)  # type: ignore[attr-defined]
        assert not server.registered.acquire(timeout=0.3)  # type: ignore[attr-defined]
        assert server.requests == ["POST /register", "POST /unregister"]  # type: ignore[attr-defined]


class _RefusingAlways(_RefusingOnce):
    """A server on the manager's port that refuses every registration with a 503 whose body names no pid."""

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers["Content-Length"]))
        self._answer(503, b"unavailable")


def test_a_registration_refused_once_more_is_warned_of_and_not_made_again(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, instance_port: int
) -> None:
    with _stand_in_manager(_RefusingAlways, requests=[]) as server:
        monkeypatch.setattr(SerenaDashboardTrayManager, "PORT", server.server_port)

        SerenaDashboardTrayManager.register_instance(port=instance_port, dashboard_url="u", project=None, started_at="t")
        SerenaDashboardTrayManager.unregister_instance(instance_port)

        assert server.requests == ["POST /register", "GET /health", "POST /register", "POST /unregister"]  # type: ignore[attr-defined]
        assert f"refused the instance on port {instance_port} once more" in caplog.text


@pytest.mark.skipif(sys.platform != "darwin", reason="a status item image is an AppKit NSImage")
def test_the_status_item_image_is_the_tray_image_at_the_status_bar_thickness() -> None:
    image = status_item_image(Path(SERENA_DASHBOARD_DIR) / "serena-icon-tray-mac.png", 22.0)

    assert (image.size().width, image.size().height) == (22.0, 22.0)

"""
The bridge process: :mod:`solidlsp.structural.bridge_process` against the real brain-supervise program, named by
BRAIN_SUPERVISE, with a stand-in bridge that speaks the frame protocol every real bridge speaks. A bridge outlives the
instance that started it, which is what each ``_Instance`` here exists to show.
"""

import gc
import json
import os
import signal
import struct
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import psutil
import pytest

from solidlsp.structural import bridge_process
from solidlsp.structural.bridge_process import BridgesLeftToSessions, BridgeState, BridgeStates, StructuralBridge
from solidlsp.structural.errors import ParseError
from solidlsp.util import supervise
from solidlsp.util.supervise.service import SERVICE, RecordService
from test.solidlsp.util.supervise_routes.support import (
    NOTING_STARTS,
    STARTS_ENV,
    noted_starts_killed_with_test,
    pid_ended_with_test,
    starts_killed_with_test,
    states_left_at_forget,
)

pytestmark = pytest.mark.skipif(not os.environ.get(supervise.PROGRAM_ENV), reason="BRAIN_SUPERVISE names no program")

_STAND_IN = textwrap.dedent(
    """
    import json, os, signal, struct, sys, time

    def on_term(*_):
        with open(sys.argv[1], "w") as marker:
            marker.write("terminated")
        sys.exit(0)

    signal.signal(signal.SIGTERM, on_term)
    while True:
        prefix = os.read(0, 4)
        if len(prefix) < 4:
            break
        (length,) = struct.unpack("<I", prefix)
        body = b""
        while len(body) < length:
            chunk = os.read(0, length - len(body))
            if not chunk:
                sys.exit(1)
            body += chunk
        request = json.loads(body)
        op = request["op"]
        if op == "echo":
            response = {"value": request["value"], "pid": os.getpid()}
        elif op == "slow":
            time.sleep(request["seconds"])
            response = {"value": "slow answer", "pid": os.getpid()}
        elif op == "die":
            sys.exit(3)
        else:
            response = {"error": {"kind": "unknown_op", "message": "unknown op: " + op}}
        encoded = json.dumps(response).encode()
        os.write(1, struct.pack("<I", len(encoded)) + encoded)
    """
)

_INSTANCE = NOTING_STARTS + textwrap.dedent(
    """
    import json, sys, threading, time
    from solidlsp.structural.bridge_process import StructuralBridge

    bridges = [StructuralBridge(sys.argv[1:], "stand-in") for _ in range(int(sys.stdin.readline()))]
    for bridge in bridges:
        print(bridge.call("echo", value="first")["pid"], flush=True)
    for line in sys.stdin:
        command = json.loads(line)
        if command["do"] == "slow":
            threading.Thread(target=bridges[0].call, args=("slow",), kwargs={"seconds": command["seconds"]}, daemon=True).start()
            time.sleep(0.2)
        elif command["do"] == "torn":
            bridges[0]._process.stdin.write(b"\\xff\\xff\\x00\\x00partial")
            bridges[0]._process.stdin.flush()
        print("done", flush=True)
    """
)


_FINALIZING_INSTANCE = textwrap.dedent(
    """
    import sys
    from solidlsp.structural.bridge_process import StructuralBridge

    class ClosesAtFinalization:
        def __init__(self, bridge):
            self.bridge = bridge

        def __del__(self):
            if sys.is_finalizing():
                self.bridge.close()

    bridge = StructuralBridge(sys.argv[1:], "stand-in")
    print(bridge.call("echo", value="first")["pid"], flush=True)
    closer = ClosesAtFinalization(bridge)
    del bridge
    """
)
"""An instance whose bridge is closed by a finalizer that runs during the interpreter's finalization."""


class _Instance:
    """A serena instance of its own, in a process group of its own so that the group can be killed as serena's is."""

    def __init__(self, request: pytest.FixtureRequest, command: list[str], bridges: int = 1) -> None:
        """The instance, and its bridges by the root's notes of them, are ended after the test whatever it left running."""
        self._process = subprocess.Popen(
            [sys.executable, "-c", _INSTANCE, *command],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        pid_ended_with_test(request, self._process.pid)
        assert self._process.stdin is not None and self._process.stdout is not None
        self._process.stdin.write(f"{bridges}\n")
        self._process.stdin.flush()
        self.pids = [int(self._process.stdout.readline()) for _ in range(bridges)]

    def tell(self, **command: object) -> None:
        assert self._process.stdin is not None and self._process.stdout is not None
        self._process.stdin.write(json.dumps(command) + "\n")
        self._process.stdin.flush()
        assert self._process.stdout.readline() == "done\n"

    def kill(self) -> None:
        os.killpg(self._process.pid, signal.SIGKILL)
        self._process.wait()


@pytest.fixture(autouse=True)
def root(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The records' root; each process the test starts is ended after it whatever it left running."""
    monkeypatch.setenv(supervise.ROOT_ENV, str(tmp_path))
    monkeypatch.setenv(STARTS_ENV, str(noted_starts_killed_with_test(request, tmp_path / "starts")))
    starts_killed_with_test(request, monkeypatch)
    return tmp_path


@pytest.fixture
def marker(tmp_path: Path) -> Path:
    return tmp_path / "terminated"


@pytest.fixture
def command(tmp_path: Path, marker: Path) -> list[str]:
    """The stand-in's command."""
    script = tmp_path / "stand_in.py"
    script.write_text(_STAND_IN)
    return [sys.executable, str(script), str(marker)]


def _running(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def _await_end(pid: int) -> None:
    deadline = time.monotonic() + 10
    while _running(pid):
        assert time.monotonic() < deadline, f"process {pid} is still running"
        time.sleep(0.01)


def test_close_ends_the_bridges_owner_thread_and_a_second_close_does_nothing(command: list[str]) -> None:
    # owner_end_events_and_registry_rulings: StructuralBridge.close retires its serial owner
    bridge = StructuralBridge(command, "stand-in")
    owner = bridge._serial.run(threading.current_thread)  # the bridge's private owner, whose end is under test

    bridge.close()
    bridge.close()

    owner.join(5.0)
    assert not owner.is_alive()


def test_a_released_bridge_keeps_running_and_a_second_release_and_a_close_stop_nothing(command: list[str], marker: Path) -> None:
    bridge = StructuralBridge(command, "stand-in")
    pid = bridge.call("echo", value="one")["pid"]

    bridge.release()
    bridge.release()
    bridge.close()

    assert _running(pid)
    assert not marker.exists()


def test_a_bridge_closed_during_the_interpreters_finalization_is_stopped(
    request: pytest.FixtureRequest, command: list[str], marker: Path
) -> None:
    instance = subprocess.run(
        [sys.executable, "-c", _FINALIZING_INSTANCE, *command], capture_output=True, text=True, timeout=10, check=False
    )
    # noting its starts would change what its finalization runs, so its bridge is ended by the pid it reports
    pid = pid_ended_with_test(request, int(instance.stdout.split()[0]))

    assert instance.returncode == 0, instance.stderr
    assert marker.read_text() == "terminated", instance.stderr
    _await_end(pid)


def test_a_call_is_answered_and_its_bridge_is_started_once(command: list[str]) -> None:
    bridge = StructuralBridge(command, "stand-in")

    first = bridge.call("echo", value="one")
    second = bridge.call("echo", value="two")

    assert first["value"] == "one"
    assert second["value"] == "two"
    assert first["pid"] == second["pid"]
    bridge.close()


def test_a_started_bridge_is_held_by_this_instance_through_its_spec_alone(command: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    # the spec names the holder as the bridge starts, so no hold of its row follows
    holds: list[tuple] = []
    monkeypatch.setattr(RecordService, "hold", lambda self, *asked: holds.append(asked))
    bridge = StructuralBridge(command, "stand-in")
    try:
        bridge.call("echo", value="one")
        assert bridge._state is not None
        named = SERVICE.show(bridge._state.record)
    finally:
        bridge.close()

    assert (named["holder_pid"], named["holder_start"]) == (os.getpid(), supervise.own_start_time())
    assert holds == []


def test_a_close_removes_the_bridge_s_state_before_its_row_is_forgotten(command: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    forgets = states_left_at_forget(monkeypatch, lambda: bool(BridgeStates(command).paths()))
    bridge = StructuralBridge(command, "stand-in")
    bridge.call("echo", value="one")

    bridge.close()

    assert forgets == [False]


def test_close_stops_the_bridge_by_its_terminate_signal_and_leaves_nothing_behind(command: list[str], marker: Path, root: Path) -> None:
    bridge = StructuralBridge(command, "stand-in")
    pid = bridge.call("echo", value="one")["pid"]

    bridge.close()

    assert marker.read_text() == "terminated"
    assert not _running(pid)
    assert list((root / supervise.OWNER / "bridge").rglob("*.json")) == []
    assert list((root / supervise.OWNER / "process").glob("*")) == []


def test_a_bridge_that_ended_is_replaced_at_the_next_call(command: list[str]) -> None:
    bridge = StructuralBridge(command, "stand-in")
    first = bridge.call("echo", value="one")["pid"]

    with pytest.raises(ParseError):
        bridge.call("die")
    second = bridge.call("echo", value="two")["pid"]

    assert second != first
    bridge.close()


def test_a_bridge_outlives_a_kill_of_its_instance_and_the_next_instance_adopts_it(
    request: pytest.FixtureRequest, command: list[str]
) -> None:
    instance = _Instance(request, command)
    pid = instance.pids[0]
    instance.kill()
    assert _running(pid)

    bridge = StructuralBridge(command, "stand-in")

    assert bridge.call("echo", value="after")["pid"] == pid
    bridge.close()


def test_the_answer_to_a_request_in_flight_at_the_kill_is_not_taken_for_the_next_answer(
    request: pytest.FixtureRequest, command: list[str]
) -> None:
    instance = _Instance(request, command)
    instance.tell(do="slow", seconds=0.6)
    instance.kill()

    bridge = StructuralBridge(command, "stand-in")

    assert bridge.call("echo", value="mine")["value"] == "mine"
    bridge.close()


def test_each_of_several_bridges_of_one_command_is_adopted_once(request: pytest.FixtureRequest, command: list[str]) -> None:
    instance = _Instance(request, command, bridges=2)
    instance.kill()

    bridges = [StructuralBridge(command, "stand-in") for _ in range(3)]
    pids = [bridge.call("echo", value="after")["pid"] for bridge in bridges]

    assert set(pids[:2]) == set(instance.pids)
    assert pids[2] not in instance.pids
    for bridge in bridges:
        bridge.close()


def test_a_bridge_held_by_a_live_instance_is_not_adopted(request: pytest.FixtureRequest, command: list[str]) -> None:
    instance = _Instance(request, command)

    bridge = StructuralBridge(command, "stand-in")

    assert bridge.call("echo", value="mine")["pid"] != instance.pids[0]
    assert _running(instance.pids[0])
    bridge.close()
    instance.kill()


def test_a_bridge_a_request_left_half_written_is_stopped_and_replaced(
    request: pytest.FixtureRequest, command: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    instance = _Instance(request, command)
    instance.tell(do="torn")
    pid = instance.pids[0]
    instance.kill()
    monkeypatch.setattr(bridge_process, "_ADOPTION_SECONDS", 0.5)

    bridge = StructuralBridge(command, "stand-in")

    assert bridge.call("echo", value="mine")["pid"] != pid
    _await_end(pid)
    bridge.close()


def test_a_bridge_that_ended_while_no_instance_ran_leaves_nothing_to_adopt(
    request: pytest.FixtureRequest, command: list[str], root: Path
) -> None:
    instance = _Instance(request, command)
    pid = instance.pids[0]
    instance.kill()
    os.kill(pid, signal.SIGKILL)
    _await_end(pid)

    bridge = StructuralBridge(command, "stand-in")

    assert bridge.call("echo", value="mine")["pid"] != pid
    assert len(list((root / supervise.OWNER / "bridge").rglob("*.json"))) == 1
    bridge.close()


class _RivalClaimsFirst(supervise.Processes):
    """
    The kernel's reports of processes, where reading the start time of the ended instance a state names lets a rival
    instance claim the state first, once; every other process is as it is.
    """

    def __init__(self, command: list[str], ended_instance: int) -> None:
        super().__init__()
        self._command = command
        self._ended_instance = ended_instance
        self.rival: list[BridgeState | None] = []
        """what the rival claimed, once it has tried."""

    def start_time(self, pid: int) -> str | None:
        if pid != self._ended_instance:
            return supervise.PROCESSES.start_time(pid)
        if not self.rival:
            self.rival.append(None)
            self.rival[0] = BridgeStates(self._command).claim()
        return ""


def test_of_two_instances_reaching_one_state_file_one_claims_it(command: list[str], tmp_path: Path) -> None:
    # the rival claims between this instance reading the state and claiming it
    processes = _RivalClaimsFirst(command, 1)
    states = BridgeStates(command, processes)
    states.save(BridgeState(record=str(tmp_path / "20261031T000000-a.json"), instance_pid=1, instance_start="1.000000"))
    rival = processes.rival

    mine = states.claim()

    assert rival[0] is not None
    assert mine is None


def test_a_bridge_left_unclosed_is_released_as_its_process_ends_and_a_closed_one_is_not(
    command: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    released: list[str] = []
    release = StructuralBridge.release

    def recording_release(bridge: StructuralBridge) -> None:
        released.append(bridge._language_key)
        release(bridge)

    monkeypatch.setattr(StructuralBridge, "release", recording_release)
    StructuralBridge(command, "dropped")
    # collection is no end event: the bridge nothing references any more is still the process's to release
    gc.collect()
    StructuralBridge(command, "closed").close()

    StructuralBridge.release_every()

    assert "dropped" in released
    assert "closed" not in released


def test_the_frame_format_is_a_little_endian_length_and_the_body() -> None:
    # the bridges in src/solidlsp/structural/backends read and write exactly this
    assert bridge_process.frame(b"abc") == struct.pack("<I", 3) + b"abc"


def test_an_end_of_a_session_raises_what_reading_the_bridge_states_left_to_sessions_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    def unreadable() -> list[BridgeStates]:
        raise PermissionError("the restart root is unreadable")

    monkeypatch.setattr(BridgeStates, "everywhere", staticmethod(unreadable))
    left = BridgesLeftToSessions(lambda session: [session])

    with pytest.raises(PermissionError, match="unreadable"):
        left.stop_of("session-a")

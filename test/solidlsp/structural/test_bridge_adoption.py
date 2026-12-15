"""
A bridge an ended instance held is taken over by its state (pg://brain/daemon/restart/readoption): the instance named by
a pid the kernel gave another process holds nothing, every live bridge is owned from the moment serena starts, and the
consumed prefix of a bridge's stdout is freed without moving the frame boundary a next instance reads on from. The bridge
is a stand-in speaking the frame protocol every real bridge speaks; each first instance is a process of its own, killed
with its whole group as serena is.
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import textwrap
import time
from collections.abc import Iterator
from pathlib import Path
from secrets import token_hex

import pytest

from solidlsp.structural.bridge_process import BridgeStates, StructuralBridge
from solidlsp.util import supervise
from solidlsp.util.supervise.service import SERVICE
from test.conftest import SCRATCH_ROOT
from test.solidlsp.util.supervise_routes.support import (
    NOTING_STARTS,
    STARTS_ENV,
    has_row,
    noted_starts_killed_with_test,
    pid_ended_with_test,
    starts_killed_with_test,
)

pytestmark = pytest.mark.skipif(not os.environ.get(supervise.PROGRAM_ENV), reason="BRAIN_SUPERVISE names no program")

SCRATCH = SCRATCH_ROOT
"""The directory under which each test here keeps its files, never a system temp directory."""

_DEADLINE_SECONDS = 60.0

_STAND_IN = textwrap.dedent(
    """
    import json, os, struct, sys
    while True:
        prefix = os.read(0, 4)
        if len(prefix) < 4:
            break
        (length,) = struct.unpack("<I", prefix)
        body = b""
        while len(body) < length:
            body += os.read(0, length - len(body))
        request = json.loads(body)
        if request["op"] == "echo":
            response = {"value": request["value"], "pid": os.getpid()}
        else:
            response = {"error": {"kind": "unknown_op", "message": "unknown op: " + request["op"]}}
        encoded = json.dumps(response).encode()
        os.write(1, struct.pack("<I", len(encoded)) + encoded)
    """
)

_INSTANCE = NOTING_STARTS + textwrap.dedent(
    """
    import sys, time
    from solidlsp.structural.bridge_process import StructuralBridge
    bridge = StructuralBridge(sys.argv[2:], "stand-in", "session-a")
    for _ in range(int(sys.argv[1])):
        bridge.call("echo", value="x" * 65536)
    print(bridge.call("echo", value="first")["pid"], flush=True)
    time.sleep(300)
    """
)


@pytest.fixture
def scratch(request: pytest.FixtureRequest) -> Iterator[Path]:
    directory = SCRATCH / f"{request.node.name[:48]}-{token_hex(4)}"
    directory.mkdir(parents=True)
    yield directory
    shutil.rmtree(directory, ignore_errors=True)


@pytest.fixture
def root(request: pytest.FixtureRequest, scratch: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The instances' root; each process the test starts is ended after it whatever it left running."""
    directory = scratch / "restart"
    monkeypatch.setenv(supervise.ROOT_ENV, str(directory))
    monkeypatch.setenv(STARTS_ENV, str(noted_starts_killed_with_test(request, scratch / "starts")))
    starts_killed_with_test(request, monkeypatch)
    return directory


@pytest.fixture
def command(scratch: Path) -> list[str]:
    script = scratch / "stand_in.py"
    script.write_text(_STAND_IN)
    return [sys.executable, str(script)]


def _first_instance(request: pytest.FixtureRequest, root: Path, command: list[str], large_calls: int = 0) -> int:
    """
    Runs a first instance whose bridge answers its calls, and kills its whole group; the instance, and the bridge by the
    root's notes of it, are ended after the test whatever it left running.

    :return: the bridge's pid.
    """
    instance = subprocess.Popen(
        [sys.executable, "-c", _INSTANCE, str(large_calls), *command],
        env={**os.environ, supervise.ROOT_ENV: str(root)},
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    pid_ended_with_test(request, instance.pid)
    assert instance.stdout is not None
    pid = int(instance.stdout.readline())
    os.killpg(instance.pid, signal.SIGKILL)
    instance.wait()
    return pid


def _state_files() -> list[Path]:
    return sorted(BridgeStates.kind_directory().rglob("*.json"))


def _await(condition: object, what: str) -> None:
    deadline = time.monotonic() + _DEADLINE_SECONDS
    while not condition():  # type: ignore[operator]
        assert time.monotonic() < deadline, what
        time.sleep(0.01)


def test_a_bridge_whose_instance_pid_the_kernel_gave_another_process_is_adopted(
    request: pytest.FixtureRequest, root: Path, command: list[str]
) -> None:
    pid = _first_instance(request, root, command)

    # the ended instance's pid, now a live process's that started at another time
    [path] = _state_files()
    path.write_text(json.dumps({**json.loads(path.read_text()), "instance_pid": os.getppid()}))
    bridge = StructuralBridge(command, "stand-in", "session-a")

    assert bridge.call("echo", value="after")["pid"] == pid
    bridge.close()


def test_every_live_bridge_is_owned_from_startup_and_its_first_use_attaches_to_it(
    request: pytest.FixtureRequest, root: Path, command: list[str]
) -> None:
    pid = _first_instance(request, root, command)
    [path] = _state_files()

    BridgeStates.hold_everywhere()
    # the take-over renamed the state file to a name that says this instance holds it
    [path] = _state_files()
    owner = json.loads(path.read_text())["instance_pid"]
    bridge = StructuralBridge(command, "stand-in", "session-a")

    assert owner == os.getpid()
    assert bridge.call("echo", value="after")["pid"] == pid
    bridge.close()


def test_a_bridge_whose_record_is_gone_is_replaced(request: pytest.FixtureRequest, root: Path, command: list[str]) -> None:
    pid = _first_instance(request, root, command)
    [path] = _state_files()
    record = Path(json.loads(path.read_text())["record"])
    BridgeStates.hold_everywhere()

    # the row of the held bridge's record goes, so its take-over finds no record to adopt
    SERVICE.forget(record)
    bridge = StructuralBridge(command, "stand-in", "session-a")
    request.addfinalizer(bridge.close)

    assert bridge.call("echo", value="after")["pid"] != pid


def test_a_bridge_held_since_startup_that_ends_unused_has_its_outcome_consumed(
    request: pytest.FixtureRequest, root: Path, command: list[str]
) -> None:
    pid = _first_instance(request, root, command)
    [path] = _state_files()
    record = Path(json.loads(path.read_text())["record"])
    BridgeStates.hold_everywhere()

    os.kill(pid, signal.SIGKILL)

    _await(lambda: not path.exists() and not has_row(record), "the ended bridge's state and record were not consumed")


def test_the_consumed_prefix_of_a_bridges_stdout_is_freed_and_a_next_instance_reads_on_from_a_frame_boundary(
    request: pytest.FixtureRequest, root: Path, command: list[str]
) -> None:
    pid = _first_instance(request, root, command, large_calls=40)
    [path] = _state_files()
    state = json.loads(path.read_text())
    with supervise.Record.load(Path(state["record"])) as record:
        stdout = Path(record.stdout)

    status = os.stat(stdout)
    assert state["stdout_offset"] > 1 << 20
    assert status.st_blocks * 512 < status.st_size - (1 << 20)

    bridge = StructuralBridge(command, "stand-in", "session-a")
    answer = bridge.call("echo", value="mine")
    assert (answer["value"], answer["pid"]) == ("mine", pid)
    bridge.close()

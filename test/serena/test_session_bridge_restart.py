"""
The structural bridges a restart of serena leaves running each serve the session they were started for
(pg://serena/resource/bridge/release): the next instance leaves each running (pg://brain/daemon/restart/survival), gives it
back to that session alone and stops it at that session's end, whether the session ended while no instance ran or ends
since. The bridges are stand-ins speaking the frame protocol every real bridge speaks, started by an instance in a process
of its own that is killed as serena is.
"""

import contextlib
import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from secrets import token_hex

import psutil
import pytest

from serena.agent import SerenaAgent
from serena.call_journal import CallJournal
from serena.config.serena_config import SerenaConfig, SerenaPaths
from serena.util.claude_session_processes import ClaudeProcess, ClaudeSessionProcesses
from solidlsp.structural.bridge_process import StructuralBridge
from solidlsp.util import supervise
from test.serena.ends import agent_shut_down_with_test, end_with_test
from test.solidlsp.util.supervise_routes.support import (
    NOTING_STARTS,
    STARTS_ENV,
    noted_starts_killed_with_test,
    pid_ended_with_test,
    starts_killed_with_test,
)

pytestmark = pytest.mark.skipif(not os.environ.get(supervise.PROGRAM_ENV), reason="BRAIN_SUPERVISE names no program")

_STAND_IN = textwrap.dedent(
    """
    import json, os, struct
    while True:
        (length,) = struct.unpack("<I", os.read(0, 4))
        body = b""
        while len(body) < length:
            body += os.read(0, length - len(body))
        encoded = json.dumps({"op": json.loads(body)["op"], "pid": os.getpid()}).encode()
        os.write(1, struct.pack("<I", len(encoded)) + encoded)
    """
)

_INSTANCE = NOTING_STARTS + textwrap.dedent(
    """
    import sys, time
    from solidlsp.structural.bridge_process import StructuralBridge
    bridges = [StructuralBridge(sys.argv[1:3], "stand-in", session or None) for session in sys.argv[3:]]
    for bridge in bridges:
        print(bridge.call("pid")["pid"], flush=True)
    time.sleep(300)
    """
)
"""An instance that starts a bridge for each session it is given, an empty one for no session, and prints their pids."""


@pytest.fixture
def command(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The stand-in's command, under a restart root of the test's own; each process the test starts ends with it."""
    monkeypatch.setenv(supervise.ROOT_ENV, str(tmp_path / "restart"))
    monkeypatch.setenv(STARTS_ENV, str(noted_starts_killed_with_test(request, tmp_path / "starts")))
    starts_killed_with_test(request, monkeypatch)
    script = tmp_path / "stand_in.py"
    script.write_text(_STAND_IN)
    return [sys.executable, str(script)]


def _bridges_of_an_ended_instance(request: pytest.FixtureRequest, command: list[str], sessions: list[str]) -> dict[str, int]:
    """:return: by session, the pid of the bridge an instance, killed since with its whole group, started for it."""
    instance = subprocess.Popen(
        [sys.executable, "-c", _INSTANCE, *command, *sessions], stdout=subprocess.PIPE, text=True, start_new_session=True
    )
    pid_ended_with_test(request, instance.pid)
    assert instance.stdout is not None
    pids = {session: int(instance.stdout.readline()) for session in sessions}
    os.killpg(instance.pid, signal.SIGKILL)
    instance.wait()
    return pids


def _running(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def _await_end(pid: int) -> None:
    with contextlib.suppress(psutil.NoSuchProcess):
        supervise.await_exit(psutil.Process(pid))


def _next_instance() -> SerenaAgent:
    """:return: the instance started after the one that left the bridges, its construction alone done."""
    return agent_shut_down_with_test(SerenaAgent(serena_config=SerenaConfig(gui_log_window=False, web_dashboard=False)))


def _take_over(instance: SerenaAgent) -> None:
    """Has the instance take over every process the ended one left, as it does when it starts."""
    journal = CallJournal()
    end_with_test(journal.close)
    instance.adopt_processes(journal).join()


def _first_use(command: list[str], session: str | None) -> int:
    """:return: the pid of the bridge a first use by the session is answered by, the bridge then closed."""
    bridge = StructuralBridge(command, "stand-in", session)
    try:
        return bridge.call("pid")["pid"]
    finally:
        bridge.close()


def test_a_restart_leaves_every_bridge_running_and_gives_each_back_to_its_session(
    request: pytest.FixtureRequest, command: list[str]
) -> None:
    """No session here has a durable record, and one bridge is of no session: a restart takes neither for an end."""
    session, nameless = f"live-{token_hex(4)}", ""
    pids = _bridges_of_an_ended_instance(request, command, [session, nameless])

    _take_over(_next_instance())

    assert all(_running(pid) for pid in pids.values())
    assert _first_use(command, f"other-{session}") not in pids.values()
    assert _first_use(command, session) == pids[session]
    assert _first_use(command, None) == pids[nameless]


@pytest.mark.parametrize("taken_over_first", [True, False])
def test_the_end_of_a_session_stops_the_bridges_a_restart_left_to_it_and_no_other(
    request: pytest.FixtureRequest, command: list[str], taken_over_first: bool
) -> None:
    """Either kind of end stops them, a subagent's with its Claude Code session's, also when it arrives before the take-over."""
    tag = token_hex(4)
    forwarded, subagent, live = f"forwarded-{tag}", f"session/{tag}/agent/a1", f"live-{tag}"
    pids = _bridges_of_an_ended_instance(request, command, [forwarded, subagent, live])
    instance = _next_instance()
    if taken_over_first:
        _take_over(instance)

    instance.evict_forwarded_session(forwarded)
    instance.evict_claude_session(tag)

    _await_end(pids[forwarded])
    _await_end(pids[subagent])
    if not taken_over_first:
        _take_over(instance)
    assert _first_use(command, live) == pids[live]


def test_a_session_whose_process_ended_while_no_instance_ran_has_its_bridge_stopped_by_the_next(
    request: pytest.FixtureRequest, command: list[str]
) -> None:
    tag = token_hex(4)
    pids = _bridges_of_an_ended_instance(request, command, [f"session/{tag}"])
    registrations = ClaudeSessionProcesses(Path(SerenaPaths().explicit_project_roots_dir) / "processes", lambda session_id: None)
    registrations.close()
    with subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE, stderr=subprocess.DEVNULL) as claude:
        start = time.strftime("%a %b %e %H:%M:%S %Y", time.gmtime(psutil.Process(claude.pid).create_time()))
        registrations.register(ClaudeProcess(tag, claude.pid, start))

    _take_over(_next_instance())

    _await_end(pids[f"session/{tag}"])

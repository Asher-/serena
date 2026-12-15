"""
The structural bridges a restart of serena leaves running each serve the session they were started for
(pg://serena/resource/bridge/release): the next instance gives a bridge back to that session alone and stops it at that
session's end, whether the session ended while no instance ran or ends since. The bridges are stand-ins speaking the frame
protocol every real bridge speaks, started by an instance in a process of its own that is killed as serena is.
"""

import contextlib
import functools
import os
import signal
import subprocess
import sys
import textwrap
from pathlib import Path
from secrets import token_hex

import psutil
import pytest

from serena.agent import SerenaAgent
from serena.call_journal import CallJournal
from serena.config.serena_config import SerenaConfig, SerenaPaths
from serena.util.session_project_roots import ExplicitProjectRootStore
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


def test_a_restart_gives_each_bridge_back_to_its_session_and_the_sessions_end_stops_it(
    request: pytest.FixtureRequest, command: list[str], tmp_path: Path
) -> None:
    tag = token_hex(4)
    live, forwarded, ended, nameless = f"live-{tag}", f"forwarded-{tag}", f"ended-{tag}", ""
    # a subagent's session, which ends with the Claude Code session it is of
    subagent = f"session/{tag}/agent/a1"
    pids = _bridges_of_an_ended_instance(request, command, [live, forwarded, subagent, ended, nameless])

    # the sessions live at the restart have their durable records; the one that ended while no instance ran has none
    store = ExplicitProjectRootStore(SerenaPaths().explicit_project_roots_dir, registered=lambda session_id: True)
    for session in (live, forwarded, subagent):
        store.set(session, str(tmp_path))
        end_with_test(functools.partial(store.discard, session))
    agent = agent_shut_down_with_test(SerenaAgent(serena_config=SerenaConfig(gui_log_window=False, web_dashboard=False)))
    journal = CallJournal()
    end_with_test(journal.close)
    agent.adopt_processes(journal).join()

    # the bridge of the session that ended meanwhile and the one that names no session are stopped, the others held
    _await_end(pids[ended])
    _await_end(pids[nameless])
    assert all(_running(pids[session]) for session in (live, forwarded, subagent))

    # the end of a session stops its bridge, by either kind of its end
    agent.evict_forwarded_session(forwarded)
    _await_end(pids[forwarded])
    agent.evict_claude_session(tag)
    _await_end(pids[subagent])

    # another session's first use starts a bridge of its own, and the live session's takes its own back
    other, returned = (StructuralBridge(command, "stand-in", session) for session in (f"other-{tag}", live))
    try:
        assert other.call("pid")["pid"] not in pids.values()
        assert returned.call("pid")["pid"] == pids[live]
    finally:
        other.close()
        returned.close()

"""
A held process: its spec names the serena instance that started it as its holder, and brain-supervise ends its group
once no holder of it has been alive for the holder grace (task://zero_leak_sources.20).
"""

import contextlib
import json
import logging
import os
import signal
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

import solidlsp
from solidlsp.util import supervise
from solidlsp.util.supervise import record as record_module
from solidlsp.util.supervise.service import SERVICE
from test.solidlsp.util.supervise_routes.support import _ExitObserver

_DSN = os.environ.get("STRONGAI_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not os.environ.get(supervise.PROGRAM_ENV) or not _DSN or "/claude_brain" in _DSN,
    reason="BRAIN_SUPERVISE names no program, or STRONGAI_DATABASE_URL names no test database",
)

_GRACE_SECONDS = 3
"""The holder grace the held instance's spec names: serena names none, so a supervisor waits the default 10 min."""

_HOLDING_INSTANCE = textwrap.dedent(
    """
    import json, logging, subprocess, sys, time
    from solidlsp.util import supervise
    from solidlsp.util.supervise.popen import Popen

    grace, ending, kind = int(sys.argv[1]), sys.argv[2], sys.argv[3]
    # the spec serena builds, with the short holder grace the test sets beside the holder it names
    named = Popen._holder
    Popen._holder = lambda self, held: {**named(self, held), "holder_grace": grace * 1_000_000_000}
    if kind == "server":
        from solidlsp.ls_config import LanguageServerId
        from solidlsp.ls_process import ProcessLaunchInfo, StdioLanguageServer
        launch = ProcessLaunchInfo(cmd=json.loads(sys.argv[4]), cwd=sys.argv[5])
        server = StdioLanguageServer(launch, LanguageServerId.PYTHON, lambda _: logging.INFO)
        server.start()
        record = server.process.record
    else:
        record = supervise.Popen(["/bin/sh", "-c", "/bin/sleep 300 & wait"], call_id="", keep=True, held=True).record
    print(record, flush=True)
    if ending == "raised":
        raise RuntimeError("the instance fails")
    if ending == "killed":
        time.sleep(300)
    """
)
"""
An instance that starts a held process, a shell leading a group with a child of its own or a stand-in language server
through serena's StdioLanguageServer, names its record, and then ends as the ending says: by returning, by an uncaught
error, or by running on until the test kills it.
"""

_SERVER = textwrap.dedent(
    """
    import sys, time
    sys.stdin.read()
    """
)
"""A stand-in language server that reads its input to its end, which a held server's FIFO never gives it."""


@pytest.mark.parametrize("held", [True, False])
def test_the_spec_of_a_held_process_names_this_instance_its_holder_and_of_another_none(held: bool) -> None:
    process = supervise.Popen(["/bin/sleep", "300"], call_id="", keep=True, held=held)
    try:
        named = SERVICE.show(process.record)
    finally:
        process.release()

    holder = (os.getpid(), supervise.own_start_time()) if held else (None, None)
    assert (named.get("holder_pid"), named.get("holder_start")) == holder


class _Holds:
    """Holds asked of a record service, each recorded, then refused with the error given, if any."""

    def __init__(self, refusal: OSError | None) -> None:
        self.asked: list[tuple[str, int, str]] = []
        self._refusal = refusal

    def hold(self, record: str, pid: int, start: str) -> None:
        self.asked.append((record, pid, start))
        if self._refusal is not None:
            raise self._refusal


@pytest.mark.parametrize(
    ("refusal", "raised", "logged"),
    [
        (None, None, ""),
        (FileNotFoundError(2, "no row"), None, ""),
        (supervise.NotHeld(1, "no holder in the spec"), None, "names no holder"),
        (OSError(5, "not recorded"), OSError, ""),
    ],
    ids=["named", "no record", "unheld", "refused"],
)
def test_a_holder_is_named_where_its_process_is_watched_and_a_refusal_raised_only_for_a_watched_one(
    refusal: OSError | None, raised: type[BaseException] | None, logged: str, caplog: pytest.LogCaptureFixture
) -> None:
    holds = _Holds(refusal)

    with caplog.at_level(logging.INFO, logger=record_module.__name__), pytest.raises(raised) if raised else contextlib.nullcontext():
        supervise.name_holder_where_watched("/r/o/process/x.json", 7, "1.000000", holds)

    assert holds.asked == [("/r/o/process/x.json", 7, "1.000000")]
    assert logged in " ".join(caplog.messages)


def _record_of_an_ended_instance(root: Path, kind: str, ending: str) -> str:
    """:return: the record of the held process an instance started under the root, once that instance has ended so."""
    environment = {**os.environ, supervise.ROOT_ENV: str(root), "PYTHONPATH": str(Path(solidlsp.__file__).parents[1])}
    server = root / "server.py"
    server.write_text(_SERVER)
    arguments = [str(_GRACE_SECONDS), ending, kind, json.dumps([sys.executable, str(server)]), str(root)]
    instance = subprocess.Popen([sys.executable, "-c", _HOLDING_INSTANCE, *arguments], env=environment, stdout=subprocess.PIPE, text=True)
    assert instance.stdout is not None
    record = instance.stdout.readline().strip()
    if ending == "killed":
        instance.kill()
    assert instance.wait(60) == {"returned": 0, "raised": 1, "killed": -signal.SIGKILL}[ending]
    return record


def _members(group: int) -> list[int]:
    """:return: every process in the process group, as ps lists them."""
    listed = subprocess.run(["ps", "-axo", "pid=,pgid="], capture_output=True, text=True, check=True).stdout.split()
    return [int(pid) for pid, pgid in zip(listed[::2], listed[1::2], strict=True) if int(pgid) == group]


@pytest.mark.parametrize("kind", ["process", "server"])
@pytest.mark.parametrize("ending", ["returned", "raised", "killed"])
def test_a_held_group_leaves_no_process_once_its_holder_has_been_gone_for_the_grace(tmp_path: Path, kind: str, ending: str) -> None:
    record = _record_of_an_ended_instance(tmp_path, kind, ending)
    fields = SERVICE.show(record)
    try:
        if supervise.start_time(fields["supervisor_pid"]):
            supervisor = _ExitObserver(fields["supervisor_pid"])
            assert supervisor.exits_within(_GRACE_SECONDS + 30), "the supervisor never exited"
            supervisor.exited_at()
        # the supervisor sends SIGKILL to what is left of the group 5 s after SIGTERM, and exits after that
        assert SERVICE.show(record).get("ended_at")
        assert _members(fields["pid"]) == []
    finally:
        # what this test started, should the supervisor have left it
        SERVICE.stop(record, signal.SIGKILL)

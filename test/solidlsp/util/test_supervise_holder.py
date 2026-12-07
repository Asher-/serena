"""
A held process: its spec names the serena instance that started it as its holder, and brain-supervise ends its group
once no holder of it has been alive for the holder grace (task://zero_leak_sources.20).
"""

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

import solidlsp
from solidlsp.util import supervise
from solidlsp.util.supervise.service import SERVICE
from test.solidlsp.util.supervise_routes.support import _ExitObserver, kill_unended

_DSN = os.environ.get("STRONGAI_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not os.environ.get(supervise.PROGRAM_ENV) or not _DSN or "/claude_brain" in _DSN,
    reason="BRAIN_SUPERVISE names no program, or STRONGAI_DATABASE_URL names no test database",
)

_GRACE_SECONDS = 3
"""The holder grace the held instance's spec names: serena names none, so a supervisor waits the default 10 min."""

_HOLDING_INSTANCE = textwrap.dedent(
    """
    import subprocess, sys
    from solidlsp.util import supervise
    from solidlsp.util.supervise.popen import Popen

    # the spec serena builds, with the short holder grace the test sets beside the holder it names
    named = Popen._holder
    Popen._holder = lambda self, held: {**named(self, held), "holder_grace": int(sys.argv[1]) * 1_000_000_000}
    process = supervise.Popen(["/bin/sh", "-c", "/bin/sleep 300 & echo $!; wait"], stdout=subprocess.PIPE, call_id="", keep=True, held=True)
    print(process.record, int(process.stdout.readline()), flush=True)
    """
)
"""An instance that starts a held process whose shell leads a group with a child of its own, names both, and exits."""


@pytest.mark.parametrize("held", [True, False])
def test_the_spec_of_a_held_process_names_this_instance_its_holder_and_of_another_none(held: bool) -> None:
    process = supervise.Popen(["/bin/sleep", "300"], call_id="", keep=True, held=held)
    try:
        named = SERVICE.show(process.record)
    finally:
        process.release()

    holder = (os.getpid(), supervise.own_start_time()) if held else (None, None)
    assert (named.get("holder_pid"), named.get("holder_start")) == holder


def test_a_held_process_s_group_is_ended_once_its_holder_has_been_gone_for_the_grace(tmp_path: Path) -> None:
    environment = {**os.environ, supervise.ROOT_ENV: str(tmp_path), "PYTHONPATH": str(Path(solidlsp.__file__).parents[1])}
    try:
        instance = subprocess.run(
            [sys.executable, "-c", _HOLDING_INSTANCE, str(_GRACE_SECONDS)],
            env=environment,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert instance.returncode == 0, instance.stderr
        record, grandchild = instance.stdout.split()
        fields = SERVICE.show(record)
        # the holder has exited, and the grace has not yet run out
        assert "ended_at" not in fields
        supervisor = _ExitObserver(fields["supervisor_pid"])

        assert supervisor.exits_within(_GRACE_SECONDS + 30), "the supervisor never exited"
        supervisor.exited_at()
        ended = SERVICE.show(record)
        assert ended.get("ended_at") and ended.get("signal") == "terminated", ended
        assert not supervise.start_time(int(grandchild))
    finally:
        kill_unended(tmp_path)

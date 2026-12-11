"""
Stopping a stdio language server whose process does not read its stdin: the stop ends the process within its timeout
rather than waiting on a write the process never consumes.
"""

import logging
import subprocess
import sys
import threading
from typing import NoReturn
from unittest.mock import MagicMock

import psutil
import pytest

from solidlsp.ls_config import LanguageServerId
from solidlsp.ls_process import StdioLanguageServer
from solidlsp.util import supervise
from solidlsp.util.subprocess_util import terminate_process_tree_with_kill_fallback


def test_stop_ends_a_server_that_never_reads_its_stdin_while_a_write_to_it_is_pending() -> None:
    server = StdioLanguageServer(
        process_launch_info=MagicMock(), ls_id=LanguageServerId.PYTHON, determine_log_level=lambda _line: logging.INFO
    )
    process = supervise.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    server._process = process

    # a message far larger than the stdin pipe holds, written on another thread as a request would be
    message = {"jsonrpc": "2.0", "method": "unread", "params": {"text": "x" * 1_000_000}}
    threading.Thread(target=server._send_payload, args=(message,), daemon=True).start()
    stopper = threading.Thread(target=server.stop, kwargs={"timeout": 2.0}, daemon=True)
    stopper.start()
    stopper.join(30)

    assert not stopper.is_alive(), "stop did not return within 30 s"
    assert process.poll() is not None


def test_stop_ends_the_owner_thread_that_writes_to_the_server() -> None:
    # owner_end_events_and_registry_rulings: the owner ends at the server's stop, never by collection
    server = StdioLanguageServer(
        process_launch_info=MagicMock(), ls_id=LanguageServerId.PYTHON, determine_log_level=lambda _line: logging.INFO
    )
    server._process = supervise.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    owner = server._owner.run(threading.current_thread)  # the owner, whose end is under test

    server.stop(timeout=2.0)

    owner.join(1.0)
    assert not owner.is_alive()


def _host_table(*_args: object) -> NoReturn:
    raise AssertionError("the host's process table was read")


@pytest.mark.skipif(sys.platform == "win32", reason="the tree is one of POSIX shells")
def test_terminating_a_process_tree_lists_only_the_tree_not_the_host(monkeypatch: pytest.MonkeyPatch) -> None:
    # a leader whose child runs a grandchild, which reports its pid
    leader = subprocess.Popen(["/bin/sh", "-c", "/bin/sh -c '/bin/sleep 60 & echo $!; wait' & wait"], stdout=subprocess.PIPE)
    assert leader.stdout is not None
    grandchild = psutil.Process(int(leader.stdout.readline()))
    # psutil's listings of every process on the host: the parent map children() builds, its iteration and its pids
    for listing in ("_ppid_map", "process_iter", "pids"):
        monkeypatch.setattr(psutil, listing, _host_table)

    terminate_process_tree_with_kill_fallback(leader, terminate_timeout=5.0)

    assert leader.poll() is not None
    grandchild.wait(timeout=5.0)
    leader.stdout.close()

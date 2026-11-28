"""
A stop closes a language server's stdout and stderr only once the server has ended: their readers wait inside a read
for as long as the server runs, and a close waits on such a read, so a close before the end would wait for as long as the
server runs (bug://serena/language_server/stdio/stop/stream/close/deadlock).
"""

import logging
import os
import sys
import threading
from pathlib import Path
from typing import IO, Any

import pytest

from solidlsp.ls_config import LanguageServerId
from solidlsp.ls_process import StdioLanguageServer
from solidlsp.lsp_protocol_handler.server import ProcessLaunchInfo
from solidlsp.util import subprocess_util, supervise

pytestmark = pytest.mark.skipif(not os.environ.get(supervise.PROGRAM_ENV), reason="BRAIN_SUPERVISE names no program")

_WAIT = 15.0
"""the seconds a test waits on a stop before failing; a bound on a hang, above the 2 s a stop gives the shutdown request"""


@pytest.fixture
def deaf_server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[StdioLanguageServer, supervise.Popen, threading.Event]:
    """:return: a started server that writes nothing and runs until it is ended, its process, and the sending of the
    signals of its stop, which reach nothing, as they did not reach the csharp server of
    symptom://serena/language_server/csharp/stop/process/survival
    """
    launch = ProcessLaunchInfo(cmd=[sys.executable, "-c", "import time; time.sleep(120)"], cwd=str(tmp_path))
    server = StdioLanguageServer(launch, LanguageServerId.PYTHON, lambda _: logging.INFO)
    server.start()
    process = server.process
    assert process is not None
    signalled = threading.Event()
    monkeypatch.setattr(subprocess_util, "terminate_process_tree_with_kill_fallback", lambda *_args, **_kwargs: signalled.set())
    return server, process, signalled


def _stop_ended_after_its_signals(server: StdioLanguageServer, process: supervise.Popen, signalled: threading.Event) -> threading.Thread:
    """:return: the stop of the server, once the server has ended after the stop's signals, by a signal the stop did not send"""
    stop = threading.Thread(target=server.stop, daemon=True)
    stop.start()
    assert signalled.wait(_WAIT)
    process.kill()
    stop.join(_WAIT)
    return stop


def test_a_stop_whose_signals_leave_the_server_running_ends_once_the_server_has_ended(
    deaf_server: tuple[StdioLanguageServer, supervise.Popen, threading.Event],
) -> None:
    stop = _stop_ended_after_its_signals(*deaf_server)

    assert not stop.is_alive()


def test_a_stop_whose_signals_leave_the_server_running_closes_its_output_only_once_the_server_has_ended(
    monkeypatch: pytest.MonkeyPatch, deaf_server: tuple[StdioLanguageServer, supervise.Popen, threading.Event]
) -> None:
    _server, process, _signalled = deaf_server
    # the private close is replaced to see the server's state at each close
    output_closes: list[bool] = []
    close = StdioLanguageServer._safely_close_pipe

    def recording_close(pipe: IO[Any] | None) -> None:
        if pipe is not None and (pipe is process.stdout or pipe is process.stderr):
            output_closes.append(process.poll() is None)
        close(pipe)

    monkeypatch.setattr(StdioLanguageServer, "_safely_close_pipe", staticmethod(recording_close))

    _stop_ended_after_its_signals(*deaf_server)

    assert output_closes == [False, False], "a stop closed the output of a server still running"

"""
A stdio language server whose stdout reader ends, whether the process exits or a BaseException that is not an Exception
aborts the reader, fails every pending request with LanguageServerTerminatedException.
"""

import logging
import os
import signal
import subprocess
import sys
import threading
from collections.abc import Iterator

import pytest

from solidlsp.ls_config import LanguageServerId
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.ls_process import LanguageServerTerminatedException, StdioLanguageServer
from solidlsp.lsp_protocol_handler.server import ProcessLaunchInfo
from solidlsp.util import supervise
from solidlsp.util.supervise.service import SERVICE

_NOTIFY_ON_REQUEST = """
import sys, time
sys.stdin.buffer.readline()
body = b'{"jsonrpc": "2.0", "method": "test/abort", "params": {}}'
sys.stdout.buffer.write(b"Content-Length: %d\\r\\n\\r\\n" % len(body) + body)
sys.stdout.buffer.flush()
time.sleep(60)
"""
"""a language server process that answers the first request with a notification instead of a response"""

_EXIT_ON_REQUEST = """
import sys
sys.stdin.buffer.readline()
sys.exit(1)
"""
"""a language server process that exits when the first request arrives"""


class _ReadAborted(BaseException):
    """A BaseException that is not an Exception, raised while the stdout reader dispatches a message."""


def _language_server(script: str) -> StdioLanguageServer:
    return StdioLanguageServer(
        ProcessLaunchInfo(cmd=[sys.executable, "-c", script]), LanguageServerId.PYTHON, lambda _: logging.DEBUG, request_timeout=10.0
    )


@pytest.fixture
def notifying_server() -> Iterator[StdioLanguageServer]:
    language_server = _language_server(_NOTIFY_ON_REQUEST)
    yield language_server
    language_server.stop()


@pytest.fixture
def exiting_server() -> Iterator[StdioLanguageServer]:
    language_server = _language_server(_EXIT_ON_REQUEST)
    yield language_server
    language_server.stop()


def _send_request_expecting_failure(language_server: StdioLanguageServer) -> SolidLSPException:
    language_server.start()
    with pytest.raises(SolidLSPException) as raised:
        language_server.send_request("textDocument/hover")
    return raised.value


def test_a_read_raising_a_base_exception_fails_the_pending_request_with_terminated(notifying_server: StdioLanguageServer) -> None:
    def abort(method: str, params: object) -> None:
        raise _ReadAborted(method)

    notifying_server.on_any_notification(abort)
    failure = _send_request_expecting_failure(notifying_server)

    assert isinstance(failure.cause, LanguageServerTerminatedException)
    assert isinstance(failure.cause.cause, _ReadAborted)


def test_a_process_that_ended_fails_the_pending_request_with_terminated(exiting_server: StdioLanguageServer) -> None:
    failure = _send_request_expecting_failure(exiting_server)

    assert isinstance(failure.cause, LanguageServerTerminatedException)


def test_the_readers_of_a_server_whose_record_is_gone_end_once_its_outputs_end(exiting_server: StdioLanguageServer) -> None:
    # the fixture stops the server as the test ends, so its owner ends with it
    language_server = exiting_server
    before = set(threading.enumerate())
    language_server.start()
    readers = [thread for thread in threading.enumerate() if thread not in before and thread.name.startswith("LSP-std")]
    process = language_server._process
    assert process is not None
    fields = supervise._fields(process.record)
    # the supervisor ends before it can write the end and the record goes, so no end is read from the record; the outputs
    # read end of file once both processes the record named have exited, as their exits report
    os.kill(fields["supervisor_pid"], signal.SIGKILL)
    SERVICE.forget(process.record)
    os.kill(fields["pid"], signal.SIGKILL)
    for reader in readers:
        reader.join(5)
    running = [reader.name for reader in readers if reader.is_alive()]
    process.close_streams()

    assert len(readers) == 2 and running == []


_PARTIAL_BODY = """
import sys
sys.stdout.buffer.write(b"Content-Length: 100\\r\\n\\r\\n{partial")
sys.stdout.buffer.flush()
"""
"""a language server process that writes a message's header and part of its body, then exits"""


def test_a_read_of_a_process_whose_release_removed_its_record_raises_terminated_once_its_output_ends() -> None:
    language_server = _language_server(_EXIT_ON_REQUEST)
    process = supervise.Popen([sys.executable, "-c", _PARTIAL_BODY], stdout=subprocess.PIPE, keep=True)
    assert process.stdout is not None and process.stdout.readline() == b"Content-Length: 100\r\n"
    # the release stops the process and removes the record, keeping the end it read, so the output reads end of file
    process.release()
    raised: list[BaseException] = []

    def read() -> None:
        try:
            language_server._read_bytes_from_process(process, process.stdout, 100)  # type: ignore[arg-type]
        except BaseException as error:
            raised.append(error)

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    reader.join(5)
    process.close_streams()

    # the read waits for the end instead of retrying, so it returns, raising, rather than reading again forever
    assert len(raised) == 1 and isinstance(raised[0], LanguageServerTerminatedException)

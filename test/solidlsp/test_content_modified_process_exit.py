# SPDX-License-Identifier: MIT

"""
A request resent on ContentModified waits for the server's work in progress to end; a server process that exits during
that wait ends it, through its stdout's end, so the request fails at once rather than waiting on a dead server.
"""

import logging
import os
import sys
import threading
from pathlib import Path

import pytest

from solidlsp.ls_config import LanguageServerId
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.ls_process import LanguageServerTerminatedException, StdioLanguageServer
from solidlsp.lsp_protocol_handler.server import ProcessLaunchInfo

pytestmark = pytest.mark.skipif(not os.environ.get("BRAIN_SUPERVISE"), reason="BRAIN_SUPERVISE names no program")

_SERVER = r"""
import json, sys
stdin, stdout = sys.stdin.buffer, sys.stdout.buffer
def read():
    length = 0
    while (line := stdin.readline().strip()):
        if line.lower().startswith(b"content-length:"):
            length = int(line.split(b":")[1])
    return json.loads(stdin.read(length))
def write(message):
    body = json.dumps(message).encode()
    stdout.write(b"Content-Length: %d\r\n\r\n" % len(body) + body)
    stdout.flush()
request = read()
# work begins, the request is answered ContentModified, and the server waits with its work still in progress
write({"jsonrpc": "2.0", "method": "$/progress", "params": {"token": "w", "value": {"kind": "begin", "title": "x"}}})
write({"jsonrpc": "2.0", "id": request["id"], "error": {"code": -32801, "message": "content modified"}})
read()
"""


def _scripted_server(tmp_path: Path) -> StdioLanguageServer:
    """:return: a stdio server running _SERVER, which retries a hover answered ContentModified"""
    script = tmp_path / "server.py"
    script.write_text(_SERVER)
    server = StdioLanguageServer(
        ProcessLaunchInfo(cmd=[sys.executable, str(script)], cwd=str(tmp_path)), LanguageServerId.PYTHON, lambda _line: logging.INFO
    )
    server.set_content_modified_retry_methods(["textDocument/hover"])
    return server


def test_a_request_waiting_for_the_servers_work_fails_at_once_when_the_server_process_exits(tmp_path: Path) -> None:
    server = _scripted_server(tmp_path)
    waiting, await_server_work = threading.Event(), server._await_server_work

    def await_work() -> Exception | None:
        waiting.set()
        return await_server_work()

    server._await_server_work = await_work  # type: ignore[method-assign]
    server.start()
    outcome: list[SolidLSPException] = []
    request = threading.Thread(target=_send_and_record_failure, args=(server, outcome))
    try:
        request.start()
        assert waiting.wait(timeout=5.0), "the request was not answered ContentModified"
        server._process.kill()  # type: ignore[union-attr]  # the server dies mid-wait: its process exits, its stdout ends
        request.join(timeout=5.0)
    finally:
        server.stop()

    assert not request.is_alive(), "the request still waits on a dead server"
    assert isinstance(outcome[0].__cause__, LanguageServerTerminatedException)


def _send_and_record_failure(server: StdioLanguageServer, outcome: list[SolidLSPException]) -> None:
    try:
        server.send_request("textDocument/hover", {})
    except SolidLSPException as e:
        outcome.append(e)

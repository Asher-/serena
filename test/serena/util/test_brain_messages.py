"""Tests the client of brain's message API through which serena sends a message to a Claude Code session."""

import asyncio
import os
import socket
import subprocess
import time
import uuid
from collections.abc import Iterator

import mcp
import pytest

from serena.util.brain_messages import BrainMcpMessageSender

pytestmark = pytest.mark.skipif(
    not os.environ.get("BRAIN_MCP") or "/claude_brain" in os.environ.get("STRONGAI_DATABASE_URL", "/claude_brain"),
    reason="BRAIN_MCP names no brain-mcp program, or STRONGAI_DATABASE_URL names no test database",
)


@pytest.fixture
def brain_mcp_url() -> Iterator[str]:
    """
    The brain-mcp program BRAIN_MCP names, serving on a free port over the test database STRONGAI_DATABASE_URL names until the
    test ends.

    :return: the URL of its streamable HTTP endpoint
    """
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = subprocess.Popen([os.environ["BRAIN_MCP"], "-port", str(port)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        while True:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                break
            except OSError:
                assert server.poll() is None, "brain-mcp ended before it listened"
                time.sleep(0.1)
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        server.terminate()
        server.wait(30)


def test_a_session_message_is_sent_through_brain_mcp(brain_mcp_url: str) -> None:
    session_id = f"serena-test-{uuid.uuid4()}"

    message_id = BrainMcpMessageSender(brain_mcp_url).send_session_message(session_id, "the job ended", "job://serena/cursor_find/test")

    async def thread() -> str:
        async with mcp.Client(brain_mcp_url) as client:
            return (await client.call_tool("message_thread", {"root_message_id": message_id})).content[0].text

    assert "serena ->  | notification | pending\n  the job ended" in asyncio.run(thread())


def test_a_message_brain_mcp_refuses_raises(brain_mcp_url: str) -> None:
    with pytest.raises(RuntimeError, match="brain-mcp refused the message"):
        BrainMcpMessageSender(brain_mcp_url).send_session_message("", "the job ended", "job://serena/cursor_find/test")

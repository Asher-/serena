"""
The clients through which serena sends a message to a Claude Code session: brain's message API, the ``message_send`` tool of
brain-mcp, which records the message for the session it is addressed to.
"""

import asyncio
import re
from abc import ABC, abstractmethod

import mcp


class MessageSender(ABC):
    """
    Sends a job's end as a message to a Claude Code session.
    """

    @abstractmethod
    def send_session_message(self, session_id: str, body: str, subject_uri: str) -> str:
        """
        Sends the ``job.ended`` notification ``body`` to a Claude Code session.

        :param session_id: the session id of the Claude Code session
        :param body: the message
        :param subject_uri: the URI the message is about, e.g. the job's
        :return: the id of the message sent
        """


class BrainMcpMessageSender(MessageSender):
    """
    Sends messages through the ``message_send`` tool of the brain-mcp server at a URL.
    """

    def __init__(self, url: str) -> None:
        """
        :param url: the URL of brain-mcp's streamable HTTP endpoint
        """
        self._url = url

    def send_session_message(self, session_id: str, body: str, subject_uri: str) -> str:
        """
        Sends the message by calling ``message_send``.

        :raises RuntimeError: if brain-mcp refused the message
        """
        return asyncio.run(self._send(session_id, body, subject_uri))

    async def _send(self, session_id: str, body: str, subject_uri: str) -> str:
        """
        Calls ``message_send`` with the message, addressed to ``session:<session_id>``, waiting at most 30 s
        for each answer of brain-mcp.

        :return: the id of the message sent, as brain-mcp's answer names it
        """
        async with mcp.Client(self._url, read_timeout_seconds=30) as client:
            result = await client.call_tool(
                "message_send",
                {
                    "sender_agent_id": "serena",
                    "message_type": "notification",
                    "body": body,
                    "to_address": f"session:{session_id}",
                    "event_kind": "job.ended",
                    "subject_uris": [subject_uri],
                },
            )
        answer = "".join(getattr(part, "text", "") for part in result.content)
        sent = re.fullmatch(r"ok: message sent to .+ \((.+)\)", answer.strip())
        if result.is_error or sent is None:
            raise RuntimeError(f"brain-mcp refused the message: {answer}")
        return sent.group(1)

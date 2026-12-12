"""
The client of brain's message bus through which serena sends a message to a Claude Code session: a row of brain's
``public.agent_messages``, which brain delivers to the session as a cross-session message, as it delivers its own
``audit.closed`` and ``job.ended`` notifications.
"""

import os

import psycopg


def _dsn() -> str:
    """
    :return: the brain database, found as every brain command finds it: the one ``STRONGAI_DATABASE_URL`` names, else
        brain's own database
    """
    return os.environ.get("STRONGAI_DATABASE_URL") or "postgres://asher@localhost:5432/claude_brain?sslmode=disable"


def send_session_message(session_id: str, body: str, subject_uri: str) -> None:
    """
    Sends the ``job.ended`` notification ``body`` from ``service:serena`` to a Claude Code session.

    :param session_id: the session id of the Claude Code session
    :param body: the message
    :param subject_uri: the URI the message is about, e.g. the job's
    """
    with psycopg.connect(_dsn(), autocommit=True, connect_timeout=10) as connection:
        connection.execute(
            "INSERT INTO public.agent_messages (id, sender_agent_id, message_type, body, to_address, from_address, event_kind, "
            "subject_uris) VALUES (gen_random_uuid()::text, 'serena', 'notification', %s, %s, 'service:serena', 'job.ended', %s)",
            (body, f"session:{session_id}", [subject_uri]),
        )

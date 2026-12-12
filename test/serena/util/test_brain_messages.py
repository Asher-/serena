"""Tests the client of brain's message bus through which serena sends a message to a Claude Code session."""

import uuid

import psycopg
import pytest

from serena.util.brain_messages import _dsn, send_session_message


def test_a_session_message_is_written_for_the_session_it_names() -> None:
    session_id = f"serena-test-{uuid.uuid4()}"

    send_session_message(session_id, "the job ended", "job://serena/cursor_find/test")

    with psycopg.connect(_dsn(), autocommit=True) as connection:
        messages = connection.execute(
            "SELECT sender_agent_id, body, from_address, event_kind, subject_uris FROM public.agent_messages WHERE to_address = %s",
            (f"session:{session_id}",),
        ).fetchall()
        connection.execute("DELETE FROM public.agent_messages WHERE to_address = %s", (f"session:{session_id}",))
    assert messages == [("serena", "the job ended", "service:serena", "job.ended", ["job://serena/cursor_find/test"])]


def test_the_brain_database_defaults_to_brains_own(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("STRONGAI_DATABASE_URL", raising=False)

    assert _dsn() == "postgres://asher@localhost:5432/claude_brain?sslmode=disable"

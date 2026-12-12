"""Tests the client of brain's message bus through which serena sends a message to a Claude Code session."""

import uuid
from collections.abc import Iterator

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from serena.util.brain_messages import _dsn, send_session_message


@pytest.fixture
def messages_database(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """
    A scratch database on the brain database's server holding only an ``agent_messages`` table, which the brain database
    names while the test runs and which is dropped afterwards.

    :return: the scratch database
    """
    name = f"serena_test_messages_{uuid.uuid4().hex}"
    with psycopg.connect(_dsn(), autocommit=True) as connection:
        connection.execute(f'CREATE DATABASE "{name}"')
    dsn = make_conninfo(_dsn(), dbname=name)
    try:
        with psycopg.connect(dsn, autocommit=True) as connection:
            connection.execute(
                "CREATE TABLE public.agent_messages (id text PRIMARY KEY, sender_agent_id text, message_type text, body text, "
                "to_address text, from_address text, event_kind text, subject_uris text[])"
            )
        monkeypatch.setenv("STRONGAI_DATABASE_URL", dsn)
        yield dsn
    finally:
        with psycopg.connect(make_conninfo(dsn, dbname="postgres"), autocommit=True) as connection:
            connection.execute(f'DROP DATABASE "{name}" WITH (FORCE)')


def test_a_session_message_is_written_for_the_session_it_names(messages_database: str) -> None:
    send_session_message("the-session", "the job ended", "job://serena/cursor_find/test")

    with psycopg.connect(messages_database) as connection:
        messages = connection.execute(
            "SELECT sender_agent_id, body, to_address, from_address, event_kind, subject_uris FROM public.agent_messages"
        ).fetchall()
    assert messages == [
        ("serena", "the job ended", "session:the-session", "service:serena", "job.ended", ["job://serena/cursor_find/test"])
    ]


def test_the_brain_database_defaults_to_brains_own(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("STRONGAI_DATABASE_URL", raising=False)

    assert _dsn() == "postgres://asher@localhost:5432/claude_brain?sslmode=disable"

"""
The eviction of a transport-keyed MCP session's per-session entries in :class:`SerenaAgent` at its connection's close.

Without it, ``_active_projects_by_session`` and ``_cursor_managers_by_session`` would hold an entry for every session that
ever connected, and ``id()`` reuse would let a later session inherit a dead session's state. ``Tool.apply_ex`` registers
the eviction on the client's connection the first time a tool runs from it, and the MCP SDK unwinds the connection's
``exit_stack`` when the connection closes; the eviction ends there, never at collection
(considered-harmful://global/maintenance/collection).
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import Iterator
from unittest.mock import MagicMock

import pytest

from serena.agent import SerenaAgent
from serena.config.serena_config import SerenaConfig
from serena.project import Project
from test.serena.session_owners import run_on_session_owners


class _FakeConnection:
    """A stand-in for ``mcp.server.connection.Connection``: the per-connection teardown its close unwinds."""

    def __init__(self) -> None:
        self.exit_stack = contextlib.AsyncExitStack()

    def close(self) -> None:
        """Unwinds the teardown, as the SDK's driver does when the connection closes."""
        asyncio.run(self.exit_stack.aclose())


@pytest.fixture
def agent() -> Iterator[SerenaAgent]:
    """Build a minimal :class:`SerenaAgent` with no active project."""
    config = SerenaConfig(gui_log_window=False, web_dashboard=False)
    agent = SerenaAgent(serena_config=config)
    yield agent
    # the agent was given its configuration, so the registry closes after the agent's shutdown
    agent.on_shutdown(timeout=0.1)
    config.projects.close().result(timeout=5)


def _project_stub(name: str) -> Project:
    """Return a :class:`Project`-typed mock the routing layer can store and retrieve."""
    project = MagicMock(spec=Project)
    project.project_name = name
    project.project_root = f"/tmp/{name}"
    return project


class TestSessionCloseEviction:
    """Per-session entries are evicted when the session's connection closes."""

    def test_close_drops_active_project_entry(self, agent: SerenaAgent) -> None:
        connection = _FakeConnection()
        session_key = id(connection)
        project = _project_stub("p1")

        agent._register_session_close(connection, session_key)
        run_on_session_owners(agent, lambda: agent._set_session_slot(session_key, project))
        assert agent._active_projects_by_session[session_key] is project
        assert session_key in agent._session_close_registrations

        connection.close()
        run_on_session_owners(agent, lambda: None)  # the eviction the close posted

        assert session_key not in agent._active_projects_by_session
        assert session_key not in agent._session_close_registrations

    def test_close_ends_the_sessions_owner(self, agent: SerenaAgent) -> None:
        # decision://serena/lock_removal/owner_lifecycle_and_config_rulings_premises B: a transport-keyed session's owner
        # ends at its transport's close, never at collection
        connection = _FakeConnection()
        session_key = id(connection)
        agent._register_session_close(connection, session_key)
        run_on_session_owners(agent, lambda: agent._set_session_slot(session_key, _project_stub("p1")))
        owner_thread = agent._session_owners[session_key].run(threading.current_thread)

        connection.close()

        owner_thread.join(1.0)
        assert not owner_thread.is_alive()
        assert session_key not in agent._session_owners

    def test_close_drops_cursor_manager_entry(self, agent: SerenaAgent) -> None:
        connection = _FakeConnection()
        session_key = id(connection)
        cursor_mgr = MagicMock(name="cursor_manager")
        # its project's holders owner runs the work posted to it at once, as an owner with nothing queued does
        cursor_mgr.project.holders_owner.post.side_effect = lambda work, on_ended=None: work()

        agent._register_session_close(connection, session_key)
        run_on_session_owners(agent, lambda: agent._set_session_cursor_manager(session_key, cursor_mgr))

        connection.close()
        run_on_session_owners(agent, lambda: None)  # the eviction the close posted

        assert session_key not in agent._cursor_managers_by_session
        assert session_key not in agent._session_close_registrations

    def test_close_evicts_both_dicts_in_one_pass(self, agent: SerenaAgent) -> None:
        connection = _FakeConnection()
        session_key = id(connection)

        agent._register_session_close(connection, session_key)
        run_on_session_owners(agent, lambda: agent._set_session_slot(session_key, _project_stub("both")))
        cursor_mgr = MagicMock(name="cursor_manager")
        # its project's holders owner runs the work posted to it at once, as an owner with nothing queued does
        cursor_mgr.project.holders_owner.post.side_effect = lambda work, on_ended=None: work()
        run_on_session_owners(agent, lambda: agent._set_session_cursor_manager(session_key, cursor_mgr))

        connection.close()
        run_on_session_owners(agent, lambda: None)  # the eviction the close posted

        assert agent._active_projects_by_session == {}
        assert agent._cursor_managers_by_session == {}
        assert agent._session_close_registrations == {}

    def test_registration_is_idempotent_per_session(self, agent: SerenaAgent) -> None:
        """Repeated ``apply_ex`` calls from one session register its eviction once."""
        connection = _FakeConnection()
        session_key = id(connection)
        evictions: list[object] = []
        agent._evict_session_state = lambda key, keep_durable_record=False: evictions.append(key)  # type: ignore[method-assign]
        # the session's owner, which its first call starts
        agent._session_owner(session_key)

        for _ in range(10):
            agent._register_session_close(connection, session_key)

        assert agent._session_close_registrations.keys() == {session_key}
        connection.close()
        run_on_session_owners(agent, lambda: None)
        assert evictions == [session_key]

    def test_closing_one_session_keeps_the_other(self, agent: SerenaAgent) -> None:
        connection_a, connection_b = _FakeConnection(), _FakeConnection()
        key_a, key_b = id(connection_a), id(connection_b)
        project_b = _project_stub("b")

        agent._register_session_close(connection_a, key_a)
        agent._register_session_close(connection_b, key_b)
        run_on_session_owners(agent, lambda: agent._set_session_slot(key_a, _project_stub("a")))
        run_on_session_owners(agent, lambda: agent._set_session_slot(key_b, project_b))

        connection_a.close()
        run_on_session_owners(agent, lambda: None)  # the eviction the close posted

        assert key_a not in agent._active_projects_by_session
        assert key_a not in agent._session_close_registrations
        assert agent._active_projects_by_session[key_b] is project_b
        assert key_b in agent._session_close_registrations

    def test_a_session_registered_after_the_close_starts_empty_and_registers_again(self, agent: SerenaAgent) -> None:
        """A later session landing on a closed session's key (``id()`` reuse) inherits nothing and is evicted at its own
        close."""
        first = _FakeConnection()
        session_key = id(first)
        agent._register_session_close(first, session_key)
        run_on_session_owners(agent, lambda: agent._set_session_slot(session_key, _project_stub("first")))
        first.close()
        run_on_session_owners(agent, lambda: None)  # the eviction the close posted

        second = _FakeConnection()
        agent._register_session_close(second, session_key)

        assert session_key not in agent._active_projects_by_session
        assert session_key in agent._session_close_registrations

    def test_a_close_after_shutdown_repopulates_nothing(self, agent: SerenaAgent) -> None:
        connection = _FakeConnection()
        session_key = id(connection)
        agent._register_session_close(connection, session_key)

        agent.on_shutdown(timeout=0.1)
        assert agent._session_close_registrations == {}

        connection.close()
        assert agent._active_projects_by_session == {}
        assert agent._cursor_managers_by_session == {}
        assert session_key not in agent._session_owners

"""
A cursor manager the agent drops closes its structural backends, now if no tool call holds it and otherwise as the last
call holding it ends: a request is never cut off mid-call, and the backends never end by collection
(decision://serena/lock_removal/backend_close_and_store_read_your_writes).
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterator
from typing import Any

import pytest

from serena.agent import SerenaAgent
from serena.config.serena_config import SerenaConfig

_BOUND = 2.0
"""the seconds within which every wait in these tests ends"""


class _FakeCursorManager:
    """a cursor manager over no project, which records its close"""

    project: Any = None

    def __init__(self) -> None:
        self.closed = threading.Event()

    def close(self) -> None:
        self.closed.set()


@pytest.fixture
def agent() -> Iterator[SerenaAgent]:
    a = SerenaAgent(serena_config=SerenaConfig(gui_log_window=False, web_dashboard=False, log_level=logging.ERROR))
    yield a
    a.on_shutdown(timeout=0.1)


def _on_owner(agent: SerenaAgent, session_key: str, work: Any) -> Any:
    return agent._session_owner(session_key).run(work)


def test_a_dropped_manager_no_call_holds_closes_at_once(agent: SerenaAgent) -> None:
    manager = _FakeCursorManager()
    _on_owner(agent, "s", lambda: agent._set_session_cursor_manager("s", manager))  # type: ignore[arg-type]

    _on_owner(agent, "s", lambda: agent._set_session_cursor_manager("s", None))

    assert manager.closed.wait(_BOUND)


def test_a_manager_dropped_while_a_call_holds_it_closes_only_as_the_call_ends(agent: SerenaAgent) -> None:
    manager = _FakeCursorManager()
    _on_owner(agent, "s", lambda: agent._set_session_cursor_manager("s", manager))  # type: ignore[arg-type]
    call = agent._pin_session_project_for_call("s")
    _on_owner(agent, "s", lambda: agent._hold_cursor_manager_for_call(call, manager))  # type: ignore[arg-type]

    # the session is evicted while the call runs
    _on_owner(agent, "s", lambda: agent._set_session_cursor_manager("s", None))
    _on_owner(agent, "s", lambda: None)
    assert not manager.closed.is_set()

    agent._unpin_project_for_call(call)

    assert manager.closed.wait(_BOUND)


def test_a_manager_two_calls_hold_closes_after_the_second_ends(agent: SerenaAgent) -> None:
    manager = _FakeCursorManager()
    _on_owner(agent, "s", lambda: agent._set_session_cursor_manager("s", manager))  # type: ignore[arg-type]
    first, second = agent._pin_session_project_for_call("s"), agent._pin_session_project_for_call("s")
    for call in (first, second):
        _on_owner(agent, "s", lambda call=call: agent._hold_cursor_manager_for_call(call, manager))  # type: ignore[arg-type,misc]
    _on_owner(agent, "s", lambda: agent._set_session_cursor_manager("s", None))

    agent._unpin_project_for_call(first)
    _on_owner(agent, "s", lambda: None)
    assert not manager.closed.is_set()
    agent._unpin_project_for_call(second)

    assert manager.closed.wait(_BOUND)


def test_the_agents_shutdown_closes_every_manager_it_keeps(agent: SerenaAgent) -> None:
    session_manager, legacy_manager = _FakeCursorManager(), _FakeCursorManager()
    _on_owner(agent, "s", lambda: agent._set_session_cursor_manager("s", session_manager))  # type: ignore[arg-type]
    agent._session_owner(None).run(lambda: agent._set_legacy_cursor_manager(legacy_manager))  # type: ignore[arg-type]

    agent.on_shutdown(timeout=0.1)

    assert session_manager.closed.wait(_BOUND)
    assert legacy_manager.closed.wait(_BOUND)

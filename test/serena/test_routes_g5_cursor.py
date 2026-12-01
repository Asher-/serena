"""
The route of CursorManager.close: closing the manager closes its structural backend registry, once per close; and a
manager the agent drops is closed, so its registry is. The agent reports the close of a dropped manager as under way
until the manager's close ends, and completes it with what that close returned or raised.
"""

import logging
import threading
from collections.abc import Iterator
from unittest.mock import MagicMock

import pytest

from serena.agent import SerenaAgent
from serena.config.serena_config import ProjectHolds, SerenaConfig
from serena.cursor import CursorManager
from serena.project import Project
from solidlsp.structural.registry import StructuralBackendRegistry
from solidlsp.util.serial_executor import SerialExecutor

_BOUND = 2.0
"""the seconds within which every wait in these tests ends"""


def test_closing_a_manager_closes_its_structural_registry() -> None:
    registry = MagicMock(spec=StructuralBackendRegistry)
    manager = CursorManager(MagicMock(spec=Project), structural_registry=registry)
    registry.close.assert_not_called()

    manager.close()

    registry.close.assert_called_once_with()


@pytest.fixture
def agent(monkeypatch: pytest.MonkeyPatch) -> Iterator[SerenaAgent]:
    # the version is a double, so that the construction does not read it from git by several subprocesses
    monkeypatch.setattr("serena.agent.serena_version", lambda: "test")
    a = SerenaAgent(serena_config=SerenaConfig(gui_log_window=False, web_dashboard=False, log_level=logging.ERROR))
    yield a
    a.on_shutdown(timeout=0.1)


@pytest.fixture
def project() -> Iterator[MagicMock]:
    """:return: a project double that may be held, whose holders owner ends with the test"""
    double = MagicMock(spec=Project)
    double.project_name = "p"
    double.project_root = "/nonexistent/p"
    double.holders_owner = SerialExecutor("Holders[p]")
    double.holds = ProjectHolds()
    yield double
    double.holders_owner.retire()


def test_a_manager_the_agent_drops_closes_its_structural_registry(agent: SerenaAgent, project: MagicMock) -> None:
    closed = threading.Event()
    registry = MagicMock(spec=StructuralBackendRegistry)
    registry.close.side_effect = closed.set
    manager = CursorManager(project, structural_registry=registry)
    owner = agent._session_owner("s")
    owner.run(lambda: agent._set_session_cursor_manager("s", manager))

    owner.run(lambda: agent._set_session_cursor_manager("s", None))

    assert closed.wait(_BOUND)
    registry.close.assert_called_once_with()


def _drop_a_manager_whose_close_waits(
    agent: SerenaAgent, project: MagicMock, failure: Exception | None = None
) -> tuple[MagicMock, threading.Event]:
    """
    Stores a real cursor manager over a registry double as session s's manager and drops it, so that the agent closes it.
    The registry's close, once begun, waits for the event returned, then raises the failure, if one is given.

    :return: the registry double, and the event that lets its close go on, once the close has begun
    """
    begun, release = threading.Event(), threading.Event()

    def close() -> None:
        begun.set()
        release.wait(_BOUND)
        if failure is not None:
            raise failure

    registry = MagicMock(spec=StructuralBackendRegistry)
    registry.close.side_effect = close
    owner = agent._session_owner("s")
    owner.run(lambda: agent._set_session_cursor_manager("s", CursorManager(project, structural_registry=registry)))
    owner.run(lambda: agent._set_session_cursor_manager("s", None))
    assert begun.wait(_BOUND)
    return registry, release


def test_the_close_of_a_dropped_manager_is_found_under_way_and_completes_once_the_manager_has_closed(
    agent: SerenaAgent, project: MagicMock
) -> None:
    registry, release = _drop_a_manager_whose_close_waits(agent, project)

    under_way = agent.cursor_manager_close("s")

    assert under_way is not None and not under_way.done()
    release.set()
    assert under_way.result(timeout=_BOUND) is None
    registry.close.assert_called_once_with()
    assert agent.cursor_manager_close("s") is None


def test_the_close_of_a_dropped_manager_whose_close_fails_completes_with_the_failure(agent: SerenaAgent, project: MagicMock) -> None:
    failure = OSError("a bridge process would not stop")
    _registry, release = _drop_a_manager_whose_close_waits(agent, project, failure)
    under_way = agent.cursor_manager_close("s")
    assert under_way is not None

    release.set()

    assert under_way.exception(timeout=_BOUND) is failure
    assert agent.cursor_manager_close("s") is None

"""
The test helper that awaits the work submitted to every session owner of an agent passes over an owner whose session is
evicted while it waits.
"""

import logging
import threading
from collections.abc import Iterator
from unittest.mock import MagicMock

import pytest

from serena.agent import SerenaAgent
from serena.config.serena_config import SerenaConfig
from serena.project import Project
from test.serena.session_owners import run_on_session_owners

_BOUND = 5.0
"""the seconds a wait lasts before its test fails; a bound on a hang, never the ordering under test"""


@pytest.fixture
def agent() -> Iterator[SerenaAgent]:
    config = SerenaConfig(gui_log_window=False, web_dashboard=False, log_level=logging.ERROR)
    made = SerenaAgent(serena_config=config)
    yield made
    made.on_shutdown(timeout=0.1)
    config.projects.close().result(timeout=5)


class _Listed(dict):
    """The agent's map of session owners, telling when its entries are listed."""

    def __init__(self, *args: object) -> None:
        super().__init__(*args)
        self.listed = threading.Event()

    def items(self):  # type: ignore[no-untyped-def]
        self.listed.set()
        return super().items()


def test_an_owner_whose_session_is_evicted_while_the_helper_waits_is_passed_over(agent: SerenaAgent) -> None:
    # the helper waits on the first owner, held, while the second one's session is evicted
    held, release = threading.Event(), threading.Event()
    agent._session_owner("session-held").post(lambda: (held.set(), release.wait(_BOUND)))
    project = MagicMock(spec=Project)
    project.project_name, project.project_root = "evicted", "/nonexistent/evicted"
    agent._session_owner("session-evicted").run(lambda: agent._set_session_slot("session-evicted", project))
    assert held.wait(_BOUND)
    agent._session_owners = _Listed(agent._session_owners)
    awaited: list[str] = []
    helper = threading.Thread(target=lambda: awaited.append(run_on_session_owners(agent, lambda: "awaited")), daemon=True)

    helper.start()
    assert agent._session_owners.listed.wait(_BOUND)
    agent._evict_session_state("session-evicted")
    assert "session-evicted" not in agent._session_owners
    release.set()
    helper.join(_BOUND)

    assert not helper.is_alive()
    assert awaited == ["awaited"]

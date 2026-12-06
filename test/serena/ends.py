"""
The ends a test registers for the things it built, run as the test ends (by the autouse fixture in this package's
conftest), before the owner-leak guard reads which owner threads are still unretired.
"""

import contextlib
import threading
from collections.abc import Callable
from concurrent.futures import Future
from typing import TYPE_CHECKING

from serena.ls_manager import LanguageServerManager

if TYPE_CHECKING:
    from serena.agent import SerenaAgent
    from serena.config.serena_config import SerenaConfig
    from serena.project import Project
    from solidlsp.util.serial_executor import SerialExecutor

_ends: list[Callable[[], object]] = []
"""the ends the running test registered, run in reverse order of registration"""


def end_with_test(end: Callable[[], object]) -> None:
    """:param end: the public end of something the running test built, run as the test ends; a future it returns is awaited"""
    _ends.append(end)


def run_test_ends() -> None:
    """Runs the ends the test registered, latest first."""
    while _ends:
        ended = _ends.pop()()
        if isinstance(ended, Future):
            # an end posted to an owner, such as a registry's close: the test ends once it is taken
            ended.result(timeout=5)


def manager_closed_with_test(manager: LanguageServerManager) -> LanguageServerManager:
    """
    :param manager: a manager the running test built
    :return: the manager, closed as the test ends; a stop that fails by design is the subject of some tests, and close
        retires the manager's owners even then
    """

    def close() -> None:
        with contextlib.suppress(Exception):
            manager.close(timeout=0.1)

    end_with_test(close)
    return manager


def agent_shut_down_with_test(agent: "SerenaAgent") -> "SerenaAgent":
    """
    :param agent: an agent the running test built
    :return: the agent, shut down as the test ends, after which the registry of its configuration closes: an agent given
        its configuration leaves the registry to whoever made the configuration
    """
    end_with_test(lambda: agent.serena_config.projects.close())
    end_with_test(lambda: agent.on_shutdown(timeout=0.1))
    return agent


def config_closed_with_test(config: "SerenaConfig") -> "SerenaConfig":
    """
    :param config: a configuration the running test loaded or built
    :return: the configuration, whose registry closes as the test ends
    """
    end_with_test(lambda: config.projects.close())
    return config


def registered_with_test(project: "Project") -> "Project":
    """
    :param project: a project instance the running test built
    :return: the project, registered in a registry of its own, which persists nothing, since an instance of no registration
        may not be held; the project shuts down and the registry closes as the test ends
    """
    from serena.config.serena_config import ProjectRegistry, RegisteredProject

    registry = ProjectRegistry()
    registry.register(RegisteredProject.from_project_instance(project))
    end_with_test(registry.close)
    end_with_test(lambda: project.shutdown(timeout=0.1))
    return project



def owner_taken(owner: "SerialExecutor") -> None:
    """
    Returns once the owner has taken every piece of work posted to it before, by running it or by ending.

    :param owner: an owner the running test's changes posted work to
    """
    taken = threading.Event()
    owner.post(taken.set, on_ended=lambda _: taken.set())
    assert taken.wait(5), f"{owner.name} took no posted work"

"""
Seeding and settling of the per-session state of a :class:`SerenaAgent` in tests, on the owner threads that keep it.
"""

from collections.abc import Callable
from typing import TypeVar

from serena.agent import SerenaAgent
from serena.project import Project
from solidlsp.util.serial_executor import SerialExecutor

T = TypeVar("T")


def run_on_session_owners(agent: SerenaAgent, work: Callable[[], T]) -> T:
    """
    :param agent: the agent
    :param work: a change to the agent's per-session state, or nothing, to await the changes submitted before
    :return: what the work returned, run on an owner thread once every session's owner has run what was submitted to it
        before this call; every session the work gave a holder has its owner
    """
    for session_key, owner in list(agent._session_owners.items()):
        try:
            owner.run(lambda: None)
        except SerialExecutor.Ended:
            # the session was evicted since: its end ran on the owner after everything submitted to it, and took the
            # owner out of the map before ending it
            if agent._session_owners.get(session_key) is owner:
                raise
    result = agent._session_owner(None).run(work)
    for session_key in {*agent._active_projects_by_session, *agent._cursor_managers_by_session}:
        agent._session_owner(session_key)
    return result


def await_release_decisions(agent: SerenaAgent, *projects: Project) -> None:
    """
    Waits until every release decision of the given projects asked of the agent before this call has been taken, and
    every stop those decisions queued has been done.

    :param agent: the agent
    :param projects: the projects
    """
    run_on_session_owners(agent, lambda: None)
    for project in projects:
        project.holders_owner.run(lambda: None)
        project.serialize_language_server_manager_work(lambda: None)

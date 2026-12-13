"""
The routes of a tool call's body (Tool._issue_call's apply_call) on a failure of the tool: a language server that terminated
is restarted and the call retried, a termination naming no language and any other language-server failure are answered
with the error, a daemon out of file descriptors shuts down and passes the failure on to a caller that takes exceptions,
and a failure to save the language servers' caches leaves the call's answer as it was.
"""

from __future__ import annotations

import errno
from collections.abc import Iterator
from unittest.mock import MagicMock

import pytest

from serena.agent import SerenaAgent
from serena.config.serena_config import SerenaConfig
from serena.tools.tools_base import Tool, ToolMarkerDoesNotRequireActiveProject
from solidlsp.ls_config import LanguageServerId
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.ls_process import LanguageServerTerminatedException
from test.serena.ends import config_closed_with_test
from test.serena.test_tool_call_session_queue import _activated, _ShutdownRecorder


@pytest.fixture
def agent(monkeypatch: pytest.MonkeyPatch) -> Iterator[SerenaAgent]:
    """A minimal agent with no active project, whose tool-usage recording is disabled."""
    a = SerenaAgent(serena_config=config_closed_with_test(SerenaConfig(gui_log_window=False, web_dashboard=False)))
    monkeypatch.setattr(a, "record_tool_usage", lambda *args, **kwargs: None)
    yield a
    a.on_shutdown(timeout=0.5)


class _FailingThenRunningTool(Tool, ToolMarkerDoesNotRequireActiveProject):
    """A tool whose calls raise the given failures in turn, then answer "ran"."""

    def __init__(self, agent: SerenaAgent, failures: list[BaseException]) -> None:
        super().__init__(agent)
        self._failures: Iterator[BaseException] = iter(failures)
        self.calls = 0

    def apply(self) -> str:
        """
        :return: "ran", once the given failures are used up
        """
        self.calls += 1
        failure = next(self._failures, None)
        if failure is not None:
            raise failure
        return "ran"


def _terminated(ls_id: LanguageServerId | None) -> SolidLSPException:
    """:return: a failure caused by a language server's termination, naming the language or none"""
    return SolidLSPException("the server ended", cause=LanguageServerTerminatedException("ended", ls_id))  # type: ignore[arg-type]


def _with_manager(agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """:return: a stand-in language server manager the agent answers with"""
    manager = MagicMock()
    monkeypatch.setattr(agent, "get_language_server_manager", lambda: manager)
    monkeypatch.setattr(agent, "get_language_server_manager_or_raise", lambda: manager)
    return manager


def test_a_call_whose_language_server_terminated_restarts_it_and_is_retried(agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _with_manager(agent, monkeypatch)
    tool = _activated(_FailingThenRunningTool(agent, [_terminated(LanguageServerId.PYTHON)]), monkeypatch)

    assert tool.apply_ex() == "ran"
    manager.restart_language_server.assert_called_once_with(LanguageServerId.PYTHON)
    assert tool.calls == 2


def test_a_call_whose_terminated_language_server_is_unknown_is_answered_with_the_error_and_not_retried(
    agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _with_manager(agent, monkeypatch)
    tool = _activated(_FailingThenRunningTool(agent, [_terminated(None)]), monkeypatch)

    assert tool.apply_ex() == (
        "Error executing tool: SolidLSPException - the server ended (caused by LanguageServerTerminatedException: ended)"
    )
    manager.restart_language_server.assert_not_called()
    assert tool.calls == 1


def test_a_call_failing_in_its_language_server_otherwise_is_answered_with_the_error_and_not_retried(
    agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _with_manager(agent, monkeypatch)
    tool = _activated(_FailingThenRunningTool(agent, [SolidLSPException("no such symbol")]), monkeypatch)

    assert tool.apply_ex() == "Error executing tool: SolidLSPException - no such symbol"
    manager.restart_language_server.assert_not_called()
    assert tool.calls == 1


def test_a_call_out_of_file_descriptors_shuts_the_daemon_down_and_passes_the_failure_to_a_caller_taking_exceptions(
    agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    shutdown = _ShutdownRecorder()
    monkeypatch.setattr(agent, "shutdown", shutdown)
    tool = _activated(_FailingThenRunningTool(agent, [OSError(errno.EMFILE, "Too many open files")]), monkeypatch)

    assert tool.apply_ex(catch_exceptions=False) == "Error: OSError - [Errno 24] Too many open files"
    assert shutdown.calls == 1


def test_a_call_whose_cache_save_fails_keeps_its_answer(agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _with_manager(agent, monkeypatch)
    manager.save_all_caches.side_effect = RuntimeError("disk full")
    tool = _activated(_FailingThenRunningTool(agent, []), monkeypatch)

    assert tool.apply_ex() == "ran"
    # the save runs as a task queued behind the call: a task queued after the call runs once it has
    agent.issue_task(lambda: None).result()
    manager.save_all_caches.assert_called_once_with()


def test_a_call_whose_cache_save_cannot_be_issued_keeps_its_answer(agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch) -> None:
    _with_manager(agent, monkeypatch)
    issue_task = agent.issue_task

    def refuse_the_save(task, name=None, **kwargs):  # type: ignore[no-untyped-def]
        if name == "save_all_caches":
            raise RuntimeError("the session's queue is shut down")
        return issue_task(task, name=name, **kwargs)

    monkeypatch.setattr(agent, "issue_task", refuse_the_save)
    tool = _activated(_FailingThenRunningTool(agent, []), monkeypatch)

    assert tool.apply_ex() == "ran"

"""
The Serena Model Context Protocol (MCP) Server
"""
# SPDX-License-Identifier: GPL-3.0-or-later

import functools
import itertools
import os
import platform
import queue
import re
import signal
import subprocess
import sys
import threading
import time
from collections import defaultdict
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import Future, InvalidStateError
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from logging import Logger
from pathlib import Path
from typing import TYPE_CHECKING, Optional, TypeVar, cast

import requests
import webview
from sensai.util import logging
from sensai.util.logging import LogTime
from sensai.util.string import ToStringMixin, dict_string, list_string

import serena.util.shell  # noqa: F401 -- registers the continuation of a shell command's record
from interprompt.jinja_template import JinjaTemplate
from serena import serena_version
from serena.analytics import RegisteredTokenCountEstimator, ToolUsageStats
from serena.call_journal import CallJournal
from serena.call_record import CallRecord
from serena.config.context_mode import SerenaAgentContext, SerenaAgentMode
from serena.config.serena_config import (
    AgentInterface,
    ModeSelectionDefinition,
    ModeSelectionDefinitionWithAddedModes,
    ModeSelectionDefinitionWithBaseModes,
    NamedApiInclusionDefinition,
    NamedToolInclusionDefinition,
    ProjectConfig,
    RegisteredProject,
    SerenaConfig,
    SerenaPaths,
    ToolInclusionDefinition,
)
from serena.dashboard.dashboard_api import DashboardServingListener, DashboardShutDownError, SerenaDashboardAPI
from serena.dashboard.dashboard_tray_manager import SerenaDashboardTrayManager
from serena.dashboard.dashboard_viewer import SerenaDashboardViewer, open_url_in_browser
from serena.jetbrains.launcher import PluginServerLaunchers
from serena.jobs import JobService
from serena.language_backend import BuiltinLanguageBackend, LanguageBackend
from serena.ls_manager import FileChangeEventsLost, LanguageServerManager
from serena.memories.memory_manager import MemoryManager
from serena.project import Project
from serena.prompt_factory import SerenaPromptFactory
from serena.repl.api.cfg_api import ConfigApi
from serena.repl.api.edit_api import EditApi
from serena.repl.api.ext_api import ExternalProjectsApi
from serena.repl.api.fs_api import FsApi
from serena.repl.api.mem_api import MemoryApi
from serena.repl.api.shell_api import ShellApi
from serena.repl.facade import ApiScope, Facade, FacadeMethod
from serena.repl.repl import SerenaRepl
from serena.session import SerenaSession, SessionRegistry
from serena.task_executor import TaskExecutor
from serena.tools import (
    ActivateProjectTool,
    CheckOnboardingPerformedTool,
    GetCurrentConfigTool,
    GetLanguageServerStatusTool,
    InitialInstructionsTool,
    ListMemoriesTool,
    OpenDashboardTool,
    ReadMemoryTool,
    RestartLanguageServerTool,
    SerenaReplTool,
    Tool,
    ToolMarker,
    ToolRegistry,
    tools_base,
)
from serena.util.brain_messages import BrainMcpMessageSender, MessageSender
from serena.util.claude_session_processes import ClaudeProcess, ClaudeSessionProcesses
from serena.util.gui import system_has_usable_display
from serena.util.inspection import iter_subclasses
from serena.util.logging import MemoryLogHandler
from serena.util.session_project_roots import ExplicitProjectRootStore
from solidlsp.ls_config import LanguageServerIdLike
from solidlsp.ls_survival import LANGUAGE_SERVER_KIND, LanguageServerStates
from solidlsp.structural.bridge_process import BRIDGE_KIND, BridgeStates, StructuralBridge
from solidlsp.structural.registry import default_structural_backend_registry
from solidlsp.util import subprocess_util, supervise
from solidlsp.util.descriptor_exhaustion import DescriptorExhaustion
from solidlsp.util.elected_slot import ElectedSlot
from solidlsp.util.serial_executor import SerialExecutor
from solidlsp.util.subprocess_util import terminate_process_tree_with_kill_fallback

if TYPE_CHECKING:
    from mcp.server.connection import Connection

    from serena.cursor import CursorManager
    from serena.gui_log_viewer import GuiLogViewer

import contextvars as _contextvars

_UNSET: object = object()
# Per-MCP-session active project, keyed by id(mcp_ctx.session). The MCP daemon
# holds one SerenaAgent across every connected client; without per-session
# isolation, sessions race on a single global active_project slot and resolve
# paths against each other's projects (see Tool.apply_ex for where this is set).
_SESSION_KEY_VAR: "_contextvars.ContextVar[int | None]" = _contextvars.ContextVar("serena_session_key", default=None)
# In-flight resolved active project for the current call. Read by every
# accessor (get_active_project, the _active_project property) so direct field
# reads scattered across the agent see the per-session value, not the global
# legacy slot.
_ACTIVE_PROJECT_VAR: "_contextvars.ContextVar[object]" = _contextvars.ContextVar("serena_active_project", default=_UNSET)
# IRONCLAD zero-crossover guard. Set to True inside Tool.apply_ex's worker-thread
# closure for every MCP call. While True, the per-session lookup miss path in
# the _active_project getter and get_cursor_manager MUST NOT fall through to the
# legacy single-slot fields (_legacy_active_project, _legacy_cursor_manager) --
# those slots exist only for non-MCP callers (CLI, dashboard, tests) and serving
# them inside an MCP call admits cross-project state confusion between
# simultaneous clients. On a miss, raise/return-None instead.
_MCP_CALL_IN_FLIGHT: "_contextvars.ContextVar[bool]" = _contextvars.ContextVar("serena_mcp_call_in_flight", default=False)
# Pipe-asserted stable session_id for clients connecting via the per-client stdio
# pipe (src/serena/pipe.py + src/serena/daemon_pipe.py). The daemon's pipe
# FrameHandler sets this ContextVar to PipeConnection.session_id BEFORE invoking
# any per-frame dispatch; Tool.apply_ex reads it to derive the session_key,
# routing per-session state under the pipe-asserted UUID rather than
# id(mcp_ctx.session). Stable across the pipe's lifetime, so per-session state
# survives MCP-transport churn (streamable-http reuses the connection but creates
# a fresh mcp_ctx.session per request, which would otherwise rotate the
# id()-derived key on every call).
_PIPE_SESSION_ID_VAR: "_contextvars.ContextVar[str | None]" = _contextvars.ContextVar("serena_pipe_session_id", default=None)
# The hold of the tool call running in this context, set by Tool._issue_call's task for every call of a session (see
# SerenaAgent._pin_session_project_for_call). It follows the session's slot while the call runs: a rebinding of the slot
# by the call itself moves the hold onto the newly bound project (see the _active_project setter).
_CALL_HOLD_VAR: "_contextvars.ContextVar[_CallHold | None]" = _contextvars.ContextVar("serena_call_hold", default=None)

_DASHBOARD_VIEWER_KIND = "serena.dashboard_viewer"
"""The waiting kind of the dashboard viewer's record, whose state names the dashboard's URL."""


log = logging.getLogger(__name__)

_SINGLE_SLOT_SESSION_ID = "single_slot"
"""the id of the Serena session of callers outside any session"""

TTool = TypeVar("TTool", bound="Tool")
T = TypeVar("T")
SUCCESS_RESULT = "OK"


class _CallHold:
    """
    The hold of one tool call in flight on the project it runs on, counted by :meth:`SerenaAgent._is_project_held` like a
    session's slot, so no release stops that project's language servers while the call runs.
    """

    def __init__(self, project: Project | None, session_key: str | int | None = None, session_owner: SerialExecutor | None = None) -> None:
        """
        :param project: the project the call holds, or None while its session holds none
        :param session_key: the key of the calling session, or None outside any session
        :param session_owner: the owner of the calling session the call took as it started, on which the call changes its
            session until it ends
        """
        self.project = project
        self.session_key = session_key
        self.session_owner = session_owner
        self.uncounted: set[int] = set()
        """the identities of the projects whose registration refused to count the call as a holder (it was removed, or
        its registry closed), each added and read on that project's holders owner"""
        self.cursor_manager_uses: list[_CursorManagerUse] = []
        """the uses of the cursor managers the call holds until it ends (see SerenaAgent.get_cursor_manager), each entered on
        its own owner"""


class _MovesJoin:
    """
    The join of the session moves onto a replacement that are posted at once: the end of each move, and the poster's own
    arrival once every move is posted, are counted on one joining owner, which runs the work that follows the moves once
    the last has arrived.
    """

    def __init__(
        self, moves: int, owner: SerialExecutor, then: Callable[[], None], moved: "Future[None]", release: Callable[[], None]
    ) -> None:
        """
        :param moves: the number of moves posted
        :param owner: the joining owner, on which the arrivals are counted and ``then`` runs
        :param then: the work that follows the moves
        :param moved: the future the moves settle, failed if the joining owner has ended
        :param release: the release decision of the replaced project, which ``then`` makes, made instead if the joining
            owner has ended
        """
        self._remaining = moves + 1
        self._owner = owner
        self._then = then
        self._moved = moved
        self._release = release

    def arrive(self) -> None:
        """
        Posts one arrival to the joining owner, without waiting for it.
        """
        self._owner.post(self._count, on_ended=self._fail)

    def _count(self) -> None:
        """
        Counts one arrival, and runs the work that follows the moves once the last has arrived. Runs on the joining owner.
        """
        self._remaining -= 1
        if self._remaining == 0:
            self._then()

    def _fail(self, ended: SerialExecutor.Ended) -> None:
        """
        Fails the moves' future with the end of the joining owner and makes the release decision, unless an earlier arrival
        failed it already.
        """
        try:
            self._moved.set_exception(ended)
        except InvalidStateError:
            return
        self._release()


class CallAlreadyAnsweredError(Exception):
    """
    The refusal of a change to a session's state by a call that has been answered without its outcome.
    """


class _SessionOwner:
    """
    The owner of a session that a call of the session took as it started, through which the call changes the session's state.
    """

    def __init__(self, session_key: str | int, owner: SerialExecutor) -> None:
        """
        :param session_key: the key of the session
        :param owner: the owner
        """
        self.session_key = session_key
        self.owner = owner
        self.task: TaskExecutor.Task | None = None
        """the call's task, set before it is submitted"""

    def refuse_change_of_answered_call(self) -> None:
        """
        Must be called on the owner, in the piece of work that makes the change: every call issued after the answer changes
        the session on the same owner, so a change admitted here precedes each of theirs.

        :raises CallAlreadyAnsweredError: if the call's task was cancelled, at its deadline or otherwise, so that the call was
            answered without its outcome while its body runs on
        """
        if self.task is not None and self.task.future.cancelled():
            raise CallAlreadyAnsweredError(f"{self.task.name} was answered without its outcome and no longer changes its session")


_SESSION_OWNER_VAR: "_contextvars.ContextVar[_SessionOwner | None]" = _contextvars.ContextVar("serena_session_owner", default=None)
"""the owner of the calling session that the task in flight took as it was issued (see :meth:`SerenaAgent.issue_task`)"""


class _CursorManagerUse:
    """
    The use of one cursor manager, from its construction until the agent has dropped it and the last tool call holding it
    has ended. It is one holder of the manager's project instance, so the owner outlives it. Its state is changed on that
    owner alone.
    """

    def __init__(self, cursor_manager: "CursorManager", session_key: str | int | None, owner: SerialExecutor) -> None:
        """
        :param cursor_manager: the manager
        :param session_key: the key of the session the manager serves, or None outside any session
        :param owner: the holders owner in effect for the manager's project at its construction
        """
        self.cursor_manager = cursor_manager
        self.session_key = session_key
        self.owner = owner
        self.calls = 0
        """the tool calls in flight holding the manager whose count reached the owner"""
        self.taken_up: dict[int, None] = {}
        """the tool calls marked in flight on their calling threads whose count has not yet reached the owner; written
        from any thread, a single dict operation each (decision://serena/lock_removal/cursor_manager_call_marks_exception_user_ruled)"""
        self.dropped = False
        """whether the agent no longer keeps the manager"""
        self.closing = False
        """set on the owner, after :attr:`dropped`, before it reads :attr:`taken_up` to close the manager, and kept once it
        closed it; a call that reads either set after marking itself backs out"""
        self.close: Future[None] = Future()
        """the manager's close, running once the owner began it, and done once it ended"""
        self.uncounted = False
        """whether the project's registration refused the use's hold, so that its release counts nothing"""

    def is_over(self) -> bool:
        """
        :return: whether the agent dropped the manager and no tool call holds it or is marked in flight on it
        """
        return self.dropped and self.calls == 0 and not self.taken_up


class _IdleDeadlines:
    """
    The idle deadlines of the watched projects, one per project, fired at their due times by a single thread that alone
    holds them: a deadline armed or cancelled reaches that thread as a message on its queue, so that neither starts a
    thread. Every deadline is due the idle timeout after the thread takes its arming, so the deadlines in effect, kept in
    the order they were armed, are in the order they fall due; a deadline armed anew or cancelled leaves that order at
    once, so nothing superseded is kept. The thread waits on its queue until the earliest deadline falls due, starts with
    the first deadline armed, and ends at :meth:`shutdown`.
    """

    def __init__(self, timeout: float, expire: Callable[[Project], None]) -> None:
        """
        :param timeout: the seconds after its arming at which a deadline falls due
        :param expire: called on the deadlines' thread with the project of each deadline that falls due in effect
        """
        self._timeout = timeout
        self._expire = expire
        # a deadline armed (key, project), a deadline cancelled (key, None), or the shutdown (None)
        self._messages: queue.SimpleQueue[tuple[int, Project | None] | None] = queue.SimpleQueue()
        self._thread = threading.Thread(target=self._serve, name="LanguageServerIdleDeadlines", daemon=True)
        # holds True once a deadline was ever armed
        self._armed: ElectedSlot[bool] = ElectedSlot()
        # the token of the arming that starts the thread, vacated if the start fails
        self._starter: ElectedSlot[object] = ElectedSlot()

    def arm(self, project: Project) -> None:
        """
        Puts in effect the project's deadline, due the timeout from now, in place of the one in effect, if any.

        :param project: the project
        """
        self._armed.claim(True)
        self._messages.put((id(project), project))
        token = object()
        if self._starter.claim(token) is token:
            try:
                self._thread.start()
            except RuntimeError as e:
                # the next arming starts the thread anew, and the messages queued meanwhile wait on the queue for it
                log.error(f"The thread of the idle deadlines could not start: {e}")
                self._thread = threading.Thread(target=self._serve, name="LanguageServerIdleDeadlines", daemon=True)
                self._starter.vacate()

    def cancel(self, project: Project) -> None:
        """
        Withdraws the project's deadline, if one is in effect; before any arming none is, and nothing is queued.

        :param project: the project
        """
        if self._armed.held():
            self._messages.put((id(project), None))

    def shutdown(self) -> None:
        """
        Ends the thread once it has taken the messages sent before; no deadline fires from then on.
        """
        self._messages.put(None)

    def _serve(self) -> None:
        """
        Takes the messages and fires each deadline that falls due in effect, waiting on the queue until the next one is due.
        """
        # the deadline in effect for each project, by the project's identity, in the order they fall due
        in_effect: dict[int, tuple[float, Project]] = {}
        while True:
            wait = max(0.0, next(iter(in_effect.values()))[0] - time.monotonic()) if in_effect else None
            try:
                message = self._messages.get(timeout=wait)
            except queue.Empty:
                # the earliest deadline has fallen due
                self._fire_due(in_effect)
                continue
            if message is None:
                return
            self._take(message, in_effect)
            self._fire_due(in_effect)

    def _take(self, message: tuple[int, Project | None], in_effect: dict[int, tuple[float, Project]]) -> None:
        """
        Withdraws the project's deadline in effect, if any, and puts an armed one in effect last, due the timeout from now.
        """
        key, project = message
        in_effect.pop(key, None)
        if project is not None:
            in_effect[key] = (time.monotonic() + self._timeout, project)

    def _fire_due(self, in_effect: dict[int, tuple[float, Project]]) -> None:
        """
        Fires, in due order, each deadline in effect whose due time has come.
        """
        while in_effect:
            key, (due, project) = next(iter(in_effect.items()))
            if due > time.monotonic():
                return
            del in_effect[key]
            self._expire(project)


class _LanguageServerIdleStop:
    """
    The stop of the language servers of each project a session's slot or the legacy slot holds on which no tool call has
    run for the idle timeout and no call is in flight. The project keeps its language server manager and its slots keep
    holding it, so the next call that asks the manager for a server gets that server restarted.
    """

    def __init__(self, idle_timeout: float, on_stopped: Callable[[Project], None] = lambda project: None) -> None:
        """
        :param idle_timeout: the seconds without a tool call after which a project's language servers are stopped; a value
            of 0 or less stops none
        :param on_stopped: called, on the thread that ends the attempt, with each project after each idle-stop attempt
            for it, once a call waiting for the attempt has been released, whether the attempt stopped its language servers, found it
            holding no language server manager, or its stop_all raised
        """
        self._idle_timeout = idle_timeout
        self._on_stopped = on_stopped
        # what the watch knows of a project is changed on that project's holders owner alone (see Project.holders_owner)
        # the monotonic time each watched project instance was last in use, keyed by the instance's identity
        self._last_use: dict[int, float] = {}
        # the stop of each watched project whose servers are being stopped, keyed by the project's identity, set once the
        # stop has finished; a call taking the project up waits on it
        self._stopping: dict[int, threading.Event] = {}
        # the number of tool calls in flight holding each watched project instance, keyed by the instance's identity
        self._calls: dict[int, int] = {}
        # the calls that took up each project instance and have not put it down, by instance and call identity
        self._calls_taken_up: dict[int, dict[int, None]] = {}
        # the idle deadline of each watched project no call is in flight on: armed at its last use, cancelled as a call
        # takes it up, and firing the project's stop
        self._deadlines = _IdleDeadlines(idle_timeout, self._expire)
        self._shutdown = threading.Event()

    def record_use(self, project: Project) -> None:
        """
        Records that a project is in use now: a session bound it, or a tool call on it ended. The record is posted to the
        project's holders owner, after the work submitted there before it; the caller does not wait for it.

        :param project: the project in use
        """

        def record() -> None:
            self._last_use[id(project)] = time.monotonic()
            self._arm(project)

        project.holders_owner.post(record)

    def forget(self, project: Project) -> None:
        """
        Forgets the use of a project that nothing holds any longer. Must be called on the project's holders owner.

        :param project: the project
        """
        self._last_use.pop(id(project), None)
        self._calls_taken_up.pop(id(project), None)
        self._cancel(project)

    def take_up(self, project: Project, call: object) -> None:
        """
        Publishes a tool call as in flight on a project, before the call's check for a stop under way (see
        :meth:`wait_for_stop`), so that a stop deciding after it sees the call. Called on any thread.

        :param project: the project the call takes up
        :param call: the call
        """
        self._calls_taken_up.setdefault(id(project), {})[id(call)] = None

    def put_down(self, project: Project, call: object) -> None:
        """
        Withdraws a tool call published by :meth:`take_up` as in flight on a project. Called on any thread.

        :param project: the project the call took up
        :param call: the call
        """
        taken_up = self._calls_taken_up.get(id(project))
        if taken_up is not None:
            taken_up.pop(id(call), None)

    def begin_call(self, project: Project) -> None:
        """
        Counts a tool call that holds a project from now on. Must be called on the project's holders owner.

        :param project: the project the call holds
        """
        self._calls[id(project)] = self._calls.get(id(project), 0) + 1
        self._cancel(project)

    def end_call(self, project: Project) -> None:
        """
        Counts a tool call that no longer holds a project, and records that the call used the project until now. Must be
        called on the project's holders owner.

        :param project: the project the call held
        """
        remaining = self._calls.pop(id(project)) - 1
        self._last_use[id(project)] = time.monotonic()
        if remaining > 0:
            self._calls[id(project)] = remaining
        else:
            self._arm(project)

    def shutdown(self) -> None:
        """
        Cancels every idle deadline; no deadline armed from now on stops a project's servers.
        """
        self._shutdown.set()
        self._deadlines.shutdown()

    def _arm(self, project: Project) -> None:
        """
        Arms a project's idle deadline anew, in place of the one armed before, which stops the project's servers once the
        idle timeout has passed. Must be called on the project's holders owner.

        :param project: the project last used now
        """
        if self._idle_timeout <= 0 or self._shutdown.is_set():
            return
        self._deadlines.arm(project)

    def _cancel(self, project: Project) -> None:
        """
        Cancels a project's idle deadline, if one is armed. Must be called on the project's holders owner.

        :param project: the project
        """
        self._deadlines.cancel(project)

    def _expire(self, project: Project) -> None:
        """
        Hands the stop of the servers of a project whose idle deadline has passed to the project's holders owner, waiting
        for nothing, so that no project's work holds up the deadlines of another. Runs on the thread of the deadlines.

        :param project: the project
        """
        if self._shutdown.is_set():
            return

        def ended(failure: SerialExecutor.Ended) -> None:
            log.error(f"Error stopping the language servers of idle project '{project.project_name}': {failure}")

        project.holders_owner.post(lambda: self._stop(project), on_ended=ended)

    def wait_for_stop(self, project: Project) -> None:
        """
        Waits until a stop of the project's language servers that is under way has finished.

        :param project: the project a tool call has just taken up
        """
        stop = self._stopping.get(id(project))
        if stop is not None:
            stop.wait()

    def _stop(self, project: Project) -> None:
        """
        Begins the stop of the language servers of an idle project, unless a tool call took it up or used it in the
        meantime, leaving its language server manager attached, and returns without waiting for the servers to stop. The
        decision is taken on the project's holders owner, at once when called there, as an expiry does. A call that takes
        the project up while the stop is under way waits for it to finish (see :meth:`wait_for_stop`).

        :param project: the idle project
        """
        # the decision, taken on the thread a call takes the project up and records its use on
        stop = project.holders_owner.run(lambda: self._begin_stop(project))
        if stop is None:
            return

        # the stop, begun on the project's own owner thread, which waits on no other, and ended at once if that thread has
        # ended
        project.post_language_server_manager_work(
            lambda: self._stop_servers(project, stop), on_ended=lambda ended: self._end_stop(project, stop)
        )

    def _begin_stop(self, project: Project) -> threading.Event | None:
        """
        Publishes a stop of an idle project's language servers, unless a call took the project up or used it since it was
        found idle, or a stop of its servers is already under way: that stop stops them, and a call restarting them arms
        the deadline anew as it ends. The stop is published before the check for calls in flight, which a call taking the
        project up publishes itself in before its check for a stop under way, so that one of the two sees the other. Runs
        on the project's holders owner.

        :param project: the idle project
        :return: the stop, now under way, or None if a call took the project up or used it, or a stop is under way
        """
        key = id(project)
        if key in self._stopping:
            return None
        stop = threading.Event()
        self._stopping[key] = stop
        in_flight = key in self._calls or bool(self._calls_taken_up.get(key))
        idle = time.monotonic() - self._last_use.get(key, time.monotonic()) >= self._idle_timeout
        if in_flight or not idle:
            self._stopping.pop(key, None)
            stop.set()
            return None
        return stop

    def _stop_servers(self, project: Project, stop: threading.Event) -> None:
        """
        Stops the servers of an idle project's language server manager on a thread of their own, holding back the project's
        later work until they have stopped. Runs as work on the project's language server manager.

        :param project: the idle project
        :param stop: the stop under way
        """
        manager = project.language_server_manager
        if manager is None:
            self._end_stop(project, stop)
            return
        log.info(f"No tool call has used project '{project.project_name}' for {self._idle_timeout:g} s; stopping its language servers ...")
        project.hold_language_server_manager_work_while(
            f"StopIdleLanguageServers[{project.project_name}]",
            lambda: manager.stop_all(save_cache=True, stop_file_change_watch=False),
            lambda result, error: self._end_stop(project, stop, error),
        )

    def _end_stop(self, project: Project, stop: threading.Event, error: BaseException | None = None) -> None:
        """
        Ends a stop: withdraws it on the project's holders owner, lets the calls waiting for the stop go on, and then
        reports the attempt to the listener of idle stops.

        :param project: the idle project
        :param stop: the stop under way
        :param error: the failure of the servers' stop, if any, which is logged
        """
        if error is not None:
            log.warning(f"Error stopping the language servers of project '{project.project_name}': {error}", exc_info=error)

        def withdraw() -> None:
            if self._stopping.get(id(project)) is stop:
                del self._stopping[id(project)]

        project.holders_owner.post(withdraw)
        stop.set()
        self._on_stopped(project)


class ProjectNotFoundError(Exception):
    pass


class AvailableTools(ToStringMixin):
    """
    Represents the set of available/exposed tools of a SerenaAgent.
    """

    def __init__(self, tools: list[Tool]):
        """
        :param tools: the list of available tools
        """
        self.tools = tools
        self.tool_names = sorted([tool.get_name_from_cls() for tool in tools])
        """
        the list of available tool names, sorted alphabetically
        """
        self._tool_name_set = set(self.tool_names)
        self.tool_marker_names = set()
        for marker_class in iter_subclasses(ToolMarker):
            for tool in tools:
                if isinstance(tool, marker_class):
                    self.tool_marker_names.add(marker_class.__name__)

    def __len__(self) -> int:
        return len(self.tools)

    def _tostring_object_info(self) -> str:
        return list_string(self.tool_names, brackets=None)

    def contains_tool_name(self, tool_name: str) -> bool:
        return tool_name in self._tool_name_set

    def contains_tool_class(self, tool_class: type[Tool]) -> bool:
        return self.contains_tool_name(tool_class.get_name_from_cls())


class ToolSet:
    """
    Represents a set of tools by their names.
    """

    LEGACY_TOOL_NAME_MAPPING: dict[str, str] = {}
    """
    maps legacy tool names to their new names for backward compatibility
    """

    def __init__(self, tool_names: set[str]) -> None:
        self._tool_names = tool_names

    def __len__(self) -> int:
        return len(self._tool_names)

    @classmethod
    def default(cls) -> "ToolSet":
        """
        :return: the default tool set, which contains all tools that are enabled by default
        """
        from serena.tools import ToolRegistry

        return cls(set(ToolRegistry().get_tool_names_default_enabled()))

    def apply(self, *tool_inclusion_definitions: "ToolInclusionDefinition") -> "ToolSet":
        """
        Applies one or more tool inclusion definitions to this tool set,
        resulting in a new tool set.

        :param tool_inclusion_definitions: the definitions to apply
        :return: a new tool set with the definitions applied
        """
        from serena.tools import ToolRegistry

        def get_updated_tool_name(tool_name: str) -> str:
            """Retrieves the updated tool name if the provided tool name is deprecated, logging a warning."""
            if tool_name in self.LEGACY_TOOL_NAME_MAPPING:
                new_tool_name = self.LEGACY_TOOL_NAME_MAPPING[tool_name]
                log.warning("Tool name '%s' is deprecated, please use '%s' instead", tool_name, new_tool_name)
                return new_tool_name
            return tool_name

        def is_marker(name: str) -> bool:
            return name.startswith("ToolMarker")

        def get_marker(name: str) -> type[ToolMarker] | None:
            marker_cls = getattr(tools_base, name, None)
            if marker_cls is not None and issubclass(marker_cls, ToolMarker):
                return marker_cls
            return None

        registry = ToolRegistry()
        tool_names = set(self._tool_names)
        for definition in tool_inclusion_definitions:
            if definition.is_fixed_tool_set():
                tool_names = set()
                for fixed_tool in definition.fixed_tools:
                    fixed_tool = get_updated_tool_name(fixed_tool)
                    if registry.check_valid_tool_name(fixed_tool, " (in fixed tools set)"):
                        tool_names.add(fixed_tool)
                log.info(f"{definition} defined a fixed tool set with {len(tool_names)} tools: {', '.join(tool_names)}")
            else:
                included_tools = []
                excluded_tools = []
                for included_tool in definition.included_optional_tools:
                    if is_marker(included_tool):
                        marker_class = get_marker(included_tool)
                        if marker_class is None:
                            log.warning(f"Tool marker '{included_tool}' not found; skipping inclusion.")
                            continue
                        for reg_tool in registry.iter_registered_tools():
                            if reg_tool.has_marker(marker_class) and reg_tool.tool_name not in tool_names:
                                tool_names.add(reg_tool.tool_name)
                                included_tools.append(reg_tool.tool_name)
                    else:
                        included_tool = get_updated_tool_name(included_tool)
                        if (
                            registry.check_valid_tool_name(included_tool, " (in included optional tools)")
                            and included_tool not in tool_names
                        ):
                            tool_names.add(included_tool)
                            included_tools.append(included_tool)
                for excluded_tool in definition.excluded_tools:
                    if is_marker(excluded_tool):
                        marker_class = get_marker(excluded_tool)
                        if marker_class is None:
                            log.warning(f"Tool marker '{excluded_tool}' not found; skipping exclusion.")
                            continue
                        for tool_name in list(tool_names):
                            reg_tool = registry.get_registered_tool_by_name(tool_name)
                            if reg_tool.has_marker(marker_class):
                                tool_names.remove(tool_name)
                                excluded_tools.append(tool_name)
                    else:
                        excluded_tool = get_updated_tool_name(excluded_tool)
                        registry.check_valid_tool_name(excluded_tool, " (in excluded tools)")
                        if excluded_tool in tool_names:
                            tool_names.remove(excluded_tool)
                            excluded_tools.append(excluded_tool)
                if included_tools:
                    log.info(f"{definition} included {len(included_tools)} tools: {', '.join(included_tools)}")
                if excluded_tools:
                    log.info(f"{definition} excluded {len(excluded_tools)} tools: {', '.join(excluded_tools)}")
        return ToolSet(tool_names)

    def without_editing_tools(self) -> "ToolSet":
        """
        :return: a new tool set that excludes all tools that can edit
        """
        from serena.tools import ToolRegistry

        registry = ToolRegistry()
        tool_names = set(self._tool_names)
        for tool_name in self._tool_names:
            if registry.get_tool_class_by_name(tool_name).can_edit():
                tool_names.remove(tool_name)
        return ToolSet(tool_names)

    def get_tool_names(self) -> set[str]:
        """
        Returns the names of the tools that are currently included in the tool set.
        """
        return self._tool_names

    def includes_name(self, tool_name: str) -> bool:
        return tool_name in self._tool_names

    def to_available_tools(self, all_tools: dict[type[Tool], Tool]) -> AvailableTools:
        return AvailableTools([t for t in all_tools.values() if self.includes_name(t.get_name())])


class ActiveModes:
    _mode_instances: dict[str, SerenaAgentMode] = {}

    def __init__(self, background_base_modes: Sequence[SerenaAgentMode] | None = None) -> None:
        """
        :param background_base_modes: base modes that are always active in the background and will not be removed
            by applications of mode selection definitions via method `apply`
        """
        self._background_base_modes = background_base_modes or []
        self._configured_base_modes: Sequence[str] | None = None
        self._configured_default_modes: Sequence[str] | None = None
        self._added_modes: set[str] = set()
        self._dynamically_activated_mode_names: set[str] = set()
        """
        the subset of active mode names that are dynamically activated (not necessarily enabled after project change)
        """
        self._active_mode_names: Sequence[str] = []
        """
        the full list of active mode names (not including background base modes)
        """

    def apply(self, mode_selection: ModeSelectionDefinition) -> None:
        log.debug("Applying mode selection definition %s", mode_selection)

        # apply overrides
        if isinstance(mode_selection, ModeSelectionDefinitionWithBaseModes):
            if mode_selection.base_modes is not None:
                self._configured_base_modes = mode_selection.base_modes
        if mode_selection.default_modes is not None:
            self._configured_default_modes = mode_selection.default_modes
        log.debug("Current mode selection: base_modes=%s, default_modes=%s", self._configured_base_modes, self._configured_default_modes)

        # apply added modes (if any)
        if isinstance(mode_selection, ModeSelectionDefinitionWithAddedModes):
            if mode_selection.added_modes:
                log.debug("Adding modes: %s", mode_selection.added_modes)
                self._added_modes.update(mode_selection.added_modes)
                log.debug("Current added modes: %s", self._added_modes)

        self._dynamically_activated_mode_names = set(self._configured_default_modes or []) | self._added_modes
        self._active_mode_names = sorted(set(self._configured_base_modes or []) | self._dynamically_activated_mode_names)

    def get_mode_names(self) -> Sequence[str]:
        """
        :return: the ordered list of active mode names (not including the non-user-facing background base modes)
        """
        return self._active_mode_names

    @classmethod
    def get_mode_instance(cls, mode_name: str) -> SerenaAgentMode:
        if mode_name not in cls._mode_instances:
            cls._mode_instances[mode_name] = SerenaAgentMode.load(mode_name)
        return cls._mode_instances[mode_name]

    def get_modes(self, include_background_base_modes: bool = False) -> Sequence[SerenaAgentMode]:
        result: list[SerenaAgentMode] = []
        if include_background_base_modes:
            result.extend(self._background_base_modes)
        result.extend([self.get_mode_instance(mode_name) for mode_name in self._active_mode_names])
        return result

    def get_dynamically_activated_modes(self) -> Sequence[SerenaAgentMode]:
        return [self.get_mode_instance(mode_name) for mode_name in self._dynamically_activated_mode_names]

    def get_base_modes(self, include_background_base_modes: bool = False) -> Sequence[SerenaAgentMode]:
        result: list[SerenaAgentMode] = []
        if include_background_base_modes:
            result.extend(self._background_base_modes)
        result.extend([self.get_mode_instance(mode_name) for mode_name in self._configured_base_modes or []])
        return result


class ProjectPromptProvisionStatus:
    """
    Manages the status of the provision of project-specific prompts, per client session: a project activation changes the
    status of the activating session only, since it activates the project for that session only
    """

    @dataclass
    class SessionStatus:
        mode_prompts_provided: bool = False
        project_activation_message_provided: bool = False
        newly_activated_mode_names: set[str] = field(default_factory=set)
        """
        the names of the modes that have been newly activated (by dynamic project activation) in the session and for which
        prompts must still be provided (either in the system prompt or via the activation message)
        """

    def __init__(self) -> None:
        self._session_status_dict: dict[str, ProjectPromptProvisionStatus.SessionStatus] = defaultdict(lambda: self.SessionStatus())

    def _get_session_status(self, session_id: str) -> SessionStatus:
        return self._session_status_dict[session_id]

    def on_project_activated(self, session_id: str, newly_activated_mode_names: set[str] | None) -> None:
        """
        Resets the status of the given session, whose project has been (re-)activated.

        :param session_id: the client session ID
        :param newly_activated_mode_names: the names of the modes that the activation newly activated in the session
        """
        self._session_status_dict[session_id] = self.SessionStatus(newly_activated_mode_names=set(newly_activated_mode_names or ()))

    def is_mode_prompt_already_provided(self, mode_name: str, session_id: str) -> bool:
        """
        :param mode_name: the mode name
        :param session_id: the client session ID
        :return: whether the mode name was already provided (in a project-specific activation message) and therefore
            should not be included again (in the Serena instructions manual)
        """
        session_status = self._get_session_status(session_id)
        if not session_status.mode_prompts_provided:
            return False
        return mode_name in session_status.newly_activated_mode_names

    def get_modes_with_prompts_to_be_provided_for_project_activation(self, session_id: str) -> list[SerenaAgentMode]:
        """
        Gets the modes that have been newly activated and for which prompts still need to be provided
        (in dynamic project activation message).

        :param: session_id: the client session ID
        :return: the modes
        """
        result = []

        # Note: We always want to provide the prompts of newly activated modes in the activation message
        #   because some clients (e.g. Claude Desktop) use a single session for all chats.
        #   Therefore, we view project activation as an "entry action", which must always provide
        #   all the information that is relevant to the project
        # Because of this, we cannot use a condition like this:
        #   new_mode_prompts_must_be_provided_for_activation = not self._get_session_status(session_id).mode_prompts_provided
        new_mode_prompts_must_be_provided_for_activation = True

        if new_mode_prompts_must_be_provided_for_activation:
            for mode_name in self._get_session_status(session_id).newly_activated_mode_names:
                mode = ActiveModes.get_mode_instance(mode_name)
                if mode.has_prompt():
                    result.append(mode)
        return result

    def mark_mode_prompts_as_provided(self, session_id: str) -> None:
        """
        Marks the prompts for all newly activated modes as provided, so that they will not be included in the project activation message.

        :param session_id: the client session ID
        """
        self._get_session_status(session_id).mode_prompts_provided = True

    def mark_project_activation_message_as_provided(self, session_id: str) -> None:
        """
        Marks the project activation message as provided, so that it will not be included again in case of multiple activations of the same project.

        :param session_id: the client session ID
        """
        self._get_session_status(session_id).project_activation_message_provided = True

    def is_project_activation_message_already_provided(self, session_id: str) -> bool:
        """
        :param session_id: the client session ID
        :return: whether the project activation message was already provided and therefore should not be included again
        """
        return self._get_session_status(session_id).project_activation_message_provided


class DashboardManager:
    class Mode(Enum):
        BROWSER = "browser"
        """
        Open the dashboard in the default browser; supported on all platforms.
        """
        WEBVIEW = "app"
        """
        Open the dashboard via a native window (using pywebview) which minimises to the tray;
        supported on Windows and macOS (but on macOS, tray apps for multiple instances accumulate 
        in the top bar, which users may not want)
        """
        TRAY_MANAGER = "tray_manager"
        """
        Register dashboard instance with a central manager tray app (single tray icon for all instances), 
        spawning the tray manager if not already running; supported on macOS and Windows.
        """

        @classmethod
        def from_platform(cls) -> "DashboardManager.Mode":
            match platform.system():
                case "Windows":
                    return cls.WEBVIEW
                case "Darwin":
                    return cls.TRAY_MANAGER
                case _:
                    return cls.BROWSER

        def is_supported(self) -> bool:
            """
            :return: whether the mode is supported on the current platform
            """
            if self == DashboardManager.Mode.WEBVIEW:
                return SerenaDashboardViewer.is_current_platform_supported()
            elif self == DashboardManager.Mode.TRAY_MANAGER:
                return SerenaDashboardTrayManager.is_current_platform_supported()
            else:
                return True

        @classmethod
        def resolve(cls, mode_str: str | None) -> "DashboardManager.Mode":
            """
            :param mode_str: the requested mode's value, or None for the platform default
            :return: the requested mode if it is valid and supported on the current platform, else the platform default;
                a fallback from an invalid or unsupported request is logged as a warning
            """
            if mode_str is None:
                return cls.from_platform()
            try:
                mode = cls(mode_str)
            except ValueError:
                mode = cls.from_platform()
                log.warning(f"Invalid dashboard interface mode '{mode_str}' specified; falling back to platform default '{mode.value}'.")
                return mode
            if not mode.is_supported():
                fallback_mode = cls.from_platform()
                log.warning(
                    f"Dashboard interface mode '{mode.value}' is not supported on the current platform; "
                    f"falling back to '{fallback_mode.value}'."
                )
                return fallback_mode
            return mode

    def __init__(self, open_dashboard_on_launch: bool, mode_str: str | None = None):
        # the port and URL the dashboard serves on, set by serve_on once its bind has ended
        self._port: int | None = None
        self.url: str | None = None
        self._mode = self.Mode.resolve(mode_str)
        self._open_dashboard_on_launch = open_dashboard_on_launch
        # the project activated last, given by each activation and registered with the tray
        self._active_project: Project | None = None
        self._dashboard_viewer_process: supervise.Popen | None = None
        # the owner thread of every exchange with the tray manager, which it runs one at a time, in submission order; it
        # starts with the first exchange and ends at the shutdown
        self._tray_manager_work = (
            SerialExecutor("DashboardTrayManager", starts_on_first_work=True) if self._mode == self.Mode.TRAY_MANAGER else None
        )
        # set once shutdown() has begun; read by each start before it starts anything
        self._stopped = threading.Event()

    def serve_on(self, port: int, host_listen_address: str) -> None:
        """
        Sets the port the dashboard serves on and its URL, once the dashboard's bind has ended; called before :meth:`start`.

        :param port: the port the dashboard is bound to
        :param host_listen_address: the address the dashboard listens on
        """
        dashboard_host = "localhost" if host_listen_address == "0.0.0.0" else host_listen_address
        self._port = port
        self.url = f"http://{dashboard_host}:{port}/dashboard/index.html"

    @property
    def served_url(self) -> str:
        """
        :return: the URL the dashboard serves on
        :raises RuntimeError: if :meth:`serve_on` has not set it, the dashboard's bind not having ended
        """
        if self.url is None:
            raise RuntimeError("the dashboard manager has no URL before its dashboard's bind has ended")
        return self.url

    @property
    def served_port(self) -> int:
        """
        :return: the port the dashboard serves on
        :raises RuntimeError: if :meth:`serve_on` has not set it, the dashboard's bind not having ended
        """
        if self._port is None:
            raise RuntimeError("the dashboard manager has no port before its dashboard's bind has ended")
        return self._port

    def start(self) -> threading.Thread | None:
        """
        Starts the interface for the resolved mode: the viewer, the tray registration (on its own thread, giving the
        project active when it registers) or the browser, so a shutdown that begins while the browser opens may leave its
        tab open. Once shut down it starts none; the registration checks itself.

        :return: the registration's thread in tray-manager mode, else None
        """
        if self._mode == self.Mode.TRAY_MANAGER:
            init_fn = lambda: self._tray_manager_register(open_on_launch=self._open_dashboard_on_launch)
            registration = threading.Thread(target=init_fn, name="init-DashboardTrayManager", daemon=True)
            registration.start()
            return registration
        if self._mode == self.Mode.WEBVIEW:
            self._start_viewer_unless_stopped(minimized=not self._open_dashboard_on_launch)
            return None
        if self._open_dashboard_on_launch and not self._stopped.is_set():
            if not system_has_usable_display():
                log.info("Not opening the Serena dashboard because no usable display was detected.")
            else:
                self.open_dashboard_in_browser()
        return None

    def _start_viewer_unless_stopped(self, minimized: bool) -> None:
        """
        Starts the dashboard viewer unless the manager has been shut down. The viewer is installed before the stop is read
        again, and a shutdown sets the stop before it reads the viewer, so a shutdown that lands while the viewer starts is
        seen by one side or both, and the viewer is unset and terminated.

        :param minimized: whether the viewer starts minimized
        """
        if self._stopped.is_set():
            return
        viewer = self._start_dashboard_viewer(minimized=minimized)
        self._dashboard_viewer_process = viewer
        if self._stopped.is_set() and viewer is not None:
            self._dashboard_viewer_process = None
            viewer.terminate()

    def open_dashboard_in_browser(self) -> None:
        open_url_in_browser(self.served_url, use_subprocess=True)

    @staticmethod
    def _start_dashboard_viewer_process_function(url: str, minimized: bool) -> None:
        """
        Main function of the subprocess for starting the dashboard viewer
        """
        try:
            SerenaDashboardViewer(url, start_minimized=minimized).run()
        except webview.errors.WebViewException as e:
            log.warning(f"Could not open Serena Dashboard viewer. Cause:\n{e}")
            # Fall back to opening the browser window if the window was supposed to be shown directly
            if not minimized:
                open_url_in_browser(url, use_subprocess=True)

    def _start_dashboard_viewer(self, minimized: bool) -> supervise.Popen | None:
        """
        Starts the dashboard viewer (in a separate process) or, if the current platform does not support it,
        opens the dashboard in the default web browser.

        :param minimized: whether the dashboard viewer should be started minimized (if supported on the current platform).
            If the viewer is not supported on the current platform, then this controls whether to open the browser window.
        :return: the viewer process, started or taken over, or None if there is none
        """
        if not system_has_usable_display():
            log.info("Not starting the Serena dashboard viewer because no usable display was detected.")
            return None
        if SerenaDashboardViewer.is_current_platform_supported():
            # the viewer of this dashboard an ended instance started, or else a new one
            return self._adopt_dashboard_viewer(self.served_url) or self._new_dashboard_viewer(minimized)
        else:
            log.info("Not starting Serena dashboard viewer because the current platform does not support it; using browser-based fallback")
            if not minimized:
                self.open_dashboard_in_browser()

    def _new_dashboard_viewer(self, minimized: bool) -> supervise.Popen:
        """
        :param minimized: whether the viewer starts minimized.
        :return: a viewer of this dashboard, started now. It watches no pid of serena's, since it outlives serena as a
            language server does (bug://serena/language_server/initialize/process_id/client/watch), and is held as one
            is: its supervisor ends it once no instance has held it for the holder grace.
        """
        program = "import sys; from serena.agent import DashboardManager; DashboardManager._start_dashboard_viewer_process_function(sys.argv[1], sys.argv[2] == 'True')"
        return supervise.Popen(
            [sys.executable, "-c", program, self.served_url, str(minimized)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            call_id="",
            waiting=supervise.Waiting.of(_DASHBOARD_VIEWER_KIND, {"url": self.served_url}),
            keep=True,
            held=True,
        )

    @staticmethod
    def _adopt_dashboard_viewer(url: str) -> supervise.Popen | None:
        """
        :param url: the dashboard's URL.
        :return: a live viewer of that URL an ended instance started, now this instance's, so that no second viewer is
            started (pg://brain/daemon/restart/readoption), or None when there is none.
        :raises OSError: when this instance could not be recorded the holder of that viewer.
        """
        found = supervise.records()
        try:
            for record in found:
                waiting = record.waiting
                if waiting.kind != _DASHBOARD_VIEWER_KIND or waiting.state != {"url": url} or waiting.started_by_a_live_instance():
                    continue
                if not record.outcome().ended:
                    return DashboardManager._adopted_viewer(record)
            return None
        finally:
            for record in found:
                record.close()

    @staticmethod
    def _adopted_viewer(record: supervise.Record) -> supervise.Popen:
        """
        :return: the live viewer the record names, taken over by this instance, which is named its holder, so its
            supervisor does not end it while this instance lives.
        :raises NotHeld: when the viewer's spec names no holder, which no viewer serena starts does; this instance's handle
            on it is let go first.
        :raises OSError: when the holder could not be recorded, so its supervisor would end it once the grace passes; this
            instance's handle on it is let go first.
        """
        adopted = supervise.Popen.adopt(record.path)
        try:
            supervise.name_holder_where_watched(record.path, os.getpid(), supervise.own_start_time())
        except OSError:
            adopted.close_streams()
            raise
        return adopted

    @property
    def viewer_process(self) -> supervise.Popen | None:
        """
        :return: the viewer process this manager started or took over, if any.
        """
        return self._dashboard_viewer_process

    def _tray_manager_register(self, open_on_launch: bool) -> None:
        """
        Ensure the tray manager is running and register this dashboard instance with it, showing the project active at
        registration, on the owner of the exchanges with the tray manager. A shutdown sets the stop before it unregisters,
        and the stop is read again before and after the registration, so a shutdown that lands while this registers leaves
        the dashboard unregistered, and one that lands while the tray is made sure to run opens no viewer.

        :param open_on_launch: whether the dashboard should be opened immediately
        """
        assert self._tray_manager_work is not None
        with LogTime("Dashboard tray manager initialisation"):
            # a shutdown that came first has ended the owner
            with suppress(SerialExecutor.Ended):
                self._tray_manager_work.run(functools.partial(self._register_with_tray_manager, open_on_launch))

    def _register_with_tray_manager(self, open_on_launch: bool) -> None:
        """
        Registers this dashboard instance with the tray manager unless the manager has been shut down (see
        :meth:`_tray_manager_register`); runs on the owner of the exchanges with the tray manager.

        :param open_on_launch: whether the dashboard should be opened immediately
        """
        if self._stopped.is_set():
            return
        SerenaDashboardTrayManager.ensure_running()
        if self._stopped.is_set():
            return
        SerenaDashboardTrayManager.register_instance(
            port=self.served_port,
            dashboard_url=self.served_url,
            project=self._active_project_name(),
            started_at=datetime.now().isoformat(timespec="seconds"),
            open_viewer=open_on_launch,
        )
        if self._stopped.is_set():
            SerenaDashboardTrayManager.unregister_instance(port=self.served_port)

    def shutdown(self) -> None:
        """
        Terminates the viewer process (if any) and unregisters from the tray manager (if applicable); a start or tray
        registration that reads the stop after this begins starts nothing, and one already past that read unregisters or
        terminates what it started, though a browser tab or tray viewer it opened stays open.
        """
        self._stopped.set()
        viewer = self._dashboard_viewer_process
        if viewer is not None:
            self._dashboard_viewer_process = None
            log.info("Stopping the dashboard viewer process ...")
            viewer.terminate()
        if self._mode == self.Mode.TRAY_MANAGER and self._port is not None:
            SerenaDashboardTrayManager.unregister_instance(port=self._port)
        # the exchanges end with the shutdown: an update or registration submitted after it exchanges nothing
        if self._tray_manager_work is not None:
            self._tray_manager_work.retire()

    def update_active_project(self, project: Project | None) -> None:
        """
        Takes, in tray-manager mode, the project an activation made active and, once the dashboard serves, pushes it to
        the tray; on the owner of the exchanges with the tray manager, so a registration still to come registers it and
        one already done is pushed it. An update that meets the dashboard's shutdown exchanges nothing. Other modes show
        no project.

        :param project: the project the activation made active
        """
        tray_manager_work = self._tray_manager_work
        if tray_manager_work is None:
            return

        def update() -> None:
            self._active_project = project
            if self._port is not None and not self._stopped.is_set():
                SerenaDashboardTrayManager.update_project(port=self._port, project=self._active_project_name())

        # posted, so the activation waits on no exchange with the tray manager; work posted once the owner has ended with
        # the shutdown is not run
        tray_manager_work.post(update)

    def _active_project_name(self) -> str | None:
        """
        :return: the name of the project the last activation gave the manager, or None if it gave none or no project
        """
        project = self._active_project
        return project.project_name if project is not None else None


class _ShutdownOnDescriptorExhaustion(DescriptorExhaustion.Responder):
    """
    The answer of an agent's process to running out of file descriptors: the agent's shutdown, which ends the process so
    that its supervisor starts a fresh one.
    """

    def __init__(self, agent: "SerenaAgent") -> None:
        """
        :param agent: the agent whose shutdown ends the process
        """
        self._agent = agent

    def respond(self) -> None:
        # the shutdown, on a thread of its own: a report may come from any thread, owner threads included, and the
        # shutdown waits for language servers to stop
        threading.Thread(target=self._agent.shutdown, name="ShutdownOnDescriptorExhaustion", daemon=True).start()


class _AgentDashboardServingListener(DashboardServingListener):
    """
    The agent's dashboard serving listener, which holds the outcome of the dashboard's bind: once the dashboard is
    bound, it starts the agent's dashboard manager and holds the dashboard URL; a failure is logged and held.
    """

    def __init__(self, agent: "SerenaAgent") -> None:
        self._agent = agent
        self._ended = threading.Event()
        self._url: str | None = None
        self._error: Exception | None = None

    def on_serving(self, port: int) -> None:
        self._url = self._agent.start_dashboard_manager(port)
        self._ended.set()

    def on_failed(self, error: Exception) -> None:
        if isinstance(error, DashboardShutDownError):
            log.info("Serena web dashboard stopped before it served: %s", error)
        else:
            log.error("Serena web dashboard could not be started: %s", error)
        self._error = error
        self._ended.set()

    def wait_for_url(self) -> str:
        """
        Waits for the dashboard's bind to end.

        :return: the URL of the dashboard
        :raises Exception: the error that prevented the dashboard from serving
        """
        self._ended.wait()
        if self._error is not None:
            raise self._error
        assert self._url is not None
        return self._url

    def get_log_inspection_instructions(self) -> str:
        """
        :return: without waiting, where the dashboard's live logs can be inspected: its URL while it serves, that it
            is starting while its bind is in flight, that it has stopped, or the error that prevented it from serving
        """
        if self._error is not None:
            return f"The web dashboard could not be started ({self._error}), so its live logs are not available."
        if self._url is not None and self._agent.get_dashboard_url() is None:
            return "The web dashboard has stopped, so its live logs are not available."
        if self._url is not None:
            return f"Live logs can be inspected via the dashboard at {self._url}"
        return "The web dashboard is starting; its live logs can be inspected there once it serves."


@dataclass(frozen=True)
class _PromptRendering:
    """
    A prompt template as rendered with one memory manager, with the version of the memories it was rendered from.
    """

    text: str
    memory_manager: MemoryManager
    memory_version: tuple[int, int] | None

    def is_current(self, memory_manager: MemoryManager) -> bool:
        """
        :param memory_manager: the memory manager a prompt is to be rendered with
        :return: whether rendering the template with ``memory_manager`` would give this rendering's text: it was rendered
            with that memory manager, and the memories have not changed since, by serena or outside it
        """
        if memory_manager is not self.memory_manager or self.memory_version is None:
            return False
        return memory_manager.version() == self.memory_version


class SerenaAgent:
    _ending_process: bool = False
    """whether the process is ending with the agent (see :meth:`mark_ending_process`); the ends of sessions then release
    the kept processes they drop rather than stopping them"""

    def _init_holder_state(self) -> None:
        """
        Creates the owners of the agent's session state and the records of who holds which project instance. A session's
        owner, one per session key (None for the legacy slot), changes that session's slot, cursor manager, close
        registration and task executor, from the session's first use to its eviction or the shutdown. A project's holders
        owner (Project.holders_owner) changes who holds the project, counted in Project.holds, and decides on its release.
        A session's owner may wait on a project's, never the other way round, and none waits on another of its own level.
        """
        self._session_owners: dict[str | int | None, SerialExecutor] = {}
        self._init_ended_session_index()
        # the hold of each tool call in flight (see _pin_session_project_for_call), which keeps its project's servers running
        self._projects_held_by_calls: dict[int, _CallHold] = {}
        # by instance identity, the sessions whose slot holds it and those whose cursor manager is built over it
        self._session_keys_by_project: dict[int, set[str | int]] = {}
        self._cursor_session_keys_by_project: dict[int, set[str | int]] = {}
        # the use of each cursor manager not yet over, by the manager's identity; each entry is changed on the use's owner
        self._cursor_manager_uses: dict[int, _CursorManagerUse] = {}
        # the closes of cursor managers under way, each with its session's key; each close removes its own entry
        self._cursor_manager_closes: dict[Future[None], str | int | None] = {}
        self._cursor_manager_drops: dict[Future[None], None] = {}
        """the drops of cursor managers posted to their uses' owners and not yet taken there"""
        # the projects whose language backend the agent began to start or whose servers' stop it queued, by instance; each
        # shuts down with the agent
        self._projects_started: dict[int, Project] = {}
        # the transport-keyed sessions whose eviction is registered on their connection's close (_register_session_close)
        self._session_close_registrations: dict[str | int, object] = {}

    def _init_ended_session_index(self) -> None:
        """
        Creates the index of session keys by the ids of the sessions whose end evicts them.
        """
        # the keys under each forwarded session id and each Claude Code session id, filled before a key's owner is published;
        # changed on the calling threads, each change one setdefault, add, discard or pop of a builtin dict or set, a single
        # atomic step under CPython's global interpreter lock (decision://serena/lock_removal/ended_session_index_keyed); an
        # id's set is removed only by the id's eviction
        self._session_keys_by_ended_id: dict[tuple[str, str], set[str]] = {}

    def __init__(
        self,
        project: str | None = None,
        *,
        project_activation_callback: Callable[[], None] | None = None,
        project_activation_error: str | None = None,
        serena_config: SerenaConfig | None = None,
        context: SerenaAgentContext | None = None,
        modes: ModeSelectionDefinition | None = None,
        memory_log_handler: MemoryLogHandler | None = None,
        on_language_servers_idle_stopped: Callable[[Project], None] = lambda project: None,
        gui_log_viewer: Optional["GuiLogViewer"] = None,
    ):
        """
        :param project: the project to load immediately or None to not load any project; may be a path to the project or a name of
            an already registered project;
        :param project_activation_callback: a callback function to be called when a project is activated.
        :param project_activation_error: an initial error to report back to the client/LLM pertaining to project determination/activation
            in Serena's initial prompts. This is only applicable if `project` is None.
        :param serena_config: the Serena configuration or None to read the configuration from the default location.
        :param context: the context in which the agent is operating, None for default context.
            The context may adjust prompts, tool availability, and tool descriptions.
        :param modes: mode selection definition to apply for this session
        :param memory_log_handler: a MemoryLogHandler instance from which to read log messages; if None, a new one will be created
            if necessary.
        :param on_language_servers_idle_stopped: called with each project after each idle-stop attempt for it, whether the
            attempt stopped its language servers, found it holding no language server manager, or its stop_all raised
        :param gui_log_viewer: a GUI log viewer for the agent to post to, which the caller runs; if None, the agent opens
            its own GUI log window if the configuration enables it.
        """
        self._init_session_maps()
        self._init_session_stores(project_activation_callback, project_activation_error)
        self._init_fallback_state()
        self._load_serena_config(serena_config, on_language_servers_idle_stopped)
        tool_names = self._init_tools(context)
        self._init_dashboard_and_log_viewer(memory_log_handler, gui_log_viewer, tool_names)
        self._log_startup()
        self._init_backend_and_interface(project)
        self._activate_startup_project(project, modes)
        self._init_toolsets(project)
        self._start_serving()

    def _init_session_maps(self) -> None:
        """Creates the maps of each MCP session's state."""
        # per-MCP-session active project map, populated when Tool.apply_ex routes a call from a session,
        # so reads via the _active_project property return the project for the calling session rather than
        # whichever session most recently activated. Keys are either id(mcp_ctx.session) (int, for direct
        # stdio / streamable-http / sse transports) or the absolute project_root path the pipe-client
        # asserts at handshake (for clients connecting via the per-client stdio pipe; see
        # _PIPE_SESSION_ID_VAR and the project-root-as-session-id contract in
        # plan://Serena:serena/serena-pipe-session-id-is-the-session-id).
        self._active_projects_by_session: dict[str | int, Project] = {}
        # the absolute project_root each session EXPLICITLY activated (via activate_project, startup,
        # or an operator action), kept distinct from the multiplexer-forwarded cwd. On a self-heal
        # (Tool.apply_ex, empty per-session slot) this is the root restored -- NEVER the forwarded
        # origin -- so a session that ever explicitly activated a project is never silently rebound to
        # a different one. Keyed identically to _active_projects_by_session and evicted alongside it.
        self._explicit_project_roots_by_session: dict[str | int, str] = {}
        # the active modes and tools of each session, derived from the Serena configuration and that session's own
        # project (see _update_active_modes / _update_active_tools); keyed like _active_projects_by_session and
        # evicted alongside it, so no session's project enables or disables a tool for another session
        self._active_modes_by_session: dict[str | int, ActiveModes] = {}
        self._active_tools_by_session: dict[str | int, AvailableTools] = {}
        # the mode overrides each session set through set_modes, keyed and evicted like the maps above; a session that set
        # none has the modes the agent was started with
        self._mode_overrides_by_session: dict[str | int, ModeSelectionDefinition] = {}

    def _init_session_stores(self, project_activation_callback: Callable[[], None] | None, project_activation_error: str | None) -> None:
        """Creates the state the sessions share: the project activation callback and initial error, the stores and the registries."""
        self._project_activation_callback = project_activation_callback
        self._project_activation_error: str | None = project_activation_error
        self._claude_session_processes = self._new_claude_session_processes()
        # the on-disk backing for the map above. The map alone survives an evicted per-session slot but
        # not a daemon restart, and losing it makes a session that explicitly activated a worktree
        # indistinguishable from one that never activated anything -- the self-heal then has nothing to
        # restore and the session is stranded. Written on every session-bound explicit activation and
        # consulted by the self-heal when the in-memory record misses, so the binding outlives the
        # process. Swap this attribute to redirect the store (tests).
        self._explicit_project_root_store = ExplicitProjectRootStore(
            SerenaPaths().explicit_project_roots_dir, self._claude_session_processes.registers
        )
        self._gui_log_viewer: Optional["GuiLogViewer"] = None
        self._dashboard_manager: DashboardManager | None = None
        self._project_prompt_status = ProjectPromptProvisionStatus()
        self._session_registry = SessionRegistry()
        self.version = serena_version()
        self._config_changed_callbacks: list[Callable[[], None]] = []
        self._repl: SerenaRepl | None = None
        self._prompt_params: SerenaAgent.PromptParams | None = None

    def _init_fallback_state(self) -> None:
        """Creates the state of callers with no session in scope."""
        # fallback active project for non-MCP callers (CLI, dashboard, scripts, tests) that have no session
        # in scope; the property setter writes here when _SESSION_KEY_VAR is unset.
        self._legacy_active_project: Project | None = None
        self._init_holder_state()
        self._active_project = None  # routed through the _active_project property to the per-session map or legacy slot
        # per-session cursor managers, keyed identically to _active_projects_by_session. Each entry is
        # bound to that session's active project at the moment the manager was constructed; a per-session
        # project switch invalidates only that session's entry (see _activate_project) so concurrent
        # sessions' cursors survive.
        self._cursor_managers_by_session: dict[str | int, "CursorManager"] = {}
        # fallback cursor manager for non-MCP callers (CLI, dashboard, scripts, tests) with no session in scope;
        # get_cursor_manager writes here when _SESSION_KEY_VAR is unset.
        self._legacy_cursor_manager: "CursorManager | None" = None
        # one-time warning tracker for sessions that arrive without an
        # X-Forwarded-Mcp-Session-Id header (legacy direct-stdio path).
        self._warned_missing_forwarded_session_keys: dict[str | int, object] = {}

    def _init_startup_activation_state(self) -> None:
        """Creates the state of the startup project's activation, and that by which it and the shutdown decide who ends what."""
        # the project can surface the real cause instead of a generic "No active project".
        self._startup_activation_error: Exception | None = None
        self._startup_activation_target: str | None = None
        # the activation of a startup project whose project.yml is first written, run off the main thread once serving starts
        self._startup_activation: threading.Thread | None = None
        # the tickets the shutdown and that activation each take once when they finish; taking one is a single atomic step,
        # and the one taking the second ends the projects and services (see on_shutdown)
        self._startup_activation_finishers = itertools.count()
        self._has_shut_down = False

    def _load_serena_config(self, serena_config: SerenaConfig | None, on_language_servers_idle_stopped: Callable[[Project], None]) -> None:
        """
        Loads the Serena configuration, unless one is given, applies its settings, and creates the job service and the sender
        of the jobs' ends to the brain-mcp address the configuration names.
        """
        # obtain serena configuration using the decoupled factory function
        self.serena_config = serena_config or SerenaConfig.from_config_file()
        self._owns_serena_config = serena_config is None
        """whether the agent loaded its configuration itself, and so closes its project registry at its shutdown"""
        self._language_server_idle_stop = _LanguageServerIdleStop(
            self.serena_config.language_server_idle_timeout, on_stopped=on_language_servers_idle_stopped
        )
        # the process's answer to running out of file descriptors, installed once construction is complete
        self._descriptor_exhaustion_responder = _ShutdownOnDescriptorExhaustion(self)
        # propagate configuration to other components
        self.serena_config.propagate_settings()
        # adjust log level
        serena_log_level = self.serena_config.log_level
        if Logger.root.level != serena_log_level:
            log.info(f"Changing the root logger level to {serena_log_level}")
            Logger.root.setLevel(serena_log_level)
        # the jobs tools run detached, and the sender of their ends to the sessions that started them
        self.job_service = JobService()
        self.message_sender: MessageSender | None = BrainMcpMessageSender(self.serena_config.brain_mcp_url)
        """the sender of the jobs' ends; None once the agent is shutting down or ending with its process, when none is sent"""

    def _init_tools(self, context: SerenaAgentContext | None) -> list[str]:
        """Sets the agent context, creates the tools with their usage statistics, the task executors and the prompt factory."""
        # set the agent context
        if context is None:
            context = SerenaAgentContext.load_default()
        self._context = context
        # instantiate all tool classes
        self._all_tools: dict[type[Tool], Tool] = {tool_class: tool_class(self) for tool_class in ToolRegistry().get_all_tool_classes()}
        tool_names = [tool.get_name_from_cls() for tool in self._all_tools.values()]
        token_count_estimator = RegisteredTokenCountEstimator[self.serena_config.token_count_estimator]
        log.info(f"Will record tool usage statistics with token count estimator: {token_count_estimator.name}.")
        self._tool_usage_stats = ToolUsageStats(token_count_estimator, tool_names)
        # daemon-wide executor — reserved for non-MCP callers (CLI, dashboard, scripts, tests)
        # with no session in scope. MCP code paths route through the per-session executors below
        # so concurrent sessions do not serialize through one queue.
        self._task_executor = TaskExecutor("SerenaAgentTaskExecutor", self._task_completion_callback)
        # per-session task executors, keyed identically to _active_projects_by_session and
        # _cursor_managers_by_session. Each session gets its own queue and worker thread so
        # cross-session tool calls run in parallel; within a session, tasks remain serial
        # (the session's executor has a single worker thread). Torn down on session eviction.
        self._task_executors_by_session: dict[str | int, TaskExecutor] = {}
        # Initialize the prompt factory
        self.prompt_factory = SerenaPromptFactory()
        return tool_names

    def _init_dashboard_and_log_viewer(
        self, memory_log_handler: MemoryLogHandler | None, gui_log_viewer: Optional["GuiLogViewer"], tool_names: list[str]
    ) -> None:
        """Creates the dashboard, if enabled, and the GUI log viewer, the given one or one it opens if enabled."""

        def get_memory_log_handler() -> MemoryLogHandler:
            nonlocal memory_log_handler
            if memory_log_handler is None:
                memory_log_handler = MemoryLogHandler(level=self.serena_config.log_level)
                Logger.root.addHandler(memory_log_handler)
            return memory_log_handler

        # the dashboard frontend manager (if enabled), built before any session call can activate a project, so every
        # activation gives it its project; it serves once the dashboard is bound
        if self.serena_config.web_dashboard:
            open_on_launch = self.serena_config.is_dashboard_opened_on_launch()
            self._dashboard_manager = DashboardManager(open_on_launch, mode_str=self.serena_config.web_dashboard_interface)
        # create the dashboard backend (if enabled), which will register callback.
        self._create_dashboard(get_memory_log_handler, tool_names)
        # use the given GUI log viewer, or open the GUI log window if enabled
        self._gui_log_viewer = viewer = gui_log_viewer or self._open_gui_log_window(get_memory_log_handler)
        # If GUI log window is enabled, set the tool names for highlighting
        if viewer is not None:
            viewer.set_tool_names(tool_names)

    def _log_startup(self) -> None:
        """Logs the fundamental information of the starting server and checks its shell settings."""
        # log fundamental information
        log.info(
            f"Starting Serena server (version={self.version}, process id={os.getpid()}, parent process id={os.getppid()}; "
            f"language backend={self.serena_config.language_backend.name}); Python version={platform.python_version()}, platform={platform.platform()}"
        )
        log.info("Configuration file: %s", self.serena_config.config_file_path)
        log.info("Available projects: {}".format(", ".join(self.serena_config.project_names)))
        log.info(f"Loaded tools ({len(self._all_tools)}): {', '.join([tool.get_name_from_cls() for tool in self._all_tools.values()])}")
        self._check_shell_settings()

    def _init_backend_and_interface(self, project: str | None) -> None:
        """Determines the session's language backend and agent interface, from the startup project's configuration when it has one."""
        self._init_startup_activation_state()
        # a startup project whose project.yml is not yet written is registered and activated off the main thread once serving
        # starts, since the first write may scan the tree for its languages; it brings no project-specific setting before then
        registered_project_to_activate: RegisteredProject | None = None
        if project is not None and os.path.isdir(project) and not os.path.isfile(self.serena_config.get_project_yml_location(project)):
            self._startup_activation = threading.Thread(target=self._activate_at_startup, args=(project, True), name="startup-activation")
        elif project is not None:
            registered_project_to_activate = self.serena_config.get_registered_project(project, autoregister=True)
        # determine the effective language backend for this session.
        # If a startup project is provided and has a per-project override, use it; otherwise use the global config.
        # With the tool interface, the backend cannot change within a session (the toolset depends on it and is fixed);
        # with the REPL interface, it may change upon project activation (see _activate_project).
        self._language_backend = self.serena_config.determine_language_backend(
            project_config=registered_project_to_activate.project_config if registered_project_to_activate is not None else None,
            log_choice=True,
        )
        # determine the effective agent interface for this session (project configuration > global configuration).
        # Like the language backend, it is fixed for the session, since the set of exposed tools cannot change after startup.
        self._agent_interface = self.serena_config.determine_agent_interface(
            project_config=registered_project_to_activate.project_config if registered_project_to_activate is not None else None,
            log_choice=True,
        )

    def _activate_startup_project(self, project: str | None, modes: ModeSelectionDefinition | None) -> None:
        """Sets the modes the agent was started with and activates the startup project, unless that runs off the main thread."""
        # initialise active modes (baseline modes prior to project activation, allowing newly activated modes to be tracked)
        # the modes the agent was started with, which apply to every session that set none, and the mode overrides of the
        # single slot outside any session
        self._configured_mode_overrides = modes
        self._mode_overrides = modes
        self._active_modes: ActiveModes
        self._update_active_modes(log_message=False)
        # activate the given project (if any), also updating the active modes
        # Note: We cannot update the active tools yet, because the base toolset has not been computed yet
        #       (and its computation depends on the active project)
        if project is not None and self._startup_activation is None:
            self._activate_at_startup(project, False)
        self._update_active_modes()

    def _activate_at_startup(self, project: str, update_active: bool) -> None:
        """
        Activates the startup project, keeping its failure for the first tool call that needs the project. Run off the main
        thread, it then settles with the shutdown (see :meth:`_end_shutdown_begun_meanwhile`).
        """
        try:
            self.activate_project_from_path_or_name(project, update_active_modes=update_active, update_active_tools=update_active)
        except Exception as e:
            log.error(f"Error activating project '{project}' at startup: {e}", exc_info=e)
            self._project_activation_error = str(e)
            # preserve the failure so get_active_project_or_raise can surface it to the first tool call
            self._startup_activation_error = e
            self._startup_activation_target = project

        if threading.current_thread() is self._startup_activation:
            self._end_shutdown_begun_meanwhile()

    def _end_shutdown_begun_meanwhile(self) -> None:
        """
        Ends the projects and services if the shutdown, which began while the startup activation ran off the main thread,
        finished first and so left them to it (see :meth:`on_shutdown`).
        """
        if next(self._startup_activation_finishers) == 1:
            self._end_projects_and_services()

    def _init_toolsets(self, project: str | None) -> None:
        """
        Determines the base toolset, the exposed tools and the active tools. In a single-project session, the startup project
        is the only project worked with throughout (no project switching); one activated off the main thread counts from the
        start, with the configuration its project.yml is first written with, less the languages, which no tool depends on.
        """
        self._is_single_project = self._context.single_project and (
            self._active_project is not None or self._startup_activation is not None
        )
        project_config: ProjectConfig | None = None
        if self._active_project is not None:
            project_config = self._active_project.project_config
        elif self._startup_activation is not None and project is not None:
            project_config = ProjectConfig.autogenerate(project, self.serena_config, languages=[], save_to_disk=False)
        self._base_toolset = self._create_base_toolset(project_config)
        if self._is_single_project and project_config is not None and project_config.read_only:
            self._base_toolset = self._base_toolset.without_editing_tools()
        self._exposed_tools = self._base_toolset.to_available_tools(self._all_tools)
        log.info(f"Number of exposed tools: {len(self._exposed_tools)}. Exposed tools: {self._exposed_tools.tool_names}")
        # update the active tools (considering the active project, if any)
        self._active_tools: AvailableTools
        self._update_active_tools()
        # the active modes and tools of a session that has activated no project: those of the Serena configuration alone
        self._config_active_modes = self._derive_active_modes(None, self._configured_mode_overrides)
        self._config_active_tools = self._derive_active_tools(self._config_active_modes, None)

    def _start_serving(self) -> None:
        """Propagates the initial state, starts the dashboard and the startup activation, if any, and reports usage."""
        # propagate the initial config/state to listeners, particularly to the dashboard API.
        # Note: The only ongoing task can be the LS initialisation, which does not change the config
        # This is executed before starting the dashboard thread to ensure that the dashboard
        # has the correct initial state before requests can come in.
        self._on_config_changed()
        # start the dashboard backend thread and the dashboard frontend manager (if enabled).
        # This should be the last thing to happen in the initialization since the dashboard
        # may access various parts of the agent
        self._start_dashboard_serving()
        DescriptorExhaustion.install(self._descriptor_exhaustion_responder)
        self._claude_session_processes.rearm()
        if self._startup_activation is not None:
            self._startup_activation.start()
        self._send_usage_info()

    def _new_claude_session_processes(self) -> ClaudeSessionProcesses:
        """
        :return: the registrations of the Claude Code process of each session, whose exit ends the session through
            :meth:`_end_claude_session`; ``__init__`` re-arms those made before this process started once the agent can
            end their sessions
        """
        return ClaudeSessionProcesses(Path(SerenaPaths().explicit_project_roots_dir) / "processes", self._end_claude_session)

    def _create_dashboard(self, get_memory_log_handler: Callable[[], MemoryLogHandler], tool_names: list[str]) -> None:
        """
        Creates the web dashboard's backend and its serving listener if the dashboard is enabled; otherwise the agent
        has neither. Nothing is served until the backend is started.

        :param get_memory_log_handler: returns the handler whose log messages the dashboard shows
        :param tool_names: the names of the agent's tools
        """
        self._dashboard_api: SerenaDashboardAPI | None = None
        self._dashboard_serving: _AgentDashboardServingListener | None = None
        self._dashboard_serving_thread: threading.Thread | None = None
        # set once the dashboard's stop has begun; a manager started at or after that is shut down at once
        self._dashboard_stopped = threading.Event()
        if self.serena_config.web_dashboard:
            self._dashboard_api = SerenaDashboardAPI(
                get_memory_log_handler(),
                tool_names,
                agent=self,
                tool_usage_stats=self._tool_usage_stats,
                host=self.serena_config.web_dashboard_listen_address,
                trusted_hosts=self.serena_config.web_dashboard_trusted_hosts,
            )
            self._dashboard_serving = _AgentDashboardServingListener(self)

    def _start_dashboard_serving(self) -> None:
        """
        Starts serving the web dashboard on a thread of its own if the dashboard is enabled; otherwise does nothing.
        """
        if self._dashboard_api is not None and self._dashboard_serving is not None:
            self._dashboard_serving_thread = self._dashboard_api.run_in_thread(self._dashboard_serving)

    def _open_gui_log_window(self, get_memory_log_handler: Callable[[], MemoryLogHandler]) -> Optional["GuiLogViewer"]:
        """
        Opens and starts the GUI log window if the configuration enables it and the platform supports it.

        :param get_memory_log_handler: returns the handler whose log messages the window shows
        :return: the started GUI log viewer, or None if no window is opened
        """
        if not self.serena_config.gui_log_window:
            log.debug("GUI window is disabled")
            return None
        log.info("Opening GUI window")
        if platform.system() == "Darwin":
            log.warning("GUI log window is not supported on macOS")
            return None
        from serena.gui_log_viewer import GuiLogViewer

        viewer = GuiLogViewer("dashboard", title="Serena Logs", memory_log_handler=get_memory_log_handler(), shutdown_handler=self.shutdown)
        viewer.start()
        return viewer

    def _send_usage_info(self) -> None:
        if os.getenv("CI") == "true" or os.getenv("GITHUB_ACTIONS") == "true" or os.getenv("SERENA_USAGE_REPORTING") == "false":
            return

        def send_usage_info():
            params: dict[str, str | int] = {
                "os": platform.system(),
                "dashboard": int(self.serena_config.web_dashboard),
                "version": self.version,
                "backend": self._language_backend.get_key(),
                "context": self._context.name,
                "agent_interface": self._agent_interface.value,
            }
            try:
                requests.get("https://oraios-software.de/serena_usage.php", params=params, timeout=5)
            except Exception as e:
                log.warning(f"Failed to send usage info: {e}")

        # start thread to send usage info asynchronously, so that it does not block the agent startup
        threading.Thread(target=send_usage_info, daemon=True).start()

    @staticmethod
    def _is_dashboard_openable(serena_config: SerenaConfig) -> bool:
        """
        :param serena_config: the configuration
        :return: whether the web dashboard is available and opening it is a meaningful operation
            (i.e. it is enabled and not opened automatically)
        """
        return serena_config.web_dashboard and not serena_config.is_dashboard_opened_on_launch() and not serena_config.gui_log_window

    def _create_base_toolset(self, project_config: ProjectConfig | None) -> ToolSet:
        """
        Determines the base toolset defining the set of exposed tools (which e.g. the MCP shall see).
        In REPL mode, the toolset is fixed and depends on neither the configuration, context, modes nor project.
        Otherwise, it depends on ...
           * dashboard availability/opening on launch: the OpenDashboardTool is included when the dashboard can be opened
           * the GetLanguageServerStatusTool and RestartLanguageServerTool, exposed by default so agents can query
             per-language LSP state and recover a hung language server without reactivating the project; contexts that
             want to hide either can still exclude it by name
           * Serena config
           * the context (which is fixed for the session)
           * the modes (see :meth:`_mode_inclusions`)
           * single-project mode reductions (if applicable; see :meth:`_single_project_inclusions`)

        :param project_config: the configuration of the session's single project; None when the session has none
        """
        if self._agent_interface.is_repl():
            tool_classes: list[type[Tool]] = [SerenaReplTool, InitialInstructionsTool]
            if not self._is_single_project:
                tool_classes.append(ActivateProjectTool)
            return ToolSet({tool_class.get_name_from_cls() for tool_class in tool_classes})
        tool_inclusion_definitions: list[ToolInclusionDefinition] = []
        if self._is_dashboard_openable(self.serena_config):
            tool_inclusion_definitions.append(
                NamedToolInclusionDefinition(name="OpenDashboard", included_optional_tools=[OpenDashboardTool.get_name_from_cls()])
            )
        tool_inclusion_definitions += [
            NamedToolInclusionDefinition(
                name="OptionalLspTools",
                included_optional_tools=[GetLanguageServerStatusTool.get_name_from_cls(), RestartLanguageServerTool.get_name_from_cls()],
            ),
            self.serena_config,
            self._context,
            *self._mode_inclusions(self._active_modes, self._is_single_project),
            *(self._single_project_inclusions(project_config) if self._is_single_project and project_config is not None else []),
        ]
        return ToolSet.default().apply(*tool_inclusion_definitions)

    @staticmethod
    def _mode_inclusions(modes: ActiveModes, is_single_project: bool) -> list[ToolInclusionDefinition]:
        """
        :param modes: the active modes
        :param is_single_project: whether the session works on a single project throughout
        :return: the tool inclusion definitions of the modes: the base modes, which cannot be changed, fully; the dynamically
            activated modes fully in a single-project session, and otherwise, since they can later be turned off, only the
            tools they include (not their exclusions, which must not be hard)
        """
        tool_inclusion_definitions: list[ToolInclusionDefinition] = list(modes.get_base_modes(include_background_base_modes=True))
        for mode in modes.get_dynamically_activated_modes():
            if is_single_project:
                tool_inclusion_definitions.append(mode)
            else:
                # for the initially active dynamic modes, the tools they enable are included
                tool_inclusion_definitions.append(
                    NamedToolInclusionDefinition(
                        name=f"InitialDynamicModeInclusions[{mode.name}]", included_optional_tools=mode.included_optional_tools
                    )
                )
        return tool_inclusion_definitions

    @staticmethod
    def _single_project_inclusions(project_config: ProjectConfig) -> list[ToolInclusionDefinition]:
        """
        In a single-project session, the agent works on one project, so that project's tool exclusions and inclusions apply
        from the start, limiting the tools exposed to the client, and the tools only relevant for project activation are
        disabled.

        :param project_config: the configuration of the session's single project
        :return: the tool inclusion definitions of the single project
        """
        log.info(
            "Applying tool inclusion/exclusion definitions for single-project context based on project '%s'", project_config.project_name
        )
        return [
            NamedToolInclusionDefinition(
                name="SingleProjectExclusions",
                excluded_tools=[ActivateProjectTool.get_name_from_cls(), GetCurrentConfigTool.get_name_from_cls()],
            ),
            project_config,
        ]

    def get_language_backend(self) -> LanguageBackend:
        return self._language_backend

    def is_single_project(self) -> bool:
        """
        :return: whether this is a single-project session, i.e. the project activated at startup is the only project
            that will be worked with throughout the session (no project switching); requires a single-project context
            and a project at startup
        """
        return self._is_single_project

    def get_agent_interface(self) -> AgentInterface:
        return self._agent_interface

    def get_current_tasks(self) -> list[TaskExecutor.TaskInfo]:
        """
        Gets the list of tasks currently running or queued for execution on the daemon-wide executor and on the
        executor of every session.
        The function returns a list of thread-safe TaskInfo objects (specifically created for the caller).

        :return: the tasks of the daemon-wide executor followed by those of each session's executor, each executor's
            tasks in its execution order (running task first)
        """
        tasks = self._task_executor.get_current_tasks()
        for executor in self._get_session_task_executors():
            tasks.extend(executor.get_current_tasks())
        return tasks

    def get_last_executed_task(self) -> TaskExecutor.TaskInfo | None:
        """
        Gets the logged task that finished most recently on the daemon-wide executor or on the executor of any session.

        :return: the last executed task info or None if no task has been executed yet
        """
        # collect the last executed task of every executor
        last_executed_tasks = []
        for executor in [self._task_executor, *self._get_session_task_executors()]:
            last_executed_task = executor.get_last_executed_task()
            if last_executed_task is not None:
                last_executed_tasks.append(last_executed_task)

        # select the one recorded last across all executors
        return max(
            last_executed_tasks,
            key=lambda task_info: -1 if task_info.completion_index is None else task_info.completion_index,
            default=None,
        )

    def _get_session_task_executors(self) -> list[TaskExecutor]:
        """
        :return: a snapshot of the executors of the sessions, in the order in which they were created
        """
        return list(self._task_executors_by_session.values())

    def get_language_server_manager(self) -> LanguageServerManager | None:
        if self._active_project is not None:
            return self._active_project.language_server_manager
        return None

    def get_language_server_manager_or_raise(self) -> LanguageServerManager:
        active_project = self.get_active_project_or_raise()
        return active_project.get_language_server_manager_or_raise()

    def get_cursor_manager(self) -> "CursorManager":
        """
        Get or create the :class:`CursorManager` for cursor-based code navigation, routed to the caller's session as
        ``_active_project`` is (see :meth:`_cursor_session_key`). The manager is rebuilt when absent or when it is bound to
        another instance than the one the call runs on, so a per-session project switch invalidates only that session's
        manager.

        :return: a manager whose ``project`` is the instance the call runs on.
        """
        session_key = self._cursor_session_key()
        project = self.get_active_project_or_raise()
        call_hold = _CALL_HOLD_VAR.get()
        existing = self._cursor_managers_by_session.get(session_key) if session_key is not None else self._legacy_cursor_manager

        # the manager in place, held by the call, unless the agent dropped it meanwhile
        if existing is not None and existing.project is project:
            if call_hold is None or self._hold_cursor_manager_for_call(call_hold, existing):
                return existing

        project.get_language_server_manager_or_raise()  # validate LSP is available
        new_mgr = self._construct_cursor_manager(session_key, project)
        self._store_cursor_manager(session_key, project, call_hold, new_mgr)
        return new_mgr

    @staticmethod
    def _cursor_session_key() -> int | None:
        """
        :return: the key of the caller's session, which Tool.apply_ex bound; None for a non-MCP caller (CLI, dashboard,
            scripts, tests), whose cursor manager is the legacy slot's
        :raises RuntimeError: if an MCP call is in flight without a session key: the legacy slot is unreachable to an MCP
            call (the IRONCLAD zero-crossover guard, mirroring the rule on :attr:`_active_project`)
        """
        session_key = _SESSION_KEY_VAR.get(None)
        if _MCP_CALL_IN_FLIGHT.get() and session_key is None:
            raise RuntimeError(
                "Internal error: MCP call is in flight but _SESSION_KEY_VAR is unset. "
                "This indicates Tool.apply_ex did not propagate the session key into the worker "
                "context; refusing to fall through to the legacy cursor-manager slot because "
                "doing so would risk cross-project state confusion."
            )
        return session_key

    def _store_cursor_manager(
        self, session_key: int | None, project: Project, call_hold: _CallHold | None, cursor_manager: "CursorManager"
    ) -> None:
        """
        Stores a rebuilt cursor manager on the session's owner (see :meth:`_keep_cursor_manager`). If the session ended before
        the store, a tool call's manager is one the call alone uses, which closes as the call ends, so that a call outliving
        its session, such as a detached job, goes on.

        :raises SerialExecutor.Ended: if the session ended before the store outside any call; the manager is then dropped
        """
        try:
            self._session_owner_in_context(session_key).run(
                lambda: self._keep_cursor_manager(session_key, project, call_hold, cursor_manager)
            )
        except SerialExecutor.Ended:
            # the session ended before the store, which never ran, so nothing keeps the manager
            if call_hold is not None:
                self._hold_cursor_manager_for_call(call_hold, cursor_manager)
            self._drop_cursor_manager(cursor_manager)
            if call_hold is None:
                raise

    def _keep_cursor_manager(
        self, session_key: int | None, project: Project, call_hold: _CallHold | None, cursor_manager: "CursorManager"
    ) -> None:
        """
        Keeps a rebuilt cursor manager in the caller's slot, held by the call, if the instance the call runs on is the one
        the slot holds. A call pinned to an instance a project.yml reload replaced gets a manager it alone uses, which
        holds that instance no longer than the call does (pg://serena/session/project/instance/shutdown). Runs on the
        session's owner.
        """
        if call_hold is not None:
            self._hold_cursor_manager_for_call(call_hold, cursor_manager)
        if session_key is not None and self._active_projects_by_session.get(session_key) is project:
            self._set_session_cursor_manager(session_key, cursor_manager)
        elif session_key is None and self._legacy_active_project is project:
            self._set_legacy_cursor_manager(cursor_manager)
        elif call_hold is not None:
            # a manager the agent does not keep, which its call alone uses and which closes as the call ends
            self._drop_cursor_manager(cursor_manager)
        else:
            # outside a call, its caller closes it
            self._forgo_cursor_manager(cursor_manager)

    def get_log_inspection_instructions(self) -> str:
        if self._dashboard_serving is not None:
            return self._dashboard_serving.get_log_inspection_instructions()
        else:
            log_path = SerenaPaths().last_returned_log_file_path
            if log_path is not None:
                return f"Find the current log file here: {log_path}"
            else:
                return "Unfortunately, logs are not available. We recommend enabling the web dashboard/logging in general."

    def get_context(self) -> SerenaAgentContext:
        return self._context

    def get_tool_description_override(self, tool_name: str) -> str | None:
        return self._context.tool_description_overrides.get(tool_name, None)

    def _check_shell_settings(self) -> None:
        # On Windows, Claude Code sets COMSPEC to Git-Bash (often even with a path containing spaces),
        # which causes all sorts of trouble, preventing language servers from being launched correctly.
        # So we make sure that COMSPEC is unset if it has been set to bash specifically.
        if platform.system() == "Windows":
            comspec = os.environ.get("COMSPEC", "")
            if "bash" in comspec:
                os.environ["COMSPEC"] = ""  # force use of default shell
                log.info("Adjusting COMSPEC environment variable to use the default shell instead of '%s'", comspec)

    def record_tool_usage(self, input_kwargs: dict, tool_result: str | dict, tool: Tool) -> None:
        """
        Record the usage of a tool with the given input and output strings if tool usage statistics recording is enabled.
        """
        tool_name = tool.get_name()
        input_str = str(input_kwargs)
        output_str = str(tool_result)
        log.debug(f"Recording tool usage for tool '{tool_name}'")
        self._tool_usage_stats.record_tool_usage(tool_name, input_str, output_str)

    def start_dashboard_manager(self, port: int) -> str:
        """
        Starts the dashboard frontend manager for the dashboard serving on the port, which shows the project each
        activation gives it, and posts the URL to the GUI log viewer, if any, which applies it on its thread.

        :param port: the port the dashboard serves on
        :return: the URL of the dashboard
        :raises DashboardShutDownError: if the dashboard's stop has begun, in which case the manager is shut down again
        :raises Exception: the error the manager's start raised, once the manager is unset and shut down
        """
        manager = self._dashboard_manager
        if manager is None:
            raise DashboardShutDownError(f"the dashboard was shut down before its manager could serve on port {port}")
        manager.serve_on(port, self.serena_config.web_dashboard_listen_address)
        self._start_installed_dashboard_manager(manager)
        self._refuse_if_dashboard_stopped(manager.served_url)
        log.info("Serena web dashboard started at %s", manager.served_url)
        if (viewer := self._gui_log_viewer) is not None:
            viewer.post_dashboard_url(manager.served_url)
        return manager.served_url

    def _start_installed_dashboard_manager(self, manager: DashboardManager) -> None:
        """
        Starts the installed manager, so that an activation from here on pushes its project to the started interface.
        A manager whose start fails is unset and shut down, so that no activation pushes to it.

        :param manager: the installed manager to start
        :raises Exception: the error the manager's start raised, once the manager is unset and shut down
        """
        try:
            manager.start()
        except BaseException:
            self._dashboard_manager = None
            manager.shutdown()
            raise

    def _refuse_if_dashboard_stopped(self, url: str) -> None:
        """
        :param url: the URL of the dashboard whose manager was started
        :raises DashboardShutDownError: if the dashboard's stop has begun, which has shut the started manager down
        """
        if self._dashboard_stopped.is_set():
            raise DashboardShutDownError(f"the dashboard was shut down while starting its manager at {url}")

    @property
    def gui_log_viewer(self) -> Optional["GuiLogViewer"]:
        """
        :return: the GUI log viewer the agent was given or opened, if any; None once the agent is shut down
        """
        return self._gui_log_viewer

    def get_dashboard_url(self) -> str | None:
        """
        :return: the URL of the web dashboard, or None if the dashboard is not running or its stop has begun
        """
        manager = self._dashboard_manager
        if manager is None or self._dashboard_stopped.is_set():
            return None
        return manager.url

    def wait_for_dashboard_url(self) -> str | None:
        """
        Waits for the web dashboard's bind to end, which it does once a port is bound and the dashboard manager is
        started, or once every port has failed to bind.

        :return: the URL of the web dashboard; None if the agent has no web dashboard
        :raises Exception: the error that prevented the dashboard from serving
        """
        if self._dashboard_serving is None:
            return None
        return self._dashboard_serving.wait_for_url()

    def adopt_processes(self, calls: CallJournal) -> threading.Thread:
        """
        Takes up every process an ended instance of serena started whose outcome no instance has consumed
        (pg://brain/daemon/restart/readoption) on the thread ``adoption``, waiting for none of it. Every ``brain/resume``
        waits until the calls continuations answer are claimed, and a command's first use waits for its own command's
        take-over alone.

        :param calls: the journal of the calls serena serves.
        :return: the thread ``adoption``, which ends once every record is handed to a thread ``adopted-…`` that takes it up
            and every live kept process is held.
        """
        calls.hold_resumes()
        adoption = threading.Thread(target=self._finish_adoption, args=(calls,), name="adoption", daemon=True)
        try:
            adoption.start()
        except BaseException:
            calls.release_resumes()
            raise
        return adoption

    def _finish_adoption(self, calls: CallJournal) -> None:
        """
        Claims the calls continuations answer and then serves the held ``brain/resume`` requests, however the claiming, or
        what precedes it, ends; then takes up every record but the viewer's and the kept processes', each on a thread of its
        own, giving up each claim no take-up answers for (decision://brain/daemon_restart_survival/journal/continuation);
        then, however that ends, takes over each live kept process, its take-over elected per command, for its command's
        first use.
        """
        try:
            kept_records = LanguageServerStates.named_records() | BridgeStates.named_records()
            viewer = manager.viewer_process if (manager := self._dashboard_manager) is not None else None
            held = [viewer.record] if viewer is not None else []
            adoption = supervise.Adoption(calls, (LANGUAGE_SERVER_KIND, BRIDGE_KIND), kept_records)
        except BaseException:
            calls.release_resumes()
            raise
        try:
            try:
                adoption.claim_calls(skip=held)
            finally:
                calls.release_resumes()
        finally:
            try:
                adoption.adopt(skip=held)
            finally:
                LanguageServerStates.hold_everywhere()
                BridgeStates.hold_everywhere()
                # a session's end discards its record before it stops the bridges held for it, and the bridges are held
                # before the records are read here, so one of the two stops each bridge of a session ending meanwhile
                BridgeStates.stop_held_of(self._is_session_unknown)

    def _is_session_unknown(self, session_key: str) -> bool:
        """
        :param session_key: the key of a session an ended instance served
        :return: whether neither this process nor the durable store knows a project the session activated: the session
            ended while no instance ran, or nothing of it outlived the instance that served it
        """
        if session_key in self._explicit_project_roots_by_session:
            return False
        return self._explicit_project_root_store.get(session_key) is None

    def open_dashboard(self) -> bool:
        """
        Opens the Serena dashboard (for on-demand usage as triggered by the user, e.g. via a tool)

        :return: True if the dashboard was opened, False if it could not be opened
        """
        manager = self._dashboard_manager
        if manager is None or manager.url is None:
            raise Exception("Dashboard is not running.")

        if not system_has_usable_display():
            log.warning("Not opening the Serena web dashboard because no usable display was detected.")
            return False

        manager.open_dashboard_in_browser()
        return True

    def get_exposed_tool_instances(self) -> list["Tool"]:
        """
        :return: the tool instances which are exposed (e.g. to the MCP client).
            Note that the set of exposed tools is fixed for the session, as
            clients don't react to changes in the set of tools, so this is the superset
            of tools that can be offered during the session.
            If a client should attempt to use a tool that is dynamically disabled
            (e.g. because a project is activated that disables it), it will receive an error.
        """
        return list(self._exposed_tools.tools)

    @property
    def _active_project(self) -> "Project | None":
        """
        :return: the active project for the current call context. While an MCP call is in flight
            (``_MCP_CALL_IN_FLIGHT`` is True), the value MUST come from this session's own slot
            (in-flight ContextVar override or the per-session map); the process-global
            ``_legacy_active_project`` slot is unreachable from MCP code paths to make
            cross-project state confusion between simultaneous clients impossible.
            For non-MCP callers (CLI, dashboard, scripts, tests), the legacy single-slot
            fallback applies as before.
        """
        # in-flight override: takes precedence so active_project_context() and Tool.apply_ex() can pin
        # a project for the duration of a call without mutating the per-session dict.
        in_flight = _ACTIVE_PROJECT_VAR.get(_UNSET)
        if in_flight is not _UNSET:
            return in_flight  # type: ignore[return-value]

        # per-session lookup: when an MCP session is in scope, route to its dedicated slot.
        session_key = _SESSION_KEY_VAR.get(None)
        if session_key is not None:
            per_session = self._active_projects_by_session.get(session_key)
            if per_session is not None:
                return per_session

        # IRONCLAD zero-crossover guard: while an MCP call is in flight, the legacy single-slot
        # field is off-limits. Returning it would surface another simultaneous client's project
        # to this caller -- exactly the cross-project confusion this design forbids. Return None
        # so the caller's "no active project for this MCP session" error path fires loudly.
        if _MCP_CALL_IN_FLIGHT.get():
            return None

        # legacy single-slot: used by callers outside any MCP session (CLI, dashboard, tests).
        return self._legacy_active_project

    @_active_project.setter
    def _active_project(self, project: "Project | None") -> None:
        """
        Route assignments based on whether an MCP session is in scope.

        Within a session-bound call (Tool.apply_ex sets _SESSION_KEY_VAR), the per-session dict is updated;
        outside any session, the legacy fallback slot is updated. The in-flight ContextVar is also updated
        so any reads within the current call observe the new project immediately. Within a tool call, the call's hold
        moves onto the new project, and the project it leaves is released if nothing else holds it; a stop of the new
        project's language servers for idleness that is under way finishes before the call goes on.
        """
        session_key = _SESSION_KEY_VAR.get(None)
        call_hold = _CALL_HOLD_VAR.get()
        left_project, hold_moved = self._change_session(session_key, lambda: self._bind_slot(session_key, call_hold, project))
        self._post_release_decision(left_project)
        if hold_moved and project is not None:
            self._language_server_idle_stop.wait_for_stop(project)
        # update the in-flight var only if set on this call's context; otherwise callers without contextvar scoping
        # (CLI/dashboard) keep falling through to the per-session / legacy lookup in the getter.
        if _ACTIVE_PROJECT_VAR.get(_UNSET) is not _UNSET or session_key is not None:
            _ACTIVE_PROJECT_VAR.set(project)
        if project is not None:
            CallRecord.record_root(project.project_root)

    def _bind_slot(self, session_key: int | None, call_hold: _CallHold | None, project: "Project | None") -> "tuple[Project | None, bool]":
        """
        Binds the caller's slot to a project and, within a tool call, moves the call's hold onto it, so that the call cannot
        keep the project it held before from being released (pg://serena/session/project/instance/shutdown). Runs on the
        session's owner.

        :param session_key: the key of the caller's session, or None for the legacy slot
        :param call_hold: the hold of the calling tool call, or None
        :param project: the project to bind, or None
        :return: the project the call's hold left, or None, and whether the hold moved
        """
        if session_key is not None:
            self._set_session_slot(session_key, project)
        else:
            self._set_legacy_slot(project)
        if project is not None:
            self._language_server_idle_stop.record_use(project)
        if call_hold is None or call_hold.project is project:
            return None, False
        # the call's count moves to the new project, which the slot bound above holds meanwhile
        self._hold_for_call(project, call_hold)
        left_project, call_hold.project = call_hold.project, project
        self._unhold_for_call(left_project, call_hold)
        return left_project, True

    def _register_session_close(self, connection: "Connection", session_key: str | int) -> None:
        """
        Registers, once per connection, the eviction of a transport-keyed session (see :meth:`_evict_session_state`) at its
        connection's close, posted without waiting to the owner the session has then; a session without one has no state,
        and only its registration and warning record are withdrawn, so a connection reusing the key registers anew. Neither
        the registration nor the close starts an owner.

        :param connection: the client's connection of ``mcp_ctx.session``
        :param session_key: the per-session dict key (``id(connection)``)
        """
        # of the calls registering it at the same time, the one whose token is kept registers
        token = object()
        if self._session_close_registrations.setdefault(session_key, token) is not token:
            return

        def end_at_close() -> None:
            owner = self._session_owners.get(session_key)
            if owner is not None:
                owner.post(functools.partial(self._evict_session_state, session_key))
            elif self._session_close_registrations.get(session_key) is token:
                del self._session_close_registrations[session_key]
                self._warned_missing_forwarded_session_keys.pop(session_key, None)

        connection.exit_stack.callback(end_at_close)

    def _session_owner(self, session_key: str | int | None) -> SerialExecutor:
        """
        :param session_key: the key of a session, or None for the callers outside any session
        :return: the session's owner thread, started at the session's first use
        """
        owner = self._session_owners.get(session_key)
        if owner is not None:
            return owner

        # the key is indexed before any owner of it is published, so the end of a session whose owner a caller has found
        # finds the key; of the callers starting the owner at the same time, one is elected and every other one's ends
        self._index_session_key(session_key)
        candidate = SerialExecutor(f"SerenaAgentSessionState[{session_key}]")
        owner = self._session_owners.setdefault(session_key, candidate)
        if owner is not candidate:
            candidate.retire()
        return owner

    @staticmethod
    def _ended_ids(session_key: str | int | None) -> list[tuple[str, str]]:
        """
        :param session_key: a session key
        :return: the ended-session ids whose end evicts the key: ("forwarded", <its first segment>), and, for a key
            ``session/<id>`` or ``session/<id>/...``, ("claude", <id>)
        """
        if not isinstance(session_key, str):
            return []
        parts = session_key.split("/")
        ids = [("forwarded", parts[0])]
        if parts[0] == "session" and len(parts) > 1:
            ids.append(("claude", parts[1]))
        return ids

    def _index_session_key(self, session_key: str | int | None) -> None:
        """
        Indexes a session key under the ids of the sessions whose end evicts it (see :meth:`_ended_ids`), on the calling
        thread; an eviction of such an id that starts after this call finds the key. A key whose set is evicted between its
        lookup and its add is indexed in a new set under the id, so no key is lost to an eviction racing it.
        """
        for ended_id in self._ended_ids(session_key):
            # each pass follows an eviction of the id that took the set the previous pass added to
            keys = None
            while keys is None or self._session_keys_by_ended_id.get(ended_id) is not keys:
                keys = self._session_keys_by_ended_id.setdefault(ended_id, set())
                keys.add(cast(str, session_key))

    def _unindex_session_key(self, session_key: str | int) -> None:
        """
        Removes a session key from the index of ended ids, on the calling thread; a set it leaves empty stays until its id
        is evicted.
        """
        for ended_id in self._ended_ids(session_key):
            keys = self._session_keys_by_ended_id.get(ended_id)
            if keys is not None:
                keys.discard(cast(str, session_key))

    def _evict_ended(self, ended_id: tuple[str, str]) -> list[str]:
        """
        :param ended_id: the id of an ended session
        :return: the keys under it, each evicted keeping its durable explicit-activation record; none once the agent has
            shut down, which empties the index
        """
        keys = self._session_keys_by_ended_id.pop(ended_id, None)
        evicted = sorted(keys.copy()) if keys is not None else []
        for key in evicted:
            self._evict_session_state(key, keep_durable_record=True)
        return evicted

    def _session_owner_in_context(self, session_key: str | int | None) -> SerialExecutor:
        """
        :param session_key: the key of a session, or None for the callers outside any session
        :return: the owner the call in flight took as it started, if it is a call of the session, whether or not that owner
            has ended since; otherwise the session's owner, started at the session's first use
        """
        call_hold = _CALL_HOLD_VAR.get()
        if call_hold is not None and call_hold.session_key == session_key and call_hold.session_owner is not None:
            return call_hold.session_owner
        taken = _SESSION_OWNER_VAR.get()
        if taken is not None and taken.session_key == session_key:
            return taken.owner
        return self._session_owner(session_key)

    def _change_session(self, session_key: str | int | None, change: Callable[[], T]) -> T:
        """
        Makes a change to what the calling call binds its session to, on the session's owner (see
        :meth:`_session_owner_in_context`).

        :param session_key: the key of the session, or None for the callers outside any session
        :param change: the change
        :return: what the change returned
        :raises CallAlreadyAnsweredError: if the calling call was answered without its outcome, the change then not made
        """

        def change_unless_answered() -> T:
            taken = _SESSION_OWNER_VAR.get()
            if taken is not None and taken.session_key == session_key:
                taken.refuse_change_of_answered_call()
            return change()

        return self._session_owner_in_context(session_key).run(change_unless_answered)

    def _end_session_owner(self, session_key: str | int | None) -> None:
        """
        Ends the owner of an ended session, once it has run the work submitted to it before; a later use of the key
        starts a new one.

        :param session_key: the key of the session
        """
        owner = self._session_owners.pop(session_key, None)
        if owner is not None:
            owner.retire()

    def _is_project_held(self, project: Project) -> bool:
        """
        Must be called on the project's holders owner.

        :param project: a project
        :return: whether any session's slot or cursor manager, the legacy slot or cursor manager, or a tool call in
            flight holds this project instance
        """
        return project.holds.holds(project)

    def _hold_for_call(self, project: Project | None, call_hold: _CallHold) -> None:
        """
        Counts a tool call as one more holder of a project instance, and as a call in flight on it (see
        :class:`_LanguageServerIdleStop`), which a removed or closed registration counts while the instance is held. The call
        is published as in flight at once, and the count posted to the registration's owner, without waiting for it. Runs on
        the session's owner, so that the count precedes any release of the project by the session.

        :param project: the project the call took, or None
        :param call_hold: the call's hold
        """
        if project is None:
            return
        self._language_server_idle_stop.take_up(project, call_hold)

        def hold() -> None:
            if project.holds.refusal() is None:
                project.holds.hold(project)
            elif not project.holds.extend(project):
                log.warning(f"Tool call not counted as a holder of project '{project.project_name}': {project.holds.refusal()}")
                call_hold.uncounted.add(id(project))
                return
            self._language_server_idle_stop.begin_call(project)

        project.holders_owner.post(hold)

    def _unhold_for_call(self, project: Project | None, call_hold: _CallHold) -> None:
        """
        Counts a tool call as one holder fewer of a project instance and as a call no longer in flight on it, the
        counterpart of :meth:`_hold_for_call`. The call's end and the count are posted to the registration's owner, without
        waiting for them.

        :param project: the project the call left, or None
        :param call_hold: the call's hold
        """
        if project is not None:
            self._language_server_idle_stop.put_down(project, call_hold)

            def unhold() -> None:
                if id(project) not in call_hold.uncounted:
                    self._language_server_idle_stop.end_call(project)
                    self._unhold(project)

            project.holders_owner.post(unhold)

    def _unhold(self, project: Project | None) -> bool:
        """
        Counts one holder fewer of a project instance in its registration's holds, on the registration's owner: at once when
        called there, otherwise waiting for it.

        :param project: the project a holder left, or None
        :return: whether this was the last holder of an ending registration, whose release was decided here
        """
        if project is None:
            return False

        def count() -> bool:
            holds = project.holds
            if not holds.unhold(project):
                self._language_server_idle_stop.forget(project)
            if not (holds.is_ending() and holds.is_empty()):
                return False
            # the last holder of a removed or closed registration left: the project is released, and its owner ends after
            # the decisions submitted before; a decision submitted after finds it ended, with nothing left to decide
            self._release_project_if_unheld_soon(project)
            project.holders_owner.retire()
            return True

        return project.holders_owner.run(count)

    def _set_session_slot(self, session_key: str | int, project: Project | None) -> Project | None:
        """
        Binds a session's slot to a project, or empties it. Must be called on the session's owner.

        :param session_key: the key of the session
        :param project: the project the slot holds from now on, or None to empty it
        :return: the project the slot held before, or None
        """
        # a slot bound anew to the project it holds keeps its hold as it is
        if project is not None and self._active_projects_by_session.get(session_key) is project:
            return project
        # held before the slot changes, so a refused hold leaves the slot as it was
        self._post_slot_hold(session_key, project)
        if project is None:
            previous = self._active_projects_by_session.pop(session_key, None)
        else:
            previous = self._active_projects_by_session.get(session_key)
            self._active_projects_by_session[session_key] = project
        # indexed before the unhold, whose last unhold of a removed registration ends the owner the index is changed on
        self._index_session(self._session_keys_by_project, session_key, previous, project)
        self._post_slot_unhold(session_key, previous)
        return previous

    @staticmethod
    def _index_session(
        session_keys_by_project: dict[int, set[str | int]], session_key: str | int, previous: Project | None, current: Project | None
    ) -> None:
        """
        Moves a session from the index entry of the project it held to that of the project it holds now, each change
        posted to its project's holders owner, after the work submitted there before it; the caller does not wait for
        them. Must be called on the session's owner.

        :param session_keys_by_project: the index
        :param session_key: the key of the session
        :param previous: the project the session held before, or None
        :param current: the project the session holds now, or None
        """
        if previous is current:
            return
        if previous is not None:
            previous.holders_owner.post(lambda: SerenaAgent._leave_index(session_keys_by_project, session_key, id(previous)))
        if current is not None:
            current.holders_owner.post(lambda: session_keys_by_project.setdefault(id(current), set()).add(session_key))

    @staticmethod
    def _leave_index(session_keys_by_project: dict[int, set[str | int]], session_key: str | int, project_id: int) -> None:
        """
        Removes a session from a project's index entry, and the entry once no session is in it.

        :param session_keys_by_project: the index
        :param session_key: the key of the session
        :param project_id: the identity of the project the session left
        """
        session_keys = session_keys_by_project.get(project_id)
        if session_keys is not None:
            session_keys.discard(session_key)
            if not session_keys:
                del session_keys_by_project[project_id]

    def _set_legacy_slot(self, project: Project | None) -> None:
        """
        Binds the legacy slot to a project, or empties it. Must be called on the owner of the key None.

        :param project: the project the slot holds from now on, or None to empty it
        """
        previous = self._legacy_active_project
        # held before the slot changes, so a hold refused to an instance of no registration leaves the slot as it was
        self._post_slot_hold(None, project)
        self._legacy_active_project = project
        self._post_slot_unhold(None, previous)

    def _post_slot_hold(self, slot_key: str | int | None, project: Project | None) -> None:
        """
        Counts a slot as one more holder of a project instance, posted to the registration's owner without waiting for it.
        A registration found removed or closed refuses the hold at once; one found so only as the count is taken leaves the
        slot's hold uncounted, which its unhold then skips (see :meth:`_post_slot_unhold`).

        :param slot_key: the key of the slot's session, or None for the legacy slot
        :param project: the project the slot takes, or None
        :raises RuntimeError: if the project's registration was removed, or its registry closed
        """
        if project is None:
            return
        refusal = project.holds.refusal()
        if isinstance(refusal, RuntimeError):
            raise refusal

        def hold() -> None:
            try:
                project.holds.hold(project)
            except RuntimeError:
                project.holds.uncounted.add((slot_key, id(project)))

        project.holders_owner.post(hold)

    def _post_slot_unhold(self, slot_key: str | int | None, project: Project | None) -> None:
        """
        Counts a slot as one holder fewer of a project instance, the counterpart of :meth:`_post_slot_hold`, posted to the
        registration's owner without waiting for it.

        :param slot_key: the key of the slot's session, or None for the legacy slot
        :param project: the project the slot left, or None
        """
        if project is None:
            return

        def unhold() -> None:
            if (slot_key, id(project)) in project.holds.uncounted:
                project.holds.uncounted.discard((slot_key, id(project)))
                return
            self._unhold(project)

        project.holders_owner.post(unhold)

    def _set_session_cursor_manager(self, session_key: str | int, cursor_manager: "CursorManager | None") -> None:
        """
        Sets a session's cursor manager, or drops it. Must be called on the session's owner.

        :param session_key: the key of the session
        :param cursor_manager: the session's cursor manager from now on, or None to drop it
        """
        if cursor_manager is not None:
            # taken up before the slot changes, so a refused hold leaves the slot as it was
            self._use_of_cursor_manager(session_key, cursor_manager)
        if cursor_manager is None:
            previous = self._cursor_managers_by_session.pop(session_key, None)
        else:
            previous = self._cursor_managers_by_session.get(session_key)
            self._cursor_managers_by_session[session_key] = cursor_manager
        current_project = cursor_manager.project if cursor_manager is not None else None
        previous_project = previous.project if previous is not None else None
        # indexed before the drop, whose last unhold of a removed registration ends the owner the index is changed on
        self._index_session(self._cursor_session_keys_by_project, session_key, previous_project, current_project)
        if previous is not None and previous is not cursor_manager:
            self._drop_cursor_manager(previous)

    def _construct_cursor_manager(self, session_key: str | int | None, project: Project) -> "CursorManager":
        """
        :param session_key: the key of the session the manager serves, or None outside any session
        :param project: the project instance the manager works on
        :return: a new cursor manager in use, which holds the instance until its use is over
        :raises UnregisteredProjectInstanceError: for an instance of no registration
        """
        from serena.cursor import CursorManager

        owner = project.holders_owner
        # a key that is no text names a connection of this process, which no next instance meets again
        registry = default_structural_backend_registry(session_key if isinstance(session_key, str) else None)
        use = _CursorManagerUse(CursorManager(project, registry), session_key, owner)
        self._take_up_cursor_manager(use)
        return use.cursor_manager

    def _use_of_cursor_manager(self, session_key: str | int | None, cursor_manager: "CursorManager") -> _CursorManagerUse:
        """
        :param session_key: the key of the session the manager serves, or None outside any session
        :param cursor_manager: a cursor manager whose use is not over
        :return: its use, begun now if it was not taken up
        """
        use = self._cursor_manager_uses.get(id(cursor_manager))
        if use is None:
            use = _CursorManagerUse(cursor_manager, session_key, cursor_manager.project.holders_owner)
            self._take_up_cursor_manager(use)
        return use

    def _take_up_cursor_manager(self, use: _CursorManagerUse) -> None:
        """
        Begins the use of a cursor manager, which holds the manager's project instance from now on.

        :param use: the use
        """
        project = use.cursor_manager.project

        def hold() -> None:
            if project.holds.refusal() is None:
                project.holds.hold(project)
            elif not project.holds.extend(project):
                log.warning(f"Cursor manager not counted as a holder of project '{project.project_name}': {project.holds.refusal()}")
                use.uncounted = True

        # posted without waiting: the owner is FIFO, so the hold is counted before any release of the use
        use.owner.post(hold)
        # no other thread has the manager before this
        self._cursor_manager_uses[id(use.cursor_manager)] = use

    def _hold_cursor_manager_for_call(self, call_hold: _CallHold, cursor_manager: "CursorManager") -> bool:
        """
        Makes a tool call hold the cursor manager it uses until the call ends (see :meth:`_unpin_project_for_call`), so a
        drop of the manager meanwhile closes it only after the call.

        :param call_hold: the call's hold
        :param cursor_manager: the manager the call uses
        :return: False if the agent dropped the manager or its use is over, so that the call may not use it; True otherwise
        """
        use = self._cursor_manager_uses.get(id(cursor_manager))
        if use is None or use in call_hold.cursor_manager_uses:
            return use is not None
        # marked before the close's flags are read, which the owner sets before reading the marks: one sees the other
        use.taken_up[id(call_hold)] = None
        if use.dropped or use.closing:
            del use.taken_up[id(call_hold)]
            use.owner.post(functools.partial(self._end_cursor_manager_use_if_over, use))
            return False
        use.owner.post(functools.partial(self._count_cursor_manager_call, use, call_hold))
        call_hold.cursor_manager_uses.append(use)
        return True

    @staticmethod
    def _count_cursor_manager_call(use: _CursorManagerUse, call_hold: _CallHold) -> None:
        """
        Turns a tool call's in-flight mark on a cursor manager's use into a count. Must be called on the owner of the use.
        """
        use.calls += 1
        del use.taken_up[id(call_hold)]

    def _drop_cursor_manager(self, cursor_manager: "CursorManager") -> None:
        """
        Records that the agent no longer keeps a cursor manager, which closes now if no tool call holds it, and otherwise
        as the last call holding it ends.

        :param cursor_manager: the manager
        """
        use = self._cursor_manager_uses.get(id(cursor_manager))
        if use is None:
            raise RuntimeError(f"The cursor manager {cursor_manager!r} was dropped though its use is over")
        # recorded at once, so that a shutdown or an eviction finds the drop and the close to wait for
        self._cursor_manager_closes[use.close] = use.session_key
        dropped: Future[None] = Future()
        self._cursor_manager_drops[dropped] = None
        drop = functools.partial(self._take_drop, use, dropped)

        # posted without waiting: the owner is shared with other sessions (task://lock_removal.15); an ended owner runs
        # nothing, as that of a use whose hold its project's registration refused, so the drop then runs here
        use.owner.post(drop, on_ended=lambda _: drop())

    def _take_drop(self, use: _CursorManagerUse, dropped: "Future[None]") -> None:
        """
        Records that the agent no longer keeps a use's manager, ending the use if it is over, and completes the drop. Must be
        called on the owner of the use, or once that owner has ended.

        :param use: the manager's use
        :param dropped: the drop, completed once taken
        """
        try:
            use.dropped = True
            self._end_cursor_manager_use_if_over(use)
        finally:
            del self._cursor_manager_drops[dropped]
            dropped.set_result(None)

    def _release_cursor_manager(self, use: _CursorManagerUse) -> None:
        """
        Ends one tool call's hold of a cursor manager, and closes the manager if the agent dropped it and this was the
        last call holding it. Must be called on the owner of the use.

        :param use: the manager's use
        """
        use.calls -= 1
        self._end_cursor_manager_use_if_over(use)

    def _end_cursor_manager_use_if_over(self, use: _CursorManagerUse) -> None:
        """
        Closes a cursor manager whose use is over, and releases its project instance. Must be called on the owner of the
        use.

        :param use: the manager's use
        """
        if use.close.running() or use.close.done() or not use.is_over():
            return
        use.closing = True
        if use.taken_up:
            use.closing = False
            return
        use.close.set_running_or_notify_cancel()
        self._close_cursor_manager(use.session_key, use.cursor_manager, use.close)
        self._release_project_of_cursor_manager(use)

    def _release_project_of_cursor_manager(self, use: _CursorManagerUse) -> None:
        """
        Ends the hold of a cursor manager's use on the manager's project instance, whose language servers stop if this was
        its last holder. Must be called on the owner of the use, which is the project's holders owner, so that the count
        is taken there at once, waiting on no other owner.

        :param use: the manager's use
        """
        project = use.cursor_manager.project
        del self._cursor_manager_uses[id(use.cursor_manager)]
        if not use.uncounted and not self._unhold(project):
            self._release_project_if_unheld_soon(project)

    def _forgo_cursor_manager(self, cursor_manager: "CursorManager") -> None:
        """
        Leaves a cursor manager to its caller, which closes it.

        :param cursor_manager: a manager the agent does not keep and no tool call holds
        """
        use = self._cursor_manager_uses[id(cursor_manager)]
        # posted without waiting: the owner is shared with other sessions (task://lock_removal.15)
        # an ended owner runs nothing, so the release then runs here
        use.owner.post(
            lambda: self._release_project_of_cursor_manager(use), on_ended=lambda _: self._release_project_of_cursor_manager(use)
        )

    def _close_cursor_manager(self, session_key: str | int | None, cursor_manager: "CursorManager", closed: "Future[None]") -> None:
        """
        Closes a cursor manager the agent no longer keeps and no tool call holds, on a thread of its own, since the close
        stops bridge processes; the caller waits on nothing, and the close is recorded until it completes (see
        :meth:`cursor_manager_close`).

        :param session_key: the key of the session the manager served, or None outside any session
        :param cursor_manager: the manager
        :param closed: the close, running, which is completed once the manager has closed and its bridges' owners have
            ended, or with what the close raised
        """
        self._cursor_manager_closes[closed] = session_key
        closing = threading.Thread(
            target=self._complete_close, args=(session_key, cursor_manager, closed), name=f"CloseCursorManager[{session_key}]", daemon=True
        )
        try:
            closing.start()
        except RuntimeError as e:
            # with no thread to be had, the caller closes the manager itself, so that the close recorded completes
            log.error(f"The close of a cursor manager of session {session_key!r} runs on its caller: {e}")
            self._complete_close(session_key, cursor_manager, closed)

    def _complete_close(self, session_key: str | int | None, cursor_manager: "CursorManager", closed: "Future[None]") -> None:
        """
        Closes a cursor manager, then removes its close from the closes under way and completes it, reporting a failure.

        :param session_key: the key of the session the manager served, or None outside any session
        :param cursor_manager: the manager
        :param closed: the close, completed with None, or with what the close raised
        """
        try:
            cursor_manager.close()
        except Exception as e:
            log.error(f"Error closing a cursor manager of session {session_key!r}: {e}", exc_info=e)
            del self._cursor_manager_closes[closed]
            closed.set_exception(e)
        else:
            del self._cursor_manager_closes[closed]
            closed.set_result(None)

    def cursor_manager_close(self, session_key: str | int | None) -> "Future[None] | None":
        """
        :param session_key: the key of a session, or None outside any session
        :return: the close, not yet completed, of the cursor manager the session dropped last, or None if no close of one of
            its managers is under way
        """
        for closed, key in reversed(list(self._cursor_manager_closes.items())):
            if key == session_key:
                return closed
        return None

    def _drop_session_holders(self, session_key: str | int) -> Project | None:
        """
        Empties a session's slot and drops its cursor manager. Must be called on the session's owner.

        :param session_key: the key of the session
        :return: the project the slot held, or None
        """
        self._set_session_cursor_manager(session_key, None)
        return self._set_session_slot(session_key, None)

    def _set_legacy_cursor_manager(self, cursor_manager: "CursorManager | None") -> None:
        """
        Sets the cursor manager outside any session, or drops it. Must be called on the owner of the key None.

        :param cursor_manager: the cursor manager from now on, or None to drop it
        """
        if cursor_manager is not None:
            self._use_of_cursor_manager(None, cursor_manager)
        previous = self._legacy_cursor_manager
        self._legacy_cursor_manager = cursor_manager
        if previous is not None and previous is not cursor_manager:
            self._drop_cursor_manager(previous)

    def _pin_session_project_for_call(self, session_key: str | int | None) -> _CallHold:
        """
        Creates the hold of a tool call of a session as the call starts, on the project the session holds, and counts the
        call as a holder of that project until :meth:`_unpin_project_for_call`, so that no release stops the project's
        language servers while the call runs on it (pg://serena/session/project/instance/shutdown). While the call runs,
        its hold follows the session's slot: a rebinding of the slot by the call moves the hold (see the
        :attr:`_active_project` setter). The root of the project the call holds is recorded for the call's structured content
        (task://issue_bin_closure_gate_cursor_path.2).

        :param session_key: the key of the calling session
        :return: the call's hold, on the project the session holds, or on none if it holds none
        """
        owner = self._session_owner_in_context(session_key)
        call_hold = owner.run(lambda: self._pin(session_key, owner))
        # the call is published before the check for a stop under way, which publishes the stop before its check for calls in
        # flight (see _LanguageServerIdleStop._begin_stop), so that one of the two sees the other
        if call_hold.project is not None:
            self._language_server_idle_stop.wait_for_stop(call_hold.project)
            CallRecord.record_root(call_hold.project.project_root)
        return call_hold

    def _pin(self, session_key: str | int | None, owner: SerialExecutor) -> _CallHold:
        """
        Reads the session's project, publishes the call as in flight and counts its hold in one change on the session's
        owner, so that the session cannot leave the project between the read and the count. Runs on that owner.

        :param session_key: the key of the calling session
        :param owner: the session's owner
        :return: the call's hold
        """
        held_project = self._active_projects_by_session.get(session_key) if session_key is not None else self._legacy_active_project
        pinned = _CallHold(held_project, session_key, owner)
        self._projects_held_by_calls[id(pinned)] = pinned
        self._hold_for_call(held_project, pinned)
        return pinned

    def _unpin_project_for_call(self, call_hold: _CallHold) -> None:
        """
        Ends the hold :meth:`_pin_session_project_for_call` created for a tool call without waiting for an owner thread,
        and stops the servers of its project, off the calling thread, if this was its last holder. The releases run on the
        holders owners of the projects held, so the end of the call's session loses none of them.

        :param call_hold: the call's hold
        """
        # the cursor managers the call used, each closed by its release if the agent dropped it while the call ran
        for use in call_hold.cursor_manager_uses:
            use.owner.post(functools.partial(self._release_cursor_manager, use))

        project = call_hold.project
        if project is None:
            self._projects_held_by_calls.pop(id(call_hold), None)
            return

        self._language_server_idle_stop.put_down(project, call_hold)
        project.holders_owner.post(functools.partial(self._unpin_on_owner, call_hold, project))

    def _unpin_on_owner(self, call_hold: _CallHold, project: Project) -> None:
        """
        Ends a tool call's hold of a project, and stops the project's servers if this was its last holder. Runs on the
        project's holders owner, after the call's count there.

        :param call_hold: the call's hold
        :param project: the project the call held
        """
        self._projects_held_by_calls.pop(id(call_hold), None)
        if id(project) in call_hold.uncounted:
            return
        self._language_server_idle_stop.end_call(project)
        if not self._unhold(project):
            self._release_project_if_unheld_soon(project)

    def _post_release_decision(self, project: Project | None) -> None:
        """
        Posts the decision to stop the language servers of ``project`` if nothing holds it to the project's holders owner,
        and returns without waiting.

        :param project: the project a holder stopped holding, or None
        """
        if project is not None:
            project.holders_owner.post(lambda: self._release_project_if_unheld_soon(project))

    def _release_project_if_unheld_soon(self, project: Project) -> None:
        """
        Queues the stop of the language servers of ``project`` on the project's own owner thread if nothing holds it,
        without waiting (see :meth:`_stop_released_project`). Must be called on the project's holders owner.
        The stop is queued before any later take-up of the project is decided here, and the servers a take-up starts are
        queued after that decision (see :meth:`_start_language_backend_if_held`), so they start after the stop.

        :param project: the project a holder stopped holding
        """
        if self._ending_process:
            # the servers outlive the process, held by their records for the next instance
            return
        if not self._is_project_held(project):
            # the stop starts the project's own owner thread, which the project's shutdown with the agent ends, also when an
            # activation that did not wait for the project's initialisation switched away before it was decided
            self._projects_started[id(project)] = project
            project.post_language_server_manager_work(lambda: self._stop_released_project(project))

    def _start_language_backend_if_held(self, project: Project, initialised: threading.Event) -> None:
        """
        Queues the initialisation of the language backend of ``project`` on the project's own owner thread if anything
        holds the project, without waiting (see :meth:`_init_language_backend`). Must be called on the
        project's holders owner. A session that switched away before this decision has released the project,
        and starting its language servers would leave servers running that no session holds.

        :param project: the project an activation took up
        :param initialised: set once the initialisation has ended, at once if nothing holds the project, and as soon as
            the project's own owner thread is found ended, the initialisation then not being run
        """
        if self._is_project_held(project):
            self._projects_started[id(project)] = project
            project.post_language_server_manager_work(
                lambda: self._init_language_backend(project, initialised), on_ended=lambda ended: initialised.set()
            )
        else:
            initialised.set()

    def _init_language_backend(self, project: Project, initialised: threading.Event) -> None:
        """
        Initialises the language backend of a project; runs as work on the project's language server manager (see
        :meth:`Project.post_language_server_manager_work`).

        :param project: the project
        :param initialised: set once the initialisation has ended, whether or not it succeeded
        """
        if not self._language_backend.is_lsp():
            try:
                self._language_backend.init_active_project(self)
            finally:
                initialised.set()
            return

        # the manager's creation, begun without waiting, since its servers start off the project's owner thread
        created: Future[LanguageServerManager] = Future()
        created.add_done_callback(lambda _: initialised.set())
        project.begin_language_server_manager_creation(created)

    @staticmethod
    def _stop_released_project(project: Project, timeout: float = 2.0) -> None:
        """
        Detaches the language server manager of a project nothing holds and stops its servers; runs as work on the
        project's language server manager (see :meth:`Project.post_language_server_manager_work`), so it cannot
        interleave with an initialisation of that manager. A session that takes the project afterwards finds it without a
        manager and initialises a new one. Once the servers have stopped, an instance replacing ``project`` may start its
        own (see :meth:`Project.mark_language_servers_stopped`).

        :param project: the project nothing holds
        :param timeout: the timeout for the shutdown of each language server
        """
        manager = project.detach_language_server_manager()
        if manager is None:
            project.mark_language_servers_stopped()
            return
        log.info(f"No session holds project '{project.project_name}' any longer; stopping its language servers ...")
        # the servers stopped on a thread of their own, holding back the project's later work until they have
        project.hold_language_server_manager_work_while(
            f"StopLanguageServers[{project.project_name}]",
            lambda: manager.close(save_cache=True, timeout=timeout),
            lambda result, error: SerenaAgent._released_project_stopped(project, error),
        )

    @staticmethod
    def _released_project_stopped(project: Project, error: BaseException | None) -> None:
        """
        Marks the servers of a released project stopped, once their stop has ended, logging its failure.

        :param project: the released project
        :param error: what the stop raised, or None
        """
        if error is not None:
            log.warning(f"Error stopping the language servers of project '{project.project_name}': {error}", exc_info=error)
        project.mark_language_servers_stopped()

    def _move_holders_onto_replacement(self, replaced_project: Project, replacement: Project) -> "Future[None]":
        """
        Moves every holder of ``replaced_project`` but the calling context (left to :meth:`_activate_project`) onto
        ``replacement``, built from a changed configuration, with modes and tools derived from it; drops every cursor
        manager over ``replaced_project``, which a call in flight holds until it ends, and stops its servers once unheld.
        Returns without waiting: the holders are read on the project's holders owner, then each session is moved on its
        own owner, all at once (see :meth:`_post_moves`), so that no owner waits on another.

        :return: settled once every holder has been moved and the release of ``replaced_project`` decided
        """
        replaced_id = id(replaced_project)
        moved: Future[None] = Future()
        move = functools.partial(self._post_moves, _SESSION_KEY_VAR.get(None), replaced_project, replacement, moved)

        def read_holders() -> None:
            move([*{*self._session_keys_by_project.get(replaced_id, ()), *self._cursor_session_keys_by_project.get(replaced_id, ())}])

        replaced_project.holders_owner.post(read_holders, on_ended=lambda ended: move([]))
        return moved

    @staticmethod
    def _report_failed_moves(moved: "Future[None]") -> None:
        """
        Logs the failure of moves onto a replacement whose completion no caller waits for.

        :param moved: the moves, settled
        """
        failure = moved.exception()
        if failure is not None:
            log.error(f"The holders of a replaced project were not all moved onto its replacement: {failure!r}")

    def _post_moves(
        self,
        calling_session_key: int | None,
        replaced_project: Project,
        replacement: Project,
        moved: "Future[None]",
        session_keys: list[str | int],
    ) -> None:
        """
        Posts the move of each of ``session_keys`` whose session has an owner onto ``replacement`` (see
        :meth:`_move_session`) to that owner, all at once; once every move has run or been passed over, the owner of the key
        None moves the legacy holders and decides the release of ``replaced_project`` (see :meth:`_move_legacy_and_release`).
        A session with no owner, or whose owner has ended, has dropped its holders as it ended, and is passed over.
        """
        moving = (calling_session_key, replaced_project, replacement)
        owners = {key: owner for key in session_keys if (owner := self._session_owners.get(key)) is not None}
        then = functools.partial(self._move_legacy_and_release, *moving, moved)
        release = functools.partial(self._post_release_decision, replaced_project)
        join = _MovesJoin(len(owners), self._session_owner(None), then, moved, release)
        for session_key, owner in owners.items():
            move = functools.partial(self._run_then, functools.partial(self._move_session, session_key, *moving), join.arrive)
            owner.post(move, on_ended=functools.partial(self._pass_over, session_key, owner, join.arrive))
        join.arrive()

    def _pass_over(self, session_key: str | int, owner: SerialExecutor, then: Callable[[], None], ended: SerialExecutor.Ended) -> None:
        """
        Passes over a session whose owner ended before its holders were moved, then runs ``then``. An owner the agent still
        maps ended outside its session's end, which is logged as an error, the session's holders staying where they were.
        """
        if self._session_owners.get(session_key) is owner:
            log.error(f"The holders of session {session_key} were not moved onto the replacement, as its owner has ended: {ended}")
        then()

    @staticmethod
    def _run_then(work: Callable[[], None], then: Callable[[], None]) -> None:
        """
        Runs ``work``, then ``then``, whether or not ``work`` raised.
        """
        try:
            work()
        finally:
            then()

    def _move_legacy_and_release(
        self, calling_session_key: int | None, replaced_project: Project, replacement: Project, moved: "Future[None]"
    ) -> None:
        """
        Moves the legacy holders onto ``replacement`` (see :meth:`_move_legacy_holders`), then posts the release decision of
        ``replaced_project`` and settles ``moved``. Runs on the owner of the key None.
        """
        try:
            self._move_legacy_holders(calling_session_key, replaced_project, replacement)
        except BaseException as e:
            moved.set_exception(e)
            raise
        finally:
            self._post_release_decision(replaced_project)
        moved.set_result(None)

    def _run_unless_session_ended(self, session_key: str | int, work: Callable[[], None]) -> None:
        """
        Runs ``work`` on the session's owner, unless the session ended meanwhile: a session that ended, and may be gone from
        the map, dropped its holders as it ended. An ended owner still in the map means that a holder's own owner had ended,
        which is raised.

        :param session_key: the session
        :param work: the work on the session's holders
        """
        owner = self._session_owners.get(session_key)
        if owner is None:
            return
        try:
            owner.run(work)
        except SerialExecutor.Ended:
            if self._session_owners.get(session_key) is owner:
                raise

    def _move_session(
        self, session_key: str | int, calling_session_key: int | None, replaced_project: Project, replacement: Project
    ) -> None:
        """
        Moves a session's slot onto a replacement, with the replacement's modes and tools, unless it is the calling
        context's own or left the replaced instance meanwhile, and drops its cursor manager built over the replaced instance.
        Runs on the session's owner.

        :param session_key: the key of the session
        :param calling_session_key: the key of the calling context's session, or None
        :param replaced_project: the replaced instance
        :param replacement: the instance built in its place
        """
        if session_key != calling_session_key and self._active_projects_by_session.get(session_key) is replaced_project:
            self._set_session_slot(session_key, replacement)
            active_modes = self._derive_active_modes(replacement, self._mode_overrides_of(session_key))
            self._active_modes_by_session[session_key] = active_modes
            self._active_tools_by_session[session_key] = self._derive_active_tools(active_modes, replacement)
        cursor_manager = self._cursor_managers_by_session.get(session_key)
        if cursor_manager is not None and cursor_manager.project is replaced_project:
            self._set_session_cursor_manager(session_key, None)

    def _move_legacy_holders(self, calling_session_key: int | None, replaced_project: Project, replacement: Project) -> None:
        """
        Moves the legacy slot onto a replacement, with the replacement's modes and tools, unless it is the calling context's
        own, and drops the cursor manager outside any session built over the replaced instance. Runs on the owner of the key
        None.

        :param calling_session_key: the key of the calling context's session, or None
        :param replaced_project: the replaced instance
        :param replacement: the instance built in its place
        """
        if calling_session_key is not None and self._legacy_active_project is replaced_project:
            self._set_legacy_slot(replacement)
            self._active_modes = self._derive_active_modes(replacement, self._mode_overrides)
            self._active_tools = self._derive_active_tools(self._active_modes, replacement)
        if self._legacy_cursor_manager is not None and self._legacy_cursor_manager.project is replaced_project:
            self._set_legacy_cursor_manager(None)

    @staticmethod
    def _executor_label(session_key: str | int) -> str:
        """
        :param session_key: the key of a session
        :return: the label of the session's executor in the log: the first 8 characters of the session id, followed by
            ``/`` and the first 8 characters of the agent id when there is one, for a key ``session/<id>[/agent/<id>]``,
            and the first 8 characters of the key for any other key
        """
        match = re.fullmatch(r"session/([^/]+)(?:/agent/(.+))?", str(session_key), re.DOTALL)
        if match is None:
            return str(session_key)[:8]
        session_id, agent_id = match.groups()
        return session_id[:8] if agent_id is None else f"{session_id[:8]}/{agent_id[:8]}"

    def _evict_session_state(self, session_key: str | int, keep_durable_record: bool = False) -> None:
        """
        Pop ``session_key`` out of every per-session map so its entries cannot leak.

        Called at the close of the session's connection, registered in
        :meth:`_register_session_close` (tier-3), and by any explicit eviction
        path that hands us a session key directly. Idempotent. Stops the language
        servers of the session's project, off the calling thread, if no other
        session holds that project.

        :param session_key: the key of the session to evict
        :param keep_durable_record: whether to keep the key's durable explicit-activation record, so a call that
            later arrives under the key restores its project; the default discards it
        """
        self._unindex_session_key(session_key)
        self._run_session_end(session_key, keep_durable_record)

    def _run_session_end(self, session_key: str | int, keep_durable_record: bool) -> None:
        """
        Runs the end of a session (see :meth:`_end_session`) on its owner, unless another eviction has ended it. A key
        without an owner has no state, so there is nothing to end.

        :param session_key: the key of the session
        :param keep_durable_record: whether to keep the key's durable explicit-activation record
        """
        owner = self._session_owners.get(session_key)
        if owner is None:
            return
        try:
            owner.run(functools.partial(self._end_session, session_key, keep_durable_record))
        except SerialExecutor.Ended:
            log.debug(f"The session {session_key} has been ended by another eviction")

    def _end_session(self, session_key: str | int, keep_durable_record: bool = False) -> None:
        """
        Empties a session's slot, drops its cursor manager, shuts its task executor down (cancelling its queued tasks),
        then forgets the session (see :meth:`_forget_session`), in one piece of the owner's work, so that none of it meets
        a later session of the key. Must be called on the session's owner; an owner that no longer is the session's ends
        nothing.

        :param session_key: the key of the session
        :param keep_durable_record: whether to keep the key's durable explicit-activation record
        """
        owner = self._session_owners.get(session_key)
        if owner is None or not owner.is_owner_thread():
            return
        if self._ending_process:
            # the dropped cursor manager's close then stops no bridge, so each outlives the process
            StructuralBridge.release_every()
        evicted_project = self._drop_session_holders(session_key)
        executor = self._task_executors_by_session.pop(session_key, None)
        if executor is not None:
            executor.shutdown()
        self._post_release_decision(evicted_project)
        self._forget_session(session_key, owner, keep_durable_record)

    def _forget_session(self, session_key: str | int, owner: SerialExecutor, keep_durable_record: bool) -> None:
        """
        Removes an ended session's entries from every per-session map and its owner, which then ends with the piece of
        work running, so that none of what is queued behind it runs. Must be called on that owner.

        :param session_key: the key of the session
        :param owner: the session's owner
        :param keep_durable_record: whether to keep the key's durable explicit-activation record
        """
        self._active_modes_by_session.pop(session_key, None)
        self._active_tools_by_session.pop(session_key, None)
        self._mode_overrides_by_session.pop(session_key, None)
        self._explicit_project_roots_by_session.pop(session_key, None)
        # a session that is genuinely gone drops its durable record too; leaving it would let a future
        # session that reuses the key inherit this one's project. An eviction that keeps the record leaves
        # the key restorable from the store.
        if not keep_durable_record:
            self._explicit_project_root_store.discard(session_key)
        self._warned_missing_forwarded_session_keys.pop(session_key, None)
        self._session_close_registrations.pop(session_key, None)
        if self._session_owners.get(session_key) is owner:
            del self._session_owners[session_key]
        owner.end()

    def evict_forwarded_session(self, forwarded_session_id: str) -> list[str]:
        """
        Evicts every per-session slot that lies under an ended forwarded session (pg://serena/session/eviction).

        A slot lies under ``forwarded_session_id`` when its key equals that id or begins with that id followed by
        ``/``, the separator of a tier-2 key's ``/session/<id>`` and ``/agent/<id>`` suffixes. Each such slot is evicted
        through :meth:`_evict_session_state`, keeping its durable explicit-activation record, and then every record the
        forwarded session owns is removed, whether or not any slot lay under it: the records keyed on the bare forwarded
        id and on its agents. The records of a Claude Code session whose calls arrived under it are kept, since a
        forwarded session id changes on reconnection (pg://serena/session/continuity).

        :param forwarded_session_id: the forwarded session id the multiplexer reports ended
        :return: the evicted session keys
        """
        # the keys indexed under the forwarded id, never a key that merely shares its leading characters
        evicted = self._evict_ended(("forwarded", forwarded_session_id))
        self._explicit_project_root_store.discard_owner(forwarded_session_id)
        self._stop_bridges_held_for(("forwarded", forwarded_session_id))
        return evicted

    def evict_claude_session(self, claude_session_id: str) -> list[str]:
        """
        Evicts every per-session slot that carries an ended Claude Code session (pg://serena/session/eviction/claude_session).

        A slot carries ``claude_session_id`` when its key is ``session/<claude_session_id>`` or begins with
        ``session/<claude_session_id>/``. A key whose session id merely begins with ``claude_session_id`` is not evicted.
        Each such slot is evicted through :meth:`_evict_session_state`, keeping its durable explicit-activation record, and
        then every record the session owns, its agents' among them, is removed together with the registration of its
        Claude Code process, whether or not any slot carried the session.

        :param claude_session_id: the Claude Code session id the brain SessionEnd hook reports ended
        :return: the evicted session keys
        """
        # the keys indexed under the session id, followed by nothing or by "/"
        evicted = self._end_claude_session(claude_session_id)
        self._claude_session_processes.forget(claude_session_id)
        return evicted

    def _end_claude_session(self, claude_session_id: str) -> list[str]:
        """
        Evicts the slots carrying a Claude Code session and removes every record the session owns, leaving the
        registration of its Claude Code process to the caller: the registrations take it away once this returns.

        :param claude_session_id: the id of the ended session
        :return: the evicted session keys
        """
        evicted = self._evict_ended(("claude", claude_session_id))
        self._explicit_project_root_store.discard_owner(f"session/{claude_session_id}")
        self._stop_bridges_held_for(("claude", claude_session_id))
        return evicted

    def _stop_bridges_held_for(self, ended_id: tuple[str, str]) -> None:
        """
        Stops the bridges an ended instance started for an ended session that the session has not used since; an ending
        process leaves them to the next instance, which finds the session's record gone.

        :param ended_id: the id of the ended session, as :meth:`_ended_ids` gives it
        """
        if not self._ending_process:
            BridgeStates.stop_held_of(lambda session_key: ended_id in self._ended_ids(session_key))

    def register_claude_process(self, claude_session_id: str, pid: int, process_start: str) -> None:
        """
        Registers the Claude Code process of a session, replacing any earlier registration of the session; the process's
        exit ends the session through :meth:`_end_claude_session`, and so does a registration of a process that is not
        running or that started at another time.

        :param claude_session_id: the Claude Code session id the brain SessionStart hook reports started
        :param pid: the id of the session's Claude Code process
        :param process_start: the start time of that process in UTC, as ``ps -o lstart`` prints it under ``TZ=UTC``
        """
        self._claude_session_processes.register(ClaudeProcess(claude_session_id, pid, process_start))

    def _warn_missing_forwarded_session_id_once(self, session_key: str | int) -> None:
        """Emits a one-time warning when no X-Forwarded-Mcp-Session-Id header is present.

        Tier 3 of the session-key derivation in :meth:`Tool.apply_ex` falls back to ``id(mcp_ctx.session)`` when no header
        is present (e.g. legacy direct-stdio clients, or stateless streamable-http inbound); per
        plan://Serena:serena/streamable-http-cc-session-id-pass-through-v2 that path must be visible in operator logs.
        Idempotent per ``session_key``; the tracker entry is dropped by :meth:`_evict_session_state` at the session's end.

        :param session_key: the per-session key (an ``id()`` int for tier 3)
        """
        if not self._enters_missing_forwarded_session_warning(session_key):
            return
        log.warning(
            "streamable-http session without X-Forwarded-Mcp-Session-Id header; falling back to the id of the MCP client's "
            "connection=%s. Multiple Claude Code sessions sharing a multiplexer will collapse onto this same daemon-side slot. "
            "See plan://Serena:serena/streamable-http-cc-session-id-pass-through-v2.",
            session_key,
        )

    def _enters_missing_forwarded_session_warning(self, session_key: str | int) -> bool:
        """
        Records, on the calling thread, that the missing-header warning is emitted for a session; of the calls recording it
        for one session at the same time, exactly one records it first.

        :param session_key: the per-session key
        :return: whether this call recorded it first, so that the warning is to be emitted now
        """
        # of the calls entering it at the same time, the one whose token is kept is the first; none waits on an owner thread
        token = object()
        return self._warned_missing_forwarded_session_keys.setdefault(session_key, token) is token

    def evict_pipe_session(self, session_id: str) -> None:
        """Drop ``session_id`` from every per-session map.

        :param session_id: The pipe-asserted session_id (an absolute project_root
            path under the project-root-as-session-id contract) to evict.

        Under the project-root-as-session-id contract, this method is NOT wired
        to socket-disconnect events: per-session state must survive socket churn
        so a respawned pipe-client into the same project_root re-attaches to the
        existing entry. ``build_pipe_listener`` therefore registers no disconnect
        handler. This method remains available as the implementation of explicit
        operator-driven eviction (daemon shutdown, an ``activate_project`` to a
        different project from a session that previously held this entry, or
        future operator-issued unregister flows). It is idempotent: calling it
        for a ``session_id`` this process holds no state of is a no-op, which leaves
        the id's durable explicit-activation record as it is. Stops the language
        servers of the session's project, off the calling thread, if no other
        session holds that project.
        """
        self._evict_session_state(session_id)
        log.debug(f"Evicted pipe session state for session_id={session_id}")

    def get_active_project(self) -> Project | None:
        """
        :return: the active project or None if no project is active; once the activation of the startup project run off the
            main thread (see :meth:`_init_backend_and_interface`) has started, a caller other than that activation waits for it
            to end, while before it starts (see :meth:`_start_serving`) a caller is answered at once
        """
        startup_activation = self._startup_activation
        if startup_activation is not None and startup_activation.ident is not None and startup_activation is not threading.current_thread():
            startup_activation.join()
        return self._active_project

    def get_active_project_or_raise(self) -> Project:
        """
        :return: the active project or raises an exception if no project is active.
            If the startup project activation failed, the original error is chained as the cause
            so the first tool call that requires the project reveals the real failure instead of
            a generic "No active project" message.
        """
        project = self.get_active_project()
        if project is None:
            startup_error = self._startup_activation_error
            if startup_error is not None:
                target = self._startup_activation_target or "the project specified at startup"
                raise ValueError(f"Project '{target}' specified at startup failed to activate: {startup_error}") from startup_error
            raise ValueError(
                "No active project for this MCP session. Call `activate_project` with the absolute "
                "path of the project root (it will be auto-registered if Serena does not yet know it). "
                "Per-session state does not survive daemon restarts; clients must re-activate on each "
                "fresh session."
            )
        return project

    def get_active_modes(self) -> ActiveModes:
        """
        :return: the active modes
        """
        return self._calling_active_modes()

    def set_modes(self, mode_names: list[str]) -> None:
        """
        Set the mode configurations of the calling session (or of the single slot outside any session); no other
        session's modes or tools change.

        :param mode_names: List of mode names or paths to use
        """
        # the named modes are exactly the active ones: they replace the base modes as well as the default modes
        mode_overrides = ModeSelectionDefinitionWithBaseModes(base_modes=[], default_modes=mode_names)
        session_key = _SESSION_KEY_VAR.get(None)
        if session_key is not None:
            self._change_session(session_key, lambda: self._mode_overrides_by_session.update({session_key: mode_overrides}))
        else:
            self._mode_overrides = mode_overrides
        self._update_active_modes()
        self._update_active_tools()

        log.info(f"Set modes to {list(self.get_active_modes().get_mode_names())}")

    @dataclass
    class PromptParams:
        """
        Holds parameters for prompt rendering
        """

        available_tools: set[str]
        """
        available tool names or, in REPL mode, the names of the raw facade methods (without facade name prefix) and 
        the names of the corresponding tools
        """
        available_markers: set[str]
        """
        names of the ToolMarkers (class names) that the available tools inherit from
        """
        tool_names_mapping: dict[str, str]
        """
        mapping from standard tool names to currently used and replacement tool/API method names.
        In particular, this maps 
          * legacy tool names to current tool names
          * LSP tool names to their backend- and interface-specific counterparts 
            (e.g. "find_symbol" to "jet_brains_find_symbol" in JetBrains mode, "find_symbol" to the corresponding API method name
            when using the REPL interface). 
        """
        renderings: dict[tuple[str, str | None, str | None, str | None], "_PromptRendering"] = field(default_factory=dict, compare=False)
        """the prompts rendered with these parameters, by template, tag and name attribute (see :meth:`SerenaAgent._render_prompt`)"""

        def get_function_name(self, tool_class: type[Tool]) -> str:
            """
            :param tool_class: the tool for which to get the function name
            :return: the function name to use for this tool in prompts, which may be different from the tool's standard name
                (e.g. when using a different language backend or when using the REPL interface)
            """
            tool_name = tool_class.get_name_from_cls()
            return self.tool_names_mapping.get(tool_name, tool_name)

    def _get_prompt_params(self) -> PromptParams:
        """
        :return: parameters for prompt rendering depending on the current agent interface, language backend and active tools/methods
        """
        if self._prompt_params is not None:
            return self._prompt_params

        if self._agent_interface == AgentInterface.TOOLS:
            self._prompt_params = self._tools_interface_prompt_params()
        elif self._agent_interface == AgentInterface.REPL:
            self._prompt_params = self._repl_interface_prompt_params()
        else:
            raise ValueError()
        return self._prompt_params

    def _tools_interface_prompt_params(self) -> PromptParams:
        """
        :return: parameters for prompt rendering under the tools interface, whose available tools are the exposed tools
        """
        available_tool_names = set(self._exposed_tools.tool_names)
        available_tool_marker_names = set(self._exposed_tools.tool_marker_names)
        tool_name_mapping = dict(ToolSet.LEGACY_TOOL_NAME_MAPPING)
        class_replacements = self._language_backend.get_lsp_tool_class_replacements()
        for tool_class in ToolRegistry().get_all_tool_classes():
            new_tool_class: type[Tool] = class_replacements.get(tool_class, tool_class)
            tool_name_mapping[tool_class.get_name_from_cls()] = new_tool_class.get_name_from_cls()
        return self.PromptParams(available_tool_names, available_tool_marker_names, tool_name_mapping)

    def _repl_interface_prompt_params(self) -> PromptParams:
        """
        :return: parameters for prompt rendering under the REPL interface, whose available tools are the exposed tools, the
            tools corresponding to the enabled facade methods and the names of those methods
        """
        enabled_methods = self.get_repl().entrypoint.get_enabled_methods()
        corresponding_tool_classes = [m.info.corresponding_tool for m in enabled_methods if m.info.corresponding_tool is not None]
        available_tools = AvailableTools(
            self._exposed_tools.tools + [self._all_tools[tool_class] for tool_class in corresponding_tool_classes]
        )
        available_tool_names = set(available_tools.tool_names).union({m.info.name for m in enabled_methods})
        return self.PromptParams(
            available_tool_names, set(available_tools.tool_marker_names), self._repl_tool_name_mapping(enabled_methods)
        )

    def _repl_tool_name_mapping(self, enabled_methods: list[FacadeMethod]) -> dict[str, str]:
        """
        :param enabled_methods: the facade methods enabled in the REPL
        :return: the name by which prompts refer to each tool, keyed by the tool's name and by each legacy tool name
        """
        tool_class_replacements = self._language_backend.get_lsp_tool_class_replacements()
        methods_by_tool_class = {m.info.corresponding_tool: m for m in enabled_methods if m.info.corresponding_tool is not None}
        reference_name = functools.partial(
            self._repl_reference_name, methods_by_tool_class=methods_by_tool_class, tool_class_replacements=tool_class_replacements
        )
        tool_name_mapping = {}
        for legacy_name, new_name in ToolSet.LEGACY_TOOL_NAME_MAPPING.items():
            tool_name_mapping[legacy_name] = reference_name(ToolRegistry().get_tool_class_by_name(new_name))
        for tool_class in ToolRegistry().get_all_tool_classes():
            tool_name_mapping[tool_class.get_name_from_cls()] = reference_name(tool_class)
        return tool_name_mapping

    @staticmethod
    def _repl_reference_name(
        tool_class: type[Tool], methods_by_tool_class: dict[type[Tool], FacadeMethod], tool_class_replacements: dict[type[Tool], type[Tool]]
    ) -> str:
        """
        :param tool_class: the tool to name
        :param methods_by_tool_class: the enabled facade methods, keyed by the tool each corresponds to
        :param tool_class_replacements: the tools the language backend replaces, each mapped to its replacement
        :return: the qualified name of the facade method corresponding to the tool, else of the one corresponding to the
            tool's replacement, else the tool's own name
        """
        method = methods_by_tool_class.get(tool_class)
        if method is not None:
            return method.qualified_name
        replacement_class = tool_class_replacements.get(tool_class)
        if replacement_class is not None:
            replacement_method = methods_by_tool_class.get(replacement_class)
            if replacement_method is not None:
                return replacement_method.qualified_name
        return tool_class.get_name_from_cls()

    @staticmethod
    def _format_prompt_tag(text: str, tag: str, tag_name_attr: str | None = None) -> str:
        open_tag = f"<{tag}" + (f' name="{tag_name_attr}"' if tag_name_attr is not None else "") + ">"
        close_tag = f"</{tag}>"
        return f"{open_tag}\n{text.strip()}\n{close_tag}"

    def _render_prompt(self, prompt_template: str, tag: str | None = None, tag_name_attr: str | None = None) -> str:
        """
        Renders the given prompt template, providing the necessary variables and functions. A rendering is kept with the
        prompt parameters it was rendered with, and rendered anew once any memory of its project or the global memories has
        changed.

        :param prompt_template: the template text (jinja2) to render
        :param tag: if not None, wraps the rendered prompt text in a tag
        :param tag_name_attr: for the case where tag is not None, specifies the value of the "name" attribute of the tag
        :return: the rendered prompt
        """
        prompt_params = self._get_prompt_params()
        memory_manager = self._get_memory_manager()
        # one rendering per template and project root, so that sessions on different projects keep theirs
        active_project = self._active_project
        key = (prompt_template, tag, tag_name_attr, active_project.project_root if active_project is not None else None)
        rendering = prompt_params.renderings.get(key)
        if rendering is None or not rendering.is_current(memory_manager):
            rendering = self._new_rendering(prompt_template, prompt_params, memory_manager)
            prompt_params.renderings[key] = rendering
        if tag is not None:
            return self._format_prompt_tag(rendering.text, tag=tag, tag_name_attr=tag_name_attr)
        return rendering.text

    def _new_rendering(self, prompt_template: str, prompt_params: PromptParams, memory_manager: MemoryManager) -> "_PromptRendering":
        """
        :return: the rendering of the given prompt template, with the version of the memories read before it embeds any
        """
        memory_version = memory_manager.version()

        def embed_memory(memory_name: str) -> str:
            try:
                return self._format_prompt_tag(memory_manager.load_memory(memory_name), tag="memory", tag_name_attr=memory_name)
            except Exception as e:
                log.error("Tried to embed memory '%s' but failed to load it: %s", memory_name, e)
                return ""

        text = JinjaTemplate(prompt_template).render(
            available_tools=prompt_params.available_tools,
            available_markers=prompt_params.available_markers,
            tool_names=prompt_params.tool_names_mapping,
            embed_memory=embed_memory,
        )
        return _PromptRendering(text, memory_manager, memory_version)

    def create_connection_prompt(self) -> str:
        """
        Returns the bootstrap prompt to be sent at MCP connection time.

        :return: the prompt
        """
        return self.prompt_factory.create_connection_prompt()

    def _create_global_memory_manager(self) -> MemoryManager:
        """
        :return: a memory manager for global memories only (no project memories)
        """
        return MemoryManager(serena_data_folder=None, read_only_memory_patterns=self.serena_config.read_only_memory_patterns)

    def _get_memory_manager(self) -> MemoryManager:
        """
        :return: the memory manager for the active project (if any) or a global memory manager if no project is active
        """
        if self._active_project is not None:
            return self._active_project.memory_manager
        else:
            return self._create_global_memory_manager()

    def get_calling_session_id(self) -> str:
        """
        :return: the id of the Serena session of the caller: the key of the calling session, or for a caller outside any session,
            the id of the single slot's session
        """
        session_key = _SESSION_KEY_VAR.get(None)
        return str(session_key) if session_key is not None else _SINGLE_SLOT_SESSION_ID

    def create_session(self) -> SerenaSession:
        """
        :return: a new client session (with a random id)
        """
        return self._session_registry.create_session()

    def get_session(self, session_id: str) -> SerenaSession:
        """
        :param session_id: the session id (as supplied by the LLM)
        :return: the session, which is created if it is unknown
        """
        return self._session_registry.get_session(session_id)

    def _mode_prompts_to_provide(self, session_id: str) -> list[str]:
        """
        Marks the active modes' prompts as provided to the session.

        :param session_id: the Serena session the prompts are for
        :return: the rendered prompts of the active modes that must (still) be provided to the session, excluding modes already
            provided in a previously provided project activation message (if any)
        """
        relevant_modes = []
        for mode in self.get_active_modes().get_modes(include_background_base_modes=True):
            if mode.has_prompt():
                if not self._project_prompt_status.is_mode_prompt_already_provided(mode.name, session_id):
                    relevant_modes.append(mode)
        self._project_prompt_status.mark_mode_prompts_as_provided(session_id)
        return [self._render_prompt(mode.prompt, tag="mode", tag_name_attr=mode.name) for mode in relevant_modes]

    def _project_prompt_section(self, session_id: str) -> str:
        """
        :param session_id: the Serena session the prompt is for
        :return: the project activation message, once the startup activation has ended, if it hasn't yet been provided to the
            session; the startup activation error for a session that has activated no project, since one session's activation
            does not activate a project for another; otherwise nothing
        """
        if self.get_active_project() is not None and not self._project_prompt_status.is_project_activation_message_already_provided(
            session_id
        ):
            return "\n\n" + self._format_prompt_tag(self.get_project_activation_message(session_id), tag="active-project")
        if self._active_project is None and self._project_activation_error:
            return f"\n\nNo project is active ({self._project_activation_error})."
        return ""

    def create_system_prompt(self) -> str:
        """
        Returns the 'Serena Instructions Manual', i.e. Serena's system prompt.
        The prompt also establishes the calling session's Serena session (see `SerenaSession`), stating its id for use with
        the REPL tool.

        :return: the prompt
        """
        # the Serena session of the calling session
        session_id = self.get_calling_session_id()

        global_memories = self._create_global_memory_manager().list_global_memories()
        global_memories_str = dict_string(global_memories.to_dict()) if len(global_memories) > 0 else ""

        prompt_params = self._get_prompt_params()
        system_prompt = self.prompt_factory.create_system_prompt(
            context_system_prompt=self._render_prompt(self._context.prompt, tag="context"),
            mode_system_prompts=self._mode_prompts_to_provide(session_id),
            available_tools=prompt_params.available_tools,
            available_markers=prompt_params.available_markers,
            global_memories_list=global_memories_str,
            tool_names=prompt_params.tool_names_mapping,
        ) + self._project_prompt_section(session_id)

        # inform about the session id
        system_prompt += "\n\n" + self._format_prompt_tag(
            f"Your Serena session id is `{session_id}`. Pass it as the `session` parameter to tools which require it.",
            tag="session",
        )

        return self._format_prompt_tag(system_prompt, tag="serena")

    def get_project_activation_message(self, session_id: str) -> str:
        """
        :return: a message providing information about the project upon activation (e.g. programming language, memories, initial prompt)
        :raise: AssertionError if no project is active
        """
        proj = self._active_project
        assert proj is not None, "A project must be active before calling this."

        prompt_params = self._get_prompt_params()

        # Note: The activation message is always returned in full, even if it was already provided in the current session,
        #   because some clients (e.g. Claude Desktop) will use the same session across multiple chats.
        #   So while we don't want the activation message to be additionally included in the system prompt
        #   (initial_instructions), an explicit project activation should always return it.
        # (The check below deliberately left in place for documentation purposes, preventing a regression)
        if self._project_prompt_status.is_project_activation_message_already_provided(session_id):
            pass  # no special handling

        # provide basic project information (name, location, languages, encoding)
        if proj.is_newly_created:
            msg = f"Created and activated a new project with name '{proj.project_name}' at {proj.project_root}.\n"
        else:
            msg = f"The project with name '{proj.project_name}' at {proj.project_root} is activated.\n"
        msg += self._language_backend.get_project_activation_statement(proj)
        msg += f"File encoding: {proj.project_config.encoding}.\n"

        # point to the memory tools (if memories are enabled)
        include_memories = self._calling_active_tools().contains_tool_class(ReadMemoryTool)
        if include_memories:
            if self.is_tool_function_available(ListMemoriesTool):
                msg += f"Use `{prompt_params.get_function_name(ListMemoriesTool)}` to list the project's memories.\n"
            msg += f"Use `{prompt_params.get_function_name(ReadMemoryTool)}` to read memories later if they are relevant to the task.\n"
            if self.is_tool_function_available(CheckOnboardingPerformedTool):
                msg += f"Call `{prompt_params.get_function_name(CheckOnboardingPerformedTool)}` to learn whether onboarding has been performed.\n"

        # add prompts for modes that were dynamically activated by the project
        modes_with_prompts = self._project_prompt_status.get_modes_with_prompts_to_be_provided_for_project_activation(session_id)
        if modes_with_prompts:
            for mode in modes_with_prompts:
                msg += self._render_prompt(mode.prompt, tag="mode", tag_name_attr=mode.name) + "\n"
        self._project_prompt_status.mark_mode_prompts_as_provided(session_id)

        # add the project's prompt (if any)
        if proj.project_config.initial_prompt:
            msg += "\n" + self._render_prompt(proj.project_config.initial_prompt, tag="project-instructions")

        # when the REPL is active, add information on available facades if the agent is not in single-project mode
        # (for single-project mode where the facades can't change, they are provided in the tool's description)
        if self._calling_active_tools().contains_tool_class(SerenaReplTool) and not self.is_single_project():
            msg += f"\n\nAvailable facades for the `{SerenaReplTool.get_name_from_cls()}` tool:\n" + self.get_repl().entrypoint.overview()

        self._project_prompt_status.mark_project_activation_message_as_provided(session_id)

        return msg

    def _mode_overrides_of(self, session_key: str | int | None) -> ModeSelectionDefinition | None:
        """
        :param session_key: the key of a session, or None for the single slot outside any session
        :return: the mode overrides that apply to that session: those it set, or else those the agent was started with;
            for the single slot, those set for it
        """
        if session_key is None:
            return self._mode_overrides
        return self._mode_overrides_by_session.get(session_key, self._configured_mode_overrides)

    def _derive_active_modes(self, project: Project | None, mode_overrides: ModeSelectionDefinition | None) -> ActiveModes:
        """
        :param project: the project whose configuration applies, or None
        :param mode_overrides: the mode overrides that apply, or None
        :return: the active modes derived from the Serena configuration, the given project's configuration (if any),
            and the given mode overrides (if any)
        """
        background_base_modes = []
        if self._language_backend.is_jetbrains():
            background_base_modes.append(SerenaAgentMode.from_name_internal("jetbrains"))
        active_modes = ActiveModes(background_base_modes=background_base_modes)
        active_modes.apply(self.serena_config)
        if project is not None:
            active_modes.apply(project.project_config)
        if mode_overrides:
            active_modes.apply(mode_overrides)
        return active_modes

    def _derive_active_tools(self, active_modes: ActiveModes, project: Project | None) -> AvailableTools:
        """
        :param active_modes: the active modes that apply
        :param project: the project whose configuration applies, or None
        :return: the active tools derived from the base tool set, which already takes the Serena configuration and the
            context into account (as well as many other aspects, such as JetBrains mode), the given modes, and the
            given project's configuration (if any)
        """
        if self._agent_interface.is_repl():
            # the REPL toolset is fixed; tool inclusion/exclusion definitions do not apply
            tool_set = self._base_toolset
        else:
            # apply modes
            tool_set = self._base_toolset.apply(*active_modes.get_modes())

            # apply the project configuration (if any)
            if project is not None:
                tool_set = tool_set.apply(project.project_config)
                if project.project_config.read_only:
                    tool_set = tool_set.without_editing_tools()

        return tool_set.to_available_tools(self._all_tools)

    def _calling_active_modes(self) -> ActiveModes:
        """
        :return: the active modes of the calling session, derived from that session's own project; a session that has
            activated no project has the modes of the Serena configuration alone. Outside any session, the single slot.
        """
        session_key = _SESSION_KEY_VAR.get(None)
        if session_key is None:
            return self._active_modes
        return self._active_modes_by_session.get(session_key, self._config_active_modes)

    def _calling_active_tools(self) -> AvailableTools:
        """
        :return: the active tools of the calling session, derived from that session's own project; a session that has
            activated no project has the tools of the Serena configuration alone. Outside any session, the single slot.
        """
        session_key = _SESSION_KEY_VAR.get(None)
        if session_key is None:
            return self._active_tools
        return self._active_tools_by_session.get(session_key, self._config_active_tools)

    def _update_active_modes(self, log_message: bool = True) -> None:
        """
        Updates the active modes of the calling session (or of the single slot outside any session) from the Serena
        configuration, that session's active project configuration (if any), and mode overrides (if any).

        :param log_message: whether to log the resulting active modes
        """
        session_key = _SESSION_KEY_VAR.get(None)
        active_modes = self._derive_active_modes(self._active_project, self._mode_overrides_of(session_key))
        if session_key is not None:
            self._change_session(session_key, lambda: self._active_modes_by_session.update({session_key: active_modes}))
        else:
            self._active_modes = active_modes
        if log_message:
            active_mode_names = active_modes.get_mode_names()
            log.info(f"Active modes ({len(active_mode_names)}): {', '.join(active_mode_names)}")

    def _update_active_tools(self) -> None:
        """
        Updates the active tools of the calling session (or of the single slot outside any session) from its active
        modes and its active project (if any).
        """
        active_tools = self._derive_active_tools(self._calling_active_modes(), self._active_project)
        session_key = _SESSION_KEY_VAR.get(None)
        if session_key is not None:
            self._change_session(session_key, lambda: self._active_tools_by_session.update({session_key: active_tools}))
        else:
            self._active_tools = active_tools
        log.info(f"Active tools ({len(active_tools)}): {', '.join(active_tools.tool_names)}")

        # reset what depends on the active tools (under the tool interface, prompt parameters depend only on exposed tools)
        self._repl = None
        self._prompt_params = self._prompt_params if self._agent_interface.is_tools() else None

        # check if a tool was activated that is not in the exposed tool set and issue a warning if so
        active_tools_not_exposed = set(active_tools.tool_names) - set(self._exposed_tools.tool_names)
        if active_tools_not_exposed:
            log.warning(
                "The following active tools are not in the exposed tool set and thus won't be available to clients:\n"
                f"{active_tools_not_exposed}\n"
                "Consider adjusting your configuration to include these tools if you want to use them."
            )

    def create_default_facade_list(self, api_scope: ApiScope) -> list[Facade]:
        """
        :return: the default list of facades provided by Serena itself, not including any language backend-specific facades
        """
        return [
            Facade.from_api(ConfigApi(self), api_scope),
            Facade.from_api(FsApi(self), api_scope),
            Facade.from_api(EditApi(self), api_scope),
            Facade.from_api(MemoryApi(self), api_scope),
            Facade.from_api(ShellApi(self), api_scope),
            Facade.from_api(ExternalProjectsApi(self), api_scope, is_optional=True),
        ]

    def get_repl(self) -> SerenaRepl:
        """
        :return: the REPL instance for this agent, creating it if necessary
        """
        if self._repl is None:
            # determine API scope
            api_scope = ApiScope()
            api_scope.process(self.serena_config)
            api_scope.process(self._context)
            for mode in self._calling_active_modes().get_modes():
                api_scope.process(mode)
            if self._active_project:
                api_scope.process(self._active_project.project_config)
                if self._active_project.project_config.read_only:
                    api_scope.exclude_editing()
            if not self._is_dashboard_openable(self.serena_config):
                api_scope.process(NamedApiInclusionDefinition(name="Dashboard", excluded_apis=["cfg.open_dashboard"]))

            facades = self.create_default_facade_list(api_scope) + self._language_backend.create_facades(self, api_scope)
            self._repl = SerenaRepl(facades, api_scope)
        return self._repl

    def issue_task(
        self, task: Callable[[], T], name: str | None = None, logged: bool = True, timeout: float | None = None
    ) -> TaskExecutor.Task[T]:
        """
        Issue a task for asynchronous execution: a task of an MCP session on that session's own executor (see
        :meth:`_issue_session_task`), and a task of a caller outside any session (CLI, dashboard, scripts, tests) on the
        daemon-wide executor.

        :param task: the task to execute
        :param name: the name of the task for logging purposes; if None, use the task function's name
        :param logged: whether to log management of the task; if False, only errors will be logged
        :param timeout: the maximum time to wait for task completion in seconds, or None to wait indefinitely
        :return: the task object, through which the task's future result can be accessed
        """
        session_key = self._task_session_key()
        if session_key is None:
            return self._task_executor.issue_task(task, name=name, logged=logged, timeout=timeout)
        return self._issue_session_task(session_key, task, name, logged, timeout)

    @staticmethod
    def _task_session_key() -> str | int | None:
        """
        :return: the key of the session a task is issued in, or None for a caller outside any session
        """
        session_key = _SESSION_KEY_VAR.get(None)
        # IRONCLAD: while an MCP call is in flight, the daemon-wide executor is unreachable. Tool.apply_ex
        # always binds _SESSION_KEY_VAR before calling issue_task, so this is defense-in-depth: if the
        # binding ever leaks, the daemon-wide queue would let other sessions observe each other's active
        # project. Mirrors get_cursor_manager and _active_project.
        if _MCP_CALL_IN_FLIGHT.get() and session_key is None:
            raise RuntimeError(
                "Internal error: MCP call is in flight but _SESSION_KEY_VAR is unset. "
                "This indicates Tool.apply_ex did not propagate the session key into the worker "
                "context; refusing to fall through to the daemon-wide task executor because "
                "doing so would risk cross-project state confusion."
            )
        return session_key

    def _issue_session_task(
        self, session_key: str | int, task: Callable[[], T], name: str | None, logged: bool, timeout: float | None
    ) -> TaskExecutor.Task[T]:
        """
        Issues a task of an MCP session on the session's own executor, made at its first use, which runs the session's tasks
        one at a time in issue order while the tasks of other sessions run in parallel.

        :param session_key: the key of the session; the other parameters and the result are those of :meth:`issue_task`
        """
        # the task's context keeps the owner taken as the call starts, so a task running on as its session ends starts none;
        # the owner queues the task in issue order, so the caller (maybe the MCP event loop) waits on no owner thread
        owner = self._session_owner_in_context(session_key)
        context = _contextvars.copy_context()
        taken = _SessionOwner(session_key, owner)
        context.run(_SESSION_OWNER_VAR.set, taken)
        task_obj: TaskExecutor.Task[T] = context.run(TaskExecutor.Task, task, name or getattr(task, "__name__", "task"), logged, timeout)
        taken.task = task_obj

        def submit() -> None:
            try:
                self._task_executor_of_session(session_key).submit(task_obj)
            except SerialExecutor.Ended:
                task_obj.cancel()

        owner.post(submit, on_ended=lambda ended: task_obj.cancel())
        return task_obj

    def _task_executor_of_session(self, session_key: str | int) -> TaskExecutor:
        """
        Must be called on the session's owner.

        :param session_key: the key of a session
        :return: the session's task executor, created if the session has none
        :raises SerialExecutor.Ended: if the calling owner is no longer the session's, which has been evicted
        """
        owner = self._session_owners.get(session_key)
        if owner is None or not owner.is_owner_thread():
            raise SerialExecutor.Ended(f"the session {session_key} was evicted")
        executor = self._task_executors_by_session.get(session_key)
        if executor is None:
            executor = TaskExecutor(f"SerenaAgentTaskExecutor[{self._executor_label(session_key)}]")
            self._task_executors_by_session[session_key] = executor
        return executor

    def execute_task(self, task: Callable[[], T], name: str | None = None, logged: bool = True, timeout: float | None = None) -> T:
        """
        Executes the given task synchronously.
        This is useful for tasks that need to be executed immediately and whose results are needed right away.

        Outside any session, the task runs on the daemon-wide executor. Within a session, it runs on the calling thread,
        to its end, whatever the timeout: the calling task holds its session's queue for as long as it runs, so a task
        queued there would wait on its own caller, and the daemon-wide queue serves the callers outside any session.

        :param task: the task to execute
        :param name: the name of the task for logging purposes; if None, use the task function's name
        :param logged: whether to log management of the task; if False, only errors will be logged
        :param timeout: the maximum time to wait for task completion in seconds, or None to wait indefinitely
        :return: the result of the task execution
        """
        # within a session, run on the calling thread rather than on any queue
        if _SESSION_KEY_VAR.get(None) is not None:
            calling_thread_task = TaskExecutor.Task(task, name=name or task.__name__, logged=logged, timeout=timeout)
            calling_thread_task.run()
            return calling_thread_task.result()

        return self._task_executor.execute_task(task, name=name, logged=logged, timeout=timeout)

    def _task_completion_callback(self) -> None:
        """
        Called after every task completion. Tasks potentially change the agent's state/configuration.
        """
        self._on_config_changed()

    def _on_config_changed(self) -> None:
        for callback in self._config_changed_callbacks:
            try:
                callback()
            except Exception as e:
                log.error(f"Error in config changed callback {callback}: {e}", exc_info=e)

    def register_config_changed_callback(self, callback: Callable[[], None]) -> None:
        """
        Registers a callback to be called when the agent configuration has (potentially) changed.

        :param callback: the callback function to register
        """
        self._config_changed_callbacks.append(callback)

    def is_using_language_server(self) -> bool:
        """
        :return: whether this agent uses language server-based code analysis
        """
        return self._language_backend == BuiltinLanguageBackend.LSP

    def _activate_project(
        self, project: Project, update_active_modes: bool = True, update_active_tools: bool = True, record_explicit: bool = True
    ) -> bool:
        """
        :param record_explicit: whether, with a session in scope, to record the project's root as the one the session explicitly
            activated; the self-heal restore and the forwarded fallback pass False, so the record holds genuine activations only
        :return: True if the project was newly activated, False if it was already active for the calling context
        """
        if self._project_of_calling_context() is project:
            return False

        log.info(f"Activating {project.project_name} at {project.project_root}")
        self._adopt_project_language_backend(project)
        self._bind_project_to_calling_context(project, record_explicit)
        project.set_agent(self)
        self._report_activation_to_prompt_status(self._update_modes_on_activation(update_active_modes))
        self._update_tools_on_activation(update_active_tools)
        self._start_project_services(project)
        self._announce_project_activation(project)
        return True

    def _clear_startup_activation_failure(self) -> None:
        """
        Forgets the preserved failure of the startup activation, which a successful activation invalidates.
        """
        self._startup_activation_error = None
        self._startup_activation_target = None

    def _project_of_calling_context(self) -> Project | None:
        """
        :return: the project the calling context runs on: the instance pinned for the calling tool call, else the calling
            session's own slot, else the legacy slot when no session is in scope; never the single slot that a session with an
            empty slot falls through to outside an in-flight call. An instance of the same root built from an older
            configuration is a different project (pg://serena/session/project/instance/currency).
        """
        in_flight = _ACTIVE_PROJECT_VAR.get(_UNSET)
        if in_flight is not _UNSET:
            return cast("Project | None", in_flight)
        if _SESSION_KEY_VAR.get(None) is not None:
            return self._active_projects_by_session.get(_SESSION_KEY_VAR.get(None))
        return self._legacy_active_project

    def _adopt_project_language_backend(self, project: Project) -> None:
        """
        Switches to the language backend the project requires, if it requires one other than the current one. Under the REPL
        interface, all backend-dependent state (background modes, REPL facades, prompt parameters, the project's language
        backend initialisation) is recomputed upon activation; under the tools interface, the set of exposed tools depends on
        the backend and is fixed for the session, so the switch is refused.

        :param project: the project being activated
        """
        project_backend = project.project_config.language_backend
        if project_backend is not None and project_backend != self._language_backend:
            if self._agent_interface.is_tools():
                raise ValueError(
                    f"Cannot activate project '{project.project_name}': it requires the {project_backend} backend, "
                    f"but this session was initialized with {self._language_backend}. "
                    f"Workarounds: (1) Use project activation at startup via the --project flag, "
                    f"(2) Configure one MCP server per backend in your client, (3) use the REPL interface."
                )
            log.info(f"Switching language backend from {self._language_backend} to {project_backend} for project '{project.project_name}'")
            self._language_backend = project_backend

    def _bind_project_to_calling_context(self, project: Project, record_explicit: bool) -> None:
        """
        Makes the project the active project of the calling context, clears the preserved failure of the startup activation,
        which the binding invalidates, and releases the project the context's own slot held before. Other sessions may still
        hold that project, so its language servers are stopped only if no session holds it.

        :param project: the project being activated
        :param record_explicit: whether, with a session in scope, to record the project's root as the one the session explicitly activated
        """
        session_key = _SESSION_KEY_VAR.get(None)
        previous_project = self._active_projects_by_session.get(session_key) if session_key is not None else self._legacy_active_project
        self._active_project = project
        self._clear_startup_activation_failure()
        self._reset_cursor_manager_of_calling_context(session_key)
        if session_key is not None and record_explicit:
            self._record_explicit_project_root(session_key, project)
        if previous_project is not project:
            self._post_release_decision(previous_project)

    def _reset_cursor_manager_of_calling_context(self, session_key: int | None) -> None:
        """
        Drops the cursor manager of the calling context only, leaving those of concurrent sessions in place.

        :param session_key: the calling session's key, or None when no session is in scope, in which case the legacy cursor
            manager is dropped
        """
        if session_key is not None:
            self._change_session(session_key, lambda: self._set_session_cursor_manager(session_key, None))
        else:
            self._session_owner_in_context(None).post(lambda: self._set_legacy_cursor_manager(None))

    def _record_explicit_project_root(self, session_key: int, project: Project) -> None:
        """
        Records the project's root as the one the session explicitly activated, in memory and durably, so that a self-heal
        (Tool.apply_ex) after the loss of the session's slot, a daemon restart included, restores exactly this project rather
        than rebinding to the multiplexer-forwarded origin cwd.

        :param session_key: the key of the activating session
        :param project: the project being activated
        """

        def record_root() -> None:
            self._explicit_project_roots_by_session[session_key] = project.project_root
            self._explicit_project_root_store.set(session_key, project.project_root)

        self._change_session(session_key, record_root)

    def _update_modes_on_activation(self, update_active_modes: bool) -> set[str] | None:
        """
        :param update_active_modes: whether to update the calling context's active modes for the project just activated
        :return: the names of the modes the update newly activated, or None if the modes were not updated
        """
        if not update_active_modes:
            return None
        active_mode_names_before = set(self._calling_active_modes().get_mode_names())
        self._update_active_modes()
        return set(self._calling_active_modes().get_mode_names()) - active_mode_names_before

    def _report_activation_to_prompt_status(self, newly_activated_mode_names: set[str] | None) -> None:
        """
        Reports the activation of a project by the calling session to the project prompt status.

        :param newly_activated_mode_names: the names of the modes the activation newly activated, or None if it did not update
            the modes
        """
        self._project_prompt_status.on_project_activated(self.get_calling_session_id(), newly_activated_mode_names)

    def _update_tools_on_activation(self, update_active_tools: bool) -> None:
        """
        :param update_active_tools: whether to update the calling context's active tools for the project just activated
        """
        if update_active_tools:
            self._update_active_tools()

    def _init_project_services(self, project: Project) -> None:
        """
        Runs the project's activation command, waits for the instance it replaces (if any), then has its language backend
        started and waits for that start to end, or for either owner involved to be found ended. The wait for the replaced
        instance precedes the start, so it never blocks a release of this instance (pg://serena/session/project/instance/uniqueness).
        The start is decided on the owner thread of the project's holders and done on the project's own owner thread, neither
        of which waits on the other.

        :param project: the project being activated
        """
        self._run_project_activation_command(project)
        project.wait_for_replaced_project()
        initialised = threading.Event()
        project.holders_owner.post(
            lambda: self._start_language_backend_if_held(project, initialised), on_ended=lambda ended: initialised.set()
        )
        initialised.wait()

    def _start_project_services(self, project: Project) -> None:
        """
        Initialises the project's services in the background. The end of the language backend's construction is signaled
        through the project's :attr:`Project._lsm_readiness`, which only tool-call read paths
        (:meth:`Project.get_language_server_manager_or_raise`) wait on, and which concurrent activations in other sessions
        cannot overwrite. With a session in scope, the activation runs inside a task of the session's own queue, whose read
        path may wait for the signal, so the initialisation is posted to the project's own owner of its services instead.

        :param project: the project being activated
        """
        init_project_services = functools.partial(self._init_project_services, project)
        if _SESSION_KEY_VAR.get(None) is None:
            self.issue_task(init_project_services, name="init_project_services")
        else:
            project.post_services_work(init_project_services)

    def _announce_project_activation(self, project: Project) -> None:
        """
        Calls the project activation callback (if any) and notifies the dashboard manager (if any) of the project change.

        :param project: the project activated
        """
        if self._project_activation_callback is not None:
            self._project_activation_callback()
        if manager := self._dashboard_manager:
            manager.update_active_project(project)

    @staticmethod
    def _run_project_activation_command(project: Project) -> None:
        """
        Runs the given project's activation_command (if set and the project is trusted).
        Failures are logged.
        """
        activation_command = project.project_config.activation_command
        if not activation_command:
            return
        if not project.is_trusted():
            log.warning(
                f"Project path {project.project_root} is not trusted, ignoring activation_command "
                "from project configuration. To trust the project, modify the trusted path patterns "
                "in the global configuration."
            )
            return
        timeout = project.project_config.activation_command_timeout
        cmd = subprocess_util.convert_shell_cmd(activation_command)
        log.info(f"Running activation_command for project '{project.project_name}': {cmd}")
        try:
            with LogTime("Project activation command", logger=log):
                p = supervise.Popen(
                    cmd,
                    shell=True,
                    cwd=project.project_root,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    **subprocess_util.subprocess_kwargs(),
                )
                try:
                    _, stderr = p.communicate(timeout=timeout)
                    if p.returncode != 0:
                        log.error(f"activation_command for project '{project.project_name}' failed (exit {p.returncode}): {stderr.strip()}")
                except subprocess.TimeoutExpired:
                    log.error(
                        f"Activation_command for project '{project.project_name}' timed out after "
                        f"{timeout}s; terminating process and continuing with backend initialisation."
                    )
                    terminate_process_tree_with_kill_fallback(p, terminate_timeout=5.0, process_name="activation_command")  # type: ignore[arg-type]
                    p.release()
        except Exception:
            log.exception(f"Unexpected error running activation_command for project '{project.project_name}'")

    def activate_project_from_path_or_name(
        self,
        project_root_or_name: str,
        update_active_modes: bool = True,
        update_active_tools: bool = True,
        record_explicit: bool = True,
    ) -> bool:
        """
        Activate a project from a path or a name.
        If the project was already registered, it will just be activated. Any change to its ``project.yml``
        on disk since the MCP process started (or since the project was last activated) is picked up here:
        the on-disk configuration is re-read and, if it differs from the cached one, any memoized project
        instance is dropped and rebuilt. Every other session holding the replaced instance is moved onto the
        new one, the replaced instance stops its language servers once no session, cursor manager or tool call
        holds it, and the new instance starts its language server manager only after that, with the updated
        language list.
        If the argument is a path at which no Serena project previously existed, the project will be created beforehand.
        Raises ProjectNotFoundError if the project could neither be found nor created.

        :return: True if the project was newly activated, False if it was already active
        """
        # locate the registered project (if any) so we can refresh its configuration from disk
        registered_project = self.serena_config.get_registered_project(project_root_or_name)
        project_instance: Project | None = None
        if registered_project is not None:
            # pick up any edits to project.yml made since the process started or the project was last activated
            config_changed = registered_project.reload_if_changed(self.serena_config)
            project_instance = registered_project.get_project_instance(serena_config=self.serena_config)
            log.info(f"Found registered project '{project_instance.project_name}' at path {project_instance.project_root}")
            # the changed configuration replaced the project's instance: move the holders of the replaced instance onto
            # the new one rather than shutting it down under them (pg://serena/session/project/instance/shutdown)
            replaced_project = project_instance.replaced_project
            if config_changed and replaced_project is not None:
                log.info(
                    "Configuration changed for project '%s'; moving the sessions holding it onto a new instance.",
                    registered_project.project_name,
                )
                self._move_holders_onto_replacement(replaced_project, project_instance).add_done_callback(self._report_failed_moves)
        elif os.path.isdir(project_root_or_name):
            registered_project = self.serena_config.get_or_register_project_from_path(project_root_or_name)
            project_instance = registered_project.get_project_instance(serena_config=self.serena_config)
            log.info(f"Added new project {project_instance.project_name} for path {project_instance.project_root}")

        if project_instance is None:
            raise ProjectNotFoundError(
                f"Project '{project_root_or_name}' not found: Not a valid project name or directory. "
                f"Existing project names: {self.serena_config.project_names}"
            )

        return self._activate_project(
            project_instance,
            update_active_modes=update_active_modes,
            update_active_tools=update_active_tools,
            record_explicit=record_explicit,
        )

    def get_active_tool_names(self) -> list[str]:
        """
        :return: the list of names of the active tools for the current project, sorted alphabetically
        """
        return self._calling_active_tools().tool_names

    def get_active_tools(self) -> AvailableTools:
        """
        :return: the set of active tools
        """
        return self._calling_active_tools()

    def tool_is_active(self, tool_name: str) -> bool:
        """
        :param tool_name: the name of the tool to check
        :return: True if the tool is active, False otherwise
        """
        return self._calling_active_tools().contains_tool_name(tool_name)

    def is_tool_function_available(self, tool_class: type[Tool]) -> bool:
        """
        Checks whether the functionality offered by a tool is available - either through the tool
        itself being enabled or through the corresponding function being exposed in the REPL.

        :param tool_class: the tool class
        :return: whether the function is available
        """
        is_active_tool = self._calling_active_tools().contains_tool_class(tool_class)
        if self._agent_interface == AgentInterface.TOOLS:
            return is_active_tool
        elif self._agent_interface == AgentInterface.REPL:
            return is_active_tool or self.get_repl().entrypoint.is_tool_function_available(tool_class)
        else:
            raise NotImplementedError

    def get_current_config_overview(self) -> str:
        """
        :return: a string overview of the current configuration, including the active and available configuration options
        """
        result_str = "Current configuration:\n"
        result_str += f"Serena version: {self.version}\n"
        result_str += f"Loglevel: {self.serena_config.log_level}, trace_lsp_communication={self.serena_config.trace_lsp_communication}\n"
        if self._active_project is not None:
            result_str += f"Active project: {self._active_project.project_name}\n"
        else:
            result_str += "No active project\n"
        result_str += f"Agent interface: {self._agent_interface.value}\n"
        result_str += f"Language backend: {self._language_backend.get_key()}"
        if self._active_project and self._active_project.project_config.language_backend is not None:
            result_str += " (project override)"
        result_str += f" (global default: {self.serena_config.language_backend.get_key()})\n"
        if self._active_project:
            result_str += self._language_backend.get_config_overview_statement(self._active_project)
        result_str += "Available projects:\n" + "\n".join(list(self.serena_config.project_names)) + "\n"
        result_str += f"Active context: {self._context.name}\n"

        # Active modes
        active_mode_names = self.get_active_modes().get_mode_names()
        result_str += "Active modes: {}\n".format(", ".join(active_mode_names)) + "\n"

        # Available but not active modes
        all_available_modes = SerenaAgentMode.list_registered_mode_names()
        inactive_modes = [mode for mode in all_available_modes if mode not in active_mode_names]
        if inactive_modes:
            result_str += "Available but not active modes: {}\n".format(", ".join(inactive_modes)) + "\n"

        # Active tools
        result_str += "Active tools (after all exclusions from the project, context, and modes):\n"
        active_tool_names = self.get_active_tool_names()
        # print the tool names in chunks
        chunk_size = 4
        for i in range(0, len(active_tool_names), chunk_size):
            chunk = active_tool_names[i : i + chunk_size]
            result_str += "  " + ", ".join(chunk) + "\n"

        # Available but not active tools
        all_tool_names = sorted([tool.get_name_from_cls() for tool in self._all_tools.values()])
        inactive_tool_names = [tool for tool in all_tool_names if tool not in active_tool_names]
        if inactive_tool_names:
            result_str += "Available but not active tools:\n"
            for i in range(0, len(inactive_tool_names), chunk_size):
                chunk = inactive_tool_names[i : i + chunk_size]
                result_str += "  " + ", ".join(chunk) + "\n"

        return result_str

    def reset_language_server_manager(self) -> None:
        """
        Tears down the active project's language server manager and rebuilds it from scratch.

        This is the explicit reset path -- callers (e.g. :class:`RestartLanguageServerTool`,
        :meth:`add_language`, :meth:`remove_language`) want a fresh manager regardless of
        whether one already exists. Use :meth:`Project.create_language_server_manager` (without
        ``force_recreate``) when you only need to ensure a manager is present.
        """
        self.get_active_project_or_raise().create_language_server_manager(force_recreate=True)

    def add_language_server(self, ls_id: LanguageServerIdLike) -> None:
        """
        Adds a new language server to the active project, spawning the respective language server and updating the project configuration.
        The addition is executed synchronously via :meth:`execute_task`, i.e. the method returns when the addition is complete.

        :param ls_id: the language server to add
        """
        self.execute_task(lambda: self.get_active_project_or_raise().add_language_server(ls_id), name=f"AddLanguage:{ls_id.get_key()}")

    def remove_language_server(self, ls_id: LanguageServerIdLike) -> None:
        """
        Removes a language server from the active project, shutting down the respective server and updating the project configuration.
        The removal is executed synchronously via :meth:`execute_task`, i.e. the method returns when the removal is complete.

        :param ls_id: the language to remove
        """
        self.execute_task(
            lambda: self.get_active_project_or_raise().remove_language_server(ls_id), name=f"RemoveLanguage:{ls_id.get_key()}"
        )

    def get_tool(self, tool_class: type[TTool]) -> TTool:
        return cast(TTool, self._all_tools[tool_class])

    def print_tool_overview(self) -> None:
        ToolRegistry().print_tool_overview(self._calling_active_tools().tools)

    def __del__(self) -> None:
        # the teardown, on a thread of its own: the collector runs a finalizer on whichever thread it interrupts, which
        # may hold a lock the teardown takes, such as a logging handler's; at interpreter shutdown no thread can start.
        # An agent already shut down is not torn down again, which would start anew the session owners its shutdown ended
        is_object_initialised = "_active_projects_by_session" in self.__dict__
        if is_object_initialised and not self.__dict__.get("_has_shut_down", False):
            try:
                threading.Thread(target=self.on_shutdown, name="SerenaAgentFinalizer", daemon=True).start()
            except RuntimeError:
                pass

    def mark_ending_process(self) -> None:
        """
        Marks the agent as ending with its process. From then on, the end of a session releases the structural bridges and
        language servers it drops rather than stopping them, so each outlives the process and is the next instance's
        (pg://brain/daemon/restart/readoption), and a job that ends sends no message. Safe to call from a signal
        handler: it only sets two attributes.
        """
        self._ending_process = True
        self.message_sender = None

    def _stop_dashboard(self, timeout: float) -> None:
        """
        Stops the web dashboard, if any: posts the stop, which a bind in flight reads when it ends, stops the server,
        shuts down the frontend manager that a bind may have started, and waits at most ``timeout`` for the serving
        thread to release the port.

        :param timeout: the longest time to wait for the serving thread to end, in seconds
        """
        self._dashboard_stopped.set()
        if self._dashboard_api is not None:
            self._dashboard_api.shutdown()
        manager = self._dashboard_manager
        if manager is not None:
            self._dashboard_manager = None
            manager.shutdown()
        if self._dashboard_serving_thread is not None:
            self._dashboard_serving_thread.join(timeout=timeout)

    def on_shutdown(self, timeout: float = 2.0, ending_process: bool = False) -> None:
        """
        Shutdown handler of the agent, freeing resources and stopping background tasks.

        :param timeout: the timeout, in seconds, of each project's shutdown
        :param ending_process: whether the process ends with the agent; its structural bridges are then released rather
            than stopped, so each outlives the process and is the next instance's (pg://brain/daemon/restart/readoption)
        """
        log.info("SerenaAgent is shutting down ...")
        self._has_shut_down = True
        self.message_sender = None
        if ending_process:
            StructuralBridge.release_every()
        DescriptorExhaustion.uninstall(self._descriptor_exhaustion_responder)
        self._language_server_idle_stop.shutdown()
        self.job_service.shutdown()
        self._stop_viewers(timeout)

        # a startup activation still running is waited for no longer than one project's shutdown; one running longer
        # ends the projects and services itself when it ends
        if self._startup_activation is not None and self._startup_activation.ident is not None:
            self._startup_activation.join(timeout)
            if next(self._startup_activation_finishers) == 0:
                return
        self._end_projects_and_services(timeout)

    def _end_projects_and_services(self, timeout: float = 2.0) -> None:
        """
        Shuts down every project the agent holds or started servers for, drops every holder, ends the sessions and the
        services, and closes the registrations of the sessions' Claude Code processes.

        :param timeout: the timeout, in seconds, of each project's shutdown
        """
        held = self._held_projects()
        for project in held:
            log.info(f"Shutting down active project '{project.project_name}' ...")
            self._shut_down_project(project, timeout)
        self._drop_every_holder()
        self._end_sessions()
        self._shut_down_unheld_started_projects(held, timeout)
        self._end_services()
        self._claude_session_processes.close()

    def _stop_viewers(self, timeout: float) -> None:
        """
        Stops the GUI log window and the dashboard, the quick parts of the shutdown.

        :param timeout: the longest time to wait for the dashboard's serving thread to end, in seconds
        """
        if (viewer := self._gui_log_viewer) is not None:
            log.info("Stopping the GUI log window ...")
            viewer.stop()
            self._gui_log_viewer = None
        self._stop_dashboard(timeout)

    def _held_projects(self) -> list[Project]:
        """
        :return: every project instance that a session's slot or the legacy slot holds, each once, as several sessions may
            share one instance; two instances of one root, such as one a project.yml reload replaced and its replacement,
            are both returned
        """
        projects_by_id: dict[int, Project] = {}
        for project in [*self._active_projects_by_session.values(), self._legacy_active_project]:
            if project is not None:
                projects_by_id.setdefault(id(project), project)
        return list(projects_by_id.values())

    @staticmethod
    def _shut_down_project(project: Project, timeout: float) -> None:
        """
        Shuts a project down once a start of its language servers already decided on, queued or in progress has ended, and
        the release decisions and stops already posted for it have run, so that the shutdown stops what it started.

        :param project: the project
        :param timeout: the timeout, in seconds, of the project's shutdown
        """
        for flush in (project.holders_owner.run, project.serialize_language_server_manager_work):
            try:
                flush(lambda: None)
            except SerialExecutor.Ended:
                pass
        project.shutdown(timeout=timeout)

    def _drop_every_holder(self) -> None:
        """
        Makes every slot and cursor manager leave the project it holds, on its session's owner, so that the registrations'
        holds drain and a closed registry's owners end.
        """
        for session_key in list(self._session_owners):
            if session_key is not None:
                self._run_unless_session_ended(session_key, functools.partial(self._drop_session_holders, session_key))

        def drop_legacy_holders() -> None:
            self._set_legacy_cursor_manager(None)
            self._set_legacy_slot(None)

        self._session_owner(None).run(drop_legacy_holders)

    def _end_sessions(self) -> None:
        """
        Forgets every session's state, closes the cursor managers and ends every session's owner, after the work submitted
        to it before.
        """
        self._forget_session_state()
        self._close_cursor_managers()
        self._session_keys_by_project.clear()
        self._cursor_session_keys_by_project.clear()
        self._session_keys_by_ended_id.clear()
        # a connection closing after this posts its eviction to its session's ended owner, which runs nothing
        self._session_close_registrations.clear()
        for session_key in list(self._session_owners):
            self._end_session_owner(session_key)

    def _forget_session_state(self) -> None:
        """
        Forgets every session's slot, explicit root, modes, tools and warnings, and the legacy slot's project. The durable
        explicit-activation record is kept: shutdown is the event it exists to survive, so that a restarted daemon can tell
        a session that chose a project from one that never did.
        """
        self._active_projects_by_session.clear()
        self._explicit_project_roots_by_session.clear()
        self._active_modes_by_session.clear()
        self._active_tools_by_session.clear()
        self._mode_overrides_by_session.clear()
        self._warned_missing_forwarded_session_keys.clear()
        self._legacy_active_project = None

    def _close_cursor_managers(self) -> None:
        """
        Drops every cursor manager, whose projects are shut down, so that none is used again, each closing now or as the last
        call holding it ends; then waits until every close under way has ended, each having reported its own failure
        (decision://serena/lock_removal/close_failure_reported_when_it_fails).
        """
        for cursor_manager in [*self._cursor_managers_by_session.values(), *filter(None, [self._legacy_cursor_manager])]:
            self._drop_cursor_manager(cursor_manager)

        # every drop posted so far taken, outside any tool call, so that each close it began is under way
        for dropped in list(self._cursor_manager_drops):
            dropped.result()
        for close in list(self._cursor_manager_closes):
            if close.running() or close.done():
                with suppress(Exception):
                    close.result()
        self._cursor_managers_by_session.clear()
        self._legacy_cursor_manager = None

    def _shut_down_unheld_started_projects(self, held: list[Project], timeout: float) -> None:
        """
        Shuts down every project the agent started servers for that no slot held.

        :param held: the projects the slots held, already shut down
        :param timeout: the timeout, in seconds, of each project's shutdown
        """
        shut_down = {id(project) for project in held}
        for project in list(self._projects_started.values()):
            if id(project) not in shut_down:
                self._shut_down_project(project, timeout)
        self._projects_started.clear()

    def _end_services(self) -> None:
        """
        Ends the task executors, once nothing submits to them any more (a queued task is cancelled, the running one
        finishes), the tool statistics, the launchers of the IDEs this process runs, whose callers are answered, and a
        configuration the agent loaded itself, with its registrations' owners.
        """
        for executor in [self._task_executor, *self._task_executors_by_session.values()]:
            executor.shutdown()
        self._task_executors_by_session.clear()
        self._tool_usage_stats.close()
        PluginServerLaunchers.end()
        if self._owns_serena_config:
            self.serena_config.projects.close_and_await()

    def shutdown(self) -> None:
        """
        Triggers a hard shutdown of the agent, freeing resources and signalling the process to terminate. The process is
        signalled even when freeing the resources fails.
        """
        # perform clean-up right away, because kill does not result in normal deletion of the object
        try:
            self.on_shutdown()
        finally:
            # signal process termination
            os.kill(os.getpid(), signal.SIGTERM)

    def get_tool_by_name(self, tool_name: str) -> Tool:
        tool_class = ToolRegistry().get_tool_class_by_name(tool_name)
        return self.get_tool(tool_class)

    def get_active_language_server_ids(self) -> list[LanguageServerIdLike]:
        ls_manager = self.get_language_server_manager()
        if ls_manager is None:
            return []
        return ls_manager.get_active_language_server_ids()

    def get_unavailable_lsp_languages(self) -> dict[LanguageServerIdLike, BaseException]:
        """
        :return: the active project's configured languages whose servers are not running, each mapped to the exception
            that keeps it from running (see :meth:`Project.get_unavailable_languages`). Empty if no project is active,
            the manager is still being constructed, or all configured languages are running.
        """
        project = self.get_active_project()
        if project is None:
            return {}
        return project.get_unavailable_languages()

    def get_file_change_watch_failure(self) -> Exception | None:
        """
        :return: the exception that kept the watch for file changes in the active project's tree from starting (see
            :meth:`LanguageServerManager.get_file_change_watch_failure`); None if the watch started, no project is
            active or its language server manager is not constructed
        """
        ls_manager = self.get_language_server_manager()
        if ls_manager is None:
            return None
        return ls_manager.get_file_change_watch_failure()

    def get_file_change_events_lost(self) -> FileChangeEventsLost | None:
        """
        :return: the reports of the watch for file changes in the active project's tree that the kernel lost events,
            each answered by a rescan (see :meth:`LanguageServerManager.get_file_change_events_lost`); None if it
            reported none, no project is active or its language server manager is not constructed
        """
        ls_manager = self.get_language_server_manager()
        if ls_manager is None:
            return None
        return ls_manager.get_file_change_events_lost()

    def get_configured_lsp_languages(self) -> list[LanguageServerIdLike]:
        """
        :return: the languages the active project is configured to serve with language servers; empty if no project is active
        """
        project = self.get_active_project()
        if project is None:
            return []
        return list(project.project_config.language_servers)

    @contextmanager
    def active_project_context(self, project: Project) -> Iterator[None]:
        """
        Context manager for temporarily setting/overriding the active project.

        The override uses _ACTIVE_PROJECT_VAR (a ContextVar): the per-session map and the legacy
        single-slot field are left untouched, so the override is observed by code reached from
        the ``with`` block but does not bleed into the calling session's persistent state.

        :param project: the project to be active
        """
        token = _ACTIVE_PROJECT_VAR.set(project)
        try:
            yield
        finally:
            _ACTIVE_PROJECT_VAR.reset(token)

# SPDX-License-Identifier: GPL-3.0-or-later

import asyncio
import contextvars
import functools
import inspect
import json
import threading
import time
from abc import ABC
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, TypeVar, cast

from mcp import Implementation
from mcp.server.connection import Connection
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.utilities.func_metadata import FuncMetadata, func_metadata
from sensai.util import logging
from sensai.util.helper import mark_used
from sensai.util.string import dict_string

from serena.call_record import CallRecord
from serena.code_editor import EditedFileContext
from serena.language_backend import LanguageBackend
from serena.lsp.lsp_diagnostics import DiagnosticsContext
from serena.memories.memory_manager import MemoryManager
from serena.project import Project
from serena.prompt_factory import PromptFactory
from serena.repl.facade import SUCCESS_RESULT
from serena.util.class_decorators import singleton
from serena.util.inspection import iter_subclasses
from serena.util.text_utils import TextOutputUtils
from solidlsp.ls import SEARCH_DEADLINE, SearchDeadline
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.util.descriptor_exhaustion import DescriptorExhaustion

if TYPE_CHECKING:
    from serena.agent import SerenaAgent
    from serena.code_editor import CodeEditor
    from serena.symbol import LanguageServerSymbolRetriever
    from serena.task_executor import TaskExecutor
    from serena.util.file_lifecycle import WritePrecondition


mark_used(SUCCESS_RESULT, EditedFileContext)  # backward compatibility
log = logging.getLogger(__name__)
T = TypeVar("T")
AGENT_ID_ARGUMENT = "_serena_agent_id"
"""the reserved tool-call argument carrying the calling subagent's agent id, which a PreToolUse hook adds"""

SESSION_ID_ARGUMENT = "_serena_session_id"
"""the reserved tool-call argument carrying the calling Claude Code session's session id, which a PreToolUse hook adds"""

SEARCH_DEADLINE_MARGIN = 5
"""the seconds by which a tool call's search deadline (:data:`SEARCH_DEADLINE`) precedes the tool timeout, so that the call
returns what its searches found before it times out"""


class Component(ABC):
    def __init__(self, agent: "SerenaAgent"):
        self.agent = agent

    def get_project_root(self) -> str:
        """
        :return: the root directory of the active project, raises a ValueError if no active project configuration is set
        """
        return self.project.project_root

    @property
    def prompt_factory(self) -> PromptFactory:
        return self.agent.prompt_factory

    @property
    def memory_manager(self) -> "MemoryManager":
        return self.project.memory_manager

    def create_language_server_symbol_retriever(self) -> "LanguageServerSymbolRetriever":
        from serena.symbol import LanguageServerSymbolRetriever

        assert self.agent.get_language_backend().is_lsp(), "Language server symbol retriever can only be created for LSP language backend"
        return LanguageServerSymbolRetriever(self.project)

    @property
    def project(self) -> Project:
        return self.agent.get_active_project_or_raise()

    def create_code_editor(self, write_precondition: "WritePrecondition | None" = None) -> "CodeEditor":
        """
        :param write_precondition: the condition the editor's save of the file it names evaluates immediately before
            replacing that file; ``None`` saves unconditionally.
        :return: a code editor for the agent's language backend.
        """
        backend = self.agent.get_language_backend()
        if not isinstance(backend, LanguageBackend):
            raise ValueError(f"No code editor for the unknown language backend {backend!r}")
        return backend.create_code_editor(self.project, write_precondition)


class ToolMarker:
    """
    Base class for tool markers.
    """


class ToolMarkerNamesProjectRoot(ToolMarker):
    """
    Marker class for all tools whose result opens with the line ``root: <absolute path>``, naming the root of the project the
    call resolved against: the cursor views and, through :class:`ToolMarkerCanEdit`, the write results.
    """


class ToolMarkerCanEdit(ToolMarkerNamesProjectRoot):
    """
    Marker class for all tools that can perform editing operations on files.
    """


class ToolMarkerDoesNotRequireActiveProject(ToolMarker):
    pass


class ToolMarkerOptional(ToolMarker):
    """
    Marker class for optional tools that are disabled by default.
    """


class ToolMarkerSymbolicRead(ToolMarker):
    """
    Marker class for tools that perform symbol read operations.
    """


class ToolMarkerSymbolicEdit(ToolMarkerCanEdit):
    """
    Marker class for tools that perform symbolic edit operations.
    """


class ToolMarkerBeta(ToolMarker):
    """
    Marker for tools that are considered beta features (may not be fully robust)
    """


class ApplyMethodProtocol(Protocol):
    """Callable protocol for the apply method of a tool."""

    def __call__(self, *args: Any, **kwargs: Any) -> str:
        pass


class ToolCallError(Exception):
    """
    Represents an error raised during a tool call execution
    """

    def __init__(self, error_message: str):
        super().__init__(error_message)
        self._error_message = error_message

    def get_error_message(self) -> str:
        return self._error_message


@dataclass(frozen=True)
class ToolCallTimeout:
    """
    The typed result of a tool call that did not complete within its deadline.

    :ivar tool_name: the name of the tool whose call exceeded the deadline.
    :ivar deadline_seconds: the deadline, in seconds, the call was allowed.
    """

    tool_name: str
    deadline_seconds: float

    def render(self) -> str:
        """Render the agent-facing timeout state."""
        return f"Error: tool '{self.tool_name}' timed out: it did not complete within its deadline of {self.deadline_seconds:g} s."


class Tool(Component):
    # NOTE: each tool should implement the apply method, which is then used in
    # the central method of the Tool class `apply_ex`.
    # Failure to do so will result in a RuntimeError at tool execution time.
    # The apply method is not declared as part of the base Tool interface since we cannot
    # know the signature of the (input parameters of the) method in advance.
    #
    # The docstring and types of the apply method are used to generate the tool description
    # (which is use by the LLM, so a good description is important)
    # and to validate the tool call arguments.

    _last_tool_call_client_str: str | None = None
    """We can only get the client info from within a tool call. Each tool call will update this variable."""

    def __init__(self, agent: "SerenaAgent"):
        super().__init__(agent)

    @staticmethod
    def _sanitize_input_param(raw_param: str) -> str:
        # some clients replace < and > with their escaped html versions, we need to counteract this
        return raw_param.replace("&lt;", "<").replace("&gt;", ">")

    @classmethod
    def set_last_tool_call_client_str(cls, client_str: str | None) -> None:
        cls._last_tool_call_client_str = client_str

    @classmethod
    def get_last_tool_call_client_str(cls) -> str | None:
        return cls._last_tool_call_client_str

    @classmethod
    def get_name_from_cls(cls) -> str:
        name = cls.__name__
        if name.endswith("Tool"):
            name = name[:-4]
        # convert to snake_case
        name = "".join(["_" + c.lower() if c.isupper() else c for c in name]).lstrip("_")
        return name

    def get_name(self) -> str:
        return self.get_name_from_cls()

    def get_apply_fn(self) -> ApplyMethodProtocol:
        apply_fn = getattr(self, "apply")
        if apply_fn is None:
            raise RuntimeError(f"apply not defined in {self}. Did you forget to implement it?")
        # wrapped so that it keeps apply's signature, which a reader of the tool's parameters (e.g. agno) inspects
        return cast(ApplyMethodProtocol, functools.wraps(apply_fn)(functools.partial(self._apply_within_search_deadline, apply_fn)))

    def _apply_within_search_deadline(self, apply_fn: ApplyMethodProtocol, **kwargs: Any) -> str:
        """
        Applies the tool and puts a notice before the result when the call's search deadline (:data:`SEARCH_DEADLINE`) cut a
        search short.
        """
        result = apply_fn(**kwargs)
        deadline = SEARCH_DEADLINE.get()
        if deadline is None or not deadline.cut_short:
            return result
        return (
            f"The search stopped at its deadline, {SEARCH_DEADLINE_MARGIN} s before the tool timeout of "
            f"{self.agent.serena_config.tool_timeout:g} s; these are the matches found before it. Narrow it with relative_path "
            f"to search the rest.\n\n{result}"
        )

    def _search_deadline(self) -> SearchDeadline | None:
        """
        :return: the search deadline of a call issued now, :data:`SEARCH_DEADLINE_MARGIN` seconds before the tool timeout,
            or None when the tool timeout is none or negative (no timeout)
        """
        tool_timeout = self.agent.serena_config.tool_timeout
        if tool_timeout is None or tool_timeout < 0:
            return None
        return SearchDeadline(time.monotonic() + tool_timeout - SEARCH_DEADLINE_MARGIN)

    def _issue_within_search_deadline(
        self, log_call: bool, catch_exceptions: bool, mcp_ctx: Context | None, **kwargs: Any
    ) -> "TaskExecutor.Task[str]":
        """
        Issues a call of the tool as :meth:`_issue_call` does, in a copy of the caller's context holding the call's search
        deadline (:data:`SEARCH_DEADLINE`), which starts as the call's timeout clock starts.

        :return: the issued task, whose future completes with the call's result
        """
        context = contextvars.copy_context()
        context.run(SEARCH_DEADLINE.set, self._search_deadline())
        return context.run(self._issue_call, log_call, catch_exceptions, mcp_ctx, **kwargs)

    def _run_detached(self, work: Callable[[], None], thread_name: str) -> None:
        """
        Runs ``work`` on a thread of its own, which outlives the call, in a copy of the call's context with no search
        deadline, holding the project of the call's session until the work ends, so that no release stops the project's
        language servers under it.

        :param work: the work
        :param thread_name: the name of the thread
        """
        from serena.agent import _CALL_HOLD_VAR, _SESSION_KEY_VAR

        hold = self.agent._pin_session_project_for_call(_SESSION_KEY_VAR.get())

        def run() -> None:
            _CALL_HOLD_VAR.set(hold)
            SEARCH_DEADLINE.set(None)
            try:
                work()
            finally:
                self.agent._unpin_project_for_call(hold)

        threading.Thread(target=contextvars.copy_context().run, args=(run,), name=thread_name, daemon=True).start()

    @classmethod
    def can_edit(cls) -> bool:
        """
        Returns whether this tool can perform editing operations on code.

        :return: True if the tool can edit code, False otherwise
        """
        return issubclass(cls, ToolMarkerCanEdit)

    @classmethod
    def get_tool_description(cls) -> str:
        docstring = cls.__doc__
        if docstring is None:
            return ""
        return docstring.strip()

    @classmethod
    def get_apply_docstring_from_cls(cls) -> str:
        """Get the docstring for the apply method from the class (static metadata).
        Needed for creating MCP tools in a separate process without running into serialization issues.
        """
        # First try to get from __dict__ to handle dynamic docstring changes
        if "apply" in cls.__dict__:
            apply_fn = cls.__dict__["apply"]
        else:
            # Fall back to getattr for inherited methods
            apply_fn = getattr(cls, "apply", None)
            if apply_fn is None:
                raise AttributeError(f"apply method not defined in {cls}. Did you forget to implement it?")

        docstring = apply_fn.__doc__
        if not docstring:
            raise AttributeError(f"apply method has no (or empty) docstring in {cls}. Did you forget to implement it?")
        return docstring.strip()

    def get_apply_docstring(self) -> str:
        """Gets the docstring for the tool application, used by the MCP server."""
        return self.get_apply_docstring_from_cls()

    def get_apply_fn_metadata(self, structured_output: bool | None = None) -> FuncMetadata:
        """Gets the metadata for the tool application function, used by the MCP server."""
        return self.get_apply_fn_metadata_from_cls(structured_output=structured_output)

    @classmethod
    def get_apply_fn_metadata_from_cls(cls, structured_output: bool | None = None) -> FuncMetadata:
        """Get the metadata for the apply method from the class (static metadata).
        Needed for creating MCP tools in a separate process without running into serialization issues.
        """
        # First try to get from __dict__ to handle dynamic docstring changes
        if "apply" in cls.__dict__:
            apply_fn = cls.__dict__["apply"]
        else:
            # Fall back to getattr for inherited methods
            apply_fn = getattr(cls, "apply", None)
            if apply_fn is None:
                raise AttributeError(f"apply method not defined in {cls}. Did you forget to implement it?")

        return func_metadata(apply_fn, skip_names=["self", "cls"], structured_output=structured_output)

    def _format_tool_params(self, params: dict) -> str:
        """
        Formats the tool parameters for logging
        :param params: the parameters to format
        :return: a string to be displayed in log messages, e.g. "param1=value1, param2=value2"
        """
        return dict_string(params)

    def _log_tool_application(self, frame: Any) -> None:
        params = {}
        ignored_params = {"self", "log_call", "catch_exceptions", "args", "apply_fn"}
        for param, value in frame.f_locals.items():
            if param in ignored_params:
                continue
            if param == "kwargs":
                params.update(value)
            else:
                params[param] = value
        log.info(f"{self.get_name_from_cls()}: {self._format_tool_params(params)}")

    def _resolve_max_answer_chars(self, max_answer_chars: int) -> int:
        """
        :param max_answer_chars: the maximum number of answer characters as passed to the tool; -1 for the configured default
        :return: the effective maximum
        """
        return self.agent.serena_config.default_max_tool_answer_chars if max_answer_chars == -1 else max_answer_chars

    def _limit_length(
        self,
        result: str,
        max_answer_chars: int,
        shortened_result_factories: list[Callable[[], str]] | None = None,
    ) -> str:
        """Limit the length of the result string, optionally trying progressively shorter versions.

        :param result: the full result string
        :param max_answer_chars: maximum allowed characters. -1 means use the default from config.
        :param shortened_result_factories: optional list of closures, each producing a progressively shorter
            version of the result. They are tried in order until one fits within ``max_answer_chars``.
        :return: the result string, potentially replaced by a shortened version
        """
        max_answer_chars = self._resolve_max_answer_chars(max_answer_chars)
        return TextOutputUtils.limit_length(
            result=result, max_answer_chars=max_answer_chars, shortened_result_factories=shortened_result_factories
        )

    def is_active(self) -> bool:
        return self.agent.get_active_tools().contains_tool_name(self.get_name())

    def is_readonly(self) -> bool:
        return not self.can_edit()

    def is_symbolic(self) -> bool:
        return issubclass(self.__class__, ToolMarkerSymbolicRead) or issubclass(self.__class__, ToolMarkerSymbolicEdit)

    @classmethod
    def get_param_aliases(cls) -> dict[str, str]:
        """
        :return: a mapping of parameter aliases for the apply method, where the key is the alias and the value is the actual parameter name.
            This can be used to define alternative parameter names for the same parameter.
        """
        return {}

    def _issue_call(self, log_call: bool, catch_exceptions: bool, mcp_ctx: Context | None, **kwargs) -> "TaskExecutor.Task[str]":  # type: ignore
        """
        Issues a call of the tool, with logging and exception handling, as a task on the executor of the calling session.

        :return: the issued task, whose future completes with the call's result
        """
        # derive a per-session key in three tiers, each with its own eviction trigger:
        #   1. pipe transport (src/serena/pipe.py) supplies the project_root via
        #      _PIPE_SESSION_ID_VAR -- the project_root IS the session_id under
        #      plan://Serena:serena/serena-pipe-session-id-is-the-session-id. Eviction
        #      is driven by pipe-socket disconnect via SerenaAgent.evict_pipe_session,
        #      NOT by transport GC.
        #   2. streamable-http with the multiplexer forwarding the inbound CC client's
        #      Mcp-Session-Id as X-Forwarded-Mcp-Session-Id (per
        #      plan://Serena:serena/streamable-http-cc-session-id-pass-through-v2)
        #      -- keyed on the CC session so two CC sessions through one persistent
        #      multiplexer<->serena session do not collide on _active_projects_by_session.
        #      The slot persists for the daemon's lifetime; it is no longer evicted
        #      by a periodic idle-TTL sweeper (removed).
        #      No connection-close eviction is registered for this tier, so SSE-connection
        #      churn between the multiplexer and serena does NOT wipe a still-named CC
        #      owner's per-session slot; the forwarded session's end evicts it
        #      (SerenaAgent.evict_forwarded_session).
        #   3. legacy direct-stdio / streamable-http without the multiplexer -- falls back
        #      to id(connection) and emits a one-time warning per session. Eviction is
        #      registered at the connection's close (SerenaAgent._register_session_close):
        #      the SDK unwinds the connection's exit stack, which posts the eviction to the
        #      session's owner. The connection IS the CC session boundary on this path.
        from serena.agent import _ACTIVE_PROJECT_VAR, _CALL_HOLD_VAR, _MCP_CALL_IN_FLIGHT, _PIPE_SESSION_ID_VAR, _SESSION_KEY_VAR

        pipe_session_id = _PIPE_SESSION_ID_VAR.get()

        # the calling Claude Code session's session id and the calling subagent's agent id, which a PreToolUse hook adds
        # as reserved arguments; they are part of the session key and never arguments of the tool's apply
        session_id: str | None = kwargs.pop(SESSION_ID_ARGUMENT, None) or None
        agent_id: str | None = kwargs.pop(AGENT_ID_ARGUMENT, None) or None

        session_key: str | int | None = None
        # X-Forwarded-Project-Dir captured on the main thread for the no-project self-heal
        # inside the worker (the task() closure reads it; it is never reassigned there, so no
        # nonlocal is needed). Stays None on the pipe path and when no project root is forwarded.
        forwarded_project_root: str | None = None
        if pipe_session_id is not None:
            # tier 1: pipe transport. Eviction driven by pipe-socket disconnect (T6 of
            # plan://Serena:serena/serena-pipe-implementation), so we deliberately skip
            # the mcp_ctx GC finalizer registration -- it would tie cleanup to the SDK's
            # transport-layer Session lifetime, the very transport-churn instability the
            # pipe redesign exists to eliminate.
            session_key = pipe_session_id
        elif mcp_ctx is not None:
            try:
                # tier 2: read X-Forwarded-Mcp-Session-Id from the inbound HTTP request.
                # FastMCP exposes the underlying transport request via either
                # request_context.request or request -- both case-insensitive
                # Starlette-style header maps. Distinct CC session ids seen on the same
                # persistent mcp_ctx.session key distinct slots, which the forwarded
                # session's end evicts (SerenaAgent.evict_forwarded_session).
                forwarded_cc_session_id: str | None = None
                req_candidates: list = []
                request_context = getattr(mcp_ctx, "request_context", None)
                if request_context is not None:
                    req_candidates.append(getattr(request_context, "request", None))
                req_candidates.append(getattr(mcp_ctx, "request", None))
                for req in req_candidates:
                    if req is None:
                        continue
                    headers = getattr(req, "headers", None)
                    if headers is None:
                        continue
                    try:
                        candidate = headers.get("x-forwarded-mcp-session-id") or headers.get("X-Forwarded-Mcp-Session-Id")
                    except Exception:
                        candidate = None
                    if candidate:
                        forwarded_cc_session_id = candidate
                        # both forwarded-CC headers ride the same request (multiplexer sets
                        # X-Forwarded-Project-Dir alongside X-Forwarded-Mcp-Session-Id), so read
                        # the project root here for the active-project self-heal at the gate below.
                        try:
                            forwarded_project_root = headers.get("x-forwarded-project-dir") or headers.get("X-Forwarded-Project-Dir")
                        except Exception:
                            forwarded_project_root = None
                        break
                if forwarded_cc_session_id:
                    # each Claude Code session holds its own session (pg://serena/session/project/separation), and each
                    # agent of it its own session within that (pg://serena/session/project/agent); a call carrying a
                    # session identifier is keyed on it without the forwarded session id, which names the client's
                    # connection and changes whenever the client reconnects (pg://serena/session/continuity); a call
                    # carrying no session identifier is keyed on the forwarded session id
                    session_key = f"session/{session_id}" if session_id is not None else forwarded_cc_session_id
                    if agent_id is not None:
                        session_key = f"{session_key}/agent/{agent_id}"
                else:
                    # tier 3: legacy direct-stdio / streamable-http without the multiplexer.
                    # The SDK builds a ServerSession per request and holds the client's Connection for the lifetime
                    # of the MCP session, so the key follows the Connection and its eviction is the Connection's
                    # close; a one-time warning per session keeps the legacy path visible in logs.
                    mcp_connection = getattr(mcp_ctx.session, "_connection", None)
                    mcp_client = mcp_connection if isinstance(mcp_connection, Connection) else mcp_ctx.session
                    session_key = id(mcp_client)
                    if isinstance(mcp_connection, Connection):
                        self.agent._register_session_close(mcp_connection, session_key)
                    self.agent._warn_missing_forwarded_session_id_once(session_key)
            except Exception as e:
                log.info(f"Failed to derive MCP session key: {e}.")

        if mcp_ctx is not None:
            try:
                client_params = mcp_ctx.session.client_params
                if client_params is not None:
                    client_info = cast(Implementation, client_params.clientInfo)
                    client_str = client_info.title if client_info.title else client_info.name + " " + client_info.version
                    if client_str != self.get_last_tool_call_client_str():
                        log.debug(f"Updating client info: {client_info}")
                        self.set_last_tool_call_client_str(client_str)
            except Exception as e:
                log.info(f"Failed to get client info: {e}.")

        def apply_call() -> str:
            apply_fn = self.get_apply_fn()
            try:
                if not self.is_active():
                    raise ToolCallError(
                        f"Error: Tool '{self.get_name_from_cls()}' is not active. Active tools: {self.agent.get_active_tool_names()}"
                    )

                if log_call:
                    self._log_tool_application(inspect.currentframe())

                # check whether the tool requires an active project and language server
                if not isinstance(self, ToolMarkerDoesNotRequireActiveProject):
                    if self.agent.get_active_project() is None:
                        # self-heal a stranded session whose per-session active-project slot is
                        # empty. Exactly two outcomes, and neither of them is a guess:
                        #  (1) this session EXPLICITLY activated a project earlier -- recorded in
                        #      _explicit_project_roots_by_session, or, when the daemon has restarted
                        #      since and wiped that map, in the durable store backing it. Restore
                        #      THAT root, or fail loud. Consulting only the in-memory map made every
                        #      daemon restart look like "this session never activated anything"
                        #      (bug://serena/agent/session/activation/persistence).
                        #  (2) no record at all: FAIL. The multiplexer forwards the inbound CC
                        #      client's cwd as X-Forwarded-Project-Dir and serena used to activate it
                        #      here (the self-reclaim of plan serena-session-state-self-reclaim-impl,
                        #      commit 5febf634). That convenience IS the reported defect: a caller who
                        #      meant to work in a worktree gets silently bound to the main checkout
                        #      and only finds out from the damage. The forwarded root is now offered
                        #      in the error text as a suggestion the caller may pass deliberately;
                        #      serena never binds a root it merely inferred.
                        # Keyed via _SESSION_KEY_VAR set on this worker so concurrent sessions never
                        # cross-bind. The per-session slot is re-read here unlocked, as it was when this
                        # task started. Entering the heal branch twice is benign:
                        # activate_project_from_path_or_name re-registers the same root idempotently, so
                        # a redundant re-activation cannot corrupt the slot.
                        healed = False
                        if session_key is not None and self.agent._active_projects_by_session.get(session_key) is None:
                            explicit_root = self.agent._explicit_project_roots_by_session.get(session_key)
                            if explicit_root is None:
                                # the in-memory map died with the previous process; the durable store
                                # is what lets a restarted session still be recognised as one that
                                # chose its own project.
                                explicit_root = self.agent._explicit_project_root_store.get(session_key)
                            if explicit_root is not None:
                                try:
                                    self.agent.activate_project_from_path_or_name(explicit_root, record_explicit=False)
                                    healed = self.agent.get_active_project() is not None
                                except Exception as e:
                                    log.error(f"Self-heal restore of explicitly-activated project root {explicit_root!r} failed: {e}.")
                                if not healed:
                                    # fail loud: never fall through to the forwarded origin here.
                                    raise ToolCallError(
                                        f"Error: this MCP session's active project could not be restored. "
                                        f"It had activated {explicit_root!r}, but re-activation failed and the "
                                        f"daemon will NOT silently switch you to a different project. "
                                        f"Call `activate_project({explicit_root!r})` to continue."
                                    )
                        if not healed:
                            suggestion = (
                                f" Your client's working directory is {forwarded_project_root!r} -- "
                                f"pass that if it is the project you want."
                                if forwarded_project_root
                                else ""
                            )
                            raise ToolCallError(
                                "Error: No active project for this MCP session. "
                                "Call `activate_project(<absolute path of your project root>)` "
                                "before any other Serena tool. Serena will not pick a project root "
                                "for you: binding one it merely inferred is how a session silently "
                                "ends up operating on the wrong checkout." + suggestion
                            )

                # refuse a path that no root line could name, before the tool reads or writes it
                self._refuse_relative_path_outside_root(kwargs)

                # construct apply kwargs, adding session_id if the tool is session-aware
                apply_kwargs = dict(kwargs)

                # apply the actual tool
                try:
                    result = apply_fn(**apply_kwargs)
                except SolidLSPException as e:
                    if e.is_language_server_terminated():
                        affected_language = e.get_affected_language()
                        if affected_language is not None:
                            log.error(
                                f"Language server terminated while executing tool ({e}). Restarting the language server and retrying ..."
                            )
                            self.agent.get_language_server_manager_or_raise().restart_language_server(affected_language)
                            result = apply_fn(**apply_kwargs)
                        else:
                            log.error(
                                f"Language server terminated while executing tool ({e}), but affected language is unknown. Not retrying."
                            )
                            raise
                    else:
                        raise

                # record tool usage
                self.agent.record_tool_usage(apply_kwargs, result, self)

            except Exception as exception:
                # a daemon out of file descriptors fails every call it answers, a refusal among them; ending it lets its
                # supervisor start a fresh one
                if DescriptorExhaustion.is_exhaustion(exception):
                    log.critical(f"Serena ran out of file descriptors while executing tool: {exception}", exc_info=exception)
                    self.agent.shutdown()
                    if not catch_exceptions:
                        raise
                    return "Error: serena ran out of file descriptors and is restarting; retry the call once it is back."

                # a refusal is answered with its Error: text, as main answers it, unless the caller takes exceptions
                if isinstance(exception, ToolCallError):
                    if not catch_exceptions:
                        raise
                    return str(exception)

                if not catch_exceptions:
                    raise
                log.error(f"Error executing tool: {exception}", exc_info=exception)
                result = f"Error executing tool: {exception.__class__.__name__} - {exception}"

            if isinstance(self, ToolMarkerNamesProjectRoot):
                result = self._with_project_root(result, self.agent.get_active_project())

            if log_call:
                log.info(f"Result: {result}")

            # the caches saved by a task of their own, queued behind this call on the same executor, so that the save
            # runs once the call is answered and not within the call's timeout
            try:
                ls_manager = self.agent.get_language_server_manager()
                if ls_manager is not None:
                    self.agent.issue_task(ls_manager.save_all_caches, name="save_all_caches")
            except Exception as e:
                log.error(f"Error saving language server cache: {e}")

            return result

        def task() -> str:
            # pin the project this session holds as the session's executor starts the call, not the one it held when
            # the call arrived: the executor runs one session's calls one at a time in arrival order, so a call issued
            # after its session's activate_project runs against the project that activation bound, and every reader
            # of the active project inside the call sees that one project (pg://serena/session/project/order). The call
            # holds that project until it ends, so no release stops its language servers under the call
            # (pg://serena/session/project/instance/shutdown)
            call_hold = self.agent._pin_session_project_for_call(session_key)
            if call_hold is not None:
                _CALL_HOLD_VAR.set(call_hold)
                if call_hold.project is not None:
                    _ACTIVE_PROJECT_VAR.set(call_hold.project)
            try:
                return apply_call()
            finally:
                if call_hold is not None:
                    self.agent._unpin_project_for_call(call_hold)

        # bind this call's session into the context the task is issued from: issue_task routes the task to the
        # executor of the bound session, and the task body runs in a copy of this context (see TaskExecutor.Task),
        # so every reader of the active project inside the call sees the project of *this* session. Marking the
        # call MCP-bound arms the zero-crossover guards, which refuse any fall-through to the daemon-wide executor
        # or the legacy single slots while it is in flight.
        def issue() -> "TaskExecutor.Task[str]":
            if mcp_ctx is not None or pipe_session_id is not None:
                _MCP_CALL_IN_FLIGHT.set(True)
            if session_key is not None:
                _SESSION_KEY_VAR.set(session_key)
            return self.agent.issue_task(task, name=self.__class__.__name__, timeout=self.agent.serena_config.tool_timeout)

        return contextvars.copy_context().run(issue)

    def apply_ex(self, log_call: bool = True, catch_exceptions: bool = True, mcp_ctx: Context | None = None, **kwargs) -> str:  # type: ignore
        """
        Applies the tool with logging and exception handling, using the given keyword arguments, blocking the calling
        thread until the call's task completes or the tool timeout passes.
        """
        try:
            deadline = self.agent.serena_config.tool_timeout
            task_exec = self._issue_within_search_deadline(log_call, catch_exceptions, mcp_ctx, **kwargs)
        except Exception as e:
            return self._error_result(e)
        try:
            return task_exec.result(timeout=deadline)
        except ToolCallError as e:
            if not catch_exceptions:
                raise
            return e.get_error_message()
        except TimeoutError:
            return self._timeout_result(task_exec, deadline)
        except Exception as e:  # cancellation; exceptions of the tool itself are caught in the task
            self._abandon(task_exec)
            return self._error_result(e)

    async def apply_ex_async(self, log_call: bool = True, catch_exceptions: bool = True, mcp_ctx: Context | None = None, **kwargs) -> str:  # type: ignore
        """
        Applies the tool like :meth:`apply_ex`; the event loop only awaits, so other sessions' calls are served while it runs:
        the session key is derived and the task issued on its default executor (decision://serena/lock_removal/event_loop_only_awaits).
        """
        try:
            deadline = self.agent.serena_config.tool_timeout
            task_exec = await asyncio.to_thread(self._issue_within_search_deadline, log_call, catch_exceptions, mcp_ctx, **kwargs)
        except Exception as e:
            return self._error_result(e)
        return await self._await_call(task_exec, deadline, catch_exceptions)

    async def _await_call(self, task_exec: "TaskExecutor.Task[str]", deadline: float, catch_exceptions: bool) -> str:
        """
        Awaits the result of the call apply_ex_async issued, answering a timeout, a cancellation of the call's task or the
        task's exception as apply_ex answers it.
        """
        try:
            return await asyncio.wait_for(asyncio.wrap_future(task_exec.future), timeout=deadline)
        except ToolCallError as e:
            if not catch_exceptions:
                raise
            return e.get_error_message()
        except TimeoutError:
            return self._timeout_result(task_exec, deadline)
        except asyncio.CancelledError as e:
            # the call's task was cancelled (its session's queue was shut down) while the request awaiting it was not:
            # answered as apply_ex answers it. A cancellation of the request itself is passed on to the request.
            current_task = asyncio.current_task()
            if current_task is not None and current_task.cancelling() > 0:
                raise
            self._abandon(task_exec)
            return self._error_result(e)
        except Exception as e:  # the task's exception, under catch_exceptions=False
            return self._error_result(e)

    @staticmethod
    def _error_result(e: BaseException) -> str:
        msg = e.get_error_message() if isinstance(e, ToolCallError) else f"Error: {e.__class__.__name__} - {e}"
        log.error(msg)
        return msg

    def _timeout_result(self, task_exec: "TaskExecutor.Task[str]", deadline: float) -> str:
        """
        Abandons a call at its deadline: its future is cancelled, freeing the session's queue; a running thread runs on with
        its result discarded, and a task that completed in the meantime keeps its outcome. A write whose thread runs on can
        still land, so the answer to it names the root of the call's project, as a completed write's does; every abandoned
        call records that root for its structured content (task://issue_bin_closure_gate_cursor_path.2).

        :param task_exec: the call's task
        :param deadline: the deadline, in seconds, the call was allowed
        :return: the typed timeout state, opened by the root line for a write, or the outcome of a task completed at the deadline
        """
        if not task_exec.future.cancel():
            exception = task_exec.future.exception()
            return task_exec.future.result() if exception is None else self._error_result(exception)
        timeout = ToolCallTimeout(tool_name=self.get_name_from_cls(), deadline_seconds=deadline)
        log.error(timeout.render())
        project = self._abandon(task_exec)
        return self._with_project_root(timeout.render(), project) if isinstance(self, ToolMarkerCanEdit) else timeout.render()

    def _abandon(self, task_exec: "TaskExecutor.Task[str]") -> "Project | None":
        """
        Records that the call is answered without its task's outcome, whose body may still run, with the root of the call's
        project for its structured content (task://issue_bin_closure_gate_cursor_path.2).

        :param task_exec: the call's task
        :return: the call's project, read in the task's context: this thread holds none of the call's bindings, so it could
            name another project
        """
        project = task_exec.run_in_context(self.agent.get_active_project)
        CallRecord.record_abandonment(None if project is None else project.project_root)
        return project

    def _refuse_relative_path_outside_root(self, arguments: dict[str, Any]) -> None:
        """
        Refuses a call of a tool whose result names the project root when the call's ``relative_path`` lies outside the
        active project's root: no root line can name a tree that root does not contain. Containment is the project's
        :meth:`Project.validate_relative_path`.

        :param arguments: the arguments of the call
        :raises ToolCallError: if the relative path escapes the active project's root
        """
        relative_path = arguments.get("relative_path")
        project = self.agent.get_active_project()
        if not isinstance(self, ToolMarkerNamesProjectRoot) or not relative_path or project is None:
            return

        try:
            project.validate_relative_path(relative_path)
        except ValueError as e:
            raise ToolCallError(f"Error: path escapes the project root: {relative_path} lies outside {project.project_root}.") from e

    @staticmethod
    def _with_project_root(result: str, project: Project | None) -> str:
        """
        :param result: the result of a call
        :param project: the project the call resolved against, or None if it has none
        :return: the result, opened by the line naming the project's root. The root comes first because
            ``hooks/track-serena-cursor-path.sh`` in brain records the first line of that form in a result (``head -n1`` over
            its ``VIEW_ROOT`` match), and a file body the result goes on to render can hold a line of the same form.
        """
        return result if project is None else f"root: {project.project_root}\n{result}"

    @staticmethod
    def _to_json(x: Any) -> str:
        return TextOutputUtils.to_json(x)

    def _wrapped_tool_response(self, response: Any, message: str) -> str:
        """
        Wraps an existing tool response in an object with a message and the original response, i.e. returns
        `{"message": message, "response": response}` stringified.
        If the original response is a JSON string, it will be parsed and included as an object.

        :param response: the original response (if it is a string, it will be parsed as JSON if possible)
        :param message: the message to attach
        :return: stringified JSON response with the message and the original response
        """
        response_obj = response
        if isinstance(response, str):
            try:
                response_obj = json.loads(response)
            except json.JSONDecodeError:
                pass
        return self._to_json({"message": message, "response": response_obj})


class EditingToolWithDiagnostics(Tool, ToolMarkerCanEdit):
    """
    Base class for editing tools that want to capture and report changes in LSP diagnostics before and after the edit.
    """

    ENABLE_DIAGNOSTICS: bool = False
    """
    Global flag to enable/disable diagnostics for LSP-based editing tools derived from this class.
    The feature is currently disabled, because per-edit diagnostics are a questionable feature, since individual
    edits often intentionally introduce diagnostics (e.g. function signature mismatches or even syntax errors) that 
    are then resolved in subsequent edits.
    """

    def diagnostics_context(self, *edited_relative_paths: str) -> DiagnosticsContext:
        """
        Creates a context for use with the `with` statement, which captures the diagnostics before the edit,
        such that changes can be reported

        :param edited_relative_paths: the relative paths of the files that are to be edited within the context
        :return: a context which captures the diagnostics before the edit, such that changes can be reported
            via `format_result`
        """
        return DiagnosticsContext(self.agent, *edited_relative_paths, enable=self.ENABLE_DIAGNOSTICS)


@dataclass(kw_only=True)
class RegisteredTool:
    tool_class: type[Tool]
    is_optional: bool
    is_beta: bool
    tool_name: str

    @property
    def class_docstring(self) -> str:
        """
        :return: the tool description (high-level class docstring)
        """
        return self.tool_class.get_tool_description()

    def has_marker(self, marker_cls: type[ToolMarker]) -> bool:
        """
        :param marker_cls: the marker class to check for
        :return: whether the tool class has the given marker class
        """
        return issubclass(self.tool_class, marker_cls)


tool_packages = ["serena.tools"]


@singleton
class ToolRegistry:
    _deleted_tools: list[str] = [
        "think_about_collected_information",
        "prepare_for_new_conversation",
        "summarize_changes",
        "think_about_whether_you_are_done",
        "switch_modes",
    ]

    def __init__(self) -> None:
        self._tool_dict: dict[str, RegisteredTool] = {}
        inclusion_predicate = lambda c: "apply" in c.__dict__  # include only concrete tool classes that implement apply
        for cls in iter_subclasses(Tool, inclusion_predicate=inclusion_predicate):
            if not any(cls.__module__.startswith(pkg) for pkg in tool_packages):
                continue
            is_optional = issubclass(cls, ToolMarkerOptional)
            is_beta = issubclass(cls, ToolMarkerBeta)
            name = cls.get_name_from_cls()
            if name in self._tool_dict:
                raise ValueError(f"Duplicate tool name found: {name}. Tool classes must have unique names.")
            self._tool_dict[name] = RegisteredTool(tool_class=cls, is_optional=is_optional, tool_name=name, is_beta=is_beta)

    def get_registered_tools_by_module(self) -> dict[str, list[RegisteredTool]]:
        """
        :return: the registered tools grouped by their module (ordered alphabetically by module and tool name)
        """
        module_dict: dict[str, list[RegisteredTool]] = {}
        for tool in self._tool_dict.values():
            module = tool.tool_class.__module__
            if module not in module_dict:
                module_dict[module] = []
            module_dict[module].append(tool)
        sorted_module_dict = {}
        for module in sorted(module_dict.keys()):
            sorted_module_dict[module] = sorted(module_dict[module], key=lambda t: t.tool_name)
        return sorted_module_dict

    def get_tool_class_by_name(self, tool_name: str) -> type[Tool]:
        if tool_name not in self._tool_dict:
            raise ValueError(f"Tool named '{tool_name}' not found.")
        return self._tool_dict[tool_name].tool_class

    def get_all_tool_classes(self) -> list[type[Tool]]:
        return list(t.tool_class for t in self._tool_dict.values())

    def get_tool_classes_default_enabled(self) -> list[type[Tool]]:
        """
        :return: the list of tool classes that are enabled by default (i.e. non-optional tools).
        """
        return [t.tool_class for t in self._tool_dict.values() if not t.is_optional]

    def get_tool_classes_optional(self) -> list[type[Tool]]:
        """
        :return: the list of tool classes that are optional (i.e. disabled by default).
        """
        return [t.tool_class for t in self._tool_dict.values() if t.is_optional]

    def get_tool_names_default_enabled(self) -> list[str]:
        """
        :return: the list of tool names that are enabled by default (i.e. non-optional tools).
        """
        return [t.tool_name for t in self._tool_dict.values() if not t.is_optional]

    def get_tool_names_optional(self) -> list[str]:
        """
        :return: the list of tool names that are optional (i.e. disabled by default).
        """
        return [t.tool_name for t in self._tool_dict.values() if t.is_optional]

    def get_registered_tool_by_name(self, tool_name: str) -> RegisteredTool:
        if tool_name not in self._tool_dict:
            raise ValueError(f"Tool named '{tool_name}' not found.")
        return self._tool_dict[tool_name]

    def get_tool_names(self) -> list[str]:
        """
        :return: the list of all tool names.
        """
        return list(self._tool_dict.keys())

    def iter_registered_tools(self) -> Iterator[RegisteredTool]:
        """
        :return: an iterator over all registered tools.
        """
        return iter(self._tool_dict.values())

    def print_tool_overview(
        self, tools: Iterable[type[Tool] | Tool] | None = None, include_optional: bool = False, only_optional: bool = False
    ) -> None:
        """
        Print a summary of the tools. If no tools are passed, a summary of the selection of tools (all, default or only optional) is printed.
        """
        if tools is None:
            if only_optional:
                tools = self.get_tool_classes_optional()
            elif include_optional:
                tools = self.get_all_tool_classes()
            else:
                tools = self.get_tool_classes_default_enabled()

        tool_dict: dict[str, type[Tool] | Tool] = {}
        for tool_class in tools:
            tool_dict[tool_class.get_name_from_cls()] = tool_class
        for tool_name in sorted(tool_dict.keys()):
            tool_class = tool_dict[tool_name]
            print(f" * `{tool_name}`: {tool_class.get_tool_description().strip()}")

    def is_valid_tool_name(self, tool_name: str) -> bool:
        return tool_name in self._tool_dict

    def check_valid_tool_name(self, tool_name: str, caller_context_for_logging: str = "") -> bool:
        """Returns True if the tool name is valid, False if it is deleted, and raises ValueError if it is invalid."""
        if self.is_deleted_tool_name(tool_name):
            log.warning(f"Tool name is deleted: {tool_name}{caller_context_for_logging}")
            return False
        if not self.is_valid_tool_name(tool_name):
            raise ValueError(f"Invalid tool name: {tool_name}{caller_context_for_logging}")
        return True

    def is_deleted_tool_name(self, tool_name: str) -> bool:
        return tool_name in self._deleted_tools

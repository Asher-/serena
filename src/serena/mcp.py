"""
The Serena Model Context Protocol (MCP) Server
"""
# SPDX-License-Identifier: GPL-3.0-or-later

import asyncio
import atexit
import contextvars
import os
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from concurrent.futures import Future
from contextlib import asynccontextmanager, contextmanager
from copy import deepcopy
from dataclasses import dataclass
from functools import partial
from logging import makeLogRecord
from pathlib import Path
from types import FrameType
from typing import Any, Literal, cast

import docstring_parser
import uvicorn
from mcp.server.mcpserver import server
from mcp.server.mcpserver.context import LifespanContextT, RequestT
from mcp.server.mcpserver.server import Context
from mcp.server.mcpserver.server import MCPServer as FastMCP
from mcp.server.mcpserver.tools.base import Tool as FastMCPTool
from mcp.server.mcpserver.utilities.func_metadata import FuncMetadata
from mcp.types import CallToolRequestParams, CallToolResult, ToolAnnotations
from mcp.types import Tool as WireTool
from sensai.util import logging
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from serena import serena_version
from serena.agent import (
    SerenaAgent,
)
from serena.call_journal import CallJournal, CallJournalLayer, JournaledCallHandler, daemon_owner
from serena.call_record import CallRecord
from serena.config.context_mode import SerenaAgentContext
from serena.config.serena_config import AgentInterface, ModeSelectionDefinition, SerenaConfig
from serena.constants import DEFAULT_CONTEXT, SERENA_LOG_FORMAT
from serena.daemon_pipe import CatalogProvider, FrameHandler, PipeListener
from serena.language_backend import LanguageBackend
from serena.tools import Tool
from serena.tools.tools_base import AGENT_ID_ARGUMENT, SESSION_ID_ARGUMENT
from serena.util.claude_session_processes import ClaudeProcess
from serena.util.exception import show_fatal_exception_safe
from serena.util.logging import AppendingLogHandler, MemoryLogHandler
from solidlsp.util import supervise
from solidlsp.util.elected_slot import ElectedSlot

log = logging.getLogger(__name__)


def configure_logging(*args, **kwargs) -> None:
    # We only do something here if logging has not yet been configured.
    # Normally, logging is configured in the MCP server startup script.
    if not logging.is_enabled():
        logging.basicConfig(level=logging.INFO, stream=sys.stderr, format=SERENA_LOG_FORMAT)


# patch the logging configuration function in fastmcp, because it's hard-coded and broken
server.configure_logging = configure_logging  # type: ignore


class ProcessEndingServer(uvicorn.Server):
    """
    A Uvicorn server that marks the agent it serves as ending its process (see :meth:`SerenaAgent.mark_ending_process`)
    when a signal ends it. Uvicorn routes SIGTERM and SIGINT through ``handle_exit`` before it closes any connection, so
    the sessions those closes end release their kept processes rather than stopping them.
    """

    def __init__(self, config: uvicorn.Config, agent: SerenaAgent) -> None:
        """
        :param config: the server's configuration
        :param agent: the agent the server serves
        """
        super().__init__(config)
        self._agent = agent

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        self._agent.mark_ending_process()
        super().handle_exit(sig, frame)


async def serve_over_http(mcp_server: FastMCP, agent: SerenaAgent, transport: str, host: str, port: int) -> None:
    """
    Serves an MCP server over HTTP on a :class:`ProcessEndingServer` until the server ends. Uvicorn is given no logging
    configuration, so that its defaults do not replace the process's.

    :param mcp_server: the MCP server
    :param agent: the agent the MCP server serves
    :param transport: the HTTP transport, "sse" or "streamable-http"
    :param host: the host to listen on
    :param port: the port to listen on
    :raises ValueError: for any other transport
    """
    if transport == "sse":
        app = mcp_server.sse_app(host=host)
    elif transport == "streamable-http":
        app = mcp_server.streamable_http_app(host=host)
    else:
        raise ValueError(f"Unsupported HTTP transport: {transport!r}")
    config = uvicorn.Config(app, host=host, port=port, log_config=None, log_level=None)
    await ProcessEndingServer(config, agent).serve()


@dataclass
class SerenaMCPRequestContext:
    agent: SerenaAgent


_CALL_SESSION_ID_VAR: contextvars.ContextVar[str | None] = contextvars.ContextVar("serena_call_session_id", default=None)
"""the session id of the tool call being run, taken out of its raw arguments by :class:`_AgentAwareMCPTool`"""


def call_session_id() -> str | None:
    """
    :return: the session id of the Claude Code session whose tool call is running (see :data:`_CALL_SESSION_ID_VAR`); None when
        the call carries none
    """
    return _CALL_SESSION_ID_VAR.get()


_CALL_AGENT_ID_VAR: contextvars.ContextVar[str | None] = contextvars.ContextVar("serena_call_agent_id", default=None)
"""the agent id of the tool call being run, taken out of its raw arguments by :class:`_AgentAwareMCPTool`"""


class _ToolTimeFile:
    """
    The file the server-side time of each tool call is appended to, named by the environment variable
    ``SERENA_TOOL_TIME_FILE``: one line per call, holding the tool's name and the milliseconds from the tool-call handler's
    await of the call to the call's end, separated by a tab. Each line is appended on a worker of the event loop's default
    executor, in one write to the descriptor the file was opened with for appending, so the lines of concurrent calls are
    written concurrently, and a call is answered only once its line is written. The first append reads the variable and
    opens the file, so neither happens on the event loop or on the main thread; of the first appends racing, one is elected
    to open it, and the others wait for that open.
    """

    _VARIABLE = "SERENA_TOOL_TIME_FILE"

    def __init__(self) -> None:
        self._opened: ElectedSlot[Future[AppendingLogHandler | None]] = ElectedSlot()
        """the opening of the file, elected among the first appends: its handler, or None while no file can be written"""

    async def record(self, tool_name: str, started: float, ended: float) -> None:
        """
        Appends the line of a call on a worker of the running event loop's default executor and returns once it is written;
        once an append has found that no file can be written, nothing is appended. The append reports its own failure (see
        :meth:`_open` and :meth:`_append`).

        :param tool_name: the name of the called tool
        :param started: the :func:`time.perf_counter` reading taken as the handler began awaiting the call
        :param ended: the :func:`time.perf_counter` reading taken as the call ended
        """
        settled = self._settled()
        if settled is None or settled.result() is not None:
            await asyncio.get_running_loop().run_in_executor(None, self._append, tool_name, started, ended)

    def _append(self, tool_name: str, started: float, ended: float) -> None:
        """
        Formats the line of a call and appends it to the file, if one can be written; the handler reports a failed write as it
        fails.
        """
        handler = self._handler()
        if handler is not None:
            handler.emit(makeLogRecord({"msg": f"{tool_name}\t{(ended - started) * 1000:.3f}"}))

    def _handler(self) -> AppendingLogHandler | None:
        """
        :return: the handler of the opened file, or None while no file can be written; of the first appends, the one that
            is elected opens the file and the others wait for that open; a later append takes the opening already held
        """
        elected = self._opened.held()
        if elected is None:
            opening: Future[AppendingLogHandler | None] = Future()
            elected = self._opened.claim(opening)
            if elected is opening:
                opening.set_result(self._open())
        return elected.result()

    def _open(self) -> AppendingLogHandler | None:
        """
        :return: a handler appending to the file the environment names, created if absent; None while it names none, or if
            the file cannot be opened, which is logged
        """
        path = os.environ.get(self._VARIABLE)
        if not path:
            return None
        try:
            return AppendingLogHandler.to_file(Path(path))
        except OSError as e:
            log.error(f"The tool time file {path} cannot be opened, so no tool time is recorded: {e}")
            return None

    def _settled(self) -> "Future[AppendingLogHandler | None] | None":
        """
        :return: the opening of the file once it has ended, or None while no append has opened it yet
        """
        opened = self._opened.held()
        return opened if opened is not None and opened.done() else None

    def close(self) -> None:
        """
        Closes the file, if it was opened; called once no call records to it any longer.
        """
        settled = self._settled()
        if settled is not None and (handler := settled.result()) is not None:
            handler.close()


class SerenaFastMCPTool(FastMCPTool):
    """
    A published tool that takes the reserved session-id and agent-id arguments out of a call's raw arguments before
    FastMCP validates them, whose argument model would otherwise drop the undeclared keys, and hands them to the call
    through ``_CALL_SESSION_ID_VAR`` and ``_CALL_AGENT_ID_VAR`` (pg://serena/session/project/separation,
    pg://serena/session/project/agent).
    """

    def __init__(self, tool: Tool, openai_tool_compatible: bool, structured_output: bool | None, time_file: _ToolTimeFile | None = None):
        """
        :param tool: the Serena tool
        :param openai_tool_compatible: whether to make the schema compatible with OpenAI tools (number for integer, etc.), as Codex needs
        :param structured_output: whether to use structured output for the tool (None = auto)
        :param time_file: the file the server-side time of each call is appended to, if any
        """
        func_name = tool.get_name()
        func_arg_metadata = tool.get_apply_fn_metadata(structured_output=structured_output)
        docstring = docstring_parser.parse(tool.get_apply_docstring() or "")
        tool_title = " ".join(word.capitalize() for word in func_name.split("_"))
        super().__init__(
            fn=self._execute_fn(tool, func_name, time_file),
            name=func_name,
            description=self._description(tool, func_name, docstring),
            parameters=self._parameters(func_arg_metadata, docstring, openai_tool_compatible),
            fn_metadata=func_arg_metadata,
            is_async=True,
            # kept in sync with the kwarg name in Tool.apply_ex: the mcp sdk infers it by reflection in from_function
            context_kwarg="mcp_ctx",
            annotations=ToolAnnotations(title=tool_title, read_only_hint=not tool.can_edit(), destructive_hint=tool.can_edit()),
            title=tool_title,
        )
        self._param_aliases = tool.get_param_aliases()

    @staticmethod
    def _execute_fn(tool: Tool, func_name: str, time_file: _ToolTimeFile | None) -> Callable[..., Awaitable[str]]:
        """
        :param tool: the Serena tool
        :param func_name: the name of the tool
        :param time_file: the file the server-side time of each call is appended to, if any
        :return: the call handler, awaited on the server's event loop while the call's task runs on its session's queue
        """

        async def execute_fn(**kwargs) -> str:
            # the session id and agent id the published tool took out of the raw arguments before validating them
            session_id = _CALL_SESSION_ID_VAR.get()
            if session_id is not None:
                kwargs[SESSION_ID_ARGUMENT] = session_id
            agent_id = _CALL_AGENT_ID_VAR.get()
            if agent_id is not None:
                kwargs[AGENT_ID_ARGUMENT] = agent_id
            started = time.perf_counter()
            try:
                return await tool.apply_ex_async(log_call=True, catch_exceptions=True, **kwargs)
            finally:
                if time_file is not None:
                    await time_file.record(func_name, started, time.perf_counter())

        return execute_fn

    @staticmethod
    def _description(tool: Tool, func_name: str, docstring: docstring_parser.Docstring) -> str:
        """
        :return: the tool's description: the description the context overrides it with, else its docstring's description,
            followed by the docstring's description of the return value, if any
        """
        overridden_description = tool.agent.get_context().tool_description_overrides.get(func_name, None)
        if overridden_description is not None:
            func_doc = overridden_description
        elif docstring.description:
            func_doc = docstring.description
        else:
            func_doc = ""
        func_doc = func_doc.strip().strip(".")
        if func_doc:
            func_doc += "."
        if docstring.returns and (docstring_returns_descr := docstring.returns.description):
            # Only add a space before "Returns" if func_doc is not empty
            prefix = " " if func_doc else ""
            func_doc = f"{func_doc}{prefix}Returns {docstring_returns_descr.strip().strip('.')}."
        return func_doc

    @staticmethod
    def _parameters(func_arg_metadata: FuncMetadata, docstring: docstring_parser.Docstring, openai_tool_compatible: bool) -> dict[str, Any]:
        """
        :return: the JSON schema of the tool's parameters, sanitized for OpenAI tools if requested, each parameter described
            by its docstring, and the reserved session-id argument declared
        """
        parameters = func_arg_metadata.arg_model.model_json_schema()
        if openai_tool_compatible:
            parameters = SerenaMCPFactory._sanitize_for_openai_tools(parameters)
        parameters_properties: dict[str, dict[str, Any]] = parameters["properties"]
        SerenaFastMCPTool._describe_parameters(parameters_properties, docstring)

        # the reserved session-id argument, declared so that a client which keeps only the arguments a schema declares
        # still sends it; the published tool takes it out before validation, so no apply receives it, and "" is no
        # session id (pg://serena/session/project/separation)
        parameters_properties[SESSION_ID_ARGUMENT] = {
            "type": "string",
            "default": "",
            "description": "Reserved: set by the client's hook to the calling session's id. Never set it yourself.",
        }
        return parameters

    @staticmethod
    def _describe_parameters(parameters_properties: dict[str, dict[str, Any]], docstring: docstring_parser.Docstring) -> None:
        """
        Adds to the schema of each parameter the description the docstring gives it, if any.
        """
        docstring_params = {param.arg_name: param for param in docstring.params}
        for parameter, properties in parameters_properties.items():
            if (param_doc := docstring_params.get(parameter)) and param_doc.description:
                param_desc = f"{param_doc.description.strip().strip('.') + '.'}"
                properties["description"] = param_desc[0].upper() + param_desc[1:]

    async def run(
        self,
        arguments: dict[str, Any],
        context: Context[LifespanContextT, RequestT],
        convert_result: bool = False,
    ) -> Any:
        # the session id and agent id, out of the arguments the tool validates
        arguments = dict(arguments)
        session_id = arguments.pop(SESSION_ID_ARGUMENT, None) or None
        agent_id = arguments.pop(AGENT_ID_ARGUMENT, None) or None

        # apply parameter aliases
        for param_alias, param_name in self._param_aliases.items():
            if param_alias in arguments and param_name not in arguments:
                arguments[param_name] = arguments.pop(param_alias)

        with self._call_identity(session_id, agent_id), CallRecord.opened() as call_record:
            result = await super().run(arguments, context, convert_result)
        return self._with_call_record(result, call_record.fields())

    @staticmethod
    @contextmanager
    def _call_identity(session_id: str | None, agent_id: str | None) -> Iterator[None]:
        """Hands the call's session id and agent id to the call through ``_CALL_SESSION_ID_VAR`` and ``_CALL_AGENT_ID_VAR``."""
        session_token = _CALL_SESSION_ID_VAR.set(session_id)
        agent_token = _CALL_AGENT_ID_VAR.set(agent_id)
        try:
            yield
        finally:
            _CALL_AGENT_ID_VAR.reset(agent_token)
            _CALL_SESSION_ID_VAR.reset(session_token)

    @staticmethod
    def _with_call_record(result: Any, fields: dict[str, Any]) -> Any:
        """
        :param result: the call's result: its text, or the CallToolResult converted from it for the wire
        :param fields: the root and cursors the call recorded (task://issue_bin_closure_gate_cursor_path.2)
        :return: the result, a CallToolResult carrying the fields beside ``result`` in its structured content
        """
        if not fields or not isinstance(result, CallToolResult):
            return result
        text = "".join(getattr(block, "text", "") for block in result.content)
        return result.model_copy(update={"structured_content": {**(result.structured_content or {"result": text}), **fields}})


class _JournaledFastMCP(FastMCP):
    """
    A server that journals each ``tools/call`` whose HTTP request names a call id in X-Brain-Call-Id, through
    :class:`JournaledCallHandler`, and whose streamable-http listener answers ``brain/resume``, so that the hop before
    serena recovers a call across a SIGKILL of serena's process group or the loss of the connection that carried it
    (pg://brain/daemon/restart/continuity).
    """

    def __init__(self, journal: CallJournal, **settings: Any) -> None:
        """
        :param journal: the journal of the calls the server serves.
        :param settings: as for :class:`FastMCP`.
        """
        super().__init__(**settings)
        self._call_journal = journal

        # the tools/call handler FastMCP registered, journaling the calls that name a call id; the registry erases each
        # handler's parameter type, and this one takes CallToolRequestParams
        lowlevel = self._lowlevel_server
        entry = lowlevel.get_request_handler("tools/call")
        assert entry is not None
        lowlevel.add_request_handler("tools/call", CallToolRequestParams, JournaledCallHandler(cast(Any, entry.handler), journal))

    def streamable_http_app(self, **kwargs: Any) -> Any:
        path = kwargs.get("streamable_http_path", "/mcp")
        return CallJournalLayer(super().streamable_http_app(**kwargs), self._call_journal, path)


class SerenaMCPFactory:
    """
    Factory for the creation of the Serena MCP server with an associated SerenaAgent.
    """

    def __init__(
        self,
        transport: Literal["stdio", "sse", "streamable-http"],
        context: str = DEFAULT_CONTEXT,
        project: str | None = None,
        memory_log_handler: MemoryLogHandler | None = None,
    ):
        """
        :param transport: The transport to use for the MCP server.
        :param context: The context name or path to context file
        :param project: Either an absolute path to the project directory or a name of an already registered project.
            If the project passed here hasn't been registered yet, it will be registered automatically and can be activated by its name
            afterward.
        :param memory_log_handler: the in-memory log handler to use for the agent's logging
        """
        self.transport = transport
        self.context = SerenaAgentContext.load(context)
        self.project = project
        self.agent: SerenaAgent | None = None
        self.memory_log_handler = memory_log_handler
        self._call_journal: CallJournal | None = None
        """the journal of a listening server's calls, closed at the process's exit"""
        self._tool_time_file = _ToolTimeFile()
        """the file the server-side time of each call is appended to, opened by the first call's append, closed once the server's serving ends"""

    @staticmethod
    def _sanitize_for_openai_tools(schema: dict) -> dict:
        """
        This method was written by GPT-5, I have not reviewed it in detail.
        Only called when `openai_tool_compatible` is True.

        Make a Pydantic/JSON Schema object compatible with OpenAI tool schema.
        - 'integer' -> 'number' (+ multipleOf: 1)
        - remove 'null' from union type arrays
        - coerce integer-only enums to number
        - best-effort simplify oneOf/anyOf when they only differ by integer/number
        """
        s = deepcopy(schema)

        def walk(node):
            if not isinstance(node, dict):
                # lists get handled by parent calls
                return node

            # ---- handle type ----
            t = node.get("type")
            if isinstance(t, str):
                if t == "integer":
                    node["type"] = "number"
                    # preserve existing multipleOf but ensure it's integer-like
                    if "multipleOf" not in node:
                        node["multipleOf"] = 1
            elif isinstance(t, list):
                # remove 'null' (OpenAI tools don't support nullables)
                t2 = [x if x != "integer" else "number" for x in t if x != "null"]
                if not t2:
                    # fall back to object if it somehow becomes empty
                    t2 = ["object"]
                node["type"] = t2[0] if len(t2) == 1 else t2
                if "integer" in t or "number" in t2:
                    # if integers were present, keep integer-like restriction
                    node.setdefault("multipleOf", 1)

            # ---- enums of integers -> number ----
            if "enum" in node and isinstance(node["enum"], list):
                vals = node["enum"]
                if vals and all(isinstance(v, int) for v in vals):
                    node.setdefault("type", "number")
                    # keep them as ints; JSON 'number' covers ints
                    node.setdefault("multipleOf", 1)

            # ---- simplify anyOf/oneOf if they only differ by integer/number ----
            for key in ("oneOf", "anyOf"):
                if key in node and isinstance(node[key], list):
                    # Special case: anyOf or oneOf with "type X" and "null"
                    if len(node[key]) == 2:
                        types = [sub.get("type") for sub in node[key]]
                        if "null" in types:
                            non_null_type = next(t for t in types if t != "null")
                            if isinstance(non_null_type, str):
                                node["type"] = non_null_type
                                node.pop(key, None)
                                continue
                    simplified = []
                    changed = False
                    for sub in node[key]:
                        sub = walk(sub)  # recurse
                        simplified.append(sub)
                    # If all subs are the same after integer→number, collapse
                    try:
                        import json

                        canon = [json.dumps(x, sort_keys=True) for x in simplified]
                        if len(set(canon)) == 1:
                            # copy the single schema up
                            only = simplified[0]
                            node.pop(key, None)
                            for k, v in only.items():
                                if k not in node:
                                    node[k] = v
                            changed = True
                    except Exception:
                        pass
                    if not changed:
                        node[key] = simplified

            # ---- recurse into known schema containers ----
            for child_key in ("properties", "patternProperties", "definitions", "$defs"):
                if child_key in node and isinstance(node[child_key], dict):
                    for k, v in list(node[child_key].items()):
                        node[child_key][k] = walk(v)

            # arrays/items
            if "items" in node:
                node["items"] = walk(node["items"])

            # allOf/if/then/else - pass through with integer→number conversions applied inside
            for key in ("allOf",):
                if key in node and isinstance(node[key], list):
                    node[key] = [walk(x) for x in node[key]]

            if "if" in node:
                node["if"] = walk(node["if"])
            if "then" in node:
                node["then"] = walk(node["then"])
            if "else" in node:
                node["else"] = walk(node["else"])

            return node

        return walk(s)

    @staticmethod
    def make_mcp_tool(
        tool: Tool, openai_tool_compatible: bool = True, structured_output: bool | None = None, time_file: _ToolTimeFile | None = None
    ) -> SerenaFastMCPTool:
        """
        Creates an MCP tool from a Serena Tool instance.

        :param tool: the Serena Tool instance to convert.
        :param openai_tool_compatible: whether to process the tool schema to be compatible with OpenAI tools
            (doesn't accept integer, needs number instead, etc.). This allows using Serena MCP within codex.
        :param structured_output: whether to use structured output for the tool (None = auto)
        :param time_file: the file the server-side time of each call is appended to, if any
        """
        return SerenaFastMCPTool(
            tool, openai_tool_compatible=openai_tool_compatible, structured_output=structured_output, time_file=time_file
        )

    def _iter_tools(self) -> Iterator[Tool]:
        assert self.agent is not None
        yield from self.agent.get_exposed_tool_instances()

    # noinspection PyProtectedMember
    def _set_mcp_tools(self, mcp: FastMCP, openai_tool_compatible: bool, structured_output: bool | None) -> None:
        """
        Update the tools in the MCP server

        :param mcp: The MCP server to update
        :param openai_tool_compatible: whether to process the tool schema to be compatible with OpenAI tools
        :param structured_output: whether to use structured output for the tools (None = auto)
        """
        if mcp is not None:
            mcp._tool_manager._tools = {}
            for tool in self._iter_tools():
                mcp_tool = self.make_mcp_tool(
                    tool, openai_tool_compatible=openai_tool_compatible, structured_output=structured_output, time_file=self._tool_time_file
                )
                mcp._tool_manager._tools[tool.get_name()] = mcp_tool
            log.info(f"Starting MCP server with {len(mcp._tool_manager._tools)} tools: {list(mcp._tool_manager._tools.keys())}")

    def _create_serena_agent(
        self, serena_config: SerenaConfig, modes: ModeSelectionDefinition | None = None, project_activation_error: str | None = None
    ) -> SerenaAgent:
        return SerenaAgent(
            project=self.project,
            serena_config=serena_config,
            context=self.context,
            modes=modes,
            memory_log_handler=self.memory_log_handler,
            project_activation_error=project_activation_error,
        )

    def create_mcp_server(
        self,
        mode_selection_def: ModeSelectionDefinition | None = None,
        port: int | None = 8000,
        language_backend: LanguageBackend | None = None,
        agent_interface: AgentInterface | None = None,
        enable_web_dashboard: bool | None = None,
        enable_gui_log_window: bool | None = None,
        open_web_dashboard: bool | None = None,
        log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] | None = None,
        trace_lsp_communication: bool | None = None,
        tool_timeout: float | None = None,
        project_activation_error: str | None = None,
    ) -> FastMCP:
        """
        Create an MCP server with process-isolated SerenaAgent to prevent asyncio contamination.

        :param mode_selection_def: the mode selection definition to apply
        :param port: The port to bind to, or None for a server that listens on no port, as one serving stdio does. No hop
            sends such a server call ids, so it opens no call journal and adopts nothing at startup, though its first use of
            a command takes over a process of it an ended instance left, which is then this server's; the processes it holds
            are recorded under :data:`serena.call_journal.SERVER`, where the daemon's startup adoption leaves them to this
            server for as long as it runs.
        :param language_backend: the language backend to use, overriding the configuration setting.
        :param agent_interface: the agent interface to use, overriding the configuration setting.
        :param enable_web_dashboard: Whether to enable the web dashboard. If not specified, will take the value from the serena configuration.
        :param enable_gui_log_window: Whether to enable the GUI log window. It currently does not work on macOS, and setting this to True will be ignored then.
            If not specified, will take the value from the serena configuration.
        :param open_web_dashboard: Whether to open the web dashboard on launch.
            If not specified, will take the value from the serena configuration.
        :param log_level: Log level. If not specified, will take the value from the serena configuration.
        :param trace_lsp_communication: Whether to trace the communication between Serena and the language servers.
            This is useful for debugging language server issues.
        :param tool_timeout: Timeout in seconds for tool execution. If not specified, will take the value from the serena configuration.
        :param project_activation_error: an initial project activation error to report back to the client
        """
        # the owner of the records of every process this server starts, named before the agent starts any
        # (decision://brain/daemon_restart_survival/journal/instance)
        supervise.OWNER = daemon_owner(port)

        try:
            config = SerenaConfig.from_config_file()

            # update configuration with the provided parameters
            if enable_web_dashboard is not None:
                config.web_dashboard = enable_web_dashboard
            if enable_gui_log_window is not None:
                config.gui_log_window = enable_gui_log_window
            if open_web_dashboard is not None:
                config.web_dashboard_open_on_launch = open_web_dashboard
            if log_level is not None:
                log_level = cast(Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"], log_level.upper())
                config.log_level = logging.getLevelNamesMapping()[log_level]
            if trace_lsp_communication is not None:
                config.trace_lsp_communication = trace_lsp_communication
            if tool_timeout is not None:
                config.tool_timeout = tool_timeout
            if language_backend is not None:
                config.language_backend = language_backend
            if agent_interface is not None:
                config.agent_interface = agent_interface

            self.agent = self._create_serena_agent(config, modes=mode_selection_def, project_activation_error=project_activation_error)

        except Exception as e:
            show_fatal_exception_safe(e)
            raise

        instructions = self._get_initial_instructions()
        log.info("MCP server initial instructions:\n%s", instructions)
        settings: dict[str, Any] = dict(
            name="Serena",
            version=serena_version(),
            lifespan=self.server_lifespan,
            website_url="https://oraios.github.io/serena",
            instructions=instructions,
        )

        # a server listening on no port, which journals no call and adopts nothing at startup
        # (decision://serena/daemon_restart_survival_serena/stdio/adoption)
        mcp: FastMCP
        if port is None:
            mcp = FastMCP(**settings)

        # a listening server, which takes up the processes an ended instance started before the first call is served
        # (pg://brain/daemon/restart/readoption) and journals its calls
        else:
            journal = self._call_journal = CallJournal()
            assert self.agent is not None
            self.agent.adopt_processes(journal)
            mcp = _JournaledFastMCP(journal, **settings)

        # Register tools once at server creation, not per SSE session: the MCP
        # SDK enters server_lifespan per Server.run() (i.e. per SSE connection),
        # so per-session registration would race on the shared tool dict.
        openai_tool_compatible = self.context.name in ["chatgpt", "codex", "oaicompat-agent"]
        self._set_mcp_tools(
            mcp, openai_tool_compatible=openai_tool_compatible, structured_output=self.agent.get_context().structured_tool_output
        )

        # Tear down the agent at process exit, not per SSE session: calling
        # agent.on_shutdown() in server_lifespan's finally block killed the
        # language server on every client disconnect, breaking other concurrent
        # sessions with "No active project" and 15-min hangs (regression from 48025c7d).
        atexit.register(self._on_process_exit)

        return mcp

    @asynccontextmanager
    async def server_lifespan(self, mcp_server: FastMCP) -> AsyncIterator[None]:
        """Per-SSE-session lifespan; intentionally a no-op.

        The MCP SDK enters this context per Server.run(), which FastMCP invokes
        per SSE connection. Tool registration and agent shutdown live in
        create_mcp_server, not here.
        """
        log.info("MCP session opened")
        try:
            yield
        finally:
            # Shut down the server if we are running in stdio mode.
            # For other transports, we do nothing; the singleton agent instance remains active.
            if self.transport == "stdio":
                log.info("MCP server shutting down")
                if self.agent is not None:
                    self.agent.on_shutdown()
            else:
                log.info("MCP session closed")

    def _on_process_exit(self) -> None:
        """
        Tear down the agent at process exit (atexit handler), then close the call journal, whose owners end with it.
        """
        if self.agent is not None:
            self.agent.on_shutdown(ending_process=True)
        if self._call_journal is not None:
            self._call_journal.close()

    _SWITCH_INTERVAL = 0.0005
    """
    the interpreter's switch interval in seconds, in place of the default 5 ms: the time after which a thread waiting for
    the global interpreter lock asks the thread holding it to release it. The interpreter documents that the actual wait can
    be longer, and that the operating system decides which waiting thread takes the lock next.
    """

    async def serve(self, serving: Awaitable[None]) -> None:
        """
        Sets the interpreter's switch interval to :attr:`_SWITCH_INTERVAL`, awaits a serving of the server this factory
        created until it ends, then closes the timing file. The setting and the closing each run on a worker of the running
        event loop's default executor, before that loop and executor end.

        :param serving: the serving of the server
        """
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, sys.setswitchinterval, self._SWITCH_INTERVAL)
        try:
            await serving
        finally:
            await loop.run_in_executor(None, self._tool_time_file.close)

    def _get_initial_instructions(self) -> str:
        assert self.agent is not None
        return self.agent.create_connection_prompt()


class SerenaCatalogProvider(CatalogProvider):
    """Production :class:`CatalogProvider` that emits Serena's tool catalog as wire-format dicts.

    Iterates the agent's exposed tools (the same set returned by
    :meth:`SerenaMCPFactory._iter_tools`) and converts each Serena ``Tool`` to a
    wire-format ``mcp.types.Tool`` dict via :meth:`SerenaMCPFactory.make_mcp_tool`.
    The resulting list is returned verbatim from every ``pipe/catalog/get`` request;
    the catalog is session-agnostic in this iteration since Serena's exposed tool
    set is fixed at server creation. Per-session shaping (e.g. project-conditional
    tool availability) would re-use the ``session_id`` parameter in a future revision.
    """

    def __init__(self, agent: SerenaAgent, openai_tool_compatible: bool = False) -> None:
        """
        :param agent: The :class:`SerenaAgent` whose exposed tools form the catalog.
        :param openai_tool_compatible: Whether to apply the OpenAI-compatible schema sanitization
            (mirrors :meth:`SerenaMCPFactory._set_mcp_tools`'s switch). Default ``False`` matches
            the standard MCP wire format; OpenAI-compatible clients (``chatgpt``, ``codex``,
            ``oaicompat-agent`` contexts) opt in by setting this ``True``.
        """
        self._agent = agent
        self._openai_tool_compatible = openai_tool_compatible

    async def get_catalog(self, session_id: str) -> list[dict[str, Any]]:
        """Return the JSON-serializable tool definitions for the requesting pipe connection.

        :param session_id: The daemon-allocated session_id; ignored in this iteration since
            Serena's catalog does not vary per session, but accepted to satisfy the
            :class:`CatalogProvider` contract and leave room for session-scoped catalogs.
        :returns: A list of dicts, each shaped as a wire-format ``mcp.types.Tool`` JSON
            object (``name``, ``description``, ``inputSchema``, optional ``annotations``,
            optional ``title``). Empty when the agent exposes no tools.
        """
        catalog: list[dict[str, Any]] = []
        for tool in self._agent.get_exposed_tool_instances():
            mcp_tool = SerenaMCPFactory.make_mcp_tool(tool, openai_tool_compatible=self._openai_tool_compatible)
            wire_tool = WireTool(
                name=mcp_tool.name,
                description=mcp_tool.description,
                input_schema=mcp_tool.parameters,
                annotations=mcp_tool.annotations,
                title=mcp_tool.title,
            )
            catalog.append(wire_tool.model_dump(by_alias=True, exclude_none=True))
        return catalog


class SerenaPipeFrameHandler(FrameHandler):
    """Production :class:`FrameHandler` that dispatches JSON-RPC frames to Serena tools directly.

    The daemon-side dispatch is a thin JSON-RPC method router that handles the small set of
    methods a host issues after handshake (``initialize``, ``notifications/initialized``,
    ``tools/call``, ``prompts/list``, ``resources/list``, ``ping``). For every dispatch
    ``_PIPE_SESSION_ID_VAR`` is set to the pipe-asserted session_id BEFORE any handler runs,
    so :meth:`Tool.apply_ex`'s session keying picks it up via the ContextVar; the per-session
    ``_active_projects_by_session`` and ``_cursor_managers_by_session`` maps then route
    correctly without needing the SDK's transport-layer Session machinery.

    ``tools/list`` requests never reach this handler -- the pipe forwarder
    (:func:`serena.pipe._run_forwarder`) answers them locally from the catalog fetched at
    handshake time, and the listener intercepts ``pipe/catalog/get`` envelopes before
    FrameHandler dispatch. The handler therefore deliberately omits a ``tools/list`` branch.

    The dispatch is direct rather than a wrapping of the SDK's lowlevel ``Server.run``
    coroutine. The wrapped form is per-connection long-lived and keeps a separate
    anyio-stream pump per session; the per-frame form here is simpler, has fewer moving
    parts, and exercises the same :meth:`Tool.apply_ex` invocation path the SDK would have
    routed to. The ``_PIPE_SESSION_ID_VAR`` keying is the only hard requirement -- whichever
    integration shape we choose, that ContextVar must be set before any tool dispatch.
    """

    def __init__(self, agent: SerenaAgent) -> None:
        """
        :param agent: The :class:`SerenaAgent` whose exposed tools handle ``tools/call`` requests.
        """
        self._agent = agent

    async def handle(self, session_id: str, frame: dict[str, Any]) -> dict[str, Any] | None:
        """Set ``_PIPE_SESSION_ID_VAR`` and dispatch one JSON-RPC frame.

        :param session_id: The daemon-allocated session_id for the originating pipe connection.
            Set into ``_PIPE_SESSION_ID_VAR`` for the duration of this dispatch so any tool
            invoked during the call sees it via the ContextVar.
        :param frame: The JSON-RPC frame as a parsed dict (already JSON-decoded by
            :class:`PipeEnvelope`).
        :returns: The JSON-RPC response frame to ferry back over the pipe, or ``None`` for
            JSON-RPC notifications (frames without an ``id``) and any other request that
            does not produce a response.
        """
        from serena.agent import _PIPE_SESSION_ID_VAR

        # set on this Task's ContextVar context so concurrent connections (each running in its
        # own _forward_frames Task with its own context copy) cannot race on the var; the
        # finally-reset preserves the caller's prior value if there ever is one (there will not
        # be in production, but tests sometimes pre-set the var to assert handler behaviour)
        token = _PIPE_SESSION_ID_VAR.set(session_id)
        try:
            return await self._dispatch(frame)
        finally:
            _PIPE_SESSION_ID_VAR.reset(token)

    async def _dispatch(self, frame: dict[str, Any]) -> dict[str, Any] | None:
        """Route ``frame`` to the matching method handler and produce the response shape.

        :param frame: The JSON-RPC frame as a parsed dict.
        :returns: The JSON-RPC response frame, or ``None`` for notifications.
        """
        method = frame.get("method")
        frame_id = frame.get("id")

        if frame_id is None:
            # JSON-RPC notification: no response is sent. We deliberately do not
            # raise on unknown notifications -- the host can send transport-level
            # signals (notifications/initialized, notifications/cancelled, ...) that
            # the daemon side has no explicit handler for and yet must not error on.
            log.debug("SerenaPipeFrameHandler: notification %r dropped", method)
            return None

        try:
            if method == "initialize":
                result = self._handle_initialize(frame.get("params") or {})
            elif method == "tools/call":
                # tools/call delegates to Tool.apply_ex, which is synchronous and blocks on its
                # own internal task_executor. Calling that directly inside the asyncio Task would
                # pin the event loop until the tool finishes -- starving every other live pipe
                # connection. Run it via the loop's default executor with the current Task's
                # context (so _PIPE_SESSION_ID_VAR stays set inside apply_ex's worker too).
                ctx = contextvars.copy_context()
                loop = asyncio.get_running_loop()
                result = await loop.run_in_executor(None, partial(ctx.run, self._handle_tools_call, frame.get("params") or {}))
            elif method == "prompts/list":
                result = {"prompts": []}
            elif method == "resources/list":
                result = {"resources": []}
            elif method == "ping":
                result = {}
            else:
                return self._error_response(frame_id, -32601, f"Method not found: {method!r}")
            return {"jsonrpc": "2.0", "id": frame_id, "result": result}
        except Exception as exc:
            log.exception("SerenaPipeFrameHandler: dispatch failed for method=%r", method)
            return self._error_response(frame_id, -32603, f"Internal error: {exc}")

    def _handle_initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        """Build the ``initialize`` response from the host's request parameters.

        Echoes the host's ``protocolVersion`` if supplied (so a host that pins to a specific
        revision sees that revision back), advertises Serena's tools/prompts/resources
        capabilities, and stamps ``serverInfo`` with the running version so the host's
        diagnostic output reflects the daemon it actually connected to.
        """
        return {
            "protocolVersion": params.get("protocolVersion", "2024-11-05"),
            "capabilities": {
                "tools": {},
                "prompts": {},
                "resources": {},
            },
            "serverInfo": {
                "name": "Serena",
                "version": serena_version(),
            },
        }

    def _handle_tools_call(self, params: dict[str, Any]) -> dict[str, Any]:
        """Invoke the requested Serena tool's ``apply_ex`` with the request arguments.

        ``mcp_ctx=None`` is passed deliberately: the pipe transport supplies the session
        identity via ``_PIPE_SESSION_ID_VAR`` (set by :meth:`handle`), and the SDK's
        transport-layer Session is not present in the daemon-side dispatch path. Tool errors
        are caught by :meth:`Tool.apply_ex` itself (with ``catch_exceptions=True``); the
        method returns the tool's stringified output, which we wrap in the standard MCP
        text-content shape, with the root and cursors the call recorded beside the text in
        ``structuredContent`` (task://issue_bin_closure_gate_cursor_path.2).
        """
        tool, arguments = self._requested_tool(params)
        with CallRecord.opened() as call_record:
            result = tool.apply_ex(log_call=True, catch_exceptions=True, mcp_ctx=None, **arguments)
        fields = call_record.fields()
        structured = {"structuredContent": {"result": result, **fields}} if fields else {}
        return {"content": [{"type": "text", "text": result}], **structured}

    def _requested_tool(self, params: dict[str, Any]) -> tuple[Tool, dict[str, Any]]:
        """
        :param params: the tools/call params
        :return: the exposed tool the request names, and the request's arguments
        :raises ValueError: for a name that is not a string, arguments that are not an object, or a name no exposed tool carries
        """
        name = params.get("name")
        if not isinstance(name, str):
            raise ValueError("tools/call params.name must be a string")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            raise ValueError("tools/call params.arguments must be an object")

        # exposed-tools lookup -- the catalog (advertised at handshake) is keyed off the same list, so any name the host can
        # issue must resolve here; an unknown name is a contract violation by the host (or catalog drift) and surfaces as a
        # tools-call-level error rather than a JSON-RPC method-not-found, which is reserved for unknown JSON-RPC methods
        tool = next((t for t in self._agent.get_exposed_tool_instances() if t.get_name() == name), None)
        if tool is None:
            raise ValueError(f"Unknown tool: {name!r}")
        return tool, arguments

    @staticmethod
    def _error_response(frame_id: Any, code: int, message: str) -> dict[str, Any]:
        """Build a JSON-RPC error response with the given code and message."""
        return {
            "jsonrpc": "2.0",
            "id": frame_id,
            "error": {"code": code, "message": message},
        }


def build_pipe_listener(agent: SerenaAgent, *, openai_tool_compatible: bool = False) -> PipeListener:
    """Construct the production :class:`PipeListener` wired into ``agent``.

    Composes the daemon-side pipe transport against a real Serena agent:

    * :class:`SerenaPipeFrameHandler` dispatches ``tools/call`` and friends
      against ``agent.get_exposed_tool_instances()``.
    * :class:`SerenaCatalogProvider` answers ``pipe/catalog/get`` from the
      same exposed-tool list.

    Per the project-root-as-session-id contract
    (``plan://Serena:serena/serena-pipe-session-id-is-the-session-id``)
    the listener is intentionally constructed WITHOUT any socket-disconnect
    handler. Daemon-side per-session state (active project, cursor manager,
    task executor) MUST survive socket disconnect so that a pipe-client
    process which exits and respawns into the same project_root re-attaches
    to the daemon's existing per-session entry and finds activation preserved.
    :meth:`SerenaAgent.evict_pipe_session` remains available for explicit
    operator-driven cleanup but is deliberately NOT wired to socket lifecycle.

    Returned listener is NOT started; the caller is responsible for calling
    :meth:`PipeListener.start` (and matching :meth:`PipeListener.stop` on
    teardown). Keeping start/stop out of this helper lets the daemon's
    asyncio coordinator (e.g. the start-mcp-server CLI dispatch when
    ``--pipe-socket-path`` is set) bind the lifecycle to the FastMCP server's
    own run loop.

    :param agent: The :class:`SerenaAgent` whose exposed tools and per-session
        state the listener routes against.
    :param openai_tool_compatible: Whether the catalog should emit the
        OpenAI-compatible schema variant; mirrors
        :meth:`SerenaMCPFactory._set_mcp_tools`'s switch and applies to the
        ``chatgpt``, ``codex``, ``oaicompat-agent`` contexts. Default
        ``False`` matches the standard MCP wire format.
    :returns: A constructed-but-not-started :class:`PipeListener` ready for
        :meth:`PipeListener.start` to bind its Unix socket.
    """
    # compose the listener with frame and catalog providers; no disconnect
    # handler is wired so daemon-side per-session state survives socket churn
    return PipeListener(
        frame_handler=SerenaPipeFrameHandler(agent),
        catalog_provider=SerenaCatalogProvider(agent, openai_tool_compatible=openai_tool_compatible),
    )


class SessionEndRoute:
    """
    The HTTP route by which the multiplexer reports that a forwarded session has ended (pg://serena/session/eviction),
    and the brain SessionEnd hook that a Claude Code session has ended (pg://serena/session/eviction/claude_session).

    A POST to :attr:`PATH` whose JSON body ``{"forwarded_session_id": "<id>"}`` names a forwarded session id evicts every
    per-session slot under that id through :meth:`SerenaAgent.evict_forwarded_session`; one whose body
    ``{"claude_session_id": "<id>"}`` names a Claude Code session id evicts every per-session slot carrying that id after
    ``/session/`` through :meth:`SerenaAgent.evict_claude_session`. A body that names both, or names no id, is answered
    400 and evicts nothing.
    """

    PATH = "/sessions/end"
    """the path of the route on the server's HTTP listener"""

    FORWARDED_SESSION_ID_FIELD = "forwarded_session_id"
    """the field of the request body that names the ended forwarded session id"""

    CLAUDE_SESSION_ID_FIELD = "claude_session_id"
    """the field of the request body that names the ended Claude Code session id"""

    def __init__(self, agent: SerenaAgent):
        """
        :param agent: the agent whose per-session slots the route evicts
        """
        self._agent = agent

    def register(self, server: FastMCP) -> None:
        """
        Adds the route to the HTTP listener ``server`` serves.

        :param server: the server whose streamable-http listener serves the route
        """
        server.custom_route(self.PATH, methods=["POST"])(self.handle)

    async def handle(self, request: Request) -> Response:
        """
        Answers a session-end notification.

        :param request: the POST to :attr:`PATH`
        :return: 200 with the evicted session keys, or 400 when the body names both a forwarded and a Claude Code session
            id, or names no non-empty string id of the session it reports ended
        """
        # the body, read as a JSON object
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            body = {}

        # a body naming both kinds of session is refused, since the two would evict different slots
        if self.FORWARDED_SESSION_ID_FIELD in body and self.CLAUDE_SESSION_ID_FIELD in body:
            both = f"{self.FORWARDED_SESSION_ID_FIELD} and {self.CLAUDE_SESSION_ID_FIELD}"
            log.warning(f"Refused a session-end notification whose body names both {both}")
            return JSONResponse({"error": f"the body must name one of {both}, not both"}, status_code=400)

        # the ended session the body names, and the eviction its end calls for
        evict: Callable[[str], list[str]]
        if self.CLAUDE_SESSION_ID_FIELD in body:
            field, evict = self.CLAUDE_SESSION_ID_FIELD, self._agent.evict_claude_session
        else:
            field, evict = self.FORWARDED_SESSION_ID_FIELD, self._agent.evict_forwarded_session
        session_id = body.get(field)
        if not isinstance(session_id, str) or not session_id:
            log.warning(f"Refused a session-end notification whose body names no {field}")
            return JSONResponse({"error": f"the body must name a non-empty string {field}"}, status_code=400)

        # the slots that session held, evicted off the event loop since dropping a cursor manager waits for its bridges to exit
        evicted = sorted(await asyncio.to_thread(evict, session_id))
        log.info(f"Session end of {field} {session_id} evicted {len(evicted)} slot(s): {evicted}")
        return JSONResponse({"evicted": evicted})


class SessionStartRoute:
    """
    The HTTP route by which the brain SessionStart hook registers the Claude Code process of a session it starts, whose
    exit then ends the session (plan://serena/explicit_activation_record_events).

    A POST to :attr:`PATH` whose JSON body ``{"claude_session_id": "<id>", "pid": <pid>, "process_start": "<start>"}``
    names the session, the pid of its Claude Code process and that process's start time registers the process through
    :meth:`SerenaAgent.register_claude_process`. A body that is not of that form is answered 400 and registers nothing.
    """

    PATH = "/sessions/start"
    """the path of the route on the server's HTTP listener"""

    def __init__(self, agent: SerenaAgent):
        """
        :param agent: the agent the route registers processes with
        """
        self._agent = agent

    def register(self, server: FastMCP) -> None:
        """
        Adds the route to the HTTP listener ``server`` serves.

        :param server: the server whose streamable-http listener serves the route
        """
        server.custom_route(self.PATH, methods=["POST"])(self.handle)

    async def handle(self, request: Request) -> Response:
        """
        Answers a session-start notification.

        :param request: the POST to :attr:`PATH`
        :return: 200 naming the registered session, or 400 when the body does not name a non-empty string session id, an
            int pid and a string start time
        """
        try:
            body = await request.json()
        except ValueError:
            body = None
        process = ClaudeProcess.of_fields(body)
        if process is None:
            log.warning(f"Refused a session-start notification whose body is malformed: {body!r}")
            error = "the body must name a claude_session_id, an int pid and a process_start"
            return JSONResponse({"error": error}, status_code=400)

        # the registration writes the process's file, so it runs off the event loop
        session_id, pid = process.claude_session_id, process.pid
        await asyncio.to_thread(self._agent.register_claude_process, session_id, pid, process.process_start)
        log.info(f"Session start of claude_session_id {session_id} registered its Claude Code process {pid}")
        return JSONResponse({"registered": session_id})


def register_session_routes(agent: SerenaAgent, server: FastMCP) -> None:
    """
    Adds the session routes of ``agent`` to the HTTP listener ``server`` serves: the multiplexer reports each ended
    forwarded session on :class:`SessionEndRoute` (pg://serena/session/eviction), and the brain SessionStart hook registers
    each session's Claude Code process, whose exit ends the session, on :class:`SessionStartRoute`.

    :param agent: the agent the routes end sessions of and register processes with
    :param server: the server whose streamable-http listener serves the routes
    """
    SessionEndRoute(agent).register(server)
    SessionStartRoute(agent).register(server)

"""Tests for the streamable-http session-key derivation in :meth:`Tool.apply_ex`.

This module locks in the three-tier session-key contract from
plan://Serena:serena/streamable-http-cc-session-id-pass-through-v2-impl (task t20,
fka t8). The tiers, highest precedence first:

  1. ``_PIPE_SESSION_ID_VAR`` -- the pipe transport supplies the project_root
     (per plan://Serena:serena/serena-pipe-session-id-is-the-session-id).
  2. ``X-Forwarded-Mcp-Session-Id`` header -- the multiplexer forwards the
     inbound CC client's Mcp-Session-Id verbatim. apply_ex probes both
     ``mcp_ctx.request_context.request.headers`` and ``mcp_ctx.request.headers``
     so it works across FastMCP transport variants. The value is used as a
     **string** session_key; a finalizer is registered on ``mcp_ctx.session``.
  3. ``id(mcp_ctx.session)`` -- legacy direct-stdio / streamable-http without
     the multiplexer. A one-time per-session warning is emitted via
     :meth:`SerenaAgent._warn_missing_forwarded_session_id_once`.

The tests exercise these tiers without spinning up an MCP server, language
server, or real Tool subclass: a tiny in-test Tool stub marked
:class:`ToolMarkerDoesNotRequireActiveProject` is instantiated on a minimal
:class:`SerenaAgent` and ``apply_ex`` is called with mock ``mcp_ctx``
objects whose ``headers`` mapping is controlled per case. apply_ex always
performs the session-key derivation **before** dispatching to the task
executor, so the side effects on the agent's per-session state are visible
synchronously on return regardless of whether the inner task succeeds.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import os
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from mcp.server.connection import Connection

from serena.agent import _PIPE_SESSION_ID_VAR, _SESSION_KEY_VAR, SerenaAgent
from serena.config.serena_config import ProjectHolds, SerenaConfig
from serena.tools.tools_base import Tool, ToolMarkerDoesNotRequireActiveProject
from serena.util.session_project_roots import ExplicitProjectRootStore
from solidlsp.util.serial_executor import SerialExecutor
from test.serena.ends import end_with_test

# --- test infrastructure --------------------------------------------------


class _NoOpProbeTool(Tool, ToolMarkerDoesNotRequireActiveProject):
    """A Tool subclass that never needs a project and always returns OK.

    ``apply`` runs inside the per-session task-executor worker, where
    ``apply_ex`` has bound :data:`_SESSION_KEY_VAR` to the derived session
    key. The probe appends every key it observes to
    :attr:`observed_session_keys`, so a test can assert which session key a
    dispatch was bound to (the tier-2 contract: the X-Forwarded value as a
    ``str``, distinct per CC session). Absence of a finalizer on
    ``mcp_ctx.session`` stays observable via
    :attr:`SerenaAgent._session_close_registrations`.
    """

    def __init__(self, agent: SerenaAgent) -> None:
        super().__init__(agent)
        self.observed_session_keys: list[str | int | None] = []

    def apply(self) -> str:
        self.observed_session_keys.append(_SESSION_KEY_VAR.get(None))
        return "OK"


class _FakeSession:
    """Minimal stand-in for the FastMCP session object that ``id()`` and
    :func:`weakref.finalize` both accept.

    Using a real Python class (rather than ``object()``) keeps
    :func:`weakref.finalize` from raising ``TypeError`` -- ``object`` does
    not support weak references, but a user-defined class does.
    """

    def __init__(self) -> None:
        self.client_params = None


class _CaseInsensitiveHeaders(dict[str, str]):
    """Starlette-style header map: ``get`` matches keys case-insensitively.

    FastMCP exposes either ``Starlette.Headers`` (truly case-insensitive) or
    a plain dict that the SDK populated already lower-cased. The header read
    logic in :meth:`Tool.apply_ex` calls ``.get(...)`` with both the
    lower-cased and canonical-cased names; this stub honours both lookups.
    """

    def get(self, key: str, default: Any = None) -> Any:
        for k, v in self.items():
            if k.lower() == key.lower():
                return v
        return default


def _make_mcp_ctx(
    *,
    forwarded_header: str | None = None,
    header_attr_path: str = "request_context.request.headers",
    session: _FakeSession | None = None,
) -> MagicMock:
    """Build a mock ``mcp_ctx`` whose header attribute path is one of the
    FastMCP variants Tool.apply_ex probes.

    :param forwarded_header: value of ``X-Forwarded-Mcp-Session-Id`` if set;
        ``None`` means the header is absent (no key in the headers map).
    :param header_attr_path: which attribute chain to populate. Either
        ``"request_context.request.headers"`` (FastMCP HTTP variant) or
        ``"request.headers"`` (alternate variant). Forces tests to cover both.
    :param session: a :class:`_FakeSession` that becomes ``mcp_ctx.session``
        so :func:`id` and weakref.finalize both work against it.
    """
    ctx = MagicMock()
    ctx.session = session if session is not None else _FakeSession()
    headers = _CaseInsensitiveHeaders()
    if forwarded_header is not None:
        headers["x-forwarded-mcp-session-id"] = forwarded_header

    if header_attr_path == "request_context.request.headers":
        ctx.request_context.request.headers = headers
        # ensure the alternate path doesn't accidentally also have the header
        ctx.request = MagicMock()
        ctx.request.headers = _CaseInsensitiveHeaders()
    elif header_attr_path == "request.headers":
        ctx.request_context = None  # disable the request_context probe path
        ctx.request.headers = headers
    elif header_attr_path == "neither":
        ctx.request_context = None
        ctx.request = None
    else:
        raise ValueError(f"unknown header_attr_path: {header_attr_path}")
    return ctx


def _legacy_mcp_ctx() -> MagicMock:
    """:return: a mock ``mcp_ctx`` without the forwarded header, whose session holds a client's connection"""
    session = _FakeSession()
    connection = Connection.__new__(Connection)
    connection.exit_stack = contextlib.AsyncExitStack()
    session._connection = connection  # type: ignore[attr-defined]
    return _make_mcp_ctx(forwarded_header=None, session=session)


@pytest.fixture
def agent() -> Iterator[SerenaAgent]:
    """Build a minimal :class:`SerenaAgent` with no active project."""
    config = SerenaConfig(gui_log_window=False, web_dashboard=False)
    a = SerenaAgent(serena_config=config)
    yield a
    a.on_shutdown(timeout=0.5)


@pytest.fixture
def tool(agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch) -> _NoOpProbeTool:
    """Instantiate the probe tool on the agent. ``is_active`` is patched to
    return True so the task closure runs through to return ``"OK"`` rather
    than the not-active error path; both branches exercise the session-key
    derivation we care about, but the green path makes assertions cleaner.
    """
    t = _NoOpProbeTool(agent)
    monkeypatch.setattr(t, "is_active", lambda: True)
    # record_tool_usage runs on the green path; stub it so the test agent's
    # tool-usage-stats backend isn't required for these unit tests.
    monkeypatch.setattr(agent, "record_tool_usage", lambda *a, **kw: None)
    return t


def _reset_pipe_var() -> contextvars.Token[str | None]:
    """Clear ``_PIPE_SESSION_ID_VAR`` for the duration of a test; restore on
    fixture teardown.
    """
    return _PIPE_SESSION_ID_VAR.set(None)


def report_not_run(work: object, on_ended: Callable[[SerialExecutor.Ended], None] | None = None) -> None:
    """Reports work posted to an owner of a project double as not run, as an ended owner does."""
    if on_ended is not None:
        on_ended(SerialExecutor.Ended("the project double's owner runs no work"))


def _activate_as_session(agent: SerenaAgent, session_key: str, project: Any, record_explicit: bool = True) -> None:
    """Run a session-bound activation with ContextVar writes (_SESSION_KEY_VAR /
    _ACTIVE_PROJECT_VAR) confined to an ephemeral context, so they do not bleed
    into other tests; the agent-dict writes tests assert on persist on the agent.
    """

    def _inner() -> None:
        _SESSION_KEY_VAR.set(session_key)
        # the double has an owner that runs the changes to its holders, and an owner of its language backend that runs
        # nothing and reports so, so that the activation's initialisation task ends
        project.holders_owner = SerialExecutor("test-holders")
        end_with_test(project.holders_owner.retire)
        project.post_language_server_manager_work.side_effect = report_not_run
        project.holds = ProjectHolds()
        agent._activate_project(
            project,
            update_active_modes=False,
            update_active_tools=False,
            record_explicit=record_explicit,
        )

    contextvars.copy_context().run(_inner)


def _double_project(root: str, name: str) -> MagicMock:
    """:return: a project double over ``root`` named ``name``, with no language backend"""
    project = MagicMock(name=name)
    project.project_root = root
    project.project_name = name
    project.project_config.language_backend = None
    return project


# --- tier 2: X-Forwarded-Mcp-Session-Id header present -------------------


class TestForwardedHeaderTier:
    """Header-tier behaviour (tier 2): apply_ex must key on the inbound CC
    session id when the multiplexer forwards it.
    """

    def test_header_via_request_context_path_yields_str_session_key(self, agent: SerenaAgent, tool: _NoOpProbeTool) -> None:
        """Case (a)+(e): X-Forwarded-Mcp-Session-Id present via
        ``mcp_ctx.request_context.request.headers`` -> session_key equals
        the header value AND is a ``str`` (NOT an ``int`` like the
        ``id()``-derived legacy key).

        Tier-2 registers no weakref.finalize on mcp_ctx.session (so SSE churn
        between the multiplexer and serena cannot wipe a still-named owner's
        slot); the derived session key is the X-Forwarded value as a str.
        """
        token = _reset_pipe_var()
        try:
            cc_session_id = "cc-session-abc-via-request-context"
            ctx = _make_mcp_ctx(
                forwarded_header=cc_session_id,
                header_attr_path="request_context.request.headers",
            )
            tool.apply_ex(mcp_ctx=ctx, log_call=False)

            # tier-2 binds the session key to the header value (a str)
            assert tool.observed_session_keys == [cc_session_id], (
                f"tier-2 did not bind the str session key {cc_session_id!r}; observed: {tool.observed_session_keys!r}"
            )
            assert isinstance(cc_session_id, str)
            # tier-2 does NOT register a weakref.finalize -- decoupling tier-2
            # from transport GC is the entire point.
            assert cc_session_id not in agent._session_close_registrations, (
                "tier-2 must not register a finalizer post idle-TTL landing; "
                f"finalizers present: {sorted(map(str, agent._session_close_registrations))!r}"
            )
            # the int-keyed legacy slot must NOT have been touched
            assert not any(isinstance(k, int) for k in agent._session_close_registrations), (
                f"unexpected int-keyed finalizer registered alongside str key: {sorted(map(str, agent._session_close_registrations))!r}"
            )
            # no missing-header warning was emitted
            assert agent._warned_missing_forwarded_session_keys == {}
        finally:
            _PIPE_SESSION_ID_VAR.reset(token)

    def test_header_via_request_path_yields_str_session_key(self, agent: SerenaAgent, tool: _NoOpProbeTool) -> None:
        """Case (a)+(e) alternate attribute path: header reached via
        ``mcp_ctx.request.headers`` when ``request_context`` is unavailable.
        This path is the second probe in apply_ex's header-extraction loop;
        the test confirms the fallback works and that tier-2 stamps
        last-touched (not a weakref.finalize) post idle-TTL landing.
        """
        token = _reset_pipe_var()
        try:
            cc_session_id = "cc-session-xyz-via-request-attr"
            ctx = _make_mcp_ctx(
                forwarded_header=cc_session_id,
                header_attr_path="request.headers",
            )
            tool.apply_ex(mcp_ctx=ctx, log_call=False)
            assert tool.observed_session_keys == [cc_session_id], (
                f"fallback header probe via mcp_ctx.request.headers must bind the str session key; observed: {tool.observed_session_keys!r}"
            )
            assert cc_session_id not in agent._session_close_registrations, "tier-2 must not register a transport-tied finalizer"
            assert agent._warned_missing_forwarded_session_keys == {}
        finally:
            _PIPE_SESSION_ID_VAR.reset(token)

    def test_two_distinct_headers_on_same_session_register_distinct_last_touched(self, agent: SerenaAgent, tool: _NoOpProbeTool) -> None:
        """Case (c): the multiplexer multiplexes many CC sessions onto a
        single persistent ``mcp_ctx.session``. apply_ex must derive a
        distinct session key for each X-Forwarded value seen on the same
        underlying session object, so two CC sessions never collide on one
        per-session slot.
        """
        token = _reset_pipe_var()
        try:
            shared_session = _FakeSession()
            cc_a = "cc-session-A-multiplexed"
            cc_b = "cc-session-B-multiplexed"

            ctx_a = _make_mcp_ctx(forwarded_header=cc_a, session=shared_session)
            ctx_b = _make_mcp_ctx(forwarded_header=cc_b, session=shared_session)

            tool.apply_ex(mcp_ctx=ctx_a, log_call=False)
            tool.apply_ex(mcp_ctx=ctx_b, log_call=False)

            # apply_ex bound a distinct session key for each X-Forwarded value
            assert tool.observed_session_keys == [cc_a, cc_b]
            # and neither is registered as a transport-tied finalizer
            assert cc_a not in agent._session_close_registrations
            assert cc_b not in agent._session_close_registrations
        finally:
            _PIPE_SESSION_ID_VAR.reset(token)


# --- tier 3: header absent, fall back to id(mcp_ctx.session) -------------


class _UnreadableHeaders(dict[str, str]):
    """A header map whose reads of the names given raise, as a request torn down under the call does."""

    def __init__(self, unreadable: tuple[str, ...], **headers: str) -> None:
        super().__init__(headers)
        self._unreadable = tuple(name.lower() for name in unreadable)

    def get(self, key: str, default: Any = None) -> Any:
        if key.lower() in self._unreadable:
            raise RuntimeError(f"{key} cannot be read")
        return _CaseInsensitiveHeaders(self).get(key, default)


class TestUnreadableForwardedHeaders:
    """A forwarded header that cannot be read is passed over, never failing the call."""

    def test_a_request_whose_headers_cannot_be_read_is_passed_over_for_the_next(self, tool: _NoOpProbeTool) -> None:
        token = _reset_pipe_var()
        try:
            ctx = _make_mcp_ctx(forwarded_header="cc-session-on-the-next-request", header_attr_path="request.headers")
            ctx.request_context = MagicMock()
            ctx.request_context.request.headers = _UnreadableHeaders(("x-forwarded-mcp-session-id",))

            tool.apply_ex(mcp_ctx=ctx, log_call=False)

            assert tool.observed_session_keys == ["cc-session-on-the-next-request"]
        finally:
            _PIPE_SESSION_ID_VAR.reset(token)

    def test_a_project_directory_that_cannot_be_read_leaves_the_session_keyed_on_its_forwarded_id(self, tool: _NoOpProbeTool) -> None:
        token = _reset_pipe_var()
        try:
            ctx = _make_mcp_ctx(forwarded_header=None)
            ctx.request_context.request.headers = _UnreadableHeaders(
                ("x-forwarded-project-dir",), **{"x-forwarded-mcp-session-id": "cc-session-with-no-readable-directory"}
            )

            tool.apply_ex(mcp_ctx=ctx, log_call=False)

            assert tool.observed_session_keys == ["cc-session-with-no-readable-directory"]
        finally:
            _PIPE_SESSION_ID_VAR.reset(token)


class TestClientInfo:
    """The calling client is recorded by its title, else its name and version, when it changes."""

    def test_a_calling_client_is_recorded_by_name_and_version_once_it_changes(
        self, tool: _NoOpProbeTool, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from mcp.types import Implementation

        monkeypatch.setattr(type(tool), "_last_tool_call_client_str", None)
        token = _reset_pipe_var()
        try:
            session = _FakeSession()
            session.client_params = MagicMock(clientInfo=Implementation(name="client", version="1.0"))
            ctx = _make_mcp_ctx(forwarded_header="cc-session-of-a-client", session=session)

            tool.apply_ex(mcp_ctx=ctx, log_call=False)
            recorded = tool.get_last_tool_call_client_str()
            tool.apply_ex(mcp_ctx=ctx, log_call=False)

            assert (recorded, tool.get_last_tool_call_client_str()) == ("client 1.0", "client 1.0")
        finally:
            _PIPE_SESSION_ID_VAR.reset(token)


class TestLegacyIdFallbackTier:
    """Tier-3 behaviour: legacy clients that don't go through the multiplexer
    (no ``X-Forwarded-Mcp-Session-Id``) must fall back to
    ``id(mcp_ctx.session)`` AND emit a single warning per session.
    """

    def test_header_absent_uses_id_key_and_logs_single_warning(
        self, agent: SerenaAgent, tool: _NoOpProbeTool, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Case (b): no header -> session_key == id(mcp_ctx.session), and a
        single warning is emitted. Repeated calls on the same session MUST
        NOT emit duplicate warnings; the agent's warned-key tracker
        deduplicates by ``session_key``.
        """
        token = _reset_pipe_var()
        try:
            shared_session = _FakeSession()
            connection = Connection.__new__(Connection)
            connection.exit_stack = contextlib.AsyncExitStack()
            shared_session._connection = connection  # type: ignore[attr-defined]
            ctx = _make_mcp_ctx(forwarded_header=None, session=shared_session)
            expected_key = id(connection)

            with caplog.at_level(logging.WARNING, logger="serena.agent"):
                tool.apply_ex(mcp_ctx=ctx, log_call=False)
                tool.apply_ex(mcp_ctx=ctx, log_call=False)
                tool.apply_ex(mcp_ctx=ctx, log_call=False)

            # session_key was the id(), tracked in the warning set
            assert expected_key in agent._warned_missing_forwarded_session_keys, (
                f"expected id({shared_session!r})={expected_key} in warned-key set; got {agent._warned_missing_forwarded_session_keys!r}"
            )
            assert expected_key in agent._session_close_registrations, (
                "the id() session_key must have its eviction registered on the connection's close"
            )

            # exactly ONE warning emitted across the three calls
            warning_msgs = [
                r.getMessage() for r in caplog.records if r.levelno == logging.WARNING and "X-Forwarded-Mcp-Session-Id" in r.getMessage()
            ]
            assert len(warning_msgs) == 1, (
                f"expected exactly one missing-header warning across 3 apply_ex calls on the same session; "
                f"got {len(warning_msgs)}: {warning_msgs!r}"
            )
        finally:
            _PIPE_SESSION_ID_VAR.reset(token)

    def test_the_missing_header_warning_is_emitted_off_the_event_loop(
        self, agent: SerenaAgent, tool: _NoOpProbeTool, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A call awaited on the server's event loop emits the missing-header warning on a thread other than the loop's,
        so the loop serves other requests while the log's handlers write it.
        """
        token = _reset_pipe_var()
        try:
            ctx = _legacy_mcp_ctx()

            async def call_on_the_loop() -> int:
                await tool.apply_ex_async(mcp_ctx=ctx, log_call=False)
                return threading.get_ident()

            with caplog.at_level(logging.WARNING, logger="serena.agent"):
                loop_thread = asyncio.run(call_on_the_loop())

            warnings = [r for r in caplog.records if r.levelno == logging.WARNING and "X-Forwarded-Mcp-Session-Id" in r.getMessage()]
            assert len(warnings) == 1
            assert warnings[0].thread != loop_thread
        finally:
            _PIPE_SESSION_ID_VAR.reset(token)

    def test_per_request_sessions_of_one_connection_share_the_connections_key(self, agent: SerenaAgent, tool: _NoOpProbeTool) -> None:
        """The mcp 2.2.0 SDK builds a session per request around the client's connection: the calls of one MCP session reach one
        session key, the connection's, with its eviction registered once on the connection's close, and not a key per request.
        """
        token = _reset_pipe_var()
        try:
            connection = Connection.__new__(Connection)
            connection.exit_stack = contextlib.AsyncExitStack()
            sessions = [_FakeSession(), _FakeSession()]
            for session in sessions:
                session._connection = connection  # type: ignore[attr-defined]
                tool.apply_ex(mcp_ctx=_make_mcp_ctx(forwarded_header=None, session=session), log_call=False)

            assert tool.observed_session_keys == [id(connection), id(connection)]
            assert id(connection) in agent._session_close_registrations
            assert not any(id(session) in agent._session_close_registrations for session in sessions)
        finally:
            _PIPE_SESSION_ID_VAR.reset(token)


# --- tier 1: pipe transport wins over header -----------------------------


class TestPipeSessionIdPrecedence:
    """Tier-1 behaviour: ``_PIPE_SESSION_ID_VAR`` is the highest-precedence
    source of ``session_key``. When set, the X-Forwarded header MUST be
    ignored and no missing-header warning may be emitted (pipe is its own
    valid tier, not the legacy fallback).
    """

    def test_pipe_var_set_ignores_forwarded_header_and_skips_finalizer(self, agent: SerenaAgent, tool: _NoOpProbeTool) -> None:
        """Case (d): pipe wins. Even if the multiplexer happens to also set
        the X-Forwarded header on a request whose context already carries a
        pipe-asserted project_root, apply_ex must use the pipe value as
        session_key and skip the mcp_ctx finalizer registration (pipe
        eviction is driven by socket disconnect, not GC).
        """
        pipe_project_root = "/tmp/test-project-root-as-session-id"
        header_value = "cc-session-should-be-ignored"
        ctx = _make_mcp_ctx(forwarded_header=header_value)

        token = _PIPE_SESSION_ID_VAR.set(pipe_project_root)
        try:
            tool.apply_ex(mcp_ctx=ctx, log_call=False)

            # neither the header value nor the id() ended up as a session_key:
            # the pipe value won, and the pipe tier does NOT register an mcp_ctx
            # finalizer (eviction is socket-disconnect driven for the pipe path).
            assert header_value not in agent._session_close_registrations, (
                f"header value should be ignored when pipe var is set; "
                f"got finalizers keyed at: {sorted(map(str, agent._session_close_registrations))!r}"
            )
            assert id(ctx.session) not in agent._session_close_registrations, (
                "pipe tier must NOT fall through to id(mcp_ctx.session) finalizer registration"
            )
            # and no missing-header warning was emitted -- the pipe is valid tier 1, not legacy
            assert agent._warned_missing_forwarded_session_keys == {}
        finally:
            _PIPE_SESSION_ID_VAR.reset(token)


# --- active-project self-heal (t2): a stranded session re-activates from the ---
# --- multiplexer-forwarded X-Forwarded-Project-Dir header instead of erroring ---


class _RequiresProjectTool(Tool):
    """A Tool that DOES require an active project, so Tool.apply_ex's no-project
    gate fires when no project is bound. ``apply`` returns a sentinel that is
    only reached once a project is active -- either pre-bound or established by
    the self-heal re-activation.
    """

    RAN = "REQUIRES-PROJECT-TOOL-RAN"

    def apply(self) -> str:
        return self.RAN


class TestActiveProjectSelfHeal:
    """When a session's per-session active-project slot is empty,
    :meth:`Tool.apply_ex` has exactly two outcomes and neither is a guess:

      1. the session has a record of explicitly activating a project (the
         in-memory map, or the durable store when a restart wiped it) --
         restore THAT root, or fail loud;
      2. no record at all -- FAIL.

    Outcome 2 used to activate the multiplexer-forwarded
    ``X-Forwarded-Project-Dir`` instead, which is convenient right up until a
    caller who meant to work in a worktree is silently bound to the main
    checkout. That branch is deleted; the forwarded cwd survives only as a
    suggestion in the error text, which the caller may pass deliberately.
    """

    @staticmethod
    def _requires_project_tool(agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch) -> "_RequiresProjectTool":
        t = _RequiresProjectTool(agent)
        monkeypatch.setattr(t, "is_active", lambda: True)
        monkeypatch.setattr(agent, "record_tool_usage", lambda *a, **kw: None)
        return t

    def test_missing_slot_with_forwarded_root_fails_and_never_binds_it(self, agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch) -> None:
        """No record + ``X-Forwarded-Project-Dir`` present -> apply_ex FAILS and
        activates nothing. Serena does not pick a project root on the caller's
        behalf; the forwarded cwd is offered in the error, not bound.

        This test asserted the opposite until 2026-08-06. Auto-binding the
        forwarded root is what silently moved sessions onto the main checkout.
        """
        token = _reset_pipe_var()
        try:
            tool = self._requires_project_tool(agent, monkeypatch)
            cc_session_id = "cc-session-no-record"
            forwarded_root = "/tmp/serena-forwarded-root"
            activated_with: list[str] = []

            def fake_activate(root: str, **kwargs: Any) -> bool:
                activated_with.append(root)
                agent._active_project = MagicMock(name="should-never-be-bound")
                return True

            monkeypatch.setattr(agent, "activate_project_from_path_or_name", fake_activate)

            ctx = _make_mcp_ctx(
                forwarded_header=cc_session_id,
                header_attr_path="request_context.request.headers",
            )
            ctx.request_context.request.headers["x-forwarded-project-dir"] = forwarded_root

            result = tool.apply_ex(mcp_ctx=ctx, log_call=False)

            assert activated_with == [], (
                f"a session with no activation record must NOT be bound to the forwarded cwd; observed activations: {activated_with!r}"
            )
            assert "No active project" in result, f"the caller must be told, not silently rebound; got: {result!r}"
            assert forwarded_root in result, "the forwarded cwd should still be offered as a suggestion the caller can pass deliberately"
            assert agent._active_projects_by_session.get(cc_session_id) is None
            assert agent._legacy_active_project is None
        finally:
            _PIPE_SESSION_ID_VAR.reset(token)

    def test_missing_slot_without_forwarded_root_still_errors(self, agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch) -> None:
        """Missing slot + NO ``X-Forwarded-Project-Dir`` -> the genuine
        'No active project' error still fires and no activation is attempted.
        """
        token = _reset_pipe_var()
        try:
            tool = self._requires_project_tool(agent, monkeypatch)
            activated_with: list[str] = []
            monkeypatch.setattr(
                agent,
                "activate_project_from_path_or_name",
                lambda root, **kw: activated_with.append(root),
            )

            ctx = _make_mcp_ctx(
                forwarded_header="cc-session-no-root",
                header_attr_path="request_context.request.headers",
            )
            # deliberately leave x-forwarded-project-dir unset

            result = tool.apply_ex(mcp_ctx=ctx, log_call=False)

            assert "No active project" in result, f"without a forwarded root the no-project error must fire; got: {result!r}"
            assert activated_with == [], "no self-heal activation may be attempted when no project root was forwarded"
        finally:
            _PIPE_SESSION_ID_VAR.reset(token)

    def test_two_distinct_sessions_restore_without_cross_binding(
        self, agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Two concurrent CC sessions multiplexed onto one transport session, each with its own DURABLE activation record,
        restore into their OWN per-session slots -- never cross-binding one session's project onto the other.

        Re-based off the deleted forwarded-root path on 2026-08-06; the property under test (no cross-binding across a
        shared transport session) is unchanged, only the route into the restore branch is.
        """
        token = _reset_pipe_var()
        try:
            tool = self._requires_project_tool(agent, monkeypatch)
            cc_a, cc_b = "cc-session-A-heal", "cc-session-B-heal"
            # roots that exist, as a read of the store removes a record whose root is gone
            root_a, root_b = str(tmp_path / "proj-A"), str(tmp_path / "proj-B")
            os.makedirs(root_a)
            os.makedirs(root_b)
            proj_a = MagicMock(name="project-A")
            proj_b = MagicMock(name="project-B")
            by_root = {root_a: proj_a, root_b: proj_b}

            agent._explicit_project_root_store = ExplicitProjectRootStore(str(tmp_path / "roots"))
            agent._explicit_project_root_store.set(cc_a, root_a)
            agent._explicit_project_root_store.set(cc_b, root_b)

            def fake_activate(root: str, **kwargs: Any) -> bool:
                agent._active_project = by_root[root]
                return True

            monkeypatch.setattr(agent, "activate_project_from_path_or_name", fake_activate)

            shared_session = _FakeSession()
            ctx_a = _make_mcp_ctx(forwarded_header=cc_a, session=shared_session)
            ctx_b = _make_mcp_ctx(forwarded_header=cc_b, session=shared_session)

            assert tool.apply_ex(mcp_ctx=ctx_a, log_call=False) == _RequiresProjectTool.RAN
            assert tool.apply_ex(mcp_ctx=ctx_b, log_call=False) == _RequiresProjectTool.RAN

            # each session bound its OWN project; no cross-binding
            assert agent._active_projects_by_session.get(cc_a) is proj_a
            assert agent._active_projects_by_session.get(cc_b) is proj_b
        finally:
            _PIPE_SESSION_ID_VAR.reset(token)

    # --- explicit-root restore vs. silent forwarded rebind (bug-bin cluster 1) ---
    # A session that EXPLICITLY activated project W and then lost its per-session
    # slot must be restored to W, never silently rebound to the multiplexer-
    # forwarded origin cwd O. The forwarded self-reclaim survives only for sessions
    # with NO explicit record (genuinely stranded / never-activated).

    def test_missing_slot_restores_explicit_root_not_forwarded(self, agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch) -> None:
        """Explicit root W recorded + slot emptied + forwarded root O (≠ W) ->
        apply_ex restores W and never activates O. This is the mis-root
        guarantee: an explicitly-activated session is never silently switched to
        the forwarded cwd.
        """
        token = _reset_pipe_var()
        try:
            tool = self._requires_project_tool(agent, monkeypatch)
            cc_session_id = "cc-session-explicit-restore"
            explicit_root = "/tmp/serena-explicit-W"  # what the session chose
            forwarded_root = "/tmp/serena-forwarded-O"  # the origin cwd the mux forwards
            healed_project = MagicMock(name="restored-W")
            activated_with: list[str] = []

            def fake_activate(root: str, **kwargs: Any) -> bool:
                activated_with.append(root)
                agent._active_project = healed_project
                return True

            monkeypatch.setattr(agent, "activate_project_from_path_or_name", fake_activate)

            # seed the explicit-activation record (as a real activate_project would),
            # then strand the session: no per-session active-project slot.
            agent._explicit_project_roots_by_session[cc_session_id] = explicit_root

            ctx = _make_mcp_ctx(
                forwarded_header=cc_session_id,
                header_attr_path="request_context.request.headers",
            )
            ctx.request_context.request.headers["x-forwarded-project-dir"] = forwarded_root

            result = tool.apply_ex(mcp_ctx=ctx, log_call=False)

            assert activated_with == [explicit_root], (
                "self-heal must restore the session's explicitly-activated root, not the "
                f"forwarded origin; observed activations: {activated_with!r}"
            )
            assert forwarded_root not in activated_with, (
                "an explicitly-activated session must NEVER be silently rebound to the forwarded root"
            )
            assert result == _RequiresProjectTool.RAN
            assert agent._active_projects_by_session.get(cc_session_id) is healed_project
        finally:
            _PIPE_SESSION_ID_VAR.reset(token)

    def test_missing_slot_explicit_restore_failure_fails_loud_not_forwarded(
        self, agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Explicit root recorded but its restore raises -> apply_ex FAILS LOUD
        (returns an error naming the project) and must NOT fall back to
        activating the forwarded origin. Silent substitution is the defect.
        """
        token = _reset_pipe_var()
        try:
            tool = self._requires_project_tool(agent, monkeypatch)
            cc_session_id = "cc-session-restore-fails"
            explicit_root = "/tmp/serena-explicit-gone"
            forwarded_root = "/tmp/serena-forwarded-O"
            activated_with: list[str] = []

            def fake_activate(root: str, **kwargs: Any) -> bool:
                activated_with.append(root)
                raise RuntimeError(f"cannot activate {root}")

            monkeypatch.setattr(agent, "activate_project_from_path_or_name", fake_activate)
            agent._explicit_project_roots_by_session[cc_session_id] = explicit_root

            ctx = _make_mcp_ctx(
                forwarded_header=cc_session_id,
                header_attr_path="request_context.request.headers",
            )
            ctx.request_context.request.headers["x-forwarded-project-dir"] = forwarded_root

            result = tool.apply_ex(mcp_ctx=ctx, log_call=False)

            assert result != _RequiresProjectTool.RAN, "the tool must NOT run when restore failed"
            assert "Error" in result and explicit_root in result, (
                f"a fail-loud error naming the un-restorable project is required; got: {result!r}"
            )
            assert activated_with == [explicit_root], (
                "exactly one activation attempt (the explicit-root restore) may occur; the "
                f"forwarded origin must NOT be attempted. observed: {activated_with!r}"
            )
            assert forwarded_root not in activated_with
        finally:
            _PIPE_SESSION_ID_VAR.reset(token)

    def test_session_bound_activation_records_explicit_root(
        self, agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A session-bound activation records its root in
        ``_explicit_project_roots_by_session`` so a later self-heal can restore
        exactly that project. ``record_explicit=False`` (used by the self-heal
        restore) must NOT write a record.

        The activation also writes the durable store, so this test binds its own
        store under ``tmp_path``. Before the store existed the same call touched
        only an in-memory dict; once it landed, an un-redirected run of this test
        wrote ``{"cc-session-record": "/tmp/serena-recorded-root"}`` into a real
        ``~/.serena``. ``_isolate_explicit_project_root_store`` in conftest is the
        blanket guard; the explicit binding here keeps the assertions below
        readable about which store they are reading.
        """
        # neutralise the background language-server launch; we exercise only the
        # per-session bookkeeping of _activate_project.
        monkeypatch.setattr(agent, "issue_task", lambda *a, **kw: None)
        store_path = str(tmp_path / "session_project_roots")
        agent._explicit_project_root_store = ExplicitProjectRootStore(store_path)

        # a root that exists, as a read of the store removes a record whose root is gone
        recorded_root = str(tmp_path / "serena-recorded-root")
        os.makedirs(recorded_root)
        _activate_as_session(agent, "cc-session-record", _double_project(recorded_root, "recorded"), record_explicit=True)
        assert agent._explicit_project_roots_by_session.get("cc-session-record") == recorded_root, (
            "a session-bound activation must record its explicit root for later self-heal"
        )
        assert ExplicitProjectRootStore(store_path).get("cc-session-record") == recorded_root, (
            "the same activation must reach the durable store, read back through a fresh instance"
        )

        _activate_as_session(agent, "cc-session-norecord", _double_project("/tmp/serena-heal-root", "heal"), record_explicit=False)
        assert "cc-session-norecord" not in agent._explicit_project_roots_by_session, (
            "record_explicit=False (the self-heal restore) must NOT record"
        )
        assert ExplicitProjectRootStore(store_path).get("cc-session-norecord") is None, (
            "record_explicit=False must not reach the durable store either"
        )


class TestExplicitRootSurvivesDaemonRestart:
    """bug://serena/agent/session/activation/persistence.

    ``_explicit_project_roots_by_session`` is the only evidence that a session
    chose a project, and it used to live purely in process memory. A daemon
    restart wiped it, which made a session that had explicitly activated a
    worktree indistinguishable from one that never activated anything -- so the
    self-heal in :meth:`Tool.apply_ex` skipped the restore branch entirely and
    the session was silently rebound to the multiplexer-forwarded origin cwd
    (the user's main checkout). These tests pin the durable record that closes
    that gap: the restart is simulated with a genuinely second
    :class:`SerenaAgent` over the same on-disk store, because an assertion made
    against the same agent instance would pass even if nothing reached the disk.
    """

    @staticmethod
    def _fresh_agent() -> SerenaAgent:
        return SerenaAgent(serena_config=SerenaConfig(gui_log_window=False, web_dashboard=False))

    def test_restarted_daemon_restores_the_explicit_root_not_the_forwarded_one(
        self, agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """THE regression. Session activates W, the daemon restarts, the session's
        next call arrives with ``X-Forwarded-Project-Dir`` = O (its CC cwd, the
        main checkout). The restarted daemon must restore W and never touch O.
        """
        store_path = str(tmp_path / "session_project_roots")
        cc_session_id = "cc-session-across-restart"
        # a root that exists, as a read of the store removes a record whose root is gone
        explicit_root = str(tmp_path / "serena-explicit-W")
        os.makedirs(explicit_root)
        forwarded_root = "/tmp/serena-forwarded-O"

        # --- before the restart -------------------------------------------
        agent._explicit_project_root_store = ExplicitProjectRootStore(store_path)
        monkeypatch.setattr(agent, "issue_task", lambda *a, **kw: None)
        _activate_as_session(agent, cc_session_id, _double_project(explicit_root, "W"))

        assert ExplicitProjectRootStore(store_path).get(cc_session_id) == explicit_root, (
            "the explicit activation must reach the disk; nothing downstream can survive a restart otherwise"
        )

        # --- the restart: a genuinely new agent, empty maps, same store ----
        restarted = self._fresh_agent()
        try:
            restarted._explicit_project_root_store = ExplicitProjectRootStore(store_path)
            assert restarted._explicit_project_roots_by_session == {}, (
                "a restarted daemon starts with no in-memory record; that is the condition under test"
            )

            tool = TestActiveProjectSelfHeal._requires_project_tool(restarted, monkeypatch)
            activated_with: list[str] = []
            healed_project = MagicMock(name="restored-W")

            def fake_activate(root: str, **kwargs: Any) -> bool:
                activated_with.append(root)
                restarted._active_project = healed_project
                return True

            monkeypatch.setattr(restarted, "activate_project_from_path_or_name", fake_activate)

            token = _reset_pipe_var()
            try:
                ctx = _make_mcp_ctx(
                    forwarded_header=cc_session_id,
                    header_attr_path="request_context.request.headers",
                )
                ctx.request_context.request.headers["x-forwarded-project-dir"] = forwarded_root
                result = tool.apply_ex(mcp_ctx=ctx, log_call=False)
            finally:
                _PIPE_SESSION_ID_VAR.reset(token)

            assert activated_with == [explicit_root], (
                "after a daemon restart the session must be restored to the root it explicitly "
                f"activated, not rebound to the forwarded origin; observed activations: {activated_with!r}"
            )
            assert forwarded_root not in activated_with, "a restart must never silently switch a session to the Claude Code client's cwd"
            assert result == _RequiresProjectTool.RAN
            assert restarted._active_projects_by_session.get(cc_session_id) is healed_project
        finally:
            restarted.on_shutdown(timeout=0.5)

    def test_shutdown_preserves_the_durable_record(self, tmp_path: Path) -> None:
        """Shutdown is precisely the event the record exists to survive, so
        ``on_shutdown`` must clear the in-memory map and leave the store alone.
        """
        store_path = str(tmp_path / "session_project_roots")
        agent = self._fresh_agent()
        agent._explicit_project_root_store = ExplicitProjectRootStore(store_path)
        kept_root = str(tmp_path / "serena-kept")
        os.makedirs(kept_root)
        agent._explicit_project_root_store.set("cc-session-shutdown", kept_root)

        agent.on_shutdown(timeout=0.5)

        assert agent._explicit_project_roots_by_session == {}
        assert ExplicitProjectRootStore(store_path).get("cc-session-shutdown") == kept_root, (
            "on_shutdown must not delete the durable record; doing so restores the pre-fix behaviour"
        )

    def test_evicting_a_session_drops_its_durable_record(self, agent: SerenaAgent, tmp_path: Path) -> None:
        """An evicted session is genuinely gone. Leaving its record behind would
        let a future session reusing the key inherit this one's project.
        """
        store_path = str(tmp_path / "session_project_roots")
        agent._explicit_project_root_store = ExplicitProjectRootStore(store_path)
        evicted_root = str(tmp_path / "serena-evicted")
        os.makedirs(evicted_root)
        agent._explicit_project_root_store.set("cc-session-evict", evicted_root)

        agent._session_owner("cc-session-evict")
        agent._evict_session_state("cc-session-evict")

        assert ExplicitProjectRootStore(store_path).get("cc-session-evict") is None
        assert os.listdir(store_path) == []

    def test_evicting_a_pipe_session_drops_its_durable_record(self, agent: SerenaAgent, tmp_path: Path) -> None:
        store_path = str(tmp_path / "session_project_roots")
        agent._explicit_project_root_store = ExplicitProjectRootStore(store_path)
        pipe_root = str(tmp_path / "serena-pipe-root")
        os.makedirs(pipe_root)
        agent._explicit_project_root_store.set(pipe_root, pipe_root)

        agent._session_owner(pipe_root)
        agent.evict_pipe_session(pipe_root)

        assert ExplicitProjectRootStore(store_path).get(pipe_root) is None
        assert os.listdir(store_path) == []

    def test_record_explicit_false_writes_no_durable_record(
        self, agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """The self-heal restore itself passes ``record_explicit=False``. It must
        not write, or the store would accumulate roots nobody explicitly chose.
        """
        store_path = str(tmp_path / "session_project_roots")
        agent._explicit_project_root_store = ExplicitProjectRootStore(store_path)
        monkeypatch.setattr(agent, "issue_task", lambda *a, **kw: None)

        _activate_as_session(
            agent,
            "cc-session-norecord",
            _double_project("/tmp/serena-heal-root", "heal"),
            record_explicit=False,
        )

        assert ExplicitProjectRootStore(store_path).get("cc-session-norecord") is None


class TestSessionKeyOverStreamableHttp:
    """A tool call carried by a real streamable-HTTP request reaches the session key :meth:`Tool._issue_call` computes."""

    _HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}

    def test_a_call_carrying_the_session_identifier_reaches_its_session_key(
        self, tool: _NoOpProbeTool, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from mcp.server.mcpserver.server import MCPServer
        from starlette.testclient import TestClient

        from serena.mcp import SerenaMCPFactory
        from serena.tools.tools_base import SESSION_ID_ARGUMENT

        # the MCP tool is built from the apply method's docstring, which the probe leaves out
        monkeypatch.setattr(type(tool).apply, "__doc__", "Records the session key the call is bound to.", raising=False)
        server = MCPServer(name="test")
        server._tool_manager._tools[tool.get_name()] = SerenaMCPFactory.make_mcp_tool(tool)
        with TestClient(server.streamable_http_app(), base_url="http://127.0.0.1:8000") as client:
            initialize = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}
            response = client.post(
                "/mcp", json={"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": initialize}, headers=self._HEADERS
            )
            assert response.status_code == 200, response.text
            headers = {**self._HEADERS, "Mcp-Session-Id": response.headers["mcp-session-id"], "X-Forwarded-Mcp-Session-Id": "cc-forwarded"}
            client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=headers)
            call = {"name": tool.get_name(), "arguments": {SESSION_ID_ARGUMENT: "claude-session"}}
            response = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}, headers=headers)
            assert response.status_code == 200, response.text

        assert tool.observed_session_keys == ["session/claude-session"]


class _CursorPlantingTool(Tool):
    """A tool that needs an active project and starts a structural cursor on the key ``key`` of its project's ``data.json``."""

    def apply(self, cursor_id: str) -> str:
        from unittest.mock import patch

        def miss(*args: object, **kwargs: object) -> None:
            raise ValueError("no language-server symbol")

        # no language server knows the symbol, so the cursor falls through to the JSON structural backend
        with patch("serena.cursor.LanguageServerSymbolRetriever") as retriever_cls:
            retriever_cls.return_value.find_unique.side_effect = miss
            self.agent.get_cursor_manager().start_cursor("key", relative_path="data.json", cursor_id=cursor_id)
        return "planted"


class _CursorFindingTool(Tool):
    """A tool that needs an active project and answers whether its session's cursor manager holds a cursor id."""

    def apply(self, cursor_id: str) -> str:
        self.agent.get_cursor_manager().get_cursor(cursor_id)
        return "found"


class TestSessionContinuityAcrossForwardedIds:
    """pg://serena/session/continuity: a call carrying a session identifier keeps its session's state whatever
    forwarded session id it arrives under.
    """

    @staticmethod
    def _call(tool: Tool, monkeypatch: pytest.MonkeyPatch, forwarded: str, **arguments: str) -> str:
        """
        :param tool: the tool to call
        :param monkeypatch: the test's monkeypatch fixture
        :param forwarded: the forwarded session id the call arrives under
        :param arguments: the call's arguments, the reserved session and agent identifiers among them
        :return: the call's answer
        """
        monkeypatch.setattr(tool, "is_active", lambda: True)
        return tool.apply_ex(mcp_ctx=_make_mcp_ctx(forwarded_header=forwarded), log_call=False, **arguments)

    def _activate(self, agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch, forwarded: str, root: Path, **ids: str) -> None:
        """Activates a stand-in project rooted at ``root`` for the caller ``ids`` names, under ``forwarded``."""
        from test.serena.test_session_project_binding import _Gate, _GatedActivationTool, _project_at

        (root / "data.json").write_text('{"key": 1}\n')
        project = _project_at(root, root.name)
        project.read_file.side_effect = lambda relative_path: (root / relative_path).read_text()
        activation = _GatedActivationTool(agent, project, _Gate.open())
        assert self._call(activation, monkeypatch, forwarded, **ids) == "activated"

    def test_a_cursor_of_a_session_is_found_under_its_next_forwarded_id(
        self, agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        session = {"_serena_session_id": "S"}
        self._activate(agent, monkeypatch, "F1", tmp_path, **session)
        assert self._call(_CursorPlantingTool(agent), monkeypatch, "F1", cursor_id="k", **session) == "planted"

        answer = self._call(_CursorFindingTool(agent), monkeypatch, "F2", cursor_id="k", **session)

        assert answer == "found", f"session S's cursor was not found under its next forwarded id: {answer!r}"

    def test_a_project_a_session_activated_is_its_active_project_under_its_next_forwarded_id(
        self, agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        session = {"_serena_session_id": "S"}
        self._activate(agent, monkeypatch, "F1", tmp_path, **session)

        answer = self._call(_RequiresProjectTool(agent), monkeypatch, "F2", **session)

        assert answer == _RequiresProjectTool.RAN, f"session S had no active project under its next forwarded id: {answer!r}"

    def test_two_sessions_under_one_forwarded_id_keep_separate_cursors(
        self, agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        root_1, root_2 = tmp_path / "P1", tmp_path / "P2"
        root_1.mkdir()
        root_2.mkdir()
        self._activate(agent, monkeypatch, "F1", root_1, _serena_session_id="S1")
        self._activate(agent, monkeypatch, "F1", root_2, _serena_session_id="S2")
        self._call(_CursorPlantingTool(agent), monkeypatch, "F1", cursor_id="k", _serena_session_id="S1")

        answer = self._call(_CursorFindingTool(agent), monkeypatch, "F1", cursor_id="k", _serena_session_id="S2")

        assert "No cursor with id 'k'" in answer, f"session S2 found session S1's cursor: {answer!r}"
        from test.serena.test_session_project_binding import _RelativeWriteTool

        written = self._call(_RelativeWriteTool(agent), monkeypatch, "F1", relative_path="out.txt", _serena_session_id="S2")
        assert written == str(root_2), f"session S2's write ran against {written!r}"
        assert not (root_1 / "out.txt").exists(), "session S2's write landed under session S1's project"

    def test_two_agents_of_one_session_keep_separate_cursors(
        self, agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        root_1, root_2 = tmp_path / "P1", tmp_path / "P2"
        root_1.mkdir()
        root_2.mkdir()
        self._activate(agent, monkeypatch, "F1", root_1, _serena_session_id="S", _serena_agent_id="A1")
        self._activate(agent, monkeypatch, "F1", root_2, _serena_session_id="S", _serena_agent_id="A2")
        self._call(_CursorPlantingTool(agent), monkeypatch, "F1", cursor_id="k", _serena_session_id="S", _serena_agent_id="A1")

        answer = self._call(_CursorFindingTool(agent), monkeypatch, "F2", cursor_id="k", _serena_session_id="S", _serena_agent_id="A2")

        assert "No cursor with id 'k'" in answer, f"agent A2 found agent A1's cursor: {answer!r}"
        from test.serena.test_session_project_binding import _RelativeWriteTool

        written = self._call(
            _RelativeWriteTool(agent), monkeypatch, "F2", relative_path="out.txt", _serena_session_id="S", _serena_agent_id="A2"
        )
        assert written == str(root_2), f"agent A2's write ran against {written!r}"
        assert not (root_1 / "out.txt").exists(), "agent A2's write landed under agent A1's project"


class TestExecutorLabelInTheLog:
    """the executor a call runs on is labelled in the log by the caller's session and agent ids"""

    @pytest.mark.parametrize(
        ("caller_ids", "label"),
        [
            ({"_serena_session_id": "S1234567-rest"}, "S1234567"),
            ({"_serena_session_id": "S1234567-rest", "_serena_agent_id": "A7654321-rest"}, "S1234567/A7654321"),
            ({}, "forwarde"),
        ],
    )
    def test_a_call_runs_on_an_executor_named_by_its_callers_ids(
        self, tool: _NoOpProbeTool, caplog: pytest.LogCaptureFixture, caller_ids: dict[str, str], label: str
    ) -> None:
        token = _reset_pipe_var()
        try:
            with caplog.at_level(logging.INFO, logger="serena.task_executor"):
                tool.apply_ex(mcp_ctx=_make_mcp_ctx(forwarded_header="forwarded-session-1"), log_call=False, **caller_ids)
        finally:
            _PIPE_SESSION_ID_VAR.reset(token)

        starts = [record.threadName for record in caplog.records if "Starting execution of" in record.getMessage()]
        assert starts == [f"SerenaAgentTaskExecutor[{label}]"], f"the call of {caller_ids!r} started on {starts!r}"


class _WaitsForSessionBTool(Tool, ToolMarkerDoesNotRequireActiveProject):
    """A tool whose call of session ``cc-session-a`` returns once a call of any other session has run."""

    def __init__(self, agent: SerenaAgent) -> None:
        super().__init__(agent)
        self.other_session_ran = threading.Event()

    def apply(self) -> str:
        if _SESSION_KEY_VAR.get(None) == "cc-session-a":
            return "OK" if self.other_session_ran.wait(timeout=5.0) else "the other session's call never ran"
        self.other_session_ran.set()
        return "OK"


def _hold_owner_starts(monkeypatch: pytest.MonkeyPatch) -> tuple[threading.Event, list[bool]]:
    """
    Holds the construction of every owner until the returned event is set.

    :return: the event, and for each owner constructed, whether its wait ended with the event set
    """
    owner_may_start = threading.Event()
    waits_ended: list[bool] = []
    owner_init = SerialExecutor.__init__

    def slow_init(owner: SerialExecutor, name: str, *args: Any, **kwargs: Any) -> None:
        waits_ended.append(owner_may_start.wait(timeout=2.0))
        owner_init(owner, name, *args, **kwargs)

    monkeypatch.setattr(SerialExecutor, "__init__", slow_init)
    return owner_may_start, waits_ended


class TestEventLoopOnlyAwaits:
    """
    decision://serena/lock_removal/event_loop_only_awaits: a call awaited on the server's event loop constructs no owner and
    starts no thread on the loop's thread; its session key is derived and its task issued on the loop's default executor,
    which the issue leaves as soon as the task is issued.
    """

    @pytest.mark.parametrize("forwarded_header", [None, "cc-session-a"])
    def test_the_loop_serves_other_work_while_a_calls_session_owner_is_slow_to_start(
        self, tool: _NoOpProbeTool, monkeypatch: pytest.MonkeyPatch, forwarded_header: str | None
    ) -> None:
        """A call of a new session whose owner is slow to start leaves the loop free: other work on the loop runs, and is
        what lets the owner start.
        """
        owner_may_start, waits_ended_by_the_loop = _hold_owner_starts(monkeypatch)
        ctx = _legacy_mcp_ctx() if forwarded_header is None else _make_mcp_ctx(forwarded_header=forwarded_header)

        async def call_beside_other_work() -> str:
            call = asyncio.create_task(tool.apply_ex_async(mcp_ctx=ctx, log_call=False))
            # other work the loop serves while the call's session owner waits to start; it then lets the owner start
            await asyncio.sleep(0.05)
            owner_may_start.set()
            return await call

        token = _reset_pipe_var()
        try:
            assert asyncio.run(call_beside_other_work()) == "OK"
        finally:
            _PIPE_SESSION_ID_VAR.reset(token)
        assert waits_ended_by_the_loop and all(waits_ended_by_the_loop)

    def test_a_calls_issue_leaves_the_default_executor_before_its_task_ends(
        self, agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With a default executor of one thread, a call that ends only once another session's call has run returns: the
        first call's issue does not hold the executor's thread while its task runs.
        """
        tool = _WaitsForSessionBTool(agent)
        monkeypatch.setattr(tool, "is_active", lambda: True)
        monkeypatch.setattr(agent, "record_tool_usage", lambda *a, **kw: None)

        async def two_calls_on_the_loop() -> list[str]:
            asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=1))
            first = asyncio.create_task(tool.apply_ex_async(mcp_ctx=_make_mcp_ctx(forwarded_header="cc-session-a"), log_call=False))
            second = asyncio.create_task(tool.apply_ex_async(mcp_ctx=_make_mcp_ctx(forwarded_header="cc-session-b"), log_call=False))
            return list(await asyncio.gather(first, second))

        token = _reset_pipe_var()
        try:
            assert asyncio.run(two_calls_on_the_loop()) == ["OK", "OK"]
        finally:
            _PIPE_SESSION_ID_VAR.reset(token)

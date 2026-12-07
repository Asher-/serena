"""
Concurrent streamable-HTTP stress test for the Serena MCP server.

Verifies the be2ecc7f fix holds under N concurrent clients with active Swift
cursors:

* tool registration is one-shot in ``create_mcp_server``,
* ``server_lifespan`` is a no-op (no per-SSE-disconnect agent teardown),
* ``agent.on_shutdown`` runs only at process exit (atexit).

Concretely asserts:

1. Only **one** ``sourcekit-lsp`` process spawns for the project, regardless
   of how many concurrent HTTP clients open cursors against it (the
   ``LanguageServerManager._language_servers`` cache must deduplicate
   across sessions in the shared agent).
2. Forcing one client to disconnect mid-operation does not break the
   surviving clients (the 48025c7d regression — "No active project" plus
   15-min hangs — must not return).

Targets eight concurrent clients to mirror the user's actual Claude Code
load (~8 sessions × Swift projects).
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shlex
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, BinaryIO
from unittest import mock

import httpx2
import pytest
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from serena.call_journal import daemon_owner
from solidlsp.ls_config import LanguageServerId
from solidlsp.util import supervise
from solidlsp.util.supervise.service import SERVICE
from test.conftest import _project_root_stating_its_language, language_tests_enabled

pytestmark = pytest.mark.swift


# parameters of the concurrent stress run
CLIENT_COUNT = 8
SERVER_BIND_TIMEOUT_SECONDS = 30.0
END_TO_END_TIMEOUT_SECONDS = 180.0  # sourcekit-lsp index time + 8 client cursor_overview calls


# ---------------------------------------------------------------------------
# Helpers — process bookkeeping + free-port discovery
# ---------------------------------------------------------------------------


def _find_free_port() -> int:
    """ask the OS for a free localhost TCP port and release it immediately."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _executable_name(fields: dict[str, Any]) -> str:
    """The name of the executable a supervise record runs: the first word of the command a shell record runs."""
    arguments = fields["args"]
    if len(arguments) == 3 and arguments[1] == "-c":
        arguments = shlex.split(arguments[2])
    return Path(arguments[0]).name


def _project_sourcekit_processes(repository_path: Path, port: int) -> list[dict[str, Any]]:
    """The records of the live sourcekit-lsp processes running in ``repository_path`` that the server on ``port`` started.

    The server records each process it starts, with its working directory, under the owner ``daemon_owner(port)`` in
    the restart root it inherits from this process, so the count reads the server's own records and walks no host
    processes.
    """
    with mock.patch.object(supervise, "OWNER", daemon_owner(port)):
        records = supervise.records()
    target = repository_path.resolve()
    found: list[dict[str, Any]] = []
    for record in records:
        with contextlib.suppress(FileNotFoundError):  # a record discarded once its outcome was consumed is no process
            fields = SERVICE.show(record.path)
            in_repository = _executable_name(fields) == "sourcekit-lsp" and Path(fields["dir"]).resolve() == target
            if in_repository and supervise.alive(fields["pid"], fields["start"]):
                found.append(fields)
    return found


def _wait_for_http_server(port: int, process: subprocess.Popen, log_file: Path, timeout_seconds: float) -> None:
    """Poll the listening socket until the HTTP server is accepting connections, for at most ``timeout_seconds``.

    A server that ends before it binds fails the wait at once. Either failure names the end of the server's log, since a
    server the fixture terminates at the deadline ends without a traceback, its log stopping at the step it had reached.
    """
    deadline = time.monotonic() + timeout_seconds
    last_error: Exception | None = None
    while time.monotonic() < deadline and process.poll() is None:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1.0):
                return
        except OSError as error:
            last_error = error
            time.sleep(0.2)

    # the failure, with the last lines of the server's log
    log_tail = "\n".join(log_file.read_text(encoding="utf-8", errors="replace").splitlines()[-20:])
    if process.poll() is not None:
        raise RuntimeError(f"server exited with {process.returncode} before binding to 127.0.0.1:{port}; its log ends:\n{log_tail}")
    raise TimeoutError(f"server did not bind to 127.0.0.1:{port} within {timeout_seconds} s: {last_error!r}; its log ends:\n{log_tail}")


def _start_server(repository_path: Path, port: int, log_handle: BinaryIO) -> subprocess.Popen:
    """Start ``serena start-mcp-server`` in streamable-http mode on the project, its output going to ``log_handle``."""
    options = {"--project": str(repository_path), "--transport": "streamable-http", "--host": "127.0.0.1", "--port": str(port)}
    options |= {"--log-level": "INFO", "--enable-web-dashboard": "false", "--enable-gui-log-window": "false"}
    command = ["uv", "run", "serena", "start-mcp-server", *(part for option in options.items() for part in option)]
    project_root = Path(__file__).resolve().parents[2]
    environment = {**os.environ, "PYTHONUNBUFFERED": "1"}
    return subprocess.Popen(command, cwd=str(project_root), stdout=log_handle, stderr=subprocess.STDOUT, env=environment)


def _stop_server(process: subprocess.Popen, grace_seconds: float = 10.0) -> None:
    """End the server, killing it if it has not ended ``grace_seconds`` after it was asked to."""
    # SIGINT ends the server through KeyboardInterrupt (uv run passes it on to serena, as
    # test_the_started_server_serves_streamable_http_on_the_port_and_logs_to_the_handle shows), so its atexit handler
    # runs agent.on_shutdown(), which stops the LSP child; uvicorn re-raises SIGTERM with its default action, which skips
    # atexit (bug://serena/mcp/http/sigterm/atexit/teardown/skipped)
    with contextlib.suppress(ProcessLookupError):
        process.send_signal(signal.SIGINT)
    try:
        process.wait(timeout=grace_seconds)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


# ---------------------------------------------------------------------------
# Fixture — spawn ``serena start-mcp-server`` in streamable-http mode
# ---------------------------------------------------------------------------


@pytest.fixture
def serena_http_server(tmp_path: Path) -> Iterator[dict[str, Any]]:
    """start a fresh Serena MCP server in streamable-http mode for the Swift test repo.

    Uses the same CLI invocation Asher will run from ``launchd`` once shared
    Serena is shipped, so the test exercises the production code path rather
    than an in-process shortcut.
    """
    if not language_tests_enabled(LanguageServerId.SWIFT):
        pytest.skip("Swift tests not enabled (xcrun toolchain unavailable)")

    repository_path = Path(_project_root_stating_its_language(LanguageServerId.SWIFT))
    port = _find_free_port()
    log_file = tmp_path / "serena-mcp.log"

    log_handle = log_file.open("wb")
    process = _start_server(repository_path, port, log_handle)
    try:
        # bring up the HTTP listener before yielding control to the test
        _wait_for_http_server(port, process, log_file, SERVER_BIND_TIMEOUT_SECONDS)
        yield {"port": port, "repository_path": repository_path, "log_file": log_file, "process": process}
    finally:
        _stop_server(process)
        log_handle.close()


# ---------------------------------------------------------------------------
# Async client workers
# ---------------------------------------------------------------------------


async def _run_overview(url: str, label: str) -> str:
    """open one streamable-HTTP session, run ``cursor_overview`` against the Swift fixture.

    cursor_overview drives the language server's symbol retriever, which forces
    the LSP child to spawn (or reuses the cached one). If the per-session
    lifespan teardown ever returns, the second client through this path will
    fail with "No active project" rather than reach the assert.
    """
    async with (
        httpx2.AsyncClient(timeout=httpx2.Timeout(60.0, read=120.0)) as http_client,
        streamable_http_client(url, http_client=http_client) as (read, write),
    ):
        async with ClientSession(read, write) as session:
            await session.initialize()
            result = await session.call_tool(
                "cursor_overview",
                {
                    "relative_path": "src/main.swift",
                    "because": (
                        f"concurrent SSE stress test client {label} verifying "
                        "the shared SerenaAgent serves multiple HTTP clients "
                        "against a single sourcekit-lsp child"
                    ),
                },
            )
            if result.is_error:
                raise AssertionError(f"client {label} got tool error: {result.content!r}")
            return f"{label}:ok"


async def _run_overview_then_disconnect_midflight(url: str, label: str) -> str:
    """drive ``cursor_overview`` to completion then drop the connection ungracefully.

    Cancellation propagates through the streamable-HTTP context manager; the
    server's ``server_lifespan`` finally-block runs (logs "MCP session closed").
    Pre-be2ecc7f, that finally-block called ``agent.on_shutdown`` and broke
    every other concurrent session.
    """
    sleep_secs = 0.10  # land the cancellation after initialize, before completion
    try:
        async with (
            httpx2.AsyncClient(timeout=httpx2.Timeout(60.0, read=120.0)) as http_client,
            streamable_http_client(url, http_client=http_client) as (read, write),
        ):
            async with ClientSession(read, write) as session:
                await session.initialize()
                # fire the call but cancel ourselves before it returns
                tool_task = asyncio.create_task(
                    session.call_tool(
                        "cursor_overview",
                        {
                            "relative_path": "src/main.swift",
                            "because": (
                                f"client {label} disconnects mid-operation to verify "
                                "the be2ecc7f fix prevents per-session teardown of agent state"
                            ),
                        },
                    )
                )
                await asyncio.sleep(sleep_secs)
                tool_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, BaseException):
                    await tool_task
                # raising here forces the streamable-HTTP context manager to exit
                # via an exception path, simulating an ungraceful client disconnect
                raise asyncio.CancelledError()
    except asyncio.CancelledError:
        return f"{label}:disconnected"


# ---------------------------------------------------------------------------
# Test body
# ---------------------------------------------------------------------------


def _run_concurrent_workload(url: str) -> tuple[list[str], list[BaseException]]:
    """drive 8 concurrent clients (1 disconnects mid-flight, 7 run to completion)."""

    async def driver() -> tuple[list[str], list[BaseException]]:
        survivors = [
            asyncio.create_task(_run_overview(url, f"c{index}"))
            for index in range(CLIENT_COUNT - 1)
        ]
        # start the dropper last so it is most likely to land its cancellation
        # while the LSP is still busy answering the survivors' overviews
        dropper = asyncio.create_task(
            _run_overview_then_disconnect_midflight(url, "drop")
        )
        all_tasks = [dropper, *survivors]
        results = await asyncio.gather(*all_tasks, return_exceptions=True)
        ok_results = [result for result in results if isinstance(result, str)]
        errors = [result for result in results if isinstance(result, BaseException)]
        return ok_results, errors

    return asyncio.run(asyncio.wait_for(driver(), timeout=END_TO_END_TIMEOUT_SECONDS))


def _assert_clients_survived(ok_results: list[str], errors: list[BaseException], log_file: Path) -> None:
    """Assert that the 7 survivors completed, the dropper disconnected, and nothing raised."""
    # Survivors (7 clients) all finished cleanly
    completed_survivors = sorted(result for result in ok_results if result.endswith(":ok"))
    expected_survivors = sorted(f"c{index}:ok" for index in range(CLIENT_COUNT - 1))
    assert completed_survivors == expected_survivors, (
        "surviving clients did not all complete successfully after the "
        f"mid-flight disconnect — be2ecc7f regression suspected.\n"
        f"  got: {completed_survivors!r}\n"
        f"  errors: {errors!r}\n"
        f"  server log: {log_file}"
    )
    assert "drop:disconnected" in ok_results, (
        f"dropper client did not surface as disconnected; results: {ok_results!r}"
    )
    assert not errors, (
        f"unexpected exceptions from concurrent workload: {errors!r}\n"
        f"server log: {log_file}"
    )


def _assert_one_sourcekit_lsp(repository_path: Path, port: int, log_file: Path) -> None:
    """Assert that exactly one sourcekit-lsp runs for the project."""
    # IRONCLAD: only ONE sourcekit-lsp child for this project
    processes = _project_sourcekit_processes(repository_path, port)
    process_ids = [fields["pid"] for fields in processes]
    command_lines = [" ".join(fields["args"]) for fields in processes]
    assert len(processes) == 1, (
        f"expected exactly 1 sourcekit-lsp process for {repository_path}; found {len(processes)}.\n"
        f"  process ids: {process_ids}\n"
        f"  command lines: {command_lines}\n"
        f"  server log: {log_file}\n"
        "Multiple LSPs imply LanguageServerManager._language_servers does not "
        "deduplicate across concurrent HTTP sessions — shared-Serena rollout is "
        "blocked until this is fixed."
    )


def test_concurrent_sse_clients_share_one_swift_lsp(
    serena_http_server: dict[str, Any],
) -> None:
    """8 HTTP clients share one sourcekit-lsp; mid-flight disconnect does not break others.

    This is the verification gate for the shared-Serena rollout: until this
    test is green, swapping the Claude Code MCP config from stdio to
    streamable-http would re-introduce the "No active project" / 15-min-hang
    failure mode previously observed.
    """
    port = serena_http_server["port"]
    repository_path: Path = serena_http_server["repository_path"]
    log_file: Path = serena_http_server["log_file"]
    url = f"http://127.0.0.1:{port}/mcp"

    ok_results, errors = _run_concurrent_workload(url)

    _assert_clients_survived(ok_results, errors, log_file)
    _assert_one_sourcekit_lsp(repository_path, port, log_file)


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-xvs"]))

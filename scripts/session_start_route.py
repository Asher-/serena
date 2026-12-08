# SPDX-License-Identifier: GPL-3.0-or-later

"""
Serves a real agent's /sessions/start route for the brain's SessionStart hook harness
(hooks/test-signal-serena-session-start.sh, row I1).

Usage: ``python scripts/session_start_route.py <fifo> <claude_session_id> <root>``. The agent runs under the caller's
``SERENA_HOME``, holds an explicit-activation record of ``root`` for the session, writes its listening port to
``fifo``, and then writes ``ended`` to ``fifo`` once the exit of the session's registered Claude Code process has
ended the session and removed that record.
"""

import socket
import sys

import uvicorn
from mcp.server.mcpserver import MCPServer

from serena.agent import SerenaAgent
from serena.config.serena_config import SerenaConfig
from serena.mcp import SessionStartRoute


class SessionStartRouteServer:
    """
    A real agent serving its /sessions/start route on a loopback port, which announces on a FIFO its port and the end of
    one Claude Code session.
    """

    def __init__(self, fifo: str, claude_session_id: str, root: str) -> None:
        """
        :param fifo: the FIFO the port and then ``ended`` are written to
        :param claude_session_id: the session whose end is announced
        :param root: the project root of the session's explicit-activation record
        """
        self._fifo = fifo
        self._key = f"session/{claude_session_id}"
        self._agent = SerenaAgent(serena_config=SerenaConfig(gui_log_window=False, web_dashboard=False))
        self._store = self._agent._explicit_project_root_store
        self._store.set(self._key, root)

        # the end of a session, followed by the announcement once it has removed the record
        processes = self._agent._claude_session_processes
        end_session = processes._end_session

        def end_and_announce(ended_session_id: str) -> None:
            end_session(ended_session_id)
            if self._store.get(self._key) is None:
                self._announce("ended")

        processes._end_session = end_and_announce

    def serve(self) -> None:
        """Serves the route until the process is killed, having announced its port."""
        server = MCPServer(name="Serena")
        SessionStartRoute(self._agent).register(server)
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        self._announce(str(sock.getsockname()[1]))
        uvicorn.Server(uvicorn.Config(server.streamable_http_app(), log_level="error")).run(sockets=[sock])

    def _announce(self, line: str) -> None:
        with open(self._fifo, "w") as f:
            f.write(f"{line}\n")


if __name__ == "__main__":
    SessionStartRouteServer(*sys.argv[1:4]).serve()

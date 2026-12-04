"""
Integration test over a real ELP: a read sent before ELP has begun any load waits for none, and Serena tracks no load. The
reload behaviour is covered by the scripted tests in test/solidlsp/test_content_modified_retry.py
(decision://serena/lock_removal/elp_reload_real_test_dropped_user_ruled).
"""

import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from solidlsp.language_servers.erlang_language_server import ErlangLanguageServer
from solidlsp.ls_config import LanguageServerId
from test.conftest import language_server_tests_enabled, start_ls_context

pytestmark = [
    pytest.mark.erlang,
    pytest.mark.skipif(not language_server_tests_enabled(LanguageServerId.ERLANG), reason="Erlang tests are disabled"),
]

_BUILD_INFO = {
    "apps": [{"name": "elp_load", "dir": "", "src_dirs": ["src"], "extra_src_dirs": [], "include_dirs": ["src"], "macros": {}}],
    "deps": [],
}
"""ELP's static project description; ELP loads a project with a build_info.json at its root without rebar3"""

_ELP_TOML = '[build_info]\nfile = "build_info.json"\n'
"""ELP's project config, naming the static project description"""


def _write_project(root: Path) -> None:
    """Writes a static ELP project, described by build_info.json, so that ELP loads it without rebar3 or the network."""
    (root / "build_info.json").write_text(json.dumps(_BUILD_INFO))
    (root / ".elp.toml").write_text(_ELP_TOML)
    src = root / "src"
    src.mkdir()
    (src / "elp_load.app.src").write_text('{application, elp_load, [{vsn, "1"}, {applications, [kernel, stdlib]}]}.\n')
    (src / "hello.erl").write_text("-module(hello).\n-export([greet/1]).\n\ngreet(Name) ->\n    {hello, Name}.\n")


_READ_DEADLINE = 30.0
"""the test's own bound on a read that would otherwise wait with no end, so that such a wait is seen as a failure"""


def test_a_read_before_elp_has_loaded_anything_waits_for_no_load(tmp_path: Path) -> None:
    """ELP loads nothing until a file is opened; a read before then is answered at once, with whatever ELP answers."""
    _write_project(tmp_path)
    outcome: list[object] = []
    with start_ls_context(LanguageServerId.ERLANG, repo_path=str(tmp_path)) as language_server:
        assert isinstance(language_server, ErlangLanguageServer)

        def read() -> None:
            started = time.process_time()
            try:
                outcome.append(language_server.request_workspace_symbol("greet"))
            except Exception as e:  # ELP's answer, whatever it is
                outcome.append(e)
            outcome.append(time.process_time() - started)

        reader = threading.Thread(target=read, daemon=True)
        wall = time.monotonic()
        reader.start()
        reader.join(timeout=_READ_DEADLINE)
        assert not reader.is_alive(), f"a read before any file was opened waited {_READ_DEADLINE} s for a load ELP never began"
        assert time.monotonic() - wall < 1.0, "the read before any load was not answered promptly"
        assert language_server._elp_load is None
    assert outcome[-1] < 1.0, f"the read used {outcome[-1]} s of its own CPU"


class _FirstLoadRead:
    """A read sent as ELP first says it loads, and the order in which the read was answered and ELP said Running."""

    def __init__(self, language_server: ErlangLanguageServer) -> None:
        self.language_server = language_server
        self.order: list[str] = []
        """'running' as ELP says Running, 'answered' as the read returns"""
        self.load_at_send: object = None
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.sent = threading.Event()
        language_server.server.on_any_notification(self._observe)

    def _observe(self, method: str, params: Any) -> None:
        status = params.get("status") if method == "elp/status" else None
        if status == "Loading" and not self.sent.is_set():
            self.load_at_send = self.language_server._elp_load
            self.reader.start()  # sent while the load the first didOpen began is pending
            self.sent.set()
        elif status == "Running":
            self.order.append("running")

    def _read(self) -> None:
        try:
            self.language_server.request_workspace_symbol("greet")
        finally:
            self.order.append("answered")


def test_a_read_sent_while_elps_first_load_is_pending_is_answered_only_after_elp_runs(tmp_path: Path) -> None:
    """The first didOpen begins Serena's first load; a read sent as ELP says Loading is answered only once ELP says Running."""
    _write_project(tmp_path)
    with start_ls_context(LanguageServerId.ERLANG, repo_path=str(tmp_path)) as language_server:
        assert isinstance(language_server, ErlangLanguageServer)
        read = _FirstLoadRead(language_server)
        with language_server.open_file("src/hello.erl"):
            assert read.sent.wait(timeout=_READ_DEADLINE), "ELP never said it was loading after the first didOpen"
            read.reader.join(timeout=_READ_DEADLINE)
            assert not read.reader.is_alive(), "the read sent during the first load was never answered"
            load_after = language_server._elp_load
    assert read.load_at_send == ("serena/elp-load", 0), f"the read was not sent while the first load was pending: {read.load_at_send}"
    assert read.order[:2] == ["running", "answered"], f"the read was answered before ELP ran: {read.order}"
    assert load_after is None, "the first load did not end as ELP ran"

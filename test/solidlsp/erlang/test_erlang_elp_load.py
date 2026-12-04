"""
Integration tests over a real ELP: the load of ELP's that Serena tracks begins as ELP loads and ends as it runs, a reload
begins a load of its own, a read ELP answers with ContentModified during the reload is resent only once ELP runs again, and a
read sent before ELP has begun any load waits for none.
"""

import json
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from solidlsp.language_servers.erlang_language_server import ErlangLanguageServer
from solidlsp.ls_config import LanguageServerId
from solidlsp.ls_process import Request
from solidlsp.lsp_protocol_handler.lsp_types import LSPErrorCodes
from solidlsp.lsp_protocol_handler.server import LSPError
from test.conftest import language_server_tests_enabled, start_ls_context

pytestmark = [
    pytest.mark.erlang,
    pytest.mark.skipif(not language_server_tests_enabled(LanguageServerId.ERLANG), reason="Erlang tests are disabled"),
]

_MODULE_COUNT = 3000
"""the modules of the project, enough that ELP's reload of its source files outlasts a read's round trip"""


def _build_info(macros: dict[str, str]) -> dict[str, Any]:
    """:return: ELP's static project description; ELP loads a project with a build_info.json at its root without rebar3"""
    app = {"name": "elp_load", "dir": "", "src_dirs": ["src"], "extra_src_dirs": [], "include_dirs": ["src"], "macros": macros}
    return {"apps": [app], "deps": []}


_ELP_TOML = '[build_info]\nfile = "build_info.json"\n'
"""ELP's project config, naming the static project description; a change of it makes ELP reload the project"""


def _write_project(root: Path) -> None:
    """Writes a static ELP project, described by build_info.json, so that ELP loads it without rebar3 or the network."""
    (root / "build_info.json").write_text(json.dumps(_build_info(macros={})))
    (root / ".elp.toml").write_text(_ELP_TOML)
    src = root / "src"
    src.mkdir()
    (src / "elp_load.app.src").write_text('{application, elp_load, [{vsn, "1"}, {applications, [kernel, stdlib]}]}.\n')
    (src / "hello.erl").write_text("-module(hello).\n-export([greet/1]).\n\ngreet(Name) ->\n    {hello, Name}.\n")
    for i in range(_MODULE_COUNT):
        (src / f"m{i}.erl").write_text(f"-module(m{i}).\n-export([f/0]).\n\nf() ->\n    {i}.\n")


def _wait_until(condition: Callable[[], bool], timeout: float) -> bool:
    expired = threading.Event()
    deadline = threading.Timer(timeout, expired.set)
    deadline.start()
    try:
        while not expired.is_set():
            if condition():
                return True
            expired.wait(0.05)
        return condition()
    finally:
        deadline.cancel()


def _nudge(server: Any) -> bool:
    """Sends ELP a message that changes nothing, upon which ELP acts on a change it has read; always False"""
    server.notify.did_change_watched_files({"changes": []})
    return False


_RELOADS = 5
"""the reloads tried until a read sent as ELP says it loads again reaches ELP before ELP runs again"""


class _Reload:
    """One reload of ELP's, and the read sent as ELP says it loads again."""

    def __init__(self, server: Any, hover_uri: str) -> None:
        self.began = threading.Event()
        self.ran_again = threading.Event()
        self.outcome: list[object] = []
        params = {"textDocument": {"uri": hover_uri}, "position": {"line": 3, "character": 0}}

        def read() -> None:
            try:
                self.outcome.append(server.send_request("textDocument/hover", params))
            except Exception as e:  # kept for the assertion
                self.outcome.append(e)

        self.reader = threading.Thread(target=read)


class _ReloadRun:
    """A real ELP over a written project, what the client heard from it and sent it, and the reloads triggered on it."""

    def __init__(self, root: Path, language_server: ErlangLanguageServer) -> None:
        self.root = root
        self.language_server = language_server
        self.server = language_server.server
        self.hover_uri = (root / "src" / "hello.erl").as_uri()
        self.events: list[tuple[Any, ...]] = []
        """what the client heard from ELP and sent it, in the order seen; appended to by the reader and the reads"""
        self.reloads: list[_Reload] = []
        """the reloads triggered after ELP's first load, the last of them in progress"""
        self.server.on_any_notification(self._observe)
        self._send_once = self.server._send_request_once
        self.server._send_request_once = self._send_and_record  # type: ignore[method-assign]

    def _observe(self, method: str, params: Any) -> None:
        # an observer runs on the reader before the handlers that begin and end ELP's load
        if method == "$/progress" and params.get("value", {}).get("kind") == "begin":
            self.events.append(("progress", params["value"].get("title")))
        if method == "elp/status":
            self.events.append(("status", params.get("status"), self.language_server._elp_load))
            self._follow_reload(params.get("status"))

    def _follow_reload(self, status: str | None) -> None:
        reload = self.reloads[-1] if self.reloads else None
        if reload is None:
            return
        if status == "Loading" and not reload.began.is_set():
            reload.began.set()
            self.events.append(("reload", len(self.reloads)))
            reload.reader.start()  # sent as ELP says it loads again
        elif status == "Running" and reload.began.is_set():
            reload.ran_again.set()

    def _send_and_record(self, method: str, params: dict | None = None) -> Request.Result:
        if method != "textDocument/hover":
            return self._send_once(method, params)
        self.events.append(("sent",))
        result = self._send_once(method, params)
        content_modified = isinstance(result.error, LSPError) and result.error.code == LSPErrorCodes.ContentModified
        self.events.append(("answered", "ContentModified" if content_modified else ("error" if result.is_error() else "result")))
        return result

    def await_first_load(self) -> None:
        """Awaits the end of the load the first didOpen began, ending as ELP runs."""
        first_load_ended = lambda: any(e[:2] == ("status", "Running") for e in self.events) and self.language_server._elp_load is None
        assert _wait_until(first_load_ended, timeout=120), "the first load of ELP's never ended"
        assert ("status", "Loading", ("serena/elp-load", 0)) in self.events, "the first didOpen did not begin the first load"

    def reload_until_a_read_meets_it(self) -> None:
        """
        Triggers reloads until a read sent as ELP says it loads again is answered ContentModified. A change of the project's
        config makes ELP reload as it handles a message after it has read the change, so the change is followed by messages that
        change nothing until ELP reloads; ELP may run again before the read reaches it, and the reload is then tried again.
        """
        while len(self.reloads) < _RELOADS:
            assert _wait_until(lambda: not self.server._work_in_progress, timeout=120), "ELP's work after its load never ended"
            reload = self._trigger_reload()
            assert _wait_until(lambda began=reload.began: _nudge(self.server) or began.wait(0.5), timeout=60), (
                f"ELP did not reload: {self.events}"
            )
            assert reload.ran_again.wait(timeout=120), "ELP did not run again after its reload"
            reload.reader.join(timeout=60)
            assert not reload.reader.is_alive(), "the read during the reload was never answered"
            if ("answered", "ContentModified") in self.reload_events():
                return

    def _trigger_reload(self) -> "_Reload":
        reload = _Reload(self.server, self.hover_uri)
        self.reloads.append(reload)
        (self.root / "build_info.json").write_text(json.dumps(_build_info(macros={"RELOAD": str(len(self.reloads))})))
        config = self.root / ".elp.toml"
        config.write_text(_ELP_TOML + f"# changed {len(self.reloads)}\n")
        self.server.notify.did_change_watched_files({"changes": [{"uri": config.as_uri(), "type": 2}]})
        return reload

    def reload_events(self) -> list[tuple[Any, ...]]:
        """:return: the events from the start of the last reload on"""
        return self.events[self.events.index(("reload", len(self.reloads))) :]

    def assert_read_resent_only_after_running(self) -> None:
        """Asserts the last reload's read was answered ContentModified, then resent only after ELP ran again, and answered."""
        reload, reload_events = self.reloads[-1], self.reload_events()
        answered = [e for e in reload_events if e[0] == "answered"]
        assert answered[0] == ("answered", "ContentModified"), f"ELP ran again before any of {_RELOADS} reads reached it: {self.events}"
        assert len(reload.outcome) == 1 and not isinstance(reload.outcome[0], Exception), f"the read failed: {reload.outcome}"
        assert answered[-1] == ("answered", "result"), reload_events
        # the first load was ("serena/elp-load", 0); the reload began a load of its own, in flight until ELP ran again
        sent = [i for i, e in enumerate(reload_events) if e[0] == "sent"]
        running = next(i for i, e in enumerate(reload_events) if e[:2] == ("status", "Running"))
        assert reload_events[running][2] == ("serena/elp-load", len(self.reloads)), reload_events
        assert sent[1:] and all(i > running for i in sent[1:]), f"the read was resent before ELP ran again: {reload_events}"


def test_a_read_during_elps_reload_is_resent_only_once_elp_runs_again(tmp_path: Path) -> None:
    _write_project(tmp_path)
    with start_ls_context(LanguageServerId.ERLANG, repo_path=str(tmp_path)) as language_server:
        assert isinstance(language_server, ErlangLanguageServer)
        run = _ReloadRun(tmp_path, language_server)
        # ELP loads the project as a file is first opened: the first didOpen begins the first load, which ends as ELP runs
        assert language_server._elp_load is None, "the start began a load ELP has not begun"
        with language_server.open_file("src/hello.erl"):
            run.await_first_load()
            run.reload_until_a_read_meets_it()
            load_after_reload = language_server._elp_load

    run.assert_read_resent_only_after_running()
    assert load_after_reload is None, "the reload's load did not end as ELP ran again"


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

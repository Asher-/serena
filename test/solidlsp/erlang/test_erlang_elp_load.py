"""
Integration test over a real ELP: the load of ELP's that Serena tracks begins as ELP loads and ends as it runs, a reload
begins a load of its own, and a read ELP answers with ContentModified during the reload is resent only once ELP runs again.
"""

import threading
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


def _write_project(root: Path) -> None:
    """Writes a rebar3 project without dependencies, so that ELP loads it without the network."""
    (root / "rebar.config").write_text("{erl_opts, [debug_info]}.\n")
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


def test_a_read_during_elps_reload_is_resent_only_once_elp_runs_again(tmp_path: Path) -> None:
    _write_project(tmp_path)
    events: list[tuple[Any, ...]] = []
    """what the client heard from ELP and sent it, in the order seen; appended to by the reader and the read"""
    ran = threading.Event()
    """set once ELP has run after its first load"""
    reloading = threading.Event()
    ran_again = threading.Event()
    read_outcome: list[object] = []
    hover_uri = (tmp_path / "src" / "hello.erl").as_uri()

    with start_ls_context(LanguageServerId.ERLANG, repo_path=str(tmp_path)) as language_server:
        assert isinstance(language_server, ErlangLanguageServer)
        server = language_server.server

        def read() -> None:
            try:
                params = {"textDocument": {"uri": hover_uri}, "position": {"line": 3, "character": 0}}
                read_outcome.append(server.send_request("textDocument/hover", params))
            except Exception as e:  # kept for the assertion
                read_outcome.append(e)

        reader = threading.Thread(target=read)

        def observe(method: str, params: Any) -> None:
            # an observer runs on the reader before the handlers that begin and end ELP's load
            if method == "$/progress" and params.get("value", {}).get("kind") == "begin":
                events.append(("progress", params["value"].get("title")))
            if method != "elp/status":
                return
            status = params.get("status")
            events.append(("status", status, language_server._elp_load))
            if status == "Loading" and ran.is_set() and not reloading.is_set():
                reloading.set()
                events.append(("reload",))
                reader.start()  # sent as ELP says it loads again
            elif status == "Running" and reloading.is_set():
                ran_again.set()

        server.on_any_notification(observe)
        send_once = server._send_request_once

        def send_and_record(method: str, params: dict | None = None) -> Request.Result:
            if method != "textDocument/hover":
                return send_once(method, params)
            events.append(("sent",))
            result = send_once(method, params)
            content_modified = isinstance(result.error, LSPError) and result.error.code == LSPErrorCodes.ContentModified
            events.append(("answered", "ContentModified" if content_modified else ("error" if result.is_error() else "result")))
            return result

        server._send_request_once = send_and_record  # type: ignore[method-assign]

        # Serena began a load at start; ELP loads the project as a file is first opened, and the load ends as ELP runs
        assert language_server._elp_load == ("serena/elp-load", 0)
        with language_server.open_file("src/hello.erl"):
            assert _wait_until(lambda: language_server._elp_load is None, timeout=120), "the first load of ELP's never ended"
            assert any(e[:2] == ("status", "Running") for e in events)
            ran.set()

            # a change of the project's config makes ELP reload. ELP reloads as it handles a message after it has read the changed
            # config, so the change is followed by messages that change nothing until ELP reloads
            assert _wait_until(lambda: not server._work_in_progress, timeout=120), "ELP's work after its load never ended"
            config = tmp_path / "rebar.config"
            config.write_text(config.read_text() + "%% changed\n")
            server.notify.did_change_watched_files({"changes": [{"uri": config.as_uri(), "type": 2}]})
            assert _wait_until(lambda: _nudge(server) or reloading.wait(0.5), timeout=60), f"ELP did not reload: {events}"
            assert ran_again.wait(timeout=120), "ELP did not run again after its reload"
            reader.join(timeout=60)
            assert not reader.is_alive(), "the read during the reload was never answered"
            load_after_reload = language_server._elp_load

    assert len(read_outcome) == 1 and not isinstance(read_outcome[0], Exception), f"the read failed: {read_outcome}"
    reload_events = events[events.index(("reload",)) :]
    sent = [i for i, e in enumerate(reload_events) if e[0] == "sent"]
    answered = [e for e in reload_events if e[0] == "answered"]
    assert answered[0] == ("answered", "ContentModified"), f"ELP answered the read during its reload at once: {reload_events}"
    assert answered[-1] == ("answered", "result"), reload_events
    # the reload began a load of its own, in flight until ELP ran again; the read was resent only after that
    running = next(i for i, e in enumerate(reload_events) if e[:2] == ("status", "Running"))
    assert reload_events[running][2] == ("serena/elp-load", 1), reload_events
    assert sent[1:] and all(i > running for i in sent[1:]), f"the read was resent before ELP ran again: {reload_events}"
    assert load_after_reload is None, "the reload's load did not end as ELP ran again"

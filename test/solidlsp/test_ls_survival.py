"""
A language server outlives the serena that started it and is adopted by the next
(task://daemon_restart_survival.15): the same process answers, with no second initialize and no second
didOpen, for a document opened before the kill. The server here is a small stand-in speaking LSP, so
what it received can be read from its journal.
"""

import io
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from typing import cast

import pytest

from solidlsp.ls_config import LanguageServerId
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.ls_process import ProcessLaunchInfo, StdioLanguageServer
from solidlsp.ls_survival import LanguageServerStates
from solidlsp.util import supervise
from solidlsp.util.supervise.service import SERVICE, RecordService
from test.conftest import _create_ls, get_repo_path
from test.solidlsp.util.supervise_routes.support import ROW_STATES, states_left_at_forget

pytestmark = pytest.mark.skipif(not os.environ.get(supervise.PROGRAM_ENV), reason="BRAIN_SUPERVISE names no program")

SERVER = textwrap.dedent(
    """
    import json, sys
    journal = open(sys.argv[1], "a", buffering=1)
    opened = set()
    def read():
        length = 0
        while True:
            line = sys.stdin.buffer.readline()
            if not line.strip():
                break
            if line.lower().startswith(b"content-length:"):
                length = int(line.split(b":")[1])
        return json.loads(sys.stdin.buffer.read(length))
    def answer(request_id, result):
        body = json.dumps({"jsonrpc": "2.0", "id": request_id, "result": result}).encode()
        sys.stdout.buffer.write(b"Content-Length: %d\\r\\n\\r\\n" % len(body) + body)
        sys.stdout.buffer.flush()
    while True:
        message = read()
        method = message.get("method")
        journal.write(method + "\\n")
        if method == "initialize":
            with open(sys.argv[1] + ".initialize", "w") as received:
                json.dump(message["params"], received)
            answer(message["id"], {"capabilities": {"documentSymbolProvider": True}})
        elif method == "textDocument/didOpen":
            opened.add(message["params"]["textDocument"]["uri"])
        elif method == "textDocument/didChange":
            with open(sys.argv[1] + ".versions", "a") as versions:
                versions.write(str(message["params"]["textDocument"]["version"]) + "\\n")
        elif method == "textDocument/documentSymbol":
            answer(message["id"], [{"name": "open" if message["params"]["textDocument"]["uri"] in opened else "closed"}])
        elif method == "workspace/refused":
            body = json.dumps({"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32601, "message": "refused"}}).encode()
            sys.stdout.buffer.write(b"Content-Length: %d\\r\\n\\r\\n" % len(body) + body)
            sys.stdout.buffer.flush()
        elif "id" in message:
            answer(message["id"], None)
    """
)

FIRST_INSTANCE = textwrap.dedent(
    """
    import json, logging, sys, time
    from solidlsp.ls_config import LanguageServerId
    from solidlsp.ls_process import StdioLanguageServer, ProcessLaunchInfo
    process = StdioLanguageServer(ProcessLaunchInfo(cmd=json.loads(sys.argv[1]), cwd=sys.argv[2]), LanguageServerId.PYTHON, lambda _: logging.INFO)
    process.start()
    process.send_request("initialize", {"processId": None})
    process.send_notification("initialized", {})
    process.send_notification("textDocument/didOpen", {"textDocument": {"uri": "file:///a", "version": 1, "languageId": "python", "text": "a"}})
    print(process.process.pid, process.send_request("textDocument/documentSymbol", {"textDocument": {"uri": "file:///a"}})[0]["name"], flush=True)
    time.sleep(300)
    """
)


@pytest.fixture(autouse=True)
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv(supervise.ROOT_ENV, str(tmp_path / "restart"))
    return tmp_path


def _start_and_kill_the_first_instance(tmp_path: Path, command: list[str]) -> tuple[int, str]:
    instance = subprocess.Popen(
        [sys.executable, "-c", FIRST_INSTANCE, json.dumps(command), str(tmp_path)],
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    assert instance.stdout is not None
    pid, symbol = instance.stdout.readline().split()
    os.killpg(instance.pid, signal.SIGKILL)
    instance.wait()
    return int(pid), symbol


def _stand_in_command(tmp_path: Path) -> list[str]:
    """:return: the command of the stand-in server, journalling under the directory."""
    server = tmp_path / "server.py"
    server.write_text(SERVER)
    return [sys.executable, str(server), str(tmp_path / "journal")]


def test_a_started_server_is_held_by_this_instance_through_its_spec_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # the spec names the holder as the server starts, so no hold of its row follows
    holds: list[tuple] = []
    monkeypatch.setattr(RecordService, "hold", lambda self, *asked: holds.append(asked))
    process = StdioLanguageServer(
        ProcessLaunchInfo(cmd=_stand_in_command(tmp_path), cwd=str(tmp_path)), LanguageServerId.PYTHON, lambda _: logging.INFO
    )
    process.start()
    try:
        assert process.process is not None
        named = SERVICE.show(process.process.record)
    finally:
        process.stop()

    assert (named["holder_pid"], named["holder_start"]) == (os.getpid(), supervise.own_start_time())
    assert holds == []


def test_the_next_instance_names_itself_the_holder_of_the_server_it_adopts(tmp_path: Path) -> None:
    command = _stand_in_command(tmp_path)
    pid, _ = _start_and_kill_the_first_instance(tmp_path, command)

    process = StdioLanguageServer(ProcessLaunchInfo(cmd=command, cwd=str(tmp_path)), LanguageServerId.PYTHON, lambda _: logging.INFO)
    process.start()
    try:
        assert process.process is not None and process.process.pid == pid
        held = ROW_STATES.of(process.process.record)
    finally:
        process.stop()

    assert held is not None and (held["holder_pid"], held["holder_start"]) == (os.getpid(), supervise.own_start_time())


def test_the_next_instance_adopts_the_server_with_no_second_initialize_or_did_open(tmp_path: Path) -> None:
    server = tmp_path / "server.py"
    server.write_text(SERVER)
    journal = tmp_path / "journal"
    command = [sys.executable, str(server), str(journal)]
    pid, symbol = _start_and_kill_the_first_instance(tmp_path, command)
    assert symbol == "open"

    # the next instance, knowing nothing but the command and the directory
    process = StdioLanguageServer(ProcessLaunchInfo(cmd=command, cwd=str(tmp_path)), LanguageServerId.PYTHON, lambda _: logging.INFO)
    process.start()
    assert process.process is not None and process.process.pid == pid
    assert process.send_request("initialize", {"processId": None}) == {"capabilities": {"documentSymbolProvider": True}}
    process.send_notification("initialized", {})
    process.send_notification(
        "textDocument/didOpen", {"textDocument": {"uri": "file:///a", "version": 1, "languageId": "python", "text": "a"}}
    )
    assert process.send_request("textDocument/documentSymbol", {"textDocument": {"uri": "file:///a"}}) == [{"name": "open"}]

    methods = journal.read_text().split()
    assert methods.count("initialize") == 1
    assert methods.count("initialized") == 1
    assert methods.count("textDocument/didOpen") == 1
    process.stop()
    assert list(LanguageServerStates.kind_directory().rglob("*.json")) == []


def test_a_document_changed_while_no_instance_ran_is_brought_up_to_date(tmp_path: Path) -> None:
    server = tmp_path / "server.py"
    server.write_text(SERVER)
    journal = tmp_path / "journal"
    command = [sys.executable, str(server), str(journal)]
    _start_and_kill_the_first_instance(tmp_path, command)

    process = StdioLanguageServer(ProcessLaunchInfo(cmd=command, cwd=str(tmp_path)), LanguageServerId.PYTHON, lambda _: logging.INFO)
    process.start()
    process.send_notification(
        "textDocument/didOpen", {"textDocument": {"uri": "file:///a", "version": 1, "languageId": "python", "text": "b"}}
    )
    process.send_request("textDocument/documentSymbol", {"textDocument": {"uri": "file:///a"}})
    methods = journal.read_text().split()
    assert methods.count("textDocument/didOpen") == 1
    assert methods.count("textDocument/didChange") == 1
    process.stop()


def test_a_change_after_an_adoption_counts_on_from_the_version_the_server_holds(tmp_path: Path) -> None:
    server = tmp_path / "server.py"
    server.write_text(SERVER)
    journal = tmp_path / "journal"
    command = [sys.executable, str(server), str(journal)]
    _start_and_kill_the_first_instance(tmp_path, command)

    # a client whose buffer of a document restarts its count on being opened again
    process = StdioLanguageServer(ProcessLaunchInfo(cmd=command, cwd=str(tmp_path)), LanguageServerId.PYTHON, lambda _: logging.INFO)
    process.start()
    process.send_notification(
        "textDocument/didOpen", {"textDocument": {"uri": "file:///a", "version": 0, "languageId": "python", "text": "b"}}
    )
    process.send_notification(
        "textDocument/didChange", {"textDocument": {"uri": "file:///a", "version": 1}, "contentChanges": [{"text": "c"}]}
    )
    process.send_request("textDocument/documentSymbol", {"textDocument": {"uri": "file:///a"}})

    assert Path(f"{journal}.versions").read_text().split() == ["2", "3"]
    process.stop()


def _quiet() -> bool:
    """:return: whether the one kept server's first instance has consumed everything the server has written."""
    states = list(LanguageServerStates.kind_directory().rglob("*.json"))
    if not states:
        return False
    state = json.loads(states[0].read_text())
    stdout = SERVICE.show(state["record"])["stdout"]
    return state["stdout_offset"] == Path(stdout).stat().st_size


def _await_quiet(deadline_seconds: float = 120, quiet_seconds: float = 3) -> None:
    """
    Waits until the one kept server's first instance has consumed everything the server wrote and the server has
    written nothing more for the quiet time given, on the wakeup of the server's output.
    """
    [state_file] = LanguageServerStates.kind_directory().rglob("*.json")
    record = Path(json.loads(state_file.read_text())["record"])
    stdout = Path(SERVICE.show(record)["stdout"])
    deadline = time.monotonic() + deadline_seconds
    with stdout.open("rb") as output:
        wakeup = supervise.Wakeup.watching(output.fileno(), record)
        try:
            while True:
                assert time.monotonic() < deadline, "the server never went quiet"
                size, since = stdout.stat().st_size, time.monotonic()
                wakeup.wait(quiet_seconds)
                if time.monotonic() - since >= quiet_seconds and stdout.stat().st_size == size and _quiet():
                    return
        finally:
            wakeup.close()


RUST_FIRST_INSTANCE = textwrap.dedent(
    """
    import sys, time
    from test.conftest import _create_ls
    from solidlsp.ls_config import LanguageServerId
    ls = _create_ls(LanguageServerId.RUST, repo_path=sys.argv[1])
    ls.start()
    print("STARTED", ls.server.process.pid, flush=True)
    time.sleep(300)
    """
)
"""A first instance that starts rust-analyzer on the repo its argument names, prints the server's pid and sleeps."""


def _start_a_rust_first_instance_and_kill_it_once_quiet(repo: Path) -> int:
    """:return: the pid of the rust-analyzer a first instance started on repo, the instance killed once it went quiet."""
    first = subprocess.Popen(
        [sys.executable, "-c", RUST_FIRST_INSTANCE, str(repo)],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        start_new_session=True,
    )
    assert first.stdout is not None
    pid = next(int(line.split()[1]) for line in first.stdout if line.startswith("STARTED"))

    # the kill comes once the instance has consumed all the server said, the ready signal among it
    _await_quiet()
    os.killpg(first.pid, signal.SIGKILL)
    first.wait()
    return pid


@pytest.mark.skipif(shutil.which("rust-analyzer") is None, reason="no rust-analyzer on PATH")
def test_a_server_adopted_after_it_went_quiet_starts_without_the_signal_it_gave_the_ended_instance(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(get_repo_path(LanguageServerId.RUST), repo)
    pid = _start_a_rust_first_instance_and_kill_it_once_quiet(repo)

    ls = _create_ls(LanguageServerId.RUST, repo_path=str(repo))
    starting = threading.Thread(target=ls.start, daemon=True)
    starting.start()
    starting.join(60)
    try:
        assert not starting.is_alive(), "the start of the adopted server still waits on a signal it will not get"
        server = cast(StdioLanguageServer, ls.server)
        assert server.adopted and server.process is not None and server.process.pid == pid
    finally:
        # the adopted server's instance ends with the test, its owners with it
        ls.stop()
        for record in supervise.records():
            with record:
                record.stop()


def test_no_language_server_waits_with_no_limit_on_what_an_adopted_server_will_not_say_again() -> None:
    offenders = []
    for path in (Path(__file__).parents[2] / "src" / "solidlsp" / "language_servers").rglob("*.py"):
        lines = path.read_text(encoding="utf-8").splitlines()
        for index, line in enumerate(lines):
            guarded = any("self.server.adopted" in above for above in lines[max(0, index - 2) : index])
            set_just_above = any(".set()" in above for above in lines[max(0, index - 3) : index])
            if re.fullmatch(r"\s*self\.\w+\.wait\(\)", line) and not (guarded or set_just_above):
                offenders.append(f"{path.name}:{index + 1}")
    assert offenders == []


def test_a_live_pid_sent_in_initialize_params_reaches_the_server_as_a_null_process_id(tmp_path: Path) -> None:
    server = tmp_path / "server.py"
    server.write_text(SERVER)
    journal = tmp_path / "journal"
    command = [sys.executable, str(server), str(journal)]
    process = StdioLanguageServer(ProcessLaunchInfo(cmd=command, cwd=str(tmp_path)), LanguageServerId.PYTHON, lambda _: logging.INFO)
    process.start()

    try:
        process.send_request("initialize", {"processId": os.getpid(), "rootUri": "file:///a"})

        assert json.loads(Path(f"{journal}.initialize").read_text()) == {"processId": None, "rootUri": "file:///a"}
    finally:
        process.stop()


def test_an_error_the_server_answers_with_is_raised_to_the_caller(tmp_path: Path) -> None:
    server = tmp_path / "server.py"
    server.write_text(SERVER)
    command = [sys.executable, str(server), str(tmp_path / "journal")]
    process = StdioLanguageServer(ProcessLaunchInfo(cmd=command, cwd=str(tmp_path)), LanguageServerId.PYTHON, lambda _: logging.INFO)
    process.start()

    try:
        with pytest.raises(SolidLSPException, match="workspace/refused"):
            process.send_request("workspace/refused", {})
    finally:
        process.stop()


def test_a_second_stop_finds_nothing_held_and_leaves_no_state(tmp_path: Path) -> None:
    server = tmp_path / "server.py"
    server.write_text(SERVER)
    command = [sys.executable, str(server), str(tmp_path / "journal")]
    process = StdioLanguageServer(ProcessLaunchInfo(cmd=command, cwd=str(tmp_path)), LanguageServerId.PYTHON, lambda _: logging.INFO)
    process.start()
    process.stop()

    process.stop()

    assert process.process is None
    assert list(LanguageServerStates.kind_directory().rglob("*.json")) == []


def test_ending_a_hold_leaves_a_name_another_ender_won_to_that_ender(tmp_path: Path) -> None:
    """
    A won release name is removed by the ender that won it, never by pattern: a name an ender left (it died between its
    rename and its unlink) is not removed by another owner's removal of the hold's names.
    """
    from solidlsp.ls_survival import _unlink_hold_names, release_path

    state_file = tmp_path / "state.json"
    release = release_path(state_file)
    release.touch()
    left = release.with_name(f"{release.name}.take.0123456789abcdef")
    left.touch()

    _unlink_hold_names(state_file)

    assert not release.exists()
    assert left.exists(), "a name another ender won was removed by pattern"


class _Ended:
    """A started process that has already ended, with what it wrote to its stderr."""

    def __init__(self, returncode: int | None, stderr: bytes) -> None:
        self.returncode = returncode
        self.stderr = io.BytesIO(stderr)


def test_a_server_that_ended_as_it_started_raises_naming_its_code_and_stderr_and_a_running_one_raises_nothing() -> None:
    StdioLanguageServer._raise_if_ended(cast(supervise.Popen, _Ended(None, b"")))

    with pytest.raises(RuntimeError, match="terminated immediately with code 3. Error: no project"):
        StdioLanguageServer._raise_if_ended(cast(supervise.Popen, _Ended(3, b"no project")))


def test_a_stop_removes_the_server_s_state_before_its_row_is_forgotten(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    command = _stand_in_command(tmp_path)
    states = LanguageServerStates(command, str(tmp_path))
    forgets = states_left_at_forget(monkeypatch, lambda: bool(states.paths()))
    process = StdioLanguageServer(ProcessLaunchInfo(cmd=command, cwd=str(tmp_path)), LanguageServerId.PYTHON, lambda _: logging.INFO)
    process.start()

    process.stop()

    assert forgets == [False]

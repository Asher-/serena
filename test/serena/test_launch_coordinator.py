"""
Launches of the JetBrains IDE by one launch command, asked for by several Serena processes at once, are run one after
another by one of them, the launcher, and each caller gets the outcome of its own launch.
"""

import json
import os
import queue
import shutil
import signal
import socket
import tempfile
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from serena.jetbrains import launch_coordinator, launcher
from serena.jetbrains.launcher import LaunchCommand, LauncherEndedError, LaunchError, PluginServerLaunchers
from solidlsp.util.serial_executor import SerialExecutor

_BOUND = 5.0
"""the seconds a wait lasts before its test fails; a bound on a hang, never the ordering under test"""


class _Ide(LaunchCommand):
    """
    A stand-in for a launch command, run in the launcher's process: each launch reports its start and ends once released,
    or at once where the stand-in holds none back.
    """

    def __init__(self, identity: str, held: bool = False) -> None:
        self._identity = identity
        self._held = held
        self.started: queue.SimpleQueue[str] = queue.SimpleQueue()
        # one entry per release, each ending one held launch
        self._releases: queue.SimpleQueue[None] = queue.SimpleQueue()
        self.lines: list[str] = []

    @property
    def identity(self) -> str:
        return self._identity

    def run(self, project_root: str) -> None:
        self.lines.append(f"start {project_root}")
        self.started.put(project_root)
        if self._held:
            self._releases.get(timeout=_BOUND)
        self.lines.append(f"end {project_root}")

    def release(self) -> None:
        self._releases.put(None)


class _FailingIde(_Ide):
    """A launch command that fails."""

    def run(self, project_root: str) -> None:
        raise RuntimeError("no such IDE")


@pytest.fixture(autouse=True)
def _launchers(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """:return: a directory of the test's own for the launchers, short enough for the name of a socket; they end with the test"""
    directory = Path(tempfile.mkdtemp(dir="/tmp" if os.path.isdir("/tmp") else None))
    monkeypatch.setattr(launcher, "_directory", lambda: directory)
    yield directory
    PluginServerLaunchers.end()
    shutil.rmtree(directory)


@pytest.fixture
def roots(tmp_path: Path) -> list[str]:
    """:return: the roots of two projects"""
    made = [tmp_path / "first", tmp_path / "second"]
    for root in made:
        root.mkdir()
    return [str(root) for root in made]


@pytest.fixture
def pool() -> Iterator[ThreadPoolExecutor]:
    with ThreadPoolExecutor(max_workers=4) as executor:
        yield executor


def _in_another_process(function: Callable[[], None]) -> "Callable[[], str]":
    """
    :return: a wait for the end of a forked process that runs the function, finding its launchers anew, returning what it raised or ""
    """
    read, write = os.pipe()
    pid = os.fork()
    if pid == 0:
        outcome = ""
        try:
            PluginServerLaunchers._elections = {}
            function()
        except BaseException as e:
            outcome = f"{type(e).__name__}: {e}"
        os.write(write, outcome.encode())
        os._exit(0)
    os.close(write)

    def wait() -> str:
        with os.fdopen(read, "rb") as report:
            outcome = report.read().decode()
        os.waitpid(pid, 0)
        return outcome

    return wait


def _server_of(launchers: Path) -> Path:
    """:return: the socket of the one launcher listening in the directory"""
    (path,) = launchers.glob("*.sock")
    return path


def _requested(launchers: Path, request: bytes) -> socket.socket:
    """:return: a connection that sent the launcher the request"""
    connection = socket.socket(socket.AF_UNIX)
    connection.settimeout(_BOUND)
    connection.connect(str(_server_of(launchers)))
    connection.sendall(request)
    return connection


def _answer_of(connection: socket.socket) -> str | None:
    """:return: the error the launcher answered on the connection, or None"""
    with connection:
        return json.loads(connection.makefile().readline())["error"]


def _request_for(root: str) -> bytes:
    return json.dumps({"token": "", "project_root": root}).encode() + b"\n"


def test_another_process_has_its_launch_run_by_the_launcher_and_gets_its_outcome(roots: list[str]) -> None:
    ide = _Ide("ide")
    PluginServerLaunchers.launch(ide, roots[0])

    other = _in_another_process(lambda: PluginServerLaunchers.launch(_FailingIde("ide"), roots[1]))

    assert other() == ""
    assert ide.lines == [f"{event} {root}" for root in roots for event in ("start", "end")]


def test_another_process_gets_the_failure_of_its_own_launch(roots: list[str]) -> None:
    with pytest.raises(LaunchError, match="no such IDE"):
        PluginServerLaunchers.launch(_FailingIde("ide"), roots[0])

    other = _in_another_process(lambda: PluginServerLaunchers.launch(_Ide("ide"), roots[1]))

    failure = other()
    assert failure.startswith("LaunchError: ")
    assert roots[1] in failure and "no such IDE" in failure


def test_launches_run_one_after_another_in_the_order_they_came(roots: list[str], pool: ThreadPoolExecutor, _launchers: Path) -> None:
    ide = _Ide("ide", held=True)
    first = pool.submit(PluginServerLaunchers.launch, ide, roots[0])
    assert ide.started.get(timeout=_BOUND) == roots[0]
    second = _requested(_launchers, _request_for(roots[1]))
    # answered only once the launcher has read the request before it on the same thread
    assert "malformed" in str(_answer_of(_requested(_launchers, b"no request\n")))

    assert ide.lines == [f"start {roots[0]}"]
    ide.release()
    first.result(_BOUND)
    assert ide.started.get(timeout=_BOUND) == roots[1]
    ide.release()

    assert _answer_of(second) is None
    assert ide.lines == [f"{event} {root}" for root in roots for event in ("start", "end")]


def test_a_request_for_a_project_whose_launch_is_under_way_shares_it(roots: list[str], pool: ThreadPoolExecutor, _launchers: Path) -> None:
    ide = _Ide("ide", held=True)
    first = pool.submit(PluginServerLaunchers.launch, ide, roots[0])
    assert ide.started.get(timeout=_BOUND) == roots[0]
    second = _requested(_launchers, _request_for(roots[0]))
    assert "malformed" in str(_answer_of(_requested(_launchers, b"no request\n")))

    ide.release()

    first.result(_BOUND)
    assert _answer_of(second) is None
    assert ide.lines == [f"start {roots[0]}", f"end {roots[0]}"]


def test_callers_of_one_process_share_one_launcher(roots: list[str], pool: ThreadPoolExecutor, _launchers: Path) -> None:
    ide = _Ide("ide")

    for launch in [pool.submit(PluginServerLaunchers.launch, ide, root) for root in roots * 2]:
        launch.result(_BOUND)

    assert len(list(_launchers.glob("*.sock"))) == 1
    assert {line for line in ide.lines if line.startswith("start")} == {f"start {root}" for root in roots}


def test_a_launcher_that_closes_answers_the_launches_under_way_and_runs_none_of_the_waiting_ones(
    roots: list[str], pool: ThreadPoolExecutor, _launchers: Path
) -> None:
    ide = _Ide("ide", held=True)
    first = pool.submit(PluginServerLaunchers.launch, ide, roots[0])
    assert ide.started.get(timeout=_BOUND) == roots[0]
    waiting = _requested(_launchers, _request_for(roots[1]))
    assert "malformed" in str(_answer_of(_requested(_launchers, b"no request\n")))
    (owner,) = [thread for thread in SerialExecutor.unretired() if thread.name == "JetBrainsLauncher"]

    PluginServerLaunchers.end()

    with pytest.raises(LaunchError, match="not known"):
        first.result(_BOUND)
    assert "not known" in str(_answer_of(waiting))
    assert owner not in SerialExecutor.unretired()
    assert list(_launchers.glob("*.sock")) == []

    # the launch under way ends by itself, and then the owner, without running the waiting one
    ide.release()
    ide.release()
    owner.join(_BOUND)
    assert not owner.is_alive()
    assert ide.lines == [f"start {roots[0]}", f"end {roots[0]}"]


@pytest.fixture
def ended_mid_request(roots: list[str], pool: ThreadPoolExecutor) -> tuple[BaseException | None, _Ide]:
    """:return: the failure of a call whose launcher, another process, was killed while running its launch, and the call's command"""
    started_read, started_write = os.pipe()

    class _Reporting(_Ide):
        def run(self, project_root: str) -> None:
            os.write(started_write, b"x")
            if project_root == roots[1]:
                threading.Event().wait()

    pid = os.fork()
    if pid == 0:
        PluginServerLaunchers.launch(_Reporting("ide"), roots[0])
        threading.Event().wait()
    ide = _Ide("ide")
    try:
        assert os.read(started_read, 1) == b"x"
        caller = pool.submit(PluginServerLaunchers.launch, ide, roots[1])
        assert os.read(started_read, 1) == b"x"
    finally:
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)
    return caller.exception(_BOUND), ide


def test_a_launcher_that_ends_mid_request_gives_its_caller_an_error_and_the_launch_is_not_run_again(
    ended_mid_request: tuple[BaseException | None, _Ide],
) -> None:
    failure, ide = ended_mid_request

    assert isinstance(failure, LaunchError)
    assert "not known" in str(failure)
    assert ide.lines == []


def test_a_call_after_its_launcher_ended_mid_request_finds_a_launcher_anew_in_this_process(
    roots: list[str], ended_mid_request: tuple[BaseException | None, _Ide]
) -> None:
    _, ide = ended_mid_request

    PluginServerLaunchers.launch(ide, roots[1])

    assert ide.lines == [f"start {roots[1]}", f"end {roots[1]}"]


def test_a_call_after_the_launcher_closed_finds_one_anew(roots: list[str]) -> None:
    ide = _Ide("ide")
    PluginServerLaunchers.launch(ide, roots[0])
    PluginServerLaunchers.end()
    PluginServerLaunchers.end()

    PluginServerLaunchers.launch(ide, roots[1])

    assert ide.lines == [f"{event} {root}" for root in roots for event in ("start", "end")]


def test_a_launcher_that_takes_over_from_one_that_was_killed_removes_its_socket(roots: list[str], _launchers: Path) -> None:
    launched_read, launched_write = os.pipe()
    pid = os.fork()
    if pid == 0:
        try:
            PluginServerLaunchers.launch(_Ide("ide"), roots[0])
            os.write(launched_write, b"x")
            threading.Event().wait()
        finally:
            os._exit(1)
    os.close(launched_write)
    try:
        assert os.read(launched_read, 1) == b"x"
        left_behind = _server_of(_launchers)
    finally:
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)
        os.close(launched_read)
    assert left_behind.exists()

    PluginServerLaunchers.launch(_Ide("ide"), roots[0])

    assert not left_behind.exists()
    assert _answer_of(_requested(_launchers, _request_for(roots[1]))) is None


def test_a_call_whose_claim_names_an_ended_launcher_fails_and_claims_no_more(roots: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    claims: list[str] = []

    class _Refused(launcher.ClaimFile):
        def claim(self) -> launcher.ClaimFile.Outcome:
            claims.append("claim")
            return self.Outcome(took=False, holder_tag="1-0.0")

    monkeypatch.setattr(launcher, "ClaimFile", _Refused)

    with pytest.raises(LauncherEndedError):
        PluginServerLaunchers.launch(_Ide("ide"), roots[0])

    assert claims == ["claim"]


def test_a_claim_that_raises_closes_the_listener_opened_for_it_and_the_call_fails(
    roots: list[str], monkeypatch: pytest.MonkeyPatch, _launchers: Path
) -> None:
    class _Raising(launcher.ClaimFile):
        def claim(self) -> launcher.ClaimFile.Outcome:
            raise OSError("the claim file cannot be written")

    monkeypatch.setattr(launcher, "ClaimFile", _Raising)

    with pytest.raises(LaunchError, match="cannot be written"):
        PluginServerLaunchers.launch(_Ide("ide"), roots[0])

    assert list(_launchers.glob("*.sock")) == []


@pytest.mark.parametrize("holder", ["none", "this process"])
def test_a_claim_held_by_no_other_process_fails_the_call_as_the_launcher_ending(
    roots: list[str], monkeypatch: pytest.MonkeyPatch, _launchers: Path, holder: str
) -> None:
    class _Unheld(launcher.ClaimFile):
        def claim(self) -> launcher.ClaimFile.Outcome:
            return self.Outcome(took=False, holder_tag=None if holder == "none" else launcher.ClaimFile.own_tag())

    monkeypatch.setattr(launcher, "ClaimFile", _Unheld)
    ide = _Ide("ide")

    with pytest.raises(LaunchError, match="is ending"):
        PluginServerLaunchers.launch(ide, roots[0])

    assert ide.lines == []
    assert list(_launchers.glob("*.sock")) == []


def test_a_loopback_endpoint_whose_file_cannot_be_written_closes_its_port(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[socket.socket] = []
    create_server = socket.create_server

    def kept(*args: object, **kwargs: object) -> socket.socket:
        created.append(create_server(*args, **kwargs))  # type: ignore[arg-type]
        return created[-1]

    monkeypatch.setattr(socket, "create_server", kept)
    endpoint = launcher._LoopbackEndpoint(tmp_path / "no such directory" / "launcher.json")

    with pytest.raises(FileNotFoundError):
        endpoint.listen()

    (port,) = created
    assert port.fileno() == -1, "the port was left open"


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="no Unix sockets")
def test_a_unix_endpoint_whose_socket_cannot_be_bound_closes_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[socket.socket] = []

    class _Kept(socket.socket):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)  # type: ignore[arg-type]
            created.append(self)

    monkeypatch.setattr(socket, "socket", _Kept)
    # longer than any platform's limit on the path of a Unix socket
    endpoint = launcher._UnixEndpoint(tmp_path / ("x" * 200 + ".sock"))

    with pytest.raises(OSError):
        endpoint.listen()

    (listener,) = created
    assert listener.fileno() == -1, "the socket was left open"


def test_a_peer_is_admitted_by_the_directory_alone_where_the_platform_reports_no_credentials(tmp_path: Path) -> None:
    endpoint = launcher._UnixEndpoint(tmp_path / "unused", platform="sunos5")
    one, other = socket.socketpair()
    with one, other:
        assert endpoint.admits(one, "")


def test_a_request_the_launcher_does_not_admit_is_refused(roots: list[str], monkeypatch: pytest.MonkeyPatch, _launchers: Path) -> None:
    ide = _Ide("ide")
    PluginServerLaunchers.launch(ide, roots[0])
    launched = list(ide.lines)

    assert "absolute path of a directory" in str(_answer_of(_requested(_launchers, _request_for("relative"))))
    assert "absolute path of a directory" in str(_answer_of(_requested(_launchers, _request_for("/no/such/directory"))))
    monkeypatch.setattr(launcher._UnixEndpoint, "admits", lambda *_: False)
    assert "another user" in str(_answer_of(_requested(_launchers, _request_for(roots[1]))))

    assert ide.lines == launched


def test_a_peer_of_another_user_is_not_admitted(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    endpoint = launcher._UnixEndpoint(tmp_path / "unused")
    one, other = socket.socketpair()
    with one, other:
        assert endpoint.admits(one, "")
        uid = os.getuid()
        monkeypatch.setattr(os, "getuid", lambda: uid + 1)
        assert not endpoint.admits(one, "")


def test_the_loopback_endpoint_admits_the_token_its_user_only_file_names_and_removes_the_file(tmp_path: Path) -> None:
    listening = launcher._LoopbackEndpoint(tmp_path / "launcher.json")
    connecting = launcher._LoopbackEndpoint(tmp_path / "launcher.json")
    with listening.listen() as listener, connecting.connect():
        accepted, _ = listener.accept()
        with accepted:
            assert listening.admits(accepted, connecting.token)
            assert not listening.admits(accepted, "guessed")
    if os.name == "posix":
        assert (tmp_path / "launcher.json").stat().st_mode & 0o077 == 0
    listening.close()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("served", [False, True], ids=["unserved", "served"])
def test_a_project_is_launched_only_where_no_plugin_server_serves_it(
    roots: list[str], monkeypatch: pytest.MonkeyPatch, served: bool
) -> None:
    commands: list[str] = []

    def start(command: str, **_options: object) -> SimpleNamespace:
        commands.append(command)
        return SimpleNamespace(communicate=lambda: (b"", b""), returncode=0)

    monkeypatch.setattr(launch_coordinator, "find_plugin_server", lambda project: object() if served else None)
    monkeypatch.setattr(launch_coordinator.supervise, "Popen", start)

    launch_coordinator.launch_plugin_server(SimpleNamespace(project_root=roots[0], project_name="first"), ["ide", "--wait"])

    assert len(commands) == (0 if served else 1)
    assert all(roots[0] in command for command in commands)


def _unanswered(connection: socket.socket) -> bool:
    """:return: whether the launcher closed the connection without answering it"""
    with connection:
        return connection.recv(1) == b""


def _failing_once_on_the_connections_thread(monkeypatch: pytest.MonkeyPatch, name: str, error: OSError) -> list[OSError]:
    """
    Makes the next call of the socket method of the given name on the thread accepting the launcher's connections raise
    the error, as the operating system raises it.

    :return: the errors raised, which holds the error once it has been raised
    """
    raised: list[OSError] = []
    original = getattr(socket.socket, name)

    def failing(self: socket.socket, *args: object) -> object:
        if threading.current_thread().name == "JetBrainsLauncherConnections" and not raised:
            raised.append(error)
            raise error
        return original(self, *args)

    monkeypatch.setattr(socket.socket, name, failing)
    return raised


def test_a_process_of_the_user_launches_by_the_launcher_listening_at_its_unix_socket(roots: list[str], _launchers: Path) -> None:
    ide = _Ide("ide")
    PluginServerLaunchers.launch(ide, roots[0])

    launcher._RemoteLauncher(launcher._UnixEndpoint(_server_of(_launchers))).launch(roots[1])

    assert ide.lines == [f"{event} {root}" for root in roots for event in ("start", "end")]


@pytest.mark.parametrize("written", [None, "no endpoint"], ids=["absent", "malformed"])
def test_a_loopback_endpoint_whose_file_names_no_launcher_is_a_launcher_that_has_ended(
    roots: list[str], tmp_path: Path, written: str | None
) -> None:
    path = tmp_path / "launcher.json"
    if written is not None:
        path.write_text(written)

    with pytest.raises(LauncherEndedError):
        launcher._RemoteLauncher(launcher._LoopbackEndpoint(path)).launch(roots[0])


def test_a_loopback_endpoint_whose_port_has_no_listener_is_a_launcher_that_has_ended(roots: list[str], tmp_path: Path) -> None:
    path = tmp_path / "launcher.json"
    # the port of a launcher that has closed it
    with socket.create_server(("127.0.0.1", 0)) as closed:
        port = closed.getsockname()[1]
    path.write_text(json.dumps({"port": port, "token": "token"}))

    with pytest.raises(LauncherEndedError, match="refused"):
        launcher._RemoteLauncher(launcher._LoopbackEndpoint(path)).launch(roots[0])


def test_an_election_is_over_once_no_launcher_could_be_found_or_the_one_found_has_ended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    found = launcher._Election()
    assert not found.over
    local = found.launcher(_Ide("ide"))
    assert not found.over
    local.close()
    assert found.over

    class _Raising(launcher.ClaimFile):
        def claim(self) -> launcher.ClaimFile.Outcome:
            raise OSError("the claim file cannot be written")

    monkeypatch.setattr(launcher, "ClaimFile", _Raising)
    failed = launcher._Election()
    with pytest.raises(LaunchError, match="cannot be written"):
        failed.launcher(_Ide("ide"))
    assert failed.over


def test_ending_the_launchers_after_a_call_that_found_none_lets_a_later_call_find_one(
    roots: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    claim_file = launcher.ClaimFile

    class _Raising(launcher.ClaimFile):
        def claim(self) -> launcher.ClaimFile.Outcome:
            raise OSError("the claim file cannot be written")

    monkeypatch.setattr(launcher, "ClaimFile", _Raising)
    ide = _Ide("ide")
    with pytest.raises(LaunchError, match="cannot be written"):
        PluginServerLaunchers.launch(ide, roots[0])

    PluginServerLaunchers.end()
    monkeypatch.setattr(launcher, "ClaimFile", claim_file)
    PluginServerLaunchers.launch(ide, roots[0])

    assert ide.lines == [f"start {roots[0]}", f"end {roots[0]}"]


def test_a_launcher_that_closes_ends_the_connections_whose_requests_it_has_not_read_whole_unanswered(
    roots: list[str], _launchers: Path
) -> None:
    ide = _Ide("ide")
    PluginServerLaunchers.launch(ide, roots[0])
    unread = _requested(_launchers, _request_for(roots[1])[:10])
    # accepted after the connection before it, so answered only once that one is registered
    assert "malformed" in str(_answer_of(_requested(_launchers, b"no request\n")))

    PluginServerLaunchers.end()

    assert _unanswered(unread)
    assert ide.lines == [f"start {roots[0]}", f"end {roots[0]}"]


def test_a_request_that_comes_in_parts_is_answered_once_whole(roots: list[str], _launchers: Path) -> None:
    ide = _Ide("ide")
    PluginServerLaunchers.launch(ide, roots[0])
    request = _request_for(roots[1])
    split = _requested(_launchers, request[:10])
    # answered only once the launcher has read the first part of the request before it on the same thread
    assert "malformed" in str(_answer_of(_requested(_launchers, b"no request\n")))

    split.sendall(request[10:])

    assert _answer_of(split) is None
    assert ide.lines == [f"{event} {root}" for root in roots for event in ("start", "end")]


@pytest.mark.parametrize("ending", ["ended", "oversized"])
def test_a_connection_that_ends_or_outgrows_the_limit_before_its_request_is_whole_is_closed_unanswered(
    roots: list[str], _launchers: Path, ending: str
) -> None:
    ide = _Ide("ide")
    PluginServerLaunchers.launch(ide, roots[0])

    if ending == "ended":
        incomplete = _requested(_launchers, _request_for(roots[1])[:10])
        incomplete.shutdown(socket.SHUT_WR)
    else:
        incomplete = _requested(_launchers, b"x" * (launcher._LocalLauncher._REQUEST_LIMIT + 1))

    assert _unanswered(incomplete)
    assert _answer_of(_requested(_launchers, _request_for(roots[1]))) is None
    assert ide.lines == [f"{event} {root}" for root in roots for event in ("start", "end")]


def test_a_connection_whose_read_fails_is_closed_unanswered_and_the_launcher_serves_on(
    roots: list[str], monkeypatch: pytest.MonkeyPatch, _launchers: Path
) -> None:
    ide = _Ide("ide")
    PluginServerLaunchers.launch(ide, roots[0])
    raised = _failing_once_on_the_connections_thread(monkeypatch, "recv", ConnectionResetError("reset by peer"))

    assert _unanswered(_requested(_launchers, _request_for(roots[1])))

    assert len(raised) == 1
    assert _answer_of(_requested(_launchers, _request_for(roots[1]))) is None
    assert ide.lines == [f"{event} {root}" for root in roots for event in ("start", "end")]


def test_a_connection_that_ends_before_it_is_accepted_leaves_the_launcher_accepting(
    roots: list[str], monkeypatch: pytest.MonkeyPatch, _launchers: Path
) -> None:
    ide = _Ide("ide")
    PluginServerLaunchers.launch(ide, roots[0])
    raised = _failing_once_on_the_connections_thread(monkeypatch, "accept", ConnectionAbortedError("aborted"))

    answer = _answer_of(_requested(_launchers, _request_for(roots[1])))

    assert len(raised) == 1
    assert answer is None
    assert ide.lines == [f"{event} {root}" for root in roots for event in ("start", "end")]


def test_a_request_whose_process_has_gone_before_its_answer_leaves_the_launcher_serving(
    roots: list[str], pool: ThreadPoolExecutor, _launchers: Path
) -> None:
    ide = _Ide("ide", held=True)
    first = pool.submit(PluginServerLaunchers.launch, ide, roots[0])
    assert ide.started.get(timeout=_BOUND) == roots[0]
    _requested(_launchers, _request_for(roots[0])).close()
    # answered only once the launcher has read the request before it on the same thread, which shares the first launch
    assert "malformed" in str(_answer_of(_requested(_launchers, b"no request\n")))

    ide.release()
    first.result(_BOUND)
    # the launches run one after another, so this one begins once the first has answered every request sharing it
    second = pool.submit(PluginServerLaunchers.launch, ide, roots[1])
    assert ide.started.get(timeout=_BOUND) == roots[1]
    ide.release()

    second.result(_BOUND)
    assert ide.lines == [f"{event} {root}" for root in roots for event in ("start", "end")]

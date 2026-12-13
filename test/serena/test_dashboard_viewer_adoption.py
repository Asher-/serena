"""
The dashboard viewer watches no pid of serena's, as a language server is told none
(bug://serena/language_server/initialize/process_id/client/watch), so it outlives serena; the next instance adopts a
live viewer of its dashboard rather than starting a second, and its startup adoption leaves that viewer to it. The viewer
program is a stand-in that records the arguments it was given, run through the real brain-supervise program in place of
the Python interpreter that would open a window.
"""

import errno
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import textwrap
from collections.abc import Iterator
from pathlib import Path
from secrets import token_hex

import pytest

import serena.agent
from serena.agent import DashboardManager, SerenaAgent
from serena.call_journal import CallJournal
from serena.dashboard.dashboard_viewer import SerenaDashboardViewer, open_url_in_browser
from solidlsp.util import supervise
from solidlsp.util.supervise.service import SERVICE, RecordService
from test.conftest import SCRATCH_ROOT
from test.serena.ends import end_with_test
from test.solidlsp.util.supervise_routes.support import (
    NOTING_STARTS,
    ROW_STATES,
    STARTS_ENV,
    noted_starts_killed_with_test,
    pid_ended_with_test,
    rows,
    starts_killed_with_test,
)

pytestmark = pytest.mark.skipif(not os.environ.get(supervise.PROGRAM_ENV), reason="BRAIN_SUPERVISE names no program")

SCRATCH = SCRATCH_ROOT
"""The directory under which each test here keeps its files, never a system temp directory."""

_URL = "http://127.0.0.1:24282/dashboard/index.html"

_VIEWER_KIND = "serena.dashboard_viewer"

_PYTHON = sys.executable
"""The interpreter, which a test's agent replaces by the stand-in viewer."""

FIRST_INSTANCE = NOTING_STARTS + textwrap.dedent(
    """
    import sys, time
    import serena.agent
    from serena.agent import DashboardManager
    from serena.dashboard.dashboard_viewer import SerenaDashboardViewer
    sys.executable = sys.argv[1]
    serena.agent.system_has_usable_display = lambda: True
    manager = DashboardManager.__new__(DashboardManager)
    manager.url = sys.argv[2]
    print(manager._start_dashboard_viewer(minimized=True).pid, flush=True)
    time.sleep(300)
    """
)


@pytest.fixture
def scratch(request: pytest.FixtureRequest) -> Iterator[Path]:
    directory = SCRATCH / f"{request.node.name[:48]}-{token_hex(4)}"
    directory.mkdir(parents=True)
    yield directory
    shutil.rmtree(directory, ignore_errors=True)


@pytest.fixture
def root(request: pytest.FixtureRequest, scratch: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The instances' root; each process the test starts is ended after it whatever it left running."""
    directory = scratch / "restart"
    monkeypatch.setenv(supervise.ROOT_ENV, str(directory))
    monkeypatch.setenv(STARTS_ENV, str(noted_starts_killed_with_test(request, scratch / "starts")))
    starts_killed_with_test(request, monkeypatch)
    return directory


@pytest.fixture
def listener() -> Iterator[socket.socket]:
    """A socket listening on 127.0.0.1 for the stand-in programs, whose accept times out after 1 s."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        server.settimeout(1)
        yield server


def _stand_in(program: Path, listener: socket.socket, runs_on: bool = False) -> Path:
    """
    Writes a stand-in program, which sends each argument it was given, on a line of its own, to the listener over one
    connection that it then closes, and ends, or runs on if ``runs_on``.

    :param program: the path to write the program to.
    :param listener: the listening socket the program connects to.
    :param runs_on: whether the program runs on once it has sent its arguments.
    :return: the program, executable.
    """
    port = listener.getsockname()[1]
    program.write_text(
        f"#!{_PYTHON} -S\n"
        "import socket, sys, time\n"
        f"socket.create_connection(('127.0.0.1', {port})).sendall('\\n'.join(sys.argv[1:]).encode())\n"
        + ("time.sleep(300)\n" if runs_on else "")
    )
    program.chmod(0o755)
    return program


@pytest.fixture
def viewer(scratch: Path, listener: socket.socket) -> Path:
    """The stand-in viewer program, which sends the arguments it was given to the listener and runs on."""
    return _stand_in(scratch / "viewer", listener, runs_on=True)


class _ViewerAgent(SerenaAgent):
    """An agent built with nothing but what starting the dashboard viewer reads, which has nothing to shut down."""

    def __del__(self) -> None:
        pass


@pytest.fixture
def agent(viewer: Path, monkeypatch: pytest.MonkeyPatch) -> SerenaAgent:
    """An agent with only what starting the dashboard viewer reads of it, on a platform with a viewer and a display."""
    monkeypatch.setattr(sys, "executable", str(viewer))
    monkeypatch.setattr(serena.agent, "system_has_usable_display", lambda: True)
    monkeypatch.setattr(SerenaDashboardViewer, "is_current_platform_supported", staticmethod(lambda: True))
    manager = DashboardManager(open_dashboard_on_launch=False, mode_str=DashboardManager.Mode.WEBVIEW.value)
    manager.serve_on(24282, "127.0.0.1")
    assert manager.url == _URL
    agent = _ViewerAgent.__new__(_ViewerAgent)
    agent._dashboard_manager = manager
    return agent


def _manager(agent: SerenaAgent) -> DashboardManager:
    """
    :param agent: an agent the ``agent`` fixture built.
    :return: the dashboard manager the fixture gave it.
    """
    assert agent._dashboard_manager is not None
    return agent._dashboard_manager


def _records() -> list[supervise.Record]:
    """:return: the records serena holds, each closed, for what they state."""
    records = supervise.records()
    for record in records:
        record.close()
    return records


def _live_viewers(root: Path) -> list[supervise.Record]:
    return [record for record in _records() if record.waiting.kind == "serena.dashboard_viewer" and not record.outcome().ended]


def _received(listener: socket.socket) -> list[str]:
    """
    :param listener: the listening socket the stand-in programs connect to.
    :return: the arguments the first stand-in program to connect sent, once it has closed its connection.
    """
    connection, _ = listener.accept()
    with connection:
        connection.settimeout(1)
        data = b""
        while chunk := connection.recv(4096):
            data += chunk
    return data.decode().splitlines()


def test_the_viewer_is_given_no_pid_of_serenas_and_is_held_by_this_instance(
    agent: SerenaAgent, listener: socket.socket, root: Path
) -> None:
    started = _manager(agent)._start_dashboard_viewer(minimized=True)
    assert started is not None

    given = _received(listener)
    assert _URL in given
    assert str(os.getpid()) not in given
    named = SERVICE.show(started.record)
    assert (named["holder_pid"], named["holder_start"]) == (os.getpid(), supervise.own_start_time())


def test_the_browser_is_opened_on_the_url_by_a_process_the_supervisor_started(
    listener: socket.socket, scratch: Path, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BROWSER", str(_stand_in(scratch / "browser", listener)))

    open_url_in_browser(_URL, use_subprocess=True)

    assert _received(listener) == [_URL]
    assert any("webbrowser.open" in json.dumps(fields) for _, fields in rows(root))


def _viewer_of_an_ended_instance(request: pytest.FixtureRequest, viewer: Path, root: Path) -> int:
    """
    Runs an instance of serena that starts a viewer of the URL, then kills that instance, leaving its viewer running; the
    instance, and the viewer by the root's notes of it, are ended after the test whatever it left running.

    :param request: the running test's request.
    :param viewer: the stand-in viewer program the instance starts.
    :param root: the instances' root.
    :return: the pid of the viewer the ended instance started.
    """
    instance = subprocess.Popen(
        [_PYTHON, "-c", FIRST_INSTANCE, str(viewer), _URL],
        env={**os.environ, supervise.ROOT_ENV: str(root)},
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    pid_ended_with_test(request, instance.pid)
    assert instance.stdout is not None
    first = int(instance.stdout.readline())
    os.killpg(instance.pid, signal.SIGKILL)
    instance.wait()
    return first


def test_a_live_viewer_an_ended_instance_started_is_adopted_and_no_second_is_started(
    request: pytest.FixtureRequest, agent: SerenaAgent, viewer: Path, root: Path
) -> None:
    first = _viewer_of_an_ended_instance(request, viewer, root)

    _manager(agent).start()
    journal = CallJournal()
    end_with_test(journal.close)
    SerenaAgent.adopt_processes(agent, journal).join()

    process = _manager(agent).viewer_process
    assert process is not None and process.pid == first
    assert len(_live_viewers(root)) == 1
    held = ROW_STATES.of(process.record)
    assert held is not None and (held["holder_pid"], held["holder_start"]) == (os.getpid(), supervise.own_start_time())


def test_a_live_viewer_an_ended_instance_started_is_waited_on_where_this_instance_holds_no_viewer(
    request: pytest.FixtureRequest, agent: SerenaAgent, viewer: Path, root: Path
) -> None:
    _viewer_of_an_ended_instance(request, viewer, root)
    journal = CallJournal()
    end_with_test(journal.close)

    SerenaAgent.adopt_processes(agent, journal).join()

    assert _manager(agent).viewer_process is None
    assert len(_live_viewers(root)) == 1
    held = ROW_STATES.of(_live_viewers(root)[0].path)
    assert held is not None and (held["holder_pid"], held["holder_start"]) == (os.getpid(), supervise.own_start_time())


def test_the_viewer_process_function_runs_a_viewer_of_the_url_that_watches_no_pid_of_serenas(monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[tuple[str, bool, int | None]] = []
    monkeypatch.setattr(
        SerenaDashboardViewer, "run", lambda viewer: ran.append((viewer.url, viewer.start_minimized, viewer.parent_process_id))
    )

    DashboardManager._start_dashboard_viewer_process_function(_URL, True)

    assert ran == [(_URL, True, None)]


@pytest.mark.parametrize(
    ("kind", "url", "started_here"),
    [("another.kind", _URL, False), (_VIEWER_KIND, "http://127.0.0.1:1/dashboard/index.html", False), (_VIEWER_KIND, _URL, True)],
)
def test_a_record_of_another_kind_another_url_or_a_live_instance_is_passed_over(
    kind: str, url: str, started_here: bool, root: Path
) -> None:
    waiting = (supervise.Waiting.of if started_here else supervise.Waiting)(kind, {"url": url})
    process = supervise.Popen(["/bin/sleep", "300"], call_id="", waiting=waiting, keep=True)

    assert [record.path for record in _records()] == [process.record]
    assert DashboardManager._adopt_dashboard_viewer(_URL) is None


def test_a_viewer_of_the_url_whose_process_has_ended_is_passed_over(root: Path) -> None:
    process = supervise.Popen(["/bin/sh", "-c", ":"], call_id="", waiting=supervise.Waiting(_VIEWER_KIND, {"url": _URL}), keep=True)
    process.wait()

    assert [record.outcome().ended for record in _records()] == [True]
    assert DashboardManager._adopt_dashboard_viewer(_URL) is None


def test_nothing_is_started_where_no_display_is_usable(agent: SerenaAgent, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(serena.agent, "system_has_usable_display", lambda: False)

    assert _manager(agent)._start_dashboard_viewer(minimized=False) is None
    assert _records() == []


def test_where_the_platform_has_no_viewer_the_dashboard_opens_in_the_browser(
    agent: SerenaAgent, listener: socket.socket, scratch: Path, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BROWSER", str(_stand_in(scratch / "browser", listener)))
    monkeypatch.setattr(sys, "executable", _PYTHON)
    monkeypatch.setattr(SerenaDashboardViewer, "is_current_platform_supported", staticmethod(lambda: False))

    started = _manager(agent)._start_dashboard_viewer(minimized=False)

    assert _received(listener) == [_URL]
    assert started is None


def test_where_the_platform_has_no_viewer_a_minimized_start_opens_nothing(
    agent: SerenaAgent, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(SerenaDashboardViewer, "is_current_platform_supported", staticmethod(lambda: False))

    assert _manager(agent)._start_dashboard_viewer(minimized=True) is None
    assert _records() == []


def test_a_viewer_whose_holder_the_service_cannot_record_is_not_taken_over_and_its_streams_are_let_go(
    request: pytest.FixtureRequest, viewer: Path, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _viewer_of_an_ended_instance(request, viewer, root)
    closed: list[supervise.Popen] = []
    close_streams = supervise.Popen.close_streams

    def refused(self: RecordService, record: Path | str, pid: int, start: str) -> None:
        raise OSError(errno.EIO, "the program could not record the holder")

    def recorded(self: supervise.Popen) -> None:
        closed.append(self)
        close_streams(self)

    monkeypatch.setattr(RecordService, "hold", refused)
    monkeypatch.setattr(supervise.Popen, "close_streams", recorded)
    with pytest.raises(OSError, match="could not record the holder"):
        DashboardManager._adopt_dashboard_viewer(_URL)

    assert len(closed) == 1


def test_a_viewer_whose_spec_names_no_holder_is_not_taken_over_and_its_streams_are_let_go(
    request: pytest.FixtureRequest, viewer: Path, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _viewer_of_an_ended_instance(request, viewer, root)
    closed: list[supervise.Popen] = []
    close_streams = supervise.Popen.close_streams

    def refused(self: RecordService, record: Path | str, pid: int, start: str) -> None:
        raise supervise.NotHeld(errno.EINVAL, "its spec names no holder")

    def recorded(self: supervise.Popen) -> None:
        closed.append(self)
        close_streams(self)

    monkeypatch.setattr(RecordService, "hold", refused)
    monkeypatch.setattr(supervise.Popen, "close_streams", recorded)
    with pytest.raises(supervise.NotHeld):
        DashboardManager._adopt_dashboard_viewer(_URL)

    assert len(closed) == 1

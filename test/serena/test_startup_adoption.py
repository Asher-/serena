"""
Serena's adoption, when it starts, of the records an ended instance left (pg://brain/daemon/restart/readoption,
decision://brain/daemon_restart_survival/journal/continuation): a shell command's call is answered with the command's
real outcome, a call whose process names no continuation is answered with the restart failure and its record is
discarded once the process ends, a kept process no state names is stopped, and a process a live instance started is
left to it. Each first instance here is a process of its own, killed with its whole group as serena is.
"""

import contextvars
import json
import os
import select
import shutil
import signal
import subprocess
import sys
import textwrap
import threading
from collections.abc import Iterator
from pathlib import Path
from secrets import token_hex
from unittest import mock

import pytest

from serena.agent import SerenaAgent
from serena.call_journal import CallJournal, CallResult
from serena.config.serena_config import SerenaConfig
from serena.mcp import SerenaConfigOverrides, SerenaMCPFactory, _JournaledFastMCP
from serena.util.shell import SHELL_COMMAND_KIND, execute_shell_command
from solidlsp.ls_survival import LANGUAGE_SERVER_KIND, LanguageServerStates
from solidlsp.util import supervise
from solidlsp.util.supervise.service import SERVICE
from test.conftest import SCRATCH_ROOT
from test.serena.call_journal_waits import observed_waits
from test.serena.ends import agent_shut_down_with_test, end_with_test
from test.solidlsp.util.supervise_routes.support import (
    NOTING_STARTS,
    STARTS_ENV,
    noted_starts_killed_with_test,
    rows,
    starts_killed_with_test,
)

pytestmark = pytest.mark.skipif(not os.environ.get(supervise.PROGRAM_ENV), reason="BRAIN_SUPERVISE names no program")

SCRATCH = SCRATCH_ROOT
"""The directory under which each test here keeps its files, never a system temp directory."""

_DEADLINE_SECONDS = 60.0

FIRST_INSTANCE = NOTING_STARTS + textwrap.dedent(
    """
    import sys, time
    from serena.call_journal import CALL_ID_VAR, CallJournal
    from serena.util.shell import execute_shell_command
    from solidlsp.util import supervise

    journal = CallJournal()
    call_id, how, command = sys.argv[1], sys.argv[2], sys.argv[3]
    journal.receive(call_id, "a_tool", {"command": command})
    CALL_ID_VAR.set(call_id)
    print("started", flush=True)
    if how == "shell":
        execute_shell_command(command, capture_stderr=True)
    else:
        supervise.run(["/bin/sh", "-c", command], capture_output=True)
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
    """
    The instances' root; each process the test starts, and each its instances note they started, is ended after it
    whatever it left running.
    """
    directory = scratch / "restart"
    monkeypatch.setenv(supervise.ROOT_ENV, str(directory))
    monkeypatch.setenv(STARTS_ENV, str(noted_starts_killed_with_test(request, scratch / "starts")))
    starts_killed_with_test(request, monkeypatch)
    return directory


def _journal() -> CallJournal:
    """:return: a journal opened in this process, closed as the test ends, so that its owners end"""
    journal = CallJournal()
    end_with_test(journal.close)
    return journal


def _announcing(command: str, started: Path) -> str:
    """
    :param command: a shell command.
    :param started: where to make the FIFO the command writes a line to as it starts.
    :return: the command, writing that line first.
    """
    os.mkfifo(started)
    return f'echo > "{started}"; {command}'


def _await_started(started: Path) -> None:
    """Waits until the command announcing itself on the FIFO given runs, for up to the deadline."""
    # held read-write, the FIFO neither blocks the open of either end nor reads end of file before the line
    fd = os.open(started, os.O_RDWR)
    try:
        assert select.select([fd], [], [], _DEADLINE_SECONDS)[0], "the command did not start"
    finally:
        os.close(fd)


def _await_ended(root: Path) -> None:
    """Waits until every process the records under the root name has ended, on each record's wait."""
    for path, _ in rows(root):
        with supervise.Record.load(path) as record:
            record.wait()


def _records(root: Path) -> list[supervise.Record]:
    """:return: the records under the root, each read and closed, for what they state."""
    records = []
    for path, _ in rows(root):
        with supervise.Record.load(path) as record:
            records.append(record)
    return records


def _first_instance_killed_while(root: Path, call_id: str, how: str, command: str) -> None:
    """Runs a first instance that serves the call by starting the command, and kills its group once the command runs."""
    started = root.parent / f"{call_id}.started"
    instance = subprocess.Popen(
        [sys.executable, "-c", FIRST_INSTANCE, call_id, how, _announcing(command, started)],
        env={**os.environ, supervise.ROOT_ENV: str(root)},
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    assert instance.stdout is not None and instance.stdout.readline() == "started\n"
    _await_started(started)
    os.killpg(instance.pid, signal.SIGKILL)
    instance.wait()


def _go(scratch: Path) -> Path:
    """:return: a FIFO a command waits on with a read of one line, until :func:`_let_on` writes it."""
    go = scratch / "go"
    os.mkfifo(go)
    return go


def _let_on(go: Path) -> None:
    """Writes the line the command reading the FIFO given waits for; the open waits for the command's read to open it."""
    with open(go, "w") as fifo:
        fifo.write("\n")


def _adoption(journal: CallJournal) -> supervise.Adoption:
    return supervise.Adoption(journal, kept_kinds=(LANGUAGE_SERVER_KIND,), kept_records=())


def test_a_shell_command_running_at_the_kill_has_its_real_outcome_delivered_to_resume(root: Path, scratch: Path) -> None:
    marker = scratch / "go"
    _first_instance_killed_while(root, "shell-1", "shell", f"while [ ! -e {marker} ]; do sleep 0.01; done; echo out; echo err >&2; exit 3")

    journal = _journal()
    adoption = _adoption(journal)
    adoption.claim_calls()
    watchers = adoption.adopt()
    resumed: list[CallResult] = []
    resumer = threading.Thread(target=lambda: resumed.append(journal.resume("shell-1")))
    resumer.start()
    marker.touch()
    resumer.join(_DEADLINE_SECONDS)
    for watcher in watchers:
        watcher.join(_DEADLINE_SECONDS)

    assert resumed and resumed[0].is_error is False
    assert json.loads(resumed[0].text) == {"stdout": "out\n", "stderr": "err\n", "return_code": 3, "cwd": os.getcwd()}
    assert _records(root) == []


def test_a_shell_command_that_ended_while_no_instance_ran_has_its_outcome_delivered_at_startup(root: Path, scratch: Path) -> None:
    go = _go(scratch)
    _first_instance_killed_while(root, "shell-2", "shell", f'read line < "{go}"; echo done')
    _let_on(go)
    _await_ended(root)

    journal = _journal()
    watchers = _adoption(journal).adopt()
    for watcher in watchers:
        watcher.join(_DEADLINE_SECONDS)

    assert json.loads(journal.resume("shell-2").text)["stdout"] == "done\n"
    assert _records(root) == []


def test_a_shell_command_whose_output_cannot_be_read_has_its_call_answered_with_the_failure_and_its_record_discarded(
    root: Path, scratch: Path
) -> None:
    go = _go(scratch)
    _first_instance_killed_while(root, "shell-4", "shell", f'read line < "{go}"; echo done')
    _let_on(go)
    _await_ended(root)
    [record] = _records(root)
    Path(record.stdout).chmod(0)

    journal = _journal()
    adoption = _adoption(journal)
    adoption.claim_calls()
    watchers = adoption.adopt()
    answer = journal.resume("shell-4")
    for watcher in watchers:
        watcher.join(_DEADLINE_SECONDS)

    assert answer.is_error and answer.text.startswith("Error: the result of the shell command could not be read from its record:")
    assert _records(root) == []


@pytest.mark.parametrize("how", ["shell", "inline"])
def test_a_record_whose_call_already_holds_an_answer_is_adopted_and_the_journal_keeps_that_answer(
    root: Path, scratch: Path, how: str
) -> None:
    call_id = f"{how}-answered"
    marker = scratch / "go"
    _first_instance_killed_while(root, call_id, how, f"while [ ! -e {marker} ]; do sleep 0.01; done; echo out")

    journal = _journal()
    journal.finish(call_id, CallResult("the answer its caller read"))
    watchers = _adoption(journal).adopt()
    marker.touch()
    for watcher in watchers:
        watcher.join(_DEADLINE_SECONDS)
    answer = journal.resume(call_id)

    assert len(watchers) == 1
    assert (answer.text, answer.is_error) == ("the answer its caller read", False)
    assert _records(root) == []


def test_a_call_whose_process_names_no_continuation_is_answered_with_the_restart_and_its_record_discarded(
    root: Path, scratch: Path
) -> None:
    marker = scratch / "go"
    _first_instance_killed_while(root, "inline-1", "inline", f"while [ ! -e {marker} ]; do sleep 0.01; done")

    journal = _journal()
    watchers = _adoption(journal).adopt()
    answer = journal.resume("inline-1")
    assert [record.outcome().ended for record in _records(root)] == [False]
    marker.touch()
    for watcher in watchers:
        watcher.join(_DEADLINE_SECONDS)

    assert answer.is_error and "restarted" in answer.text
    assert _records(root) == []


def test_a_process_a_live_instance_started_is_left_to_it(root: Path) -> None:
    process = supervise.Popen(["/bin/sleep", "300"], keep=True)

    watchers = _adoption(_journal()).adopt()

    assert watchers == []
    assert process.poll() is None
    assert [record.path for record in _records(root)] == [process.record]
    process.kill()
    process.wait()
    process.release()


_KEPT_STARTER = NOTING_STARTS + textwrap.dedent(
    """
    import sys, time
    from solidlsp.util import supervise
    command = sys.argv[2:] or ["/bin/sleep", "300"]
    supervise.Popen(command, call_id="", waiting=supervise.Waiting.of(sys.argv[1]), keep=True)
    print("started", flush=True)
    time.sleep(300)
    """
)
"""An instance that starts a kept process waited on as the kind it is given, running the command given after the kind, if
any, else a sleep, and runs on."""


def test_a_kept_process_no_state_names_is_stopped_and_its_record_discarded(root: Path) -> None:
    instance = subprocess.Popen(
        [sys.executable, "-c", _KEPT_STARTER, LANGUAGE_SERVER_KIND],
        env={**os.environ, supervise.ROOT_ENV: str(root)},
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    assert instance.stdout is not None and instance.stdout.readline() == "started\n"
    os.killpg(instance.pid, signal.SIGKILL)
    instance.wait()
    pid = SERVICE.show(_records(root)[0].path)["pid"]

    for watcher in _adoption(_journal()).adopt():
        watcher.join(_DEADLINE_SECONDS)

    assert _records(root) == []
    assert not supervise.start_time(pid)


def _instance_killed_keeping_an_unstoppable_server(root: Path) -> None:
    """Runs a first instance that keeps a language server which ignores its stop, with no state naming it, and kills it."""
    unstoppable = [sys.executable, "-c", "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(300)"]
    instance = subprocess.Popen(
        [sys.executable, "-c", _KEPT_STARTER, LANGUAGE_SERVER_KIND, *unstoppable],
        env={**os.environ, supervise.ROOT_ENV: str(root)},
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    assert instance.stdout is not None and instance.stdout.readline() == "started\n"
    os.killpg(instance.pid, signal.SIGKILL)
    instance.wait()


def test_adoption_takes_up_every_record_an_ended_instance_left(root: Path) -> None:
    _instance_killed_keeping_an_unstoppable_server(root)
    [record] = _records(root)
    agent = agent_shut_down_with_test(SerenaAgent(serena_config=SerenaConfig(gui_log_window=False, web_dashboard=False)))

    SerenaAgent.adopt_processes(agent, _journal()).join()
    # the thread that took up this test's record, named for it
    for thread in [thread for thread in threading.enumerate() if thread.name == f"adopted-{record.path.stem}"]:
        thread.join()

    # the kept server no state names is stopped, and its record discarded
    assert _records(root) == []


def test_a_call_a_continuation_answers_is_claimed_before_resumes_are_served(
    root: Path, scratch: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    go = _go(scratch)
    _first_instance_killed_while(root, "shell-5", "shell", f'read line < "{go}"; echo done')
    waits = observed_waits(monkeypatch)
    journal = _journal()
    adoption = _adoption(journal)

    adoption.claim_calls()
    resumed: list[CallResult] = []
    resumer = threading.Thread(target=lambda: resumed.append(journal.resume("shell-5")))
    resumer.start()
    assert waits.get(timeout=_DEADLINE_SECONDS) is resumer
    held = list(resumed)
    watchers = adoption.adopt()
    _let_on(go)
    resumer.join(_DEADLINE_SECONDS)
    for watcher in watchers:
        watcher.join(_DEADLINE_SECONDS)

    # the claimed call is answered by its process's real outcome, not by the restart
    assert held == []
    assert json.loads(resumed[0].text)["stdout"] == "done\n"


@pytest.mark.parametrize("how", [(supervise.Adoption, "claim_calls"), (LanguageServerStates, "named_records")])
def test_held_resumes_are_served_when_claiming_the_calls_fails(root: Path, monkeypatch: pytest.MonkeyPatch, how: tuple[type, str]) -> None:
    agent = agent_shut_down_with_test(SerenaAgent(serena_config=SerenaConfig(gui_log_window=False, web_dashboard=False)))
    journal = _journal()
    monkeypatch.setattr(*how, mock.Mock(side_effect=OSError("unreadable")))
    journal.hold_resumes()

    with pytest.raises(OSError):
        agent._finish_adoption(journal)
    resuming = threading.Thread(target=journal.await_resumable)
    resuming.start()
    resuming.join(_DEADLINE_SECONDS)

    assert not resuming.is_alive()


def test_held_resumes_are_served_when_the_adoption_thread_cannot_start(root: Path) -> None:
    agent = agent_shut_down_with_test(SerenaAgent(serena_config=SerenaConfig(gui_log_window=False, web_dashboard=False)))
    journal = _journal()

    with mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("can't start new thread")), pytest.raises(RuntimeError):
        agent.adopt_processes(journal)
    resuming = threading.Thread(target=journal.await_resumable)
    resuming.start()
    resuming.join(_DEADLINE_SECONDS)

    assert not resuming.is_alive()


def test_a_claimed_call_whose_holder_cannot_be_recorded_is_answered_with_the_restart(
    root: Path, scratch: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _first_instance_killed_while(root, "shell-6", "shell", "sleep 300")
    journal = _journal()
    adoption = _adoption(journal)
    monkeypatch.setattr("solidlsp.util.supervise.adoption._hold", mock.Mock(side_effect=OSError("unrecorded")))

    adoption.claim_calls()
    watchers = adoption.adopt()
    resumed: list[CallResult] = []
    resumer = threading.Thread(target=lambda: resumed.append(journal.resume("shell-6")))
    resumer.start()
    resumer.join(_DEADLINE_SECONDS)
    for watcher in watchers:
        watcher.join(_DEADLINE_SECONDS)

    # the call claimed before its take-up failed is given up, not left waiting
    assert not resumer.is_alive()
    assert resumed[0].is_error and "restarted" in resumed[0].text


def test_claims_whose_records_adoption_never_reaches_are_given_up(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _first_instance_killed_while(root, "shell-8", "shell", "sleep 300")
    journal = _journal()
    adoption = _adoption(journal)
    adoption.claim_calls()
    monkeypatch.setattr("solidlsp.util.supervise.adoption.records", mock.Mock(side_effect=OSError("unreadable")))

    with pytest.raises(OSError):
        adoption.adopt()
    resumed: list[CallResult] = []
    resumer = threading.Thread(target=lambda: resumed.append(journal.resume("shell-8")))
    resumer.start()
    resumer.join(_DEADLINE_SECONDS)

    # the call claimed, whose record adopt never reached, is given up, not left waiting
    assert not resumer.is_alive()
    assert resumed[0].is_error and "restarted" in resumed[0].text


def test_claimed_calls_are_answered_when_holding_the_kept_commands_fails(
    root: Path, scratch: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    go = _go(scratch)
    _first_instance_killed_while(root, "shell-7", "shell", f'read line < "{go}"; echo done')
    agent = agent_shut_down_with_test(SerenaAgent(serena_config=SerenaConfig(gui_log_window=False, web_dashboard=False)))
    journal = _journal()
    monkeypatch.setattr(LanguageServerStates, "hold_everywhere", mock.Mock(side_effect=OSError("unreadable")))
    journal.hold_resumes()

    with pytest.raises(OSError):
        agent._finish_adoption(journal)
    resumed: list[CallResult] = []
    resumer = threading.Thread(target=lambda: resumed.append(journal.resume("shell-7")))
    resumer.start()
    _let_on(go)
    resumer.join(_DEADLINE_SECONDS)

    # the call claimed before the holds failed is still taken up, and answered by its process's real outcome
    assert not resumer.is_alive()
    assert json.loads(resumed[0].text)["stdout"] == "done\n"


def test_a_listening_server_is_created_while_adoption_runs(root: Path, scratch: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _instance_killed_keeping_an_unstoppable_server(root)
    [record] = _records(root)
    monkeypatch.setattr(supervise, "OWNER", supervise.OWNER)
    # adoption waits, at its first step, until the line the test writes once the server is returned
    go = _go(scratch)  # decision://serena/daemon_restart_survival_serena/listening_server_test_claim_held_open
    monkeypatch.setattr(supervise.Adoption, "claim_calls", mock.Mock(side_effect=lambda skip=(): go.read_text()))
    adoptions: list[threading.Thread] = []
    adopt = SerenaAgent.adopt_processes
    monkeypatch.setattr(SerenaAgent, "adopt_processes", lambda agent, calls: adoptions.append(adopt(agent, calls)) or adoptions[-1])
    factory = SerenaMCPFactory("sse")
    overrides = SerenaConfigOverrides(enable_web_dashboard=False, enable_gui_log_window=False)
    assert isinstance(factory.create_mcp_server(port=0, overrides=overrides), _JournaledFastMCP)
    agent_shut_down_with_test(factory.agent)

    # the server was returned while the adoption it started still runs
    assert [adoption.is_alive() for adoption in adoptions] == [True]
    _let_on(go)
    # the take-over the server started, which ends the process that ignores its stop
    adoptions[0].join()
    for thread in [thread for thread in threading.enumerate() if thread.name == f"adopted-{record.path.stem}"]:
        thread.join()
    assert _records(root) == []


def test_a_shell_command_names_the_call_it_serves_and_its_continuation(root: Path, scratch: Path) -> None:
    go, started = _go(scratch), scratch / "started"
    shell_command = _announcing(f'read line < "{go}"; echo out', started)
    results = []

    # the command run in a context serving a call, as serena's task executor runs a tool in the call's context
    def serve() -> None:
        supervise.CALL_ID.set("shell-3")
        results.append(execute_shell_command(shell_command, cwd=str(scratch)))

    command = threading.Thread(target=contextvars.copy_context().run, args=(serve,))
    command.start()
    _await_started(started)
    record = _records(root)[0]
    _let_on(go)
    command.join(_DEADLINE_SECONDS)

    assert (record.call_id, record.waiting.kind, record.waiting.state) == (
        "shell-3",
        SHELL_COMMAND_KIND,
        {"cwd": str(scratch), "capture_stderr": False},
    )
    assert [(result.stdout, result.return_code, result.stderr) for result in results] == [("out\n", 0, None)]
    assert _records(root) == []


def test_a_shell_command_given_no_directory_runs_in_the_current_one(root: Path) -> None:
    result = execute_shell_command("pwd")

    assert result.cwd == str(Path.cwd())
    assert (Path(result.stdout.strip()).resolve(), result.return_code) == (Path.cwd().resolve(), 0)
    assert _records(root) == []

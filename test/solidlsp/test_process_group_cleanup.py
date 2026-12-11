"""Regression tests for issue #1818: LSP process-group cleanup must not require enumerating
the system process table (``psutil.Process.children(recursive=True)``), which can be denied
even for processes we started and own (``Operation not permitted`` from
``sysctl(KERN_PROC_ALL)`` in a sandboxed macOS environment).

``StdioLanguageServer`` already starts every LSP process in its own session
(``start_independent_lsp_process`` defaults to True, see ``ls_config.py``), which makes the
process its own POSIX process group leader, with a PGID equal to its PID at launch;
``subprocess_util.terminate_process_tree_with_kill_fallback`` accepts that PGID as
``process_group_id`` and, when given, signals the whole group directly via ``os.killpg``
instead of walking the tree with ``psutil``. No language markers: these exercise
``subprocess_util`` directly with plain Python helper processes and run in catch-all.
"""

from __future__ import annotations

import os
import platform
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import psutil
import pytest

from solidlsp.util import subprocess_util
from solidlsp.util.subprocess_util import _signal_process_group, terminate_process_tree_with_kill_fallback

pytestmark = pytest.mark.skipif(platform.system() == "Windows", reason="process groups / os.killpg are POSIX-specific")


def _group_is_gone(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return False
    except ProcessLookupError:
        return True


def _wait_until(predicate, timeout: float = 5.0, interval: float = 0.1) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def _process_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def _pid_is_gone(pid: int) -> bool:
    try:
        psutil.Process(pid)
        return False
    except psutil.NoSuchProcess:
        return True


class _DenyingProcess:
    """Stand-in for ``psutil.Process`` that always raises ``AccessDenied``, used to simulate
    a sandboxed environment denying process-table enumeration without needing one. A real class
    (not a plain function) so it substitutes cleanly for ``psutil.Process`` in the
    ``subprocess.Popen | psutil.Process`` type union that subprocess_util.py evaluates eagerly.
    """

    def __new__(cls, pid: int) -> "_DenyingProcess":
        raise psutil.AccessDenied(pid)


def _spawn_ready(src: str) -> subprocess.Popen:
    """Starts ``src`` in its own session and waits for it to print READY, mirroring
    test_pdeathsig.py's driver pattern (deterministic sync instead of a blind sleep).
    """
    proc = subprocess.Popen([sys.executable, "-c", src], start_new_session=True, stdout=subprocess.PIPE, text=True)
    stdout = proc.stdout
    assert stdout is not None
    ready_line = stdout.readline()
    assert ready_line.strip() == "READY", f"helper process failed to start: {ready_line!r}"
    return proc


class TestSignalProcessGroup:
    def test_nonexistent_group_is_treated_as_already_clean(self) -> None:
        bogus_pgid = 2**30  # not a real PGID; must be handled like an already-gone group
        _signal_process_group(bogus_pgid, terminate=True)  # must not raise

    def test_permission_error_is_caught_and_logged(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def raise_eperm(pgid: int, sig: int) -> None:
            raise PermissionError("simulated sandbox denial")

        monkeypatch.setattr(os, "killpg", raise_eperm)
        _signal_process_group(12345, terminate=True)  # must not raise


class TestTerminateProcessTreeWithKillFallback:
    def test_terminates_child_and_grandchild_via_group_id(self) -> None:
        """A focused POSIX cleanup test: start a child and grandchild in one new session,
        invoke the cleanup utility by PGID only, and verify both are gone, without ever
        calling psutil.
        """
        src = textwrap.dedent(
            """
            import subprocess, sys, time
            subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
            print("READY", flush=True)
            time.sleep(300)
            """
        )
        proc = _spawn_ready(src)
        pgid = proc.pid
        try:
            assert not _group_is_gone(pgid), "process group should be alive before cleanup"
            terminate_process_tree_with_kill_fallback(proc, terminate_timeout=5.0, process_group_id=pgid)
            assert _wait_until(lambda: _group_is_gone(pgid)), f"process group {pgid} survived cleanup"
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2.0)

    def test_graceful_termination_uses_one_shared_deadline(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The descendant wait and leader wait must share ``terminate_timeout``."""
        now = [0.0]
        descendant_wait_timeouts: list[float] = []
        leader_wait_timeouts: list[float] = []

        class FakeDescendant:
            def wait(self, timeout: float) -> None:
                descendant_wait_timeouts.append(timeout)
                now[0] += 3.0

        class FakePopen:
            pid = 123
            args = ["fake-language-server"]

            def poll(self) -> None:
                return None

            def wait(self, timeout: float) -> int:
                leader_wait_timeouts.append(timeout)
                return 0

        monkeypatch.setattr(subprocess_util, "monotonic", lambda: now[0])
        monkeypatch.setattr(subprocess_util, "_get_process_descendants", lambda _process: [FakeDescendant()])
        monkeypatch.setattr(subprocess_util, "_signal_process_tree", lambda *args, **kwargs: None)

        terminate_process_tree_with_kill_fallback(FakePopen(), terminate_timeout=5.0)

        assert descendant_wait_timeouts == [pytest.approx(5.0)]
        assert leader_wait_timeouts == [pytest.approx(2.0)]

    def test_kill_fallback_uses_one_shared_deadline(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The forceful descendant wait and leader wait must share the 2s fallback budget."""
        now = [0.0]
        descendant_wait_timeouts: list[float] = []
        leader_wait_timeouts: list[float] = []

        class FakeDescendant:
            wait_count = 0

            def wait(self, timeout: float) -> None:
                descendant_wait_timeouts.append(timeout)
                self.wait_count += 1
                if self.wait_count == 1:
                    now[0] += timeout
                    raise psutil.TimeoutExpired(timeout, 456)
                now[0] += 1.5

        class FakePopen:
            pid = 123
            args = ["fake-language-server"]

            def poll(self) -> None:
                return None

            def wait(self, timeout: float) -> int:
                leader_wait_timeouts.append(timeout)
                return 0

        monkeypatch.setattr(subprocess_util, "monotonic", lambda: now[0])
        monkeypatch.setattr(subprocess_util, "_get_process_descendants", lambda _process: [FakeDescendant()])
        monkeypatch.setattr(subprocess_util, "_signal_process_tree", lambda *args, **kwargs: None)

        terminate_process_tree_with_kill_fallback(FakePopen(), terminate_timeout=5.0)

        assert descendant_wait_timeouts == [pytest.approx(5.0), pytest.approx(2.0)]
        assert leader_wait_timeouts == [pytest.approx(0.5)]

    def test_group_cleanup_kills_descendant_after_leader_exits(self) -> None:
        """A group leader may exit after SIGTERM while a descendant keeps running.

        Cleanup must snapshot descendants before signaling, wait for them, and use the
        group kill fallback instead of treating the exited leader as sufficient.
        """
        child_code = textwrap.dedent(
            """
            import signal, time
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            time.sleep(300)
            """
        )
        leader_code = textwrap.dedent(
            f"""
            import subprocess, sys, time
            subprocess.Popen([sys.executable, "-c", {child_code!r}], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            print("READY", flush=True)
            time.sleep(300)
            """
        )
        proc = _spawn_ready(leader_code)
        child_pid: int | None = None
        try:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                children = psutil.Process(proc.pid).children(recursive=True)
                if children:
                    child_pid = children[0].pid
                    break
                time.sleep(0.05)
            assert child_pid is not None, "expected the process-group leader to have a child"
            child_pid_value = child_pid

            terminate_process_tree_with_kill_fallback(proc, terminate_timeout=0.2, process_group_id=proc.pid)

            assert _wait_until(lambda: not _process_alive(child_pid_value)), "descendant survived group cleanup"
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            if proc.poll() is None:
                proc.wait(timeout=2.0)
            if child_pid is not None and _process_alive(child_pid):
                try:
                    os.kill(child_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def test_kill_fallback_reaps_leader_after_descendant_wait_expires(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The leader must still be reaped if descendants consume the kill budget."""
        now = [0.0]
        descendant_wait_timeouts: list[float] = []
        leader_wait_timeouts: list[float] = []

        class FakeDescendant:
            def wait(self, timeout: float) -> None:
                descendant_wait_timeouts.append(timeout)
                now[0] += timeout
                if len(descendant_wait_timeouts) == 1:
                    raise psutil.TimeoutExpired(timeout, 456)

        class FakePopen:
            pid = 123
            args = ["fake-language-server"]

            def poll(self) -> None:
                return None

            def wait(self, timeout: float) -> int:
                leader_wait_timeouts.append(timeout)
                return -signal.SIGKILL

        monkeypatch.setattr(subprocess_util, "monotonic", lambda: now[0])
        monkeypatch.setattr(subprocess_util, "_get_process_descendants", lambda _process: [FakeDescendant()])
        monkeypatch.setattr(subprocess_util, "_signal_process_tree", lambda *args, **kwargs: None)

        terminate_process_tree_with_kill_fallback(FakePopen(), terminate_timeout=5.0)

        assert descendant_wait_timeouts == [pytest.approx(5.0), pytest.approx(2.0)]
        assert leader_wait_timeouts == [pytest.approx(0.1)]

    def test_falls_back_to_kill_when_group_ignores_sigterm(self) -> None:
        src = textwrap.dedent(
            """
            import signal, time
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            print("READY", flush=True)
            time.sleep(300)
            """
        )
        proc = _spawn_ready(src)
        pgid = proc.pid
        try:
            terminate_process_tree_with_kill_fallback(proc, terminate_timeout=1.0, process_group_id=pgid)
            assert _wait_until(lambda: _group_is_gone(pgid)), f"process group {pgid} survived SIGKILL fallback"
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2.0)

    def test_already_exited_group_does_not_raise(self) -> None:
        proc = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
        pgid = proc.pid
        proc.wait(timeout=5.0)
        assert _wait_until(lambda: _group_is_gone(pgid)), "group should be released once the leader is reaped"
        terminate_process_tree_with_kill_fallback(proc, terminate_timeout=1.0, process_group_id=pgid)

    def test_process_group_id_none_never_calls_killpg(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """start_independent_lsp_process=False means the process shares our own process
        group, so cleanup must never call killpg: doing so could signal Serena itself.
        """

        def fail_if_called(pgid: int, sig: int) -> None:
            raise AssertionError("os.killpg must not be called when process_group_id is None")

        monkeypatch.setattr(os, "killpg", fail_if_called)
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
        try:
            terminate_process_tree_with_kill_fallback(proc, terminate_timeout=5.0, process_group_id=None)
            proc.wait(timeout=5.0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2.0)


class TestPsutilDenialConsequences:
    """Demonstrates the actual production consequence when process-table enumeration is denied,
    without depending on macOS: ``psutil.AccessDenied`` is the same exception class regardless of
    which syscall the platform used to deny it. Without a known ``process_group_id``,
    ``_signal_process_tree`` falls back to signaling only the ``Popen`` object it was given (see
    its ``except (psutil.NoSuchProcess, psutil.AccessDenied, Exception): pass`` branch), so a
    child the leader spawned itself leaks. Passing the group id (this fix) avoids psutil
    entirely and reaps it regardless.
    """

    @staticmethod
    def _spawn_leader_with_child() -> tuple[subprocess.Popen, int]:
        src = textwrap.dedent(
            """
            import subprocess, sys, time
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
            print(child.pid, flush=True)
            print("READY", flush=True)
            time.sleep(300)
            """
        )
        proc = subprocess.Popen([sys.executable, "-c", src], start_new_session=True, stdout=subprocess.PIPE, text=True)
        stdout = proc.stdout
        assert stdout is not None
        child_pid = int(stdout.readline().strip())
        ready_line = stdout.readline()
        assert ready_line.strip() == "READY", f"helper process failed to start: {ready_line!r}"
        return proc, child_pid

    def test_psutil_denial_without_group_id_leaks_the_leaders_child(self, monkeypatch: pytest.MonkeyPatch) -> None:
        proc, child_pid = self._spawn_leader_with_child()

        monkeypatch.setattr("solidlsp.util.subprocess_util.psutil.Process", _DenyingProcess)
        try:
            # The call shape every site used before this fix: no process_group_id.
            terminate_process_tree_with_kill_fallback(proc, terminate_timeout=2.0, process_name="leader")
            assert _wait_until(lambda: proc.poll() is not None), "leader itself should still die (direct signal, not enumerated)"
            time.sleep(0.3)
            assert _process_alive(child_pid), (
                "expected the leader's own child to leak when psutil is denied and no process_group_id is given "
                "(this is the #1818 defect: process-table denial silently drops descendants)"
            )
        finally:
            for pid in (child_pid, proc.pid):
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if proc.poll() is None:
                proc.wait(timeout=2.0)

    def test_process_group_id_survives_psutil_denial(self, monkeypatch: pytest.MonkeyPatch) -> None:
        proc, child_pid = self._spawn_leader_with_child()
        pgid = proc.pid

        monkeypatch.setattr("solidlsp.util.subprocess_util.psutil.Process", _DenyingProcess)
        try:
            terminate_process_tree_with_kill_fallback(proc, terminate_timeout=5.0, process_group_id=pgid)
            assert _wait_until(lambda: _group_is_gone(pgid)), f"process group {pgid} survived cleanup despite psutil denial"
            assert not _process_alive(child_pid), "leader's child leaked even though the group id path avoids psutil entirely"
        finally:
            for pid in (child_pid, proc.pid):
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if proc.poll() is None:
                proc.wait(timeout=2.0)


class TestProcessTreeDescendantReaping:
    def test_kill_fallback_signals_snapshot_after_leader_exits(self) -> None:
        """A leader can exit before the fallback runs while a child ignores SIGTERM.

        The fallback must use the pre-signal descendant snapshot; re-enumerating from
        the exited leader would leave the child and its zombie grandchild behind.
        """
        child_code = textwrap.dedent(
            """
            import signal, subprocess, sys, time
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            subprocess.Popen([sys.executable, "-c", "import sys; sys.exit(17)"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(300)
            """
        )
        leader_code = textwrap.dedent(
            f"""
            import subprocess, sys, time
            subprocess.Popen([sys.executable, "-c", {child_code!r}], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            print("READY", flush=True)
            time.sleep(300)
            """
        )
        proc = _spawn_ready(leader_code)
        try:
            descendants: list[psutil.Process] = []
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                descendants = psutil.Process(proc.pid).children(recursive=True)
                if len(descendants) >= 2 and any(child.status() == psutil.STATUS_ZOMBIE for child in descendants):
                    break
                time.sleep(0.05)
            assert len(descendants) >= 2, "expected leader, child, and grandchild processes"
            assert any(child.status() == psutil.STATUS_ZOMBIE for child in descendants), "expected a zombie grandchild"

            terminate_process_tree_with_kill_fallback(proc, terminate_timeout=0.2, process_name="leader")

            assert _wait_until(lambda: all(_pid_is_gone(child.pid) for child in descendants)), (
                "kill fallback must not leave the saved child or zombie grandchild behind"
            )
        finally:
            for child in descendants:
                try:
                    child.kill()
                except psutil.Error:
                    pass
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=2.0)

    def test_waits_for_discovered_descendants_after_signaling(self, monkeypatch: pytest.MonkeyPatch) -> None:
        events: list[str] = []
        # the leader 123's child 1, whose child is 2
        children = {123: [1], 1: [2], 2: []}
        names = {1: "child", 2: "grandchild"}
        monkeypatch.setattr(subprocess_util, "_children_of", children.__getitem__)
        monkeypatch.setattr(subprocess_util.psutil, "Process", lambda pid: _RecordedProcess(names[pid], events))

        subprocess_util.terminate_process_tree_with_kill_fallback(_RecordedPopen("leader", events), terminate_timeout=1.0)

        assert events == [
            "terminate:child",
            "terminate:grandchild",
            "terminate:leader",
            "wait:grandchild",
            "wait:child",
            "wait:leader",
        ]

    @pytest.mark.parametrize("failure", [subprocess.TimeoutExpired(["unkillable"], 0.1), RuntimeError("no wait")])
    def test_a_leader_that_outlives_its_kill_or_cannot_be_waited_on_is_left_and_the_stop_returns(
        self, failure: Exception, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        signals: list[str] = []

        class FailingPopen:
            pid = 123
            args = ["unkillable"]

            def poll(self) -> None:
                return None

            def terminate(self) -> None:
                signals.append("terminate")

            def kill(self) -> None:
                signals.append("kill")

            def wait(self, timeout: float) -> int:
                raise failure

        # the kernel lists no child of the leader
        monkeypatch.setattr(subprocess_util, "_children_of", lambda _pid: [])

        terminate_process_tree_with_kill_fallback(FailingPopen(), terminate_timeout=0.1)

        assert signals == (["terminate", "kill"] if isinstance(failure, subprocess.TimeoutExpired) else ["terminate"])

    def test_off_darwin_the_children_of_a_process_are_read_from_each_of_its_threads_listing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(subprocess_util.sys, "platform", "linux")
        monkeypatch.setattr(subprocess_util, "_PROC", tmp_path)
        # a kernel whose threads list no children: none of this process's own threads has a listing
        assert subprocess_util._children_of(42) is None

        for process, thread, children in (("self", "1", ""), ("42", "123", "7 8 "), ("42", "124", "9 ")):
            (tmp_path / process / "task" / thread).mkdir(parents=True)
            (tmp_path / process / "task" / thread / "children").write_text(children)

        assert sorted(subprocess_util._children_of(42)) == [7, 8, 9]
        # a process that is gone lists no children
        assert subprocess_util._children_of(43) == []

    @pytest.mark.parametrize("host", ["darwin", "freebsd"])
    @pytest.mark.skipif(sys.platform != "darwin", reason="libproc's per-parent listing is macOS's")
    def test_on_darwin_the_children_of_a_process_are_its_own_and_none_else(self, host: str, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(subprocess_util.sys, "platform", host)
        # each read of the host's process table, the parent map psutil builds
        host_reads: list[None] = []
        ppid_map = psutil._ppid_map
        monkeypatch.setattr(psutil, "_ppid_map", lambda: host_reads.append(None) or ppid_map())
        parent = subprocess.Popen(["/bin/sh", "-c", "/bin/sleep 60 & echo $!; wait"], stdout=subprocess.PIPE)
        assert parent.stdout is not None
        child = int(parent.stdout.readline())
        try:
            assert [descendant.pid for descendant in subprocess_util._get_process_descendants(parent)] == [child]
            # libproc lists the parent's own children; a host without it reads its process table once for the tree
            assert len(host_reads) == (0 if host == "darwin" else 1)
        finally:
            parent.kill()
            os.kill(child, signal.SIGKILL)
            parent.wait()
            parent.stdout.close()


class _RecordedProcess:
    """A process standing in for a descendant, recording each signal and wait it gets in a list it shares."""

    def __init__(self, name: str, events: list[str]) -> None:
        self.name = name
        self.events = events

    def terminate(self) -> None:
        self.events.append(f"terminate:{self.name}")

    def kill(self) -> None:
        self.events.append(f"kill:{self.name}")

    def wait(self, timeout: float) -> int:
        self.events.append(f"wait:{self.name}")
        return 0


class _RecordedPopen(_RecordedProcess):
    """A leader of pid 123, standing in for a ``subprocess.Popen``, recording each signal and wait it gets."""

    pid = 123
    args = ["fake-language-server"]

    def poll(self) -> None:
        return None

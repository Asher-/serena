"""Tests for :class:`ExplicitProjectRootStore`.

The store exists so that the record of a session's explicit project activation
outlives the daemon process. Every test here is therefore written against a
*fresh store instance* over the same directory wherever the cross-restart
property is what matters -- reusing one instance would pass even if the data
never reached the disk.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from serena.config.config_records import RecordFile
from serena.config.serena_config import SerenaPaths
from serena.util import session_project_roots
from serena.util.session_project_roots import ExplicitProjectRootStore


def _directory(tmp_path: Path) -> Path:
    return tmp_path / "state" / "session_project_roots"


def _store(tmp_path: Path) -> ExplicitProjectRootStore:
    return ExplicitProjectRootStore(_directory(tmp_path))


def _root(tmp_path: Path, name: str) -> str:
    """:return: the path of a project root directory of the given name, which exists"""
    root = tmp_path / "roots" / name
    root.mkdir(parents=True, exist_ok=True)
    return str(root)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _record_file(tmp_path: Path, key: str) -> Path:
    """:return: the file of the record of the given key, in the directory of its owner"""
    return _directory(tmp_path) / _sha256(ExplicitProjectRootStore.owner(key)) / f"{_sha256(key)}.json"


def _write_record(tmp_path: Path, key: str, root: str | None, updated_at: float) -> Path:
    """:return: the file of a record written as the store writes one, at the given time"""
    path = _record_file(tmp_path, key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"key": key, "root": root, "updated_at": updated_at}), encoding="utf-8")
    return path


def _legacy_file(tmp_path: Path, entries: object) -> Path:
    """:return: the file of a store of the old format beside the store's directory, holding the given JSON value"""
    path = tmp_path / "state" / "session_project_roots.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(entries), encoding="utf-8")
    return path


class TestConftestIsolationGuardIsInEffect:
    """The blanket guard in ``test/serena/conftest.py`` has a silent failure mode.

    ``_isolate_explicit_project_root_store`` redirects the store by patching the
    :class:`SerenaPaths` *singleton*, and :class:`SerenaAgent` binds its own store
    from ``SerenaPaths().explicit_project_roots_dir`` at construction. Drop the
    ``@singleton`` decorator and the patch lands on a throwaway instance, so the
    agent silently resumes writing into the developer's real ``~/.serena`` -- the
    exact defect the fixture exists to prevent -- with nothing turning red.

    Every other test in this package binds its own store explicitly, so none of
    them exercises the fixture: delete it and they all still pass. That is why
    these two tests are here, and why they deliberately assert on the *resolved
    path* rather than on the real store's contents. The fixture's own docstring
    declines the latter as flaky, and it is right to -- a serena daemon running
    on the same machine writes that store legitimately.

    Not covered, and stated rather than implied: if ``SerenaAgent`` ever stops
    reading its path from ``SerenaPaths()``, these assertions still pass while
    the agent pollutes. Catching that needs a constructed agent, which is far
    heavier than this module's scope.
    """

    def test_the_path_an_agent_would_bind_is_not_the_real_user_store(self) -> None:
        bound = Path(SerenaPaths().explicit_project_roots_dir).resolve()
        real = (Path.home() / ".serena" / "session_project_roots").resolve()
        assert bound != real, (
            "the conftest fixture is not covering SerenaPaths -- a SerenaAgent built in this "
            "suite would write the developer's real activation store. Most likely cause: "
            "SerenaPaths lost its @singleton decorator, so the fixture patched a throwaway instance"
        )

    def test_a_store_built_the_way_the_agent_builds_it_writes_inside_the_sandbox(self) -> None:
        """Proves the redirect is live, not merely a different-looking string."""
        path = Path(SerenaPaths().explicit_project_roots_dir).resolve()
        # Check BEFORE building a store: in the very scenario this class exists to catch, ``path`` IS the real
        # ~/.serena store, and building one migrates the real old-format store.
        assert (Path.home() / ".serena").resolve() not in path.parents, (
            f"refusing to write: the suite's activation store resolves under the real user store: {path}"
        )
        store = ExplicitProjectRootStore(path)
        key = "conftest-isolation-guard-probe"
        try:
            # a root that exists
            store.set(key, str(path.parent))
            assert path.is_dir(), "the redirected store path was not written through"
            assert ExplicitProjectRootStore(path).get(key) == str(path.parent)
        finally:
            store.discard(key)


class TestRoundTrip:
    def test_set_then_get_returns_the_root(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        store.set("cc-session-a", _root(tmp_path, "project-a"))
        assert store.get("cc-session-a") == _root(tmp_path, "project-a")

    def test_unknown_key_returns_none(self, tmp_path: Path) -> None:
        assert _store(tmp_path).get("never-seen") is None

    def test_a_fresh_instance_over_the_same_directory_sees_the_record(self, tmp_path: Path) -> None:
        """The whole point: a new process must be able to read what the previous one wrote."""
        _store(tmp_path).set("cc-session-a", _root(tmp_path, "project-a"))
        assert _store(tmp_path).get("cc-session-a") == _root(tmp_path, "project-a"), (
            "the record must survive the store instance that wrote it, or it cannot survive a daemon restart"
        )

    def test_set_overwrites_a_previous_root_for_the_same_session(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        store.set("cc-session-a", _root(tmp_path, "project-a"))
        store.set("cc-session-a", _root(tmp_path, "project-b"))
        assert _store(tmp_path).get("cc-session-a") == _root(tmp_path, "project-b")

    def test_sessions_do_not_collide(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        store.set("cc-session-a", _root(tmp_path, "project-a"))
        store.set("cc-session-b", _root(tmp_path, "project-b"))
        reloaded = _store(tmp_path)
        assert reloaded.get("cc-session-a") == _root(tmp_path, "project-a")
        assert reloaded.get("cc-session-b") == _root(tmp_path, "project-b")

    def test_the_directory_is_created_on_first_write(self, tmp_path: Path) -> None:
        directory = tmp_path / "does" / "not" / "exist" / "roots"
        ExplicitProjectRootStore(directory).set("cc-session-a", _root(tmp_path, "project-a"))
        assert directory.is_dir()
        assert ExplicitProjectRootStore(directory).get("cc-session-a") == _root(tmp_path, "project-a")


class TestNonDurableKeys:
    """Tier-3 session keys are ``id(mcp_ctx.session)`` ints whose meaning ends with
    the process. Persisting one would let a future session at a recycled address
    inherit an unrelated project root.
    """

    def test_int_key_is_not_written(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        store.set(140234981234, _root(tmp_path, "project-a"))
        assert not _directory(tmp_path).exists(), "an id()-derived key must never reach the disk"

    def test_int_key_reads_as_absent(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        store.set(140234981234, _root(tmp_path, "project-a"))
        assert store.get(140234981234) is None

    def test_int_key_discard_is_a_noop(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        store.set("cc-session-a", _root(tmp_path, "project-a"))
        store.discard(140234981234)
        assert store.get("cc-session-a") == _root(tmp_path, "project-a")


class TestDiscard:
    def test_discard_removes_the_record(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        store.set("cc-session-a", _root(tmp_path, "project-a"))
        store.discard("cc-session-a")
        assert _store(tmp_path).get("cc-session-a") is None

    def test_discard_leaves_other_sessions_intact(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        store.set("cc-session-a", _root(tmp_path, "project-a"))
        store.set("cc-session-b", _root(tmp_path, "project-b"))
        store.discard("cc-session-a")
        assert _store(tmp_path).get("cc-session-b") == _root(tmp_path, "project-b")

    def test_discarding_an_unknown_key_is_a_noop(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        store.discard("never-seen")
        assert store.get("never-seen") is None

    def test_a_record_that_cannot_be_removed_is_left_with_a_notice(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store = _store(tmp_path)
        store.set("cc-session-a", _root(tmp_path, "project-a"))

        def fail_to_remove(self: object) -> None:
            raise PermissionError("cannot remove")

        monkeypatch.setattr(session_project_roots.RecordFile, "remove", fail_to_remove)
        with caplog.at_level(logging.WARNING):
            store.discard("cc-session-a")
        monkeypatch.undo()

        assert any("Could not remove the explicit-activation record" in record.getMessage() for record in caplog.records)
        assert store.get("cc-session-a") == _root(tmp_path, "project-a")


class TestRecordsDoNotEndByAge:
    """A record ends by an event that ends its session, never by its age
    (decision://serena/lock_removal/explicit_activation_records_end_by_event_user_ruled).
    """

    def test_a_record_written_a_year_ago_reads_back_its_root(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        written_at = time.time() - 365 * 24 * 60 * 60
        with monkeypatch.context() as at_write:
            at_write.setattr(time, "time", lambda: written_at)
            _store(tmp_path).set("cc-session-a", _root(tmp_path, "project-a"))

        assert _store(tmp_path).get("cc-session-a") == _root(tmp_path, "project-a")


def _claude_session(tmp_path: Path, session_id: str, process_start: str) -> None:
    """Records ``session_id`` as Claude Code records a session it runs, as run by this test's process from ``process_start``."""
    sessions = tmp_path / "claude" / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    fields = {"pid": os.getpid(), "sessionId": session_id, "procStart": process_start, "kind": "interactive"}
    (sessions / f"{session_id}.json").write_text(json.dumps(fields), encoding="utf-8")


def _bounded_store(tmp_path: Path) -> ExplicitProjectRootStore:
    """:return: a store over the test's directory, bound by the Claude Code sessions recorded in the test's own directory"""
    return ExplicitProjectRootStore(_directory(tmp_path), tmp_path / "claude" / "sessions")


@pytest.fixture
def running() -> str:
    """:return: the start time of this test's process, in UTC, as ``ps -o lstart`` prints it and Claude Code records it"""
    utc = {**os.environ, "TZ": "UTC"}
    return subprocess.run(
        ["ps", "-o", "lstart=", "-p", str(os.getpid())], capture_output=True, text=True, check=True, env=utc
    ).stdout.strip()


class TestRecordsOfEndedClaudeSessions:
    """A write drops the records of every Claude Code session that no running Claude Code process records."""

    def test_a_write_drops_the_records_of_a_session_no_running_claude_process_records(self, tmp_path: Path, running: str) -> None:
        _claude_session(tmp_path, "T", running)
        sessions = tmp_path / "claude" / "sessions"
        (sessions / "1.json").write_text("{not json", encoding="utf-8")
        (sessions / "2.json").write_text("[]", encoding="utf-8")
        (sessions / "3.json").mkdir()
        (sessions / "4.key").write_text("not a session", encoding="utf-8")
        (_directory(tmp_path) / "processes").mkdir(parents=True)
        _bounded_store(tmp_path).set("session/S", _root(tmp_path, "project-a"))
        _bounded_store(tmp_path).set("session/S/agent/A", _root(tmp_path, "project-a"))

        _bounded_store(tmp_path).set("session/T", _root(tmp_path, "project-b"))

        assert _bounded_store(tmp_path).get("session/S") is None
        assert _bounded_store(tmp_path).get("session/S/agent/A") is None
        assert _bounded_store(tmp_path).get("session/T") == _root(tmp_path, "project-b")

    def test_a_write_keeps_the_records_of_a_session_a_running_claude_process_records(self, tmp_path: Path, running: str) -> None:
        _claude_session(tmp_path, "S", running)
        _bounded_store(tmp_path).set("session/S/agent/A", _root(tmp_path, "project-a"))

        _bounded_store(tmp_path).set("session/T", _root(tmp_path, "project-b"))

        assert _bounded_store(tmp_path).get("session/S/agent/A") == _root(tmp_path, "project-a")

    def test_a_write_drops_the_records_of_a_session_recorded_with_another_start_time(self, tmp_path: Path) -> None:
        _claude_session(tmp_path, "S", "Thu Jan  1 00:00:00 1970")
        _bounded_store(tmp_path).set("session/S", _root(tmp_path, "project-a"))

        _bounded_store(tmp_path).set("session/T", _root(tmp_path, "project-b"))

        assert _bounded_store(tmp_path).get("session/S") is None

    def test_a_write_drops_a_flat_record_of_an_ended_session(self, tmp_path: Path, running: str) -> None:
        _claude_session(tmp_path, "T", running)
        flat = _directory(tmp_path) / f"{_sha256('session/S/agent/A')}.json"
        flat.parent.mkdir(parents=True)
        flat.write_text(json.dumps({"key": "session/S/agent/A", "root": _root(tmp_path, "project-a"), "updated_at": time.time()}))

        _bounded_store(tmp_path).set("session/T", _root(tmp_path, "project-b"))

        assert _bounded_store(tmp_path).get("session/S/agent/A") is None

    def test_a_write_keeps_the_records_of_forwarded_and_pipe_sessions(self, tmp_path: Path, running: str) -> None:
        _claude_session(tmp_path, "T", running)
        pipe_root = _root(tmp_path, "pipe")
        for key in ("F", "F/agent/A", pipe_root):
            _bounded_store(tmp_path).set(key, _root(tmp_path, "project-a"))

        _bounded_store(tmp_path).set("session/T", _root(tmp_path, "project-b"))

        for key in ("F", "F/agent/A", pipe_root):
            assert _bounded_store(tmp_path).get(key) == _root(tmp_path, "project-a")

    def test_a_write_drops_nothing_while_the_claude_sessions_cannot_be_listed(self, tmp_path: Path) -> None:
        _bounded_store(tmp_path).set("session/S", _root(tmp_path, "project-a"))

        _bounded_store(tmp_path).set("session/T", _root(tmp_path, "project-b"))

        assert _bounded_store(tmp_path).get("session/S") == _root(tmp_path, "project-a")

    def test_a_store_is_bound_by_the_claude_sessions_of_the_claude_config_directory(
        self, tmp_path: Path, running: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
        _claude_session(tmp_path, "T", running)
        _store(tmp_path).set("session/S", _root(tmp_path, "project-a"))

        _store(tmp_path).set("session/T", _root(tmp_path, "project-b"))

        assert _store(tmp_path).get("session/S") is None


class TestFlatLayout:
    """A record a store of the flat layout wrote, one file per key in the store's directory itself, is read as before."""

    def test_a_record_of_the_flat_layout_reads_back_its_root_and_is_discarded_with_its_owner(self, tmp_path: Path) -> None:
        flat = _directory(tmp_path) / f"{_sha256('session/S1/agent/A1')}.json"
        flat.parent.mkdir(parents=True)
        record = {"key": "session/S1/agent/A1", "root": _root(tmp_path, "project-a"), "updated_at": time.time()}
        flat.write_text(json.dumps(record), encoding="utf-8")

        assert _store(tmp_path).get("session/S1/agent/A1") == _root(tmp_path, "project-a")
        _store(tmp_path).discard_owner("session/S1")
        assert _store(tmp_path).get("session/S1/agent/A1") is None

    def test_a_flat_record_that_cannot_be_moved_into_its_owners_directory_reads_back_its_root_with_a_notice(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        flat = _directory(tmp_path) / f"{_sha256('session/S1')}.json"
        flat.parent.mkdir(parents=True)
        flat.write_text(json.dumps({"key": "session/S1", "root": _root(tmp_path, "project-a"), "updated_at": time.time()}))
        (_directory(tmp_path) / _sha256("session/S1")).write_text("a file where the owner's directory belongs")

        with caplog.at_level(logging.WARNING):
            assert _store(tmp_path).get("session/S1") == _root(tmp_path, "project-a")

        assert "Could not move the explicit-activation record of 'session/S1' into its owner's directory" in caplog.text


class TestRacesWithAnEnd:
    """A record is never lost to, nor overwritten by, another operation on its owner's directory running beside it."""

    def test_a_flat_record_never_replaces_a_record_of_its_key_written_while_it_is_adopted(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        flat, newer = _directory(tmp_path) / f"{_sha256('session/S1')}.json", _record_file(tmp_path, "session/S1")
        flat.parent.mkdir(parents=True)
        flat.write_text(json.dumps({"key": "session/S1", "root": _root(tmp_path, "project-a"), "updated_at": time.time()}))
        read = ExplicitProjectRootStore._read

        # a set of the key writes its record while the flat record is being read for adoption
        def read_while_a_set_writes(store: ExplicitProjectRootStore, path: Path) -> dict[str, object] | None:
            entry = read(store, path)
            if path == flat:
                newer.parent.mkdir(exist_ok=True)
                newer.write_text(json.dumps({"key": "session/S1", "root": _root(tmp_path, "project-b"), "updated_at": time.time()}))
            return entry

        monkeypatch.setattr(ExplicitProjectRootStore, "_read", read_while_a_set_writes)
        _store(tmp_path).get("session/S1")
        monkeypatch.undo()

        assert _store(tmp_path).get("session/S1") == _root(tmp_path, "project-b")

    def test_a_flat_record_an_end_discards_while_it_is_adopted_is_not_read(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        flat = _directory(tmp_path) / f"{_sha256('session/S1')}.json"
        flat.parent.mkdir(parents=True)
        flat.write_text(json.dumps({"key": "session/S1", "root": _root(tmp_path, "project-a"), "updated_at": time.time()}))
        link, ends = os.link, ["session/S1"]

        # an end discards the owner once, after the flat record is read for adoption and before it is moved
        def link_after_an_end(source: Path, target: Path) -> None:
            while ends:
                _store(tmp_path).discard_owner(ends.pop())
            link(source, target)

        monkeypatch.setattr(os, "link", link_after_an_end)

        assert _store(tmp_path).get("session/S1") is None

    def test_a_write_whose_owner_directory_an_end_removes_is_made_again(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        store, owner_directory = _store(tmp_path), _record_file(tmp_path, "session/S1").parent
        write, ends = RecordFile._write, [owner_directory]

        # an end removes the owner's directory once, after the write created it and before the record's file is opened
        def write_after_an_end(candidate: Path, text: str) -> None:
            while ends:
                shutil.rmtree(ends.pop())
            write(candidate, text)

        monkeypatch.setattr(RecordFile, "_write", staticmethod(write_after_an_end))
        store.set("session/S1", _root(tmp_path, "project-a"))

        assert _store(tmp_path).get("session/S1") == _root(tmp_path, "project-a")


class TestFlatLayoutEnds:
    """A record of the flat layout ends with the discard of its key, or of its owner, even before any read adopted it."""

    def _write_flat(self, tmp_path: Path, key: str) -> None:
        flat = _directory(tmp_path) / f"{_sha256(key)}.json"
        flat.parent.mkdir(parents=True, exist_ok=True)
        flat.write_text(json.dumps({"key": key, "root": _root(tmp_path, "project-a"), "updated_at": time.time()}), encoding="utf-8")

    def test_discarding_a_key_ends_its_unread_flat_record(self, tmp_path: Path) -> None:
        self._write_flat(tmp_path, "cc-session-a")

        _store(tmp_path).discard("cc-session-a")

        assert _store(tmp_path).get("cc-session-a") is None

    def test_discarding_an_owner_ends_its_unread_flat_record(self, tmp_path: Path) -> None:
        self._write_flat(tmp_path, "session/S1")

        _store(tmp_path).discard_owner("session/S1")

        assert _store(tmp_path).get("session/S1") is None

    def test_a_root_set_over_an_unread_flat_record_ends_it(self, tmp_path: Path) -> None:
        self._write_flat(tmp_path, "session/S1/agent/A1")

        _store(tmp_path).set("session/S1/agent/A1", _root(tmp_path, "project-b"))
        _store(tmp_path).discard_owner("session/S1")

        assert _store(tmp_path).get("session/S1/agent/A1") is None


class TestDiscardOwner:
    """The end of an owner's session removes every record the owner holds, and no other owner's."""

    def test_discarding_an_owner_removes_its_records_and_leaves_other_owners(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        for key in ("session/S1", "session/S1/agent/A1", "session/S2", "F1/agent/A1"):
            store.set(key, _root(tmp_path, "project-a"))

        store.discard_owner("session/S1")

        reloaded = _store(tmp_path)
        assert reloaded.get("session/S1") is None
        assert reloaded.get("session/S1/agent/A1") is None
        assert reloaded.get("session/S2") == _root(tmp_path, "project-a")
        assert reloaded.get("F1/agent/A1") == _root(tmp_path, "project-a")

    def test_a_pipe_sessions_record_is_its_own_owner(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        pipe_root = _root(tmp_path, "project-a")
        for key in (pipe_root, "session/S1"):
            store.set(key, pipe_root)

        store.discard_owner(pipe_root)

        assert _store(tmp_path).get(pipe_root) is None
        assert _store(tmp_path).get("session/S1") == pipe_root

    def test_discarding_an_owner_with_no_record_is_a_noop(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        store.set("session/S2", _root(tmp_path, "project-a"))

        store.discard_owner("session/S1")

        assert store.get("session/S2") == _root(tmp_path, "project-a")

    def test_records_that_cannot_be_removed_are_left_with_a_notice(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store = _store(tmp_path)
        store.set("session/S1", _root(tmp_path, "project-a"))

        def fail_to_remove(*args: object, **kwargs: object) -> None:
            raise PermissionError("cannot remove")

        monkeypatch.setattr(session_project_roots.shutil, "rmtree", fail_to_remove)
        with caplog.at_level(logging.WARNING):
            store.discard_owner("session/S1")
        monkeypatch.undo()

        assert any("Could not remove the explicit-activation records" in record.getMessage() for record in caplog.records)
        assert store.get("session/S1") == _root(tmp_path, "project-a")


class TestRecordEnds:
    """
    A record ends by the discard of its session alone; one whose root directory is gone is read as it is. Nothing scans
    the store, at construction or otherwise.
    """

    def test_a_record_whose_root_is_gone_is_read_and_its_file_kept(self, tmp_path: Path) -> None:
        root = _root(tmp_path, "project-a")
        record = _write_record(tmp_path, "cc-session-a", root, time.time())
        os.rmdir(root)
        assert _store(tmp_path).get("cc-session-a") == root
        assert record.exists()

    def test_a_record_whose_root_is_a_file_is_read_and_its_file_kept(self, tmp_path: Path) -> None:
        root = tmp_path / "not-a-directory"
        root.write_text("", encoding="utf-8")
        record = _write_record(tmp_path, "cc-session-a", str(root), time.time())
        assert _store(tmp_path).get("cc-session-a") == str(root)
        assert record.exists()

    def test_the_discard_of_its_session_removes_the_record(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        store.set("cc-session-a", _root(tmp_path, "project-a"))
        store.discard("cc-session-a")
        assert not _record_file(tmp_path, "cc-session-a").exists()

    def test_no_read_or_discard_lists_the_store(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Building a store, and its reads and discards, each touch the files of their own key and list nothing."""
        gone = _write_record(tmp_path, "cc-session-gone", str(tmp_path / "gone"), time.time())
        old = _write_record(tmp_path, "cc-session-old", _root(tmp_path, "project-old"), time.time() - 100 * 24 * 60 * 60)
        corrupt = _record_file(tmp_path, "cc-session-corrupt")
        corrupt.parent.mkdir(parents=True)
        corrupt.write_text("{not json at all", encoding="utf-8")
        _store(tmp_path).set("cc-session-a", _root(tmp_path, "project-a"))

        def listing(*args: object, **kwargs: object) -> None:
            raise AssertionError("the store listed a directory")

        for name in ("listdir", "scandir", "walk"):
            monkeypatch.setattr(os, name, listing)
        for name in ("iterdir", "glob", "rglob"):
            monkeypatch.setattr(Path, name, listing)
        store = _store(tmp_path)
        assert store.get("cc-session-a") == _root(tmp_path, "project-a")
        store.discard("cc-session-a")
        monkeypatch.undo()

        assert gone.exists() and old.exists() and corrupt.exists()


class TestMigration:
    """A store of the old format, one JSON object of every record in the file beside the directory, is taken over."""

    def test_the_records_of_an_old_store_are_taken_over_and_the_old_store_removed(self, tmp_path: Path) -> None:
        legacy = _legacy_file(
            tmp_path,
            {
                "cc-session-a": {"root": _root(tmp_path, "project-a"), "updated_at": time.time()},
                "session/S1": {"root": _root(tmp_path, "project-s1"), "updated_at": time.time()},
            },
        )

        _store(tmp_path)

        assert not legacy.exists()
        reloaded = _store(tmp_path)
        assert reloaded.get("cc-session-a") == _root(tmp_path, "project-a")
        assert reloaded.get("F1/session/S1") == _root(tmp_path, "project-s1")

    def test_malformed_records_of_an_old_store_are_not_taken_over(self, tmp_path: Path) -> None:
        _legacy_file(
            tmp_path,
            {
                "no-root": {"updated_at": time.time()},
                "root-not-a-string": {"root": 17, "updated_at": time.time()},
                "no-timestamp": {"root": _root(tmp_path, "project-a")},
                "entry-not-an-object": _root(tmp_path, "project-b"),
                "good": {"root": _root(tmp_path, "project-c"), "updated_at": time.time()},
            },
        )

        store = _store(tmp_path)

        assert store.get("good") == _root(tmp_path, "project-c")
        for key in ("no-root", "root-not-a-string", "no-timestamp", "entry-not-an-object"):
            assert store.get(key) is None

    def test_a_record_of_an_old_store_does_not_replace_a_newer_record(self, tmp_path: Path) -> None:
        _store(tmp_path).set("cc-session-a", _root(tmp_path, "project-new"))
        _legacy_file(tmp_path, {"cc-session-a": {"root": _root(tmp_path, "project-old"), "updated_at": time.time()}})

        assert _store(tmp_path).get("cc-session-a") == _root(tmp_path, "project-new")

    @pytest.mark.parametrize("contents", ["{not json at all", '"a string"'])
    def test_an_old_store_that_cannot_be_read_is_ignored_with_a_notice_and_left_in_place(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, contents: str
    ) -> None:
        legacy = _legacy_file(tmp_path, None)
        legacy.write_text(contents, encoding="utf-8")

        with caplog.at_level(logging.WARNING):
            store = _store(tmp_path)

        assert legacy.read_text(encoding="utf-8") == contents
        assert any("Ignoring the explicit-activation store of the old format" in record.getMessage() for record in caplog.records)
        store.set("cc-session-a", _root(tmp_path, "project-a"))
        assert _store(tmp_path).get("cc-session-a") == _root(tmp_path, "project-a")

    def test_an_old_store_whose_records_cannot_be_written_is_left_in_place_with_a_notice(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The store's directory is a regular file, so no record of the old store can be created in it."""
        legacy = _legacy_file(tmp_path, {"cc-session-a": {"root": _root(tmp_path, "project-a"), "updated_at": time.time()}})
        _directory(tmp_path).write_text("", encoding="utf-8")

        with caplog.at_level(logging.WARNING):
            store = _store(tmp_path)

        assert legacy.exists()
        assert any("Could not migrate the explicit-activation store" in record.getMessage() for record in caplog.records)
        assert store.get("cc-session-a") is None


class TestDegradesRatherThanRaises:
    """A store that cannot be read or written costs the cross-restart restore. It
    must never break an activation or a tool call.
    """

    @pytest.mark.parametrize("contents", ["{not json at all", '"a string"', json.dumps({"root": "/tmp/project-a", "updated_at": 1})])
    def test_a_corrupt_record_reads_as_absent(self, tmp_path: Path, contents: str) -> None:
        store = _store(tmp_path)
        path = _record_file(tmp_path, "cc-session-a")
        path.parent.mkdir(parents=True)
        path.write_text(contents, encoding="utf-8")
        assert store.get("cc-session-a") is None

    def test_a_corrupt_record_can_still_be_written_over(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        path = _record_file(tmp_path, "cc-session-a")
        path.parent.mkdir(parents=True)
        path.write_text("{not json at all", encoding="utf-8")
        store.set("cc-session-a", _root(tmp_path, "project-a"))
        assert _store(tmp_path).get("cc-session-a") == _root(tmp_path, "project-a")

    def test_a_record_under_another_key_of_the_same_name_reads_as_absent(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        path = _record_file(tmp_path, "cc-session-a")
        path.parent.mkdir(parents=True)
        path.write_text(
            json.dumps({"key": "cc-session-b", "root": _root(tmp_path, "project-b"), "updated_at": time.time()}), encoding="utf-8"
        )
        assert store.get("cc-session-a") is None

    def test_an_unwritable_directory_does_not_raise(self, tmp_path: Path) -> None:
        """The store directory sits under a regular file, so creating it and its records fails."""
        blocker = tmp_path / "blocker"
        blocker.write_text("", encoding="utf-8")
        store = ExplicitProjectRootStore(blocker / "nested" / "roots")
        store.set("cc-session-a", _root(tmp_path, "project-a"))  # must not raise
        assert store.get("cc-session-a") is None

    def test_no_temporary_file_is_left_behind(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        store.set("cc-session-a", _root(tmp_path, "project-a"))
        store.discard("cc-session-a")
        assert list(_directory(tmp_path).rglob(".*")) == []


class TestConcurrentWrites:
    """Sessions activating at once each replace a record of their own; none may lose another's record."""

    _SESSION_COUNT = 8

    def _run_concurrently(self, action: Callable[[int], None]) -> None:
        start = threading.Barrier(self._SESSION_COUNT)

        def act(session: int) -> None:
            start.wait()
            action(session)

        with ThreadPoolExecutor(max_workers=self._SESSION_COUNT) as pool:
            list(pool.map(act, range(self._SESSION_COUNT)))

    def test_concurrent_activations_of_different_sessions_are_all_recorded(self, tmp_path: Path) -> None:
        store = _store(tmp_path)

        self._run_concurrently(lambda session: store.set(f"cc-session-{session}", _root(tmp_path, f"project-{session}")))

        reloaded = _store(tmp_path)
        for session in range(self._SESSION_COUNT):
            assert reloaded.get(f"cc-session-{session}") == _root(tmp_path, f"project-{session}")

    def test_concurrent_discards_remove_only_their_own_records(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        for session in range(self._SESSION_COUNT):
            store.set(f"cc-session-{session}", _root(tmp_path, f"project-{session}"))

        self._run_concurrently(lambda session: store.discard(f"cc-session-{session}") if session % 2 == 0 else None)

        reloaded = _store(tmp_path)
        for session in range(self._SESSION_COUNT):
            expected = None if session % 2 == 0 else _root(tmp_path, f"project-{session}")
            assert reloaded.get(f"cc-session-{session}") == expected

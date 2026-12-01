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
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from serena.config.serena_config import SerenaPaths
from serena.util import session_project_roots
from serena.util.session_project_roots import ExplicitProjectRootStore


def _directory(tmp_path: Path) -> Path:
    return tmp_path / "state" / "session_project_roots"


def _store(tmp_path: Path, **kwargs: float) -> ExplicitProjectRootStore:
    return ExplicitProjectRootStore(_directory(tmp_path), **kwargs)


def _root(tmp_path: Path, name: str) -> str:
    """:return: the path of a project root directory of the given name, which exists"""
    root = tmp_path / "roots" / name
    root.mkdir(parents=True, exist_ok=True)
    return str(root)


def _record_file(tmp_path: Path, key: str) -> Path:
    """:return: the file of the record of the given key"""
    return _directory(tmp_path) / f"{hashlib.sha256(key.encode('utf-8')).hexdigest()}.json"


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

    def test_each_record_is_a_file_of_its_own_named_by_its_key(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        store.set("cc-session-a", _root(tmp_path, "project-a"))
        store.set("cc-session-b", _root(tmp_path, "project-b"))
        assert sorted(os.listdir(_directory(tmp_path))) == sorted(
            _record_file(tmp_path, key).name for key in ("cc-session-a", "cc-session-b")
        )
        assert json.loads(_record_file(tmp_path, "cc-session-a").read_text(encoding="utf-8"))["root"] == _root(tmp_path, "project-a")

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


class TestRecordEnds:
    """
    decision://serena/lock_removal/audit_e8b83ad6_a_g_h_rulings (A): a read that finds a record older than the maximum
    age (30 days by default) treats it as absent and removes its file, and the discard of its session removes it. A
    record whose root directory is gone is read as it is, as main reads it, since ruling (A) orders the age alone. Nothing scans the store, at construction or otherwise.
    """

    def test_the_default_maximum_age_is_30_days(self) -> None:
        assert session_project_roots.DEFAULT_MAX_AGE_SECONDS == 30 * 24 * 60 * 60

    def test_a_record_older_than_the_max_age_reads_as_absent_and_its_file_is_removed(self, tmp_path: Path) -> None:
        root = _root(tmp_path, "project-a")
        stale = _write_record(tmp_path, "cc-session-stale", root, time.time() - 100)
        assert _store(tmp_path, max_age_seconds=10).get("cc-session-stale") is None
        assert not stale.exists()
        assert os.listdir(_directory(tmp_path)) == []

    def test_a_record_within_the_max_age_whose_root_exists_is_kept_by_a_read(self, tmp_path: Path) -> None:
        root = _root(tmp_path, "project-a")
        record = _write_record(tmp_path, "cc-session-fresh", root, time.time() - 100)
        assert _store(tmp_path, max_age_seconds=3600).get("cc-session-fresh") == root
        assert record.exists()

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

    def test_a_record_replaced_after_the_read_found_it_expired_is_put_back(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A write that replaces an expired record after the read judged it, and before the read's rename, stands."""
        _write_record(tmp_path, "cc-session-a", _root(tmp_path, "project-old"), time.time() - 100)
        store, rename = _store(tmp_path, max_age_seconds=10), os.rename

        def write_then_rename(source: str | Path, target: str | Path) -> None:
            _write_record(tmp_path, "cc-session-a", _root(tmp_path, "project-new"), time.time())
            rename(source, target)

        monkeypatch.setattr(session_project_roots.os, "rename", write_then_rename)
        store._retire(_record_file(tmp_path, "cc-session-a"))
        monkeypatch.undo()
        assert store.get("cc-session-a") == _root(tmp_path, "project-new")

    def test_no_operation_lists_the_store(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Building a store, and its reads, writes and discards, each touch the files of their own key and list nothing."""
        gone = _write_record(tmp_path, "cc-session-gone", str(tmp_path / "gone"), time.time())
        expired = _write_record(tmp_path, "cc-session-expired", _root(tmp_path, "project-old"), time.time() - 100 * 24 * 60 * 60)
        corrupt = _record_file(tmp_path, "cc-session-corrupt")
        corrupt.write_text("{not json at all", encoding="utf-8")

        def listing(*args: object, **kwargs: object) -> None:
            raise AssertionError("the store listed a directory")

        monkeypatch.setattr(os, "listdir", listing)
        monkeypatch.setattr(os, "scandir", listing)
        monkeypatch.setattr(os, "walk", listing)
        monkeypatch.setattr(Path, "iterdir", listing)
        monkeypatch.setattr(Path, "glob", listing)
        monkeypatch.setattr(Path, "rglob", listing)
        store = _store(tmp_path)
        store.set("cc-session-a", _root(tmp_path, "project-a"))
        assert store.get("cc-session-a") == _root(tmp_path, "project-a")
        store.discard("cc-session-a")
        monkeypatch.undo()

        assert gone.exists() and expired.exists() and corrupt.exists()

    def test_a_record_replaced_after_the_read_found_its_root_gone_is_put_back(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A write that replaces an ended record after the read judged it, and before the read's rename, stands."""
        _write_record(tmp_path, "cc-session-a", str(tmp_path / "gone"), time.time())
        store, rename = _store(tmp_path), os.rename

        def write_then_rename(source: str | Path, target: str | Path) -> None:
            _write_record(tmp_path, "cc-session-a", _root(tmp_path, "project-new"), time.time())
            rename(source, target)

        monkeypatch.setattr(session_project_roots.os, "rename", write_then_rename)
        store._retire(_record_file(tmp_path, "cc-session-a"))
        monkeypatch.undo()
        assert store.get("cc-session-a") == _root(tmp_path, "project-new")
        assert os.listdir(_directory(tmp_path)) == [_record_file(tmp_path, "cc-session-a").name]

    def test_a_record_written_after_the_read_took_one_aside_stands(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A write after the rename makes a record of the name, so the record taken aside is not put back over it."""
        _write_record(tmp_path, "cc-session-a", str(tmp_path / "gone"), time.time())
        store, rename = _store(tmp_path), os.rename

        def write_rename_write(source: str | Path, target: str | Path) -> None:
            _write_record(tmp_path, "cc-session-a", _root(tmp_path, "project-new"), time.time())
            rename(source, target)
            _write_record(tmp_path, "cc-session-a", _root(tmp_path, "project-latest"), time.time())

        monkeypatch.setattr(session_project_roots.os, "rename", write_rename_write)
        store._retire(_record_file(tmp_path, "cc-session-a"))
        monkeypatch.undo()
        assert store.get("cc-session-a") == _root(tmp_path, "project-latest")
        assert os.listdir(_directory(tmp_path)) == [_record_file(tmp_path, "cc-session-a").name]

    def test_a_record_gone_before_the_read_takes_it_aside_stays_gone(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        record = _write_record(
            tmp_path, "cc-session-a", _root(tmp_path, "project-a"), time.time() - session_project_roots.DEFAULT_MAX_AGE_SECONDS - 60
        )
        store = _store(tmp_path)

        def remove_then_rename(source: str | Path, target: str | Path) -> None:
            record.unlink()
            raise FileNotFoundError(source)

        monkeypatch.setattr(session_project_roots.os, "rename", remove_then_rename)
        assert store.get("cc-session-a") is None
        monkeypatch.undo()
        assert os.listdir(_directory(tmp_path)) == []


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

    def test_expired_and_malformed_records_of_an_old_store_are_not_taken_over(self, tmp_path: Path) -> None:
        _legacy_file(
            tmp_path,
            {
                "stale": {"root": _root(tmp_path, "project-old"), "updated_at": time.time() - 100},
                "no-root": {"updated_at": time.time()},
                "root-not-a-string": {"root": 17, "updated_at": time.time()},
                "no-timestamp": {"root": _root(tmp_path, "project-a")},
                "entry-not-an-object": _root(tmp_path, "project-b"),
                "good": {"root": _root(tmp_path, "project-c"), "updated_at": time.time()},
            },
        )

        store = _store(tmp_path, max_age_seconds=10)

        assert store.get("good") == _root(tmp_path, "project-c")
        assert sorted(os.listdir(_directory(tmp_path))) == [_record_file(tmp_path, "good").name]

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
        assert [name for name in os.listdir(_directory(tmp_path)) if name.startswith(".")] == []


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

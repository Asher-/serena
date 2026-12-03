"""
The index of serena's live records: every id entered is held until it is forgotten, whatever other threads enter and
forget at the same moment, and an id brain-supervise entered into its legacy index is held while its record exists.
"""

import json
import threading
from pathlib import Path

from solidlsp.util.supervise import LiveIndex

_THREADS = 4
_IDS_PER_THREAD = 25


def test_ids_entered_and_forgotten_by_concurrent_threads_leave_exactly_the_ids_not_forgotten(tmp_path: Path) -> None:
    index = LiveIndex(tmp_path / "serena")
    start = threading.Barrier(_THREADS)

    # each thread enters its ids and forgets every other one, all threads at once
    def enter_and_forget(thread: int) -> None:
        start.wait()
        for number in range(_IDS_PER_THREAD):
            identifier = f"{thread}-{number:03d}"
            index.enter(identifier)
            if number % 2:
                index.forget(identifier)

    threads = [threading.Thread(target=enter_and_forget, args=(thread,)) for thread in range(_THREADS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)

    expected = {f"{thread}-{number:03d}" for thread in range(_THREADS) for number in range(0, _IDS_PER_THREAD, 2)}
    assert set(index.ids()) == expected


def test_a_forgotten_id_is_no_longer_held(tmp_path: Path) -> None:
    index = LiveIndex(tmp_path / "serena")
    index.enter("kept")
    index.enter("gone")

    index.forget("gone")

    assert index.ids() == ["kept"]


def test_an_id_in_the_legacy_index_brain_supervise_keeps_is_held_while_its_record_exists(tmp_path: Path) -> None:
    owner = tmp_path / "serena"
    _append_legacy(owner, "legacy", "discarded")
    _write_record(owner, "legacy")
    index = LiveIndex(owner)
    index.enter("entered")

    assert index.ids() == ["entered", "legacy"]


def test_an_id_entered_twice_is_held_once(tmp_path: Path) -> None:
    index = LiveIndex(tmp_path / "serena")
    index.enter("twice")

    index.enter("twice")

    assert index.ids() == ["twice"]


def test_forgetting_an_id_never_entered_leaves_the_held_ids_held(tmp_path: Path) -> None:
    index = LiveIndex(tmp_path / "serena")
    index.enter("kept")

    index.forget("never-entered")

    assert index.ids() == ["kept"]


def test_the_ids_of_an_owner_that_entered_none_are_those_of_its_legacy_index_whose_record_exists(tmp_path: Path) -> None:
    owner = tmp_path / "serena"
    _append_legacy(owner, "legacy-b", "discarded", "legacy-a")
    _write_record(owner, "legacy-a")
    _write_record(owner, "legacy-b")

    assert LiveIndex(owner).ids() == ["legacy-a", "legacy-b"]


def _append_legacy(owner: Path, *identifiers: str) -> None:
    """Appends ids to the legacy index as brain-supervise does: a whole file holding the ids, created when absent."""
    legacy = owner / "live" / "process.json"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    ids = json.loads(legacy.read_text()) if legacy.exists() else []
    legacy.write_text(json.dumps(ids + list(identifiers)))


def _write_record(owner: Path, identifier: str) -> Path:
    record = owner / "process" / f"{identifier}.json"
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(json.dumps({"owner": "serena", "id": identifier}))
    return record


def test_ids_the_supervisor_appends_again_after_a_read_whose_records_are_discarded_are_held_nowhere(tmp_path: Path) -> None:
    owner = tmp_path / "serena"
    index = LiveIndex(owner)
    for round_ in range(3):
        identifiers = [f"{round_}-{number}" for number in range(4)]
        records = []
        for identifier in identifiers:
            # serena enters the id, then the supervisor appends it to the legacy index and writes the record
            index.enter(identifier)
            _append_legacy(owner, identifier)
            records.append(_write_record(owner, identifier))
        assert set(identifiers) <= set(index.ids())
        for identifier, record in zip(identifiers, records):
            # serena discards the record once its outcome is consumed
            record.unlink()
            index.forget(identifier)

    assert index.ids() == []
    assert not (owner / "live" / "process.json").exists()


def test_an_id_the_supervisor_appends_between_the_read_of_the_legacy_index_and_its_removal_is_held_once(tmp_path: Path) -> None:
    owner = tmp_path / "serena"
    _append_legacy(owner, "before")
    _write_record(owner, "before")

    class _AppendAfterRead(LiveIndex):
        def _legacy_ids(self) -> list[str]:
            read = super()._legacy_ids()
            # serena entered the id before starting its process; the supervisor appends it before the read's removal
            self.enter("between")
            _append_legacy(owner, "between")
            _write_record(owner, "between")
            return read

    assert _AppendAfterRead(owner).ids() == ["before", "between"]
    assert LiveIndex(owner).ids() == ["before", "between"]


def test_two_reads_at_once_of_one_legacy_index_hold_each_id_with_a_record_once(tmp_path: Path) -> None:
    owner = tmp_path / "serena"
    with_record = [f"kept-{number}" for number in range(20)]
    _append_legacy(owner, *with_record, "discarded")
    for identifier in with_record:
        _write_record(owner, identifier)
    start = threading.Barrier(2)
    results: list[list[str]] = []

    def read() -> None:
        start.wait()
        results.append(LiveIndex(owner).ids())

    readers = [threading.Thread(target=read) for _ in range(2)]
    for reader in readers:
        reader.start()
    for reader in readers:
        reader.join(5)

    assert results == [sorted(with_record), sorted(with_record)]
    assert LiveIndex(owner).ids() == sorted(with_record)
    assert not (owner / "live" / "process.json").exists()

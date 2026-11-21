"""
The index of serena's live records: every id entered is held until it is forgotten, whatever other threads enter and
forget at the same moment, and an id brain-supervise entered into its legacy index is held too.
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


def test_an_id_in_the_legacy_index_brain_supervise_keeps_is_held(tmp_path: Path) -> None:
    owner = tmp_path / "serena"
    legacy = owner / "live" / "process.json"
    legacy.parent.mkdir(parents=True)
    legacy.write_text(json.dumps(["legacy"]))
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


def test_the_ids_of_an_owner_that_entered_none_are_those_of_its_legacy_index(tmp_path: Path) -> None:
    owner = tmp_path / "serena"
    legacy = owner / "live" / "process.json"
    legacy.parent.mkdir(parents=True)
    legacy.write_text(json.dumps(["legacy-b", "legacy-a"]))

    assert LiveIndex(owner).ids() == ["legacy-a", "legacy-b"]

"""
The index of session keys by the ids of the sessions whose end evicts them (decision://serena/lock_removal/ended_session_index_keyed)
is changed on the calling threads, with no owner thread: no key indexed is lost to an eviction of its id racing the index, and
an emptied set stays at most once per id.
"""

import threading
from types import SimpleNamespace
from typing import Any

import pytest

from serena.agent import SerenaAgent

_FORWARDED_ID = ("forwarded", "fwd")


def _index_agent(evicted: list[str], index: dict[tuple[str, str], set[str]] | None = None) -> SimpleNamespace:
    """:return: a stand-in agent with the index, whose evictions of session state are appended to ``evicted``"""
    return SimpleNamespace(
        _session_keys_by_ended_id={} if index is None else index,
        _ended_ids=SerenaAgent._ended_ids,
        _evict_session_state=lambda key, keep_durable_record=False: evicted.append(key),
    )


def test_an_index_whose_set_is_evicted_between_its_lookup_and_its_add_is_indexed_in_a_new_set() -> None:
    evicted: list[str] = []

    class _EvictsAfterTheFirstLookup(dict):
        evicting = True

        def setdefault(self, key: Any, default: Any = None) -> Any:
            keys = super().setdefault(key, default)
            if self.evicting:
                self.evicting = False
                SerenaAgent._evict_ended(agent, key)
            return keys

    index = _EvictsAfterTheFirstLookup({_FORWARDED_ID: {"fwd/agent/earlier"}})
    agent = _index_agent(evicted, index)
    SerenaAgent._index_session_key(agent, "fwd/agent/late")

    # the eviction took the set before the late key reached it; the late key is indexed anew, as a late index always was
    assert evicted == ["fwd/agent/earlier"]
    assert dict(index) == {_FORWARDED_ID: {"fwd/agent/late"}}


def test_pipe_sessions_leave_at_most_one_emptied_set_per_root() -> None:
    roots = ("/work/a", "/work/b", "/work/c")
    agent = _index_agent([])
    for _ in range(3):
        for root in roots:
            SerenaAgent._index_session_key(agent, root)
            SerenaAgent._unindex_session_key(agent, root)

    # an emptied set stays once under each id the roots are indexed under, however often their sessions came and went
    ids = {ended_id for root in roots for ended_id in SerenaAgent._ended_ids(root)}
    assert agent._session_keys_by_ended_id == {ended_id: set() for ended_id in ids}
    assert len(agent._session_keys_by_ended_id) <= len(roots)


class _GatedIndex(dict):
    """An index whose first lookup by the indexing thread can be held between its lookup and its add."""

    def __init__(self, contents: dict, hold_the_lookup: bool) -> None:
        super().__init__(contents)
        self.looked_up = threading.Event()
        self.may_add = threading.Event()
        self._hold = hold_the_lookup

    def setdefault(self, key: Any, default: Any = None) -> Any:
        keys = super().setdefault(key, default)
        if self._hold:
            self._hold = False
            self.looked_up.set()
            assert self.may_add.wait(timeout=1.0)
        return keys


def _run_in_order(order: str, indexing: threading.Thread, evicting: threading.Thread, index: _GatedIndex) -> None:
    """Runs the indexing and the eviction in the interleaving ``order`` names, forced by the index's gates."""
    first, second = (indexing, evicting) if order != "evict before index" else (evicting, indexing)
    first.start()
    if order == "evict between lookup and add":
        assert index.looked_up.wait(timeout=1.0)
        second.start()
        second.join(timeout=1.0)
        index.may_add.set()
        first.join(timeout=1.0)
    else:
        first.join(timeout=1.0)
        second.start()
        second.join(timeout=1.0)


@pytest.mark.parametrize(
    ("order", "evicted_keys", "still_indexed"),
    [
        ("index before evict", ["fwd/agent/earlier", "fwd/agent/late"], {}),
        ("evict between lookup and add", ["fwd/agent/earlier"], {_FORWARDED_ID: {"fwd/agent/late"}}),
        ("evict before index", ["fwd/agent/earlier"], {_FORWARDED_ID: {"fwd/agent/late"}}),
    ],
)
def test_a_key_indexed_on_one_thread_while_its_id_is_evicted_on_another_is_evicted_or_still_indexed(
    order: str, evicted_keys: list[str], still_indexed: dict
) -> None:
    """Replaces the load-sized race test deleted for finding 293/a7f474df5f1e: each interleaving is forced by gates."""
    evicted: list[str] = []
    index = _GatedIndex({_FORWARDED_ID: {"fwd/agent/earlier"}}, hold_the_lookup=order == "evict between lookup and add")
    agent = _index_agent(evicted, index)
    indexing = threading.Thread(target=SerenaAgent._index_session_key, args=(agent, "fwd/agent/late"))
    evicting = threading.Thread(target=SerenaAgent._evict_ended, args=(agent, _FORWARDED_ID))

    _run_in_order(order, indexing, evicting, index)

    assert not indexing.is_alive() and not evicting.is_alive()
    assert sorted(evicted) == evicted_keys
    assert dict(index) == still_indexed

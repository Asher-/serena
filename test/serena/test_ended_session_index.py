"""
The index of session keys by the ids of the sessions whose end evicts them (decision://serena/lock_removal/ended_session_index_keyed)
is changed on the calling threads, with no owner thread: no key indexed is lost to an eviction of its id racing the index, and
an emptied set stays at most once per id.
"""

import sys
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


@pytest.mark.parametrize("round_", range(5))
def test_keys_indexed_while_their_id_is_evicted_from_other_threads_are_each_evicted_or_still_indexed(round_: int) -> None:
    evicted: list[str] = []
    agent = _index_agent(evicted)
    keys = [f"fwd/agent/{i}" for i in range(2000)]
    failures: list[BaseException] = []
    start = threading.Barrier(8)

    def run(work: Any) -> None:
        start.wait()
        try:
            work()
        except BaseException as e:
            failures.append(e)

    def index(part: list[str]) -> None:
        for key in part:
            SerenaAgent._index_session_key(agent, key)

    def evict() -> None:
        for _ in range(200):
            SerenaAgent._evict_ended(agent, _FORWARDED_ID)

    threads = [threading.Thread(target=run, args=(lambda part=keys[i::4]: index(part),)) for i in range(4)]
    threads += [threading.Thread(target=run, args=(evict,)) for _ in range(4)]
    # threads switch as often as the interpreter allows, so the indexes and evictions interleave
    switch_interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
    finally:
        sys.setswitchinterval(switch_interval)

    # the eviction after every index has returned takes what the racing evictions left
    SerenaAgent._evict_ended(agent, _FORWARDED_ID)
    assert failures == []
    assert set(evicted) == set(keys)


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

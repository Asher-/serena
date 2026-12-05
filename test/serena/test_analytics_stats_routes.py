import queue
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import Future

import pytest

from serena.analytics import RegisteredTokenCountEstimator, ToolUsageStats

_made: list[ToolUsageStats] = []
"""the statistics the running test made, each closed with it, so that its owner ends"""


def _stats(estimator: RegisteredTokenCountEstimator) -> ToolUsageStats:
    stats = ToolUsageStats(estimator)
    _made.append(stats)
    return stats


@pytest.fixture(autouse=True)
def _close_stats() -> Iterator[None]:
    yield
    while _made:
        _made.pop().close()


class TestToolUsageStatsReads:
    def test_a_tool_never_recorded_reads_as_no_calls(self) -> None:
        stats = _stats(RegisteredTokenCountEstimator.CHAR_COUNT)
        stats.record_tool_usage("read_file", "x", "y")

        assert stats.get_stats("find_symbol") == ToolUsageStats.Entry()

    def test_the_stats_dict_of_no_recordings_is_empty(self) -> None:
        stats = _stats(RegisteredTokenCountEstimator.CHAR_COUNT)

        assert stats.get_tool_stats_dict() == {}


class _RecordingHeldBehindTheOwner:
    """
    Statistics holding one recording of ``find_symbol``, with a second one queued behind work that occupies the tool's
    owner thread until ``release`` is set, so that it cannot yet apply. The owner is occupied through the stats' own
    owner rather than one given to them: no public operation holds the owner for longer than an instant, and a
    constructor parameter for the owner would be production surface that nothing but these tests use.
    """

    def __init__(self) -> None:
        self.stats = _stats(RegisteredTokenCountEstimator.CHAR_COUNT)
        self.stats.record_tool_usage("find_symbol", "hello world", "result")
        self.release = threading.Event()
        self._entered = threading.Event()
        threading.Thread(target=lambda: self.stats._owner("find_symbol").run(self._hold_owner), daemon=True).start()
        assert self._entered.wait(1)
        # the hold follows the first recording on the owner, so that recording has applied
        self.first = self.stats.get_stats("find_symbol")
        self.recorded: Future[None] = Future()
        """settled once the queued recording has applied"""
        threading.Thread(target=self._record, daemon=True).start()

    def _hold_owner(self) -> None:
        self._entered.set()
        self.release.wait()

    def _record(self) -> None:
        self.stats.record_tool_usage("find_symbol", "held", "result")
        self.recorded.set_result(None)


@pytest.fixture
def held_recording() -> Iterator[_RecordingHeldBehindTheOwner]:
    """
    :return: a recording held behind its busy owner, which is released after the test and applied before its stats close
    """
    held = _RecordingHeldBehindTheOwner()
    yield held
    held.release.set()
    held.recorded.result(timeout=1)


class TestToolUsageStatsWithItsOwnerThread:
    def test_reads_proceed_while_the_owner_is_busy(self, held_recording: _RecordingHeldBehindTheOwner) -> None:
        stats, first = held_recording.stats, held_recording.first

        # reads answer from the entries as they stand while the owner is busy
        assert stats.get_stats("find_symbol") == first
        assert stats.get_tool_stats_dict() == {
            "find_symbol": {"num_times_called": 1, "input_tokens": first.input_tokens, "output_tokens": first.output_tokens}
        }

    def test_a_recording_queued_behind_the_busy_owner_accumulates_once_the_owner_is_free(
        self, held_recording: _RecordingHeldBehindTheOwner
    ) -> None:
        first = held_recording.first

        held_recording.release.set()
        held_recording.recorded.result(timeout=1)
        held_recording.stats.close()
        second = held_recording.stats.get_stats("find_symbol")
        assert second.num_times_called == 2
        assert second.output_tokens == 2 * first.output_tokens
        assert second.input_tokens > first.input_tokens

    def test_a_recording_returns_while_its_owner_is_busy_and_applies_once_the_owner_is_free(
        self, held_recording: _RecordingHeldBehindTheOwner
    ) -> None:
        stats = held_recording.stats

        held_recording.recorded.result(timeout=1)
        stats.record_tool_usage("find_symbol", "x", "y")
        assert stats.get_stats("find_symbol").num_times_called == 1

        held_recording.release.set()
        stats.close()
        assert stats.get_stats("find_symbol").num_times_called == 3

    def test_a_recording_of_one_tool_applies_while_the_owner_of_another_is_busy(self, held_recording: _RecordingHeldBehindTheOwner) -> None:
        stats = held_recording.stats

        stats.record_tool_usage("read_file", "x", "y")
        stats._owner("read_file").run(lambda: None)

        assert stats.get_stats("read_file").num_times_called == 1
        assert stats.get_stats("find_symbol").num_times_called == 1


class _OwnerAfterCloseBarrier:
    """
    The owner of a recorded tool's entry, held so that work submitted to it runs after :meth:`ToolUsageStats.close` has
    closed the statistics but before the owner is retired: behind held work come close's barrier, then ``gate``, then
    the late work. The owner is wrapped in the stats' own map of owners, as no public operation holds it.
    """

    def __init__(self, stats: ToolUsageStats, tool_name: str) -> None:
        self._stats, self._owner = stats, stats._owners[tool_name]
        self._runs_queued: queue.SimpleQueue[None] = queue.SimpleQueue()
        self.gate = threading.Event()
        stats._owners[tool_name] = self  # type: ignore[assignment]

    def run(self, work):  # type: ignore[no-untyped-def]
        result: Future = Future()
        self._owner.post(lambda: result.set_result(work()))
        self._runs_queued.put(None)
        return result.result(timeout=1)

    def post(self, work, on_ended=None) -> None:  # type: ignore[no-untyped-def]
        self._owner.post(work, on_ended)

    def retire(self) -> None:
        self._owner.retire()

    def close_then(self, late: Callable[[], None]) -> threading.Thread:
        """
        Closes the statistics on a thread of its own, with ``late`` queueing its work behind close's barrier and ``gate``.

        :return: the closing thread, which ends once the statistics are closed
        """
        held = threading.Event()
        self._owner.post(lambda: held.wait(1))
        closing = threading.Thread(target=self._stats.close)
        closing.start()
        self._runs_queued.get(timeout=1)
        self._owner.post(lambda: self.gate.wait(1))
        late()
        held.set()
        return closing

    def started_run(self, target: Callable[[], None]) -> threading.Thread:
        """:return: a thread running ``target``, started and returned once the run it makes on this owner is queued"""
        thread = threading.Thread(target=target)
        thread.start()
        self._runs_queued.get(timeout=1)
        return thread


class TestToolUsageStatsAtClose:
    def test_a_recording_that_runs_after_the_close_changes_nothing(self) -> None:
        stats = _stats(RegisteredTokenCountEstimator.CHAR_COUNT)
        stats.record_tool_usage("find_symbol", "x", "y")
        owner = _OwnerAfterCloseBarrier(stats, "find_symbol")
        ran = threading.Event()
        closing = owner.close_then(lambda: (stats.record_tool_usage("find_symbol", "late", "call"), owner.post(ran.set)))
        closing.join(1)

        owner.gate.set()

        assert ran.wait(1)
        assert stats.get_stats("find_symbol").num_times_called == 1

    def test_a_clearing_that_runs_after_the_close_changes_nothing(self) -> None:
        stats = _stats(RegisteredTokenCountEstimator.CHAR_COUNT)
        stats.record_tool_usage("find_symbol", "x", "y")
        owner = _OwnerAfterCloseBarrier(stats, "find_symbol")
        clearing: list[threading.Thread] = []
        closing = owner.close_then(lambda: clearing.append(owner.started_run(stats.clear)))
        closing.join(1)

        owner.gate.set()
        clearing[0].join(1)

        assert not clearing[0].is_alive()
        assert stats.get_stats("find_symbol").num_times_called == 1


class _ElectionLostAfterLookup(dict):  # type: ignore[type-arg]
    """A map of owners whose lookup misses the owner another caller elected first, as a caller racing that election sees it."""

    def get(self, key, default=None):  # type: ignore[no-untyped-def]
        return default


def test_an_owner_lookup_that_loses_the_election_takes_the_elected_owner() -> None:
    stats = _stats(RegisteredTokenCountEstimator.CHAR_COUNT)
    elected = stats._owner("find_symbol")
    stats._owners = _ElectionLostAfterLookup(stats._owners)

    assert stats._owner("find_symbol") is elected

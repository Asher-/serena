import threading
from collections.abc import Iterator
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

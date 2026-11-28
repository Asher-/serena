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


class TestToolUsageStatsWithItsOwnerThread:
    def test_reads_proceed_while_the_owner_is_busy_and_recordings_accumulate(self) -> None:
        """
        The owner thread is occupied through the stats' own owner rather than one given to them: no public operation
        holds the owner for longer than an instant, and a constructor parameter for the owner would be production surface
        that nothing but this test uses.
        """
        stats = _stats(RegisteredTokenCountEstimator.CHAR_COUNT)
        stats.record_tool_usage("find_symbol", "hello world", "result")
        first = stats.get_stats("find_symbol")

        # occupy the owner thread until released, so that a recording queued behind it cannot yet apply
        release = threading.Event()
        entered = threading.Event()

        def hold_owner() -> None:
            entered.set()
            release.wait()

        threading.Thread(target=lambda: stats._owner("find_symbol").run(hold_owner), daemon=True).start()
        assert entered.wait(1)
        done: Future[None] = Future()
        threading.Thread(
            target=lambda: (stats.record_tool_usage("find_symbol", "held", "result"), done.set_result(None)), daemon=True
        ).start()

        # reads answer from the entries as they stand while the owner is busy
        assert stats.get_stats("find_symbol") == first
        assert stats.get_tool_stats_dict() == {
            "find_symbol": {"num_times_called": 1, "input_tokens": first.input_tokens, "output_tokens": first.output_tokens}
        }

        release.set()
        done.result(timeout=1)
        second = stats.get_stats("find_symbol")
        assert second.num_times_called == 2
        assert second.output_tokens == 2 * first.output_tokens
        assert second.input_tokens > first.input_tokens

    def test_a_recording_of_one_tool_waits_on_no_recording_of_another(self, monkeypatch: pytest.MonkeyPatch) -> None:
        stats = _stats(RegisteredTokenCountEstimator.CHAR_COUNT)
        release, entered = threading.Event(), threading.Event()
        after_call = ToolUsageStats.Entry.after_call

        def held_for_the_first_tool(entry: ToolUsageStats.Entry, input_tokens: int, output_tokens: int) -> ToolUsageStats.Entry:
            if not entered.is_set():
                entered.set()
                assert release.wait(5)
            return after_call(entry, input_tokens, output_tokens)

        monkeypatch.setattr(ToolUsageStats.Entry, "after_call", held_for_the_first_tool)
        held = threading.Thread(target=lambda: stats.record_tool_usage("find_symbol", "x", "y"), daemon=True)
        held.start()
        try:
            assert entered.wait(5)
            stats.record_tool_usage("read_file", "x", "y")
            assert stats.get_stats("read_file").num_times_called == 1
        finally:
            release.set()
            held.join(5)
        assert stats.get_stats("find_symbol").num_times_called == 1

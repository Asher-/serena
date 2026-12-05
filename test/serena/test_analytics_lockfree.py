from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor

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


class TestToolUsageStatsUnderConcurrentRecording:
    def test_every_concurrent_call_is_counted(self) -> None:
        stats = _stats(RegisteredTokenCountEstimator.CHAR_COUNT)
        num_threads, calls_per_thread = 8, 200

        def record(_: int) -> None:
            for _ in range(calls_per_thread):
                stats.record_tool_usage("find_symbol", "abcd", "ef")

        with ThreadPoolExecutor(max_workers=num_threads) as executor:
            list(executor.map(record, range(num_threads)))
        stats.close()

        entry = stats.get_stats("find_symbol")
        assert entry.num_times_called == num_threads * calls_per_thread
        assert entry.input_tokens == num_threads * calls_per_thread * stats._estimate_token_count("abcd")
        assert entry.output_tokens == num_threads * calls_per_thread * stats._estimate_token_count("ef")

    def test_a_recorded_call_is_reflected_once_the_stats_close(self) -> None:
        stats = _stats(RegisteredTokenCountEstimator.CHAR_COUNT)

        stats.record_tool_usage("read_file", "x", "y")
        stats.close()

        assert stats.get_tool_stats_dict()["read_file"]["num_times_called"] == 1

    def test_clear_discards_the_calls_recorded_before_it(self) -> None:
        stats = _stats(RegisteredTokenCountEstimator.CHAR_COUNT)
        stats.record_tool_usage("read_file", "x", "y")

        stats.clear()
        stats.close()

        assert stats.get_tool_stats_dict() == {}

    def test_close_keeps_the_calls_recorded_before_it_and_a_later_recording_does_nothing(self) -> None:
        stats = _stats(RegisteredTokenCountEstimator.CHAR_COUNT)
        stats.record_tool_usage("read_file", "x", "y")

        stats.close()
        stats.record_tool_usage("read_file", "x", "y")
        stats.clear()

        assert stats.get_tool_stats_dict()["read_file"]["num_times_called"] == 1

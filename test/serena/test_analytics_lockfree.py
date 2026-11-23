from concurrent.futures import ThreadPoolExecutor

from serena.analytics import RegisteredTokenCountEstimator, ToolUsageStats


class TestToolUsageStatsUnderConcurrentRecording:
    def test_every_concurrent_call_is_counted(self) -> None:
        stats = ToolUsageStats(RegisteredTokenCountEstimator.CHAR_COUNT)
        num_threads, calls_per_thread = 8, 200

        def record(_: int) -> None:
            for _ in range(calls_per_thread):
                stats.record_tool_usage("find_symbol", "abcd", "ef")

        with ThreadPoolExecutor(max_workers=num_threads) as executor:
            list(executor.map(record, range(num_threads)))

        entry = stats.get_stats("find_symbol")
        assert entry.num_times_called == num_threads * calls_per_thread
        assert entry.input_tokens == num_threads * calls_per_thread * stats._estimate_token_count("abcd")
        assert entry.output_tokens == num_threads * calls_per_thread * stats._estimate_token_count("ef")

    def test_a_recorded_call_is_visible_to_the_recording_thread_at_once(self) -> None:
        stats = ToolUsageStats(RegisteredTokenCountEstimator.CHAR_COUNT)

        stats.record_tool_usage("read_file", "x", "y")

        assert stats.get_tool_stats_dict()["read_file"]["num_times_called"] == 1

    def test_clear_discards_the_calls_recorded_before_it(self) -> None:
        stats = ToolUsageStats(RegisteredTokenCountEstimator.CHAR_COUNT)
        stats.record_tool_usage("read_file", "x", "y")

        stats.clear()

        assert stats.get_tool_stats_dict() == {}

    def test_close_keeps_the_calls_recorded_before_it_and_a_later_recording_does_nothing(self) -> None:
        stats = ToolUsageStats(RegisteredTokenCountEstimator.CHAR_COUNT)
        stats.record_tool_usage("read_file", "x", "y")

        stats.close()
        stats.record_tool_usage("read_file", "x", "y")
        stats.clear()

        assert stats.get_tool_stats_dict()["read_file"]["num_times_called"] == 1

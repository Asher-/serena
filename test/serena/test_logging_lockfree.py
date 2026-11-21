import logging
import threading
from concurrent.futures import ThreadPoolExecutor

from serena.util.logging import MemoryLogHandler


def _record(msg: str) -> logging.LogRecord:
    return logging.LogRecord("test", logging.INFO, __file__, 1, msg, None, None)


def _await_processed(handler: MemoryLogHandler, count: int) -> list[str]:
    messages_seen = threading.Event()

    def on_emit(_msg: str) -> None:
        if len(handler.get_log_messages().messages) >= count:
            messages_seen.set()

    handler.add_emit_callback(on_emit)
    handler.emit(_record("sentinel"))
    assert messages_seen.wait(timeout=5)
    return [m for m in handler.get_log_messages().messages if not m.endswith("sentinel")]


class TestMemoryLogHandlerUnderConcurrentEmits:
    def test_every_concurrently_emitted_message_is_buffered_once(self) -> None:
        handler = MemoryLogHandler(max_messages=None)
        num_threads, per_thread = 8, 100
        try:

            def emit(thread_idx: int) -> None:
                for i in range(per_thread):
                    handler.emit(_record(f"t{thread_idx}-m{i}"))

            with ThreadPoolExecutor(max_workers=num_threads) as executor:
                list(executor.map(emit, range(num_threads)))

            messages = _await_processed(handler, num_threads * per_thread + 1)
            suffixes = sorted(m.rsplit(" ", 1)[-1] for m in messages)
            assert suffixes == sorted(f"t{t}-m{i}" for t in range(num_threads) for i in range(per_thread))
        finally:
            handler.close()

    def test_the_buffer_keeps_the_newest_messages_with_their_history_index(self) -> None:
        handler = MemoryLogHandler(max_messages=3)
        try:
            for i in range(5):
                handler.emit(_record(f"m{i}"))
            _await_processed(handler, 3)

            log_messages = handler.get_log_messages()
            assert log_messages.max_idx == 5
            assert [m.rsplit(" ", 1)[-1] for m in log_messages.messages] == ["m3", "m4", "sentinel"]
            assert [m.rsplit(" ", 1)[-1] for m in handler.get_log_messages(from_idx=5).messages] == ["sentinel"]
        finally:
            handler.close()

    def test_clear_discards_the_messages_emitted_before_it(self) -> None:
        handler = MemoryLogHandler(max_messages=None)
        try:
            for i in range(10):
                handler.emit(_record(f"m{i}"))

            handler.clear_log_messages()

            log_messages = handler.get_log_messages()
            assert log_messages.messages == []
            assert log_messages.max_idx == -1
        finally:
            handler.close()

    def test_clears_racing_close_all_return_with_the_buffer_cleared(self) -> None:
        handler = MemoryLogHandler(max_messages=None)
        for i in range(10):
            handler.emit(_record(f"m{i}"))
        num_clearers = 8
        start = threading.Barrier(num_clearers + 1)

        def clear() -> None:
            start.wait()
            handler.clear_log_messages()

        clearers = [threading.Thread(target=clear) for _ in range(num_clearers)]
        for clearer in clearers:
            clearer.start()
        start.wait()
        handler.close()
        for clearer in clearers:
            clearer.join(timeout=1)

        assert not any(clearer.is_alive() for clearer in clearers)
        assert handler.get_log_messages().messages == []

    def test_messages_emitted_after_a_clear_are_reported_from_index_zero(self) -> None:
        handler = MemoryLogHandler(max_messages=None)
        try:
            for i in range(10):
                handler.emit(_record(f"before{i}"))
            handler.clear_log_messages()
            handler.emit(_record("after0"))

            messages = _await_processed(handler, 2)

            log_messages = handler.get_log_messages()
            assert [m.rsplit(" ", 1)[-1] for m in messages] == ["after0"]
            assert log_messages.max_idx == 1
            assert [m.rsplit(" ", 1)[-1] for m in handler.get_log_messages(from_idx=1).messages] == ["sentinel"]
        finally:
            handler.close()

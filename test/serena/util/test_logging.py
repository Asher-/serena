# SPDX-License-Identifier: GPL-3.0-or-later

import gc
import logging
import threading
import weakref

from serena.util.logging import MemoryLogHandler


def test_memory_log_handler_close_drains_queue_and_releases_worker() -> None:
    handler = MemoryLogHandler()
    worker = handler.worker_thread
    handler_reference = weakref.ref(handler)
    record = logging.LogRecord("test", logging.INFO, __file__, 1, "queued message", (), None)

    handler.emit(record)
    handler.close()
    worker.join(timeout=2)

    assert not worker.is_alive()
    assert handler.get_log_messages().messages[0].endswith("queued message")

    del handler
    gc.collect()
    assert handler_reference() is None


def test_memory_log_handler_can_close_from_emit_callback() -> None:
    handler = MemoryLogHandler()
    worker = handler.worker_thread
    record = logging.LogRecord("test", logging.INFO, __file__, 1, "close handler", (), None)

    def close_handler(_: str) -> None:
        handler.close()

    handler.add_emit_callback(close_handler)
    handler.emit(record)
    worker.join(timeout=2)

    assert not worker.is_alive()


def test_memory_log_handler_keeps_only_the_messages_emitted_before_close() -> None:
    handler = MemoryLogHandler()
    worker = handler.worker_thread

    handler.emit(logging.LogRecord("test", logging.INFO, __file__, 1, "before close", (), None))
    handler.close()
    worker.join(timeout=2)
    handler.emit(logging.LogRecord("test", logging.INFO, __file__, 1, "after close", (), None))

    assert [message.rsplit(" - ", 1)[-1] for message in handler.get_log_messages().messages] == ["before close"]


def test_memory_log_handler_buffers_formatted_records_a_logger_hands_it_from_many_threads() -> None:
    handler = MemoryLogHandler(max_messages=None)
    logger = logging.getLogger("test.memory_log_handler.integration")
    logger.propagate = False
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    threads, per_thread = 4, 25
    all_seen = threading.Event()
    seen: list[str] = []

    def on_emit(message: str) -> None:
        seen.append(message)
        if len(seen) == threads * per_thread:
            all_seen.set()

    handler.add_emit_callback(on_emit)
    try:
        workers = [
            threading.Thread(target=lambda index=index: [logger.info("thread %d message %d", index, number) for number in range(per_thread)])
            for index in range(threads)
        ]
        for thread in workers:
            thread.start()
        for thread in workers:
            thread.join(timeout=2)

        assert all_seen.wait(timeout=2)
        messages = handler.get_log_messages().messages
        assert sorted(message.split(" - ", 1)[-1] for message in messages) == sorted(
            f"thread {index} message {number}" for index in range(threads) for number in range(per_thread)
        )
        assert all(message.startswith("INFO") for message in messages)
    finally:
        logger.removeHandler(handler)
        handler.close()

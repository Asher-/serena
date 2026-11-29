# SPDX-License-Identifier: GPL-3.0-or-later

import gc
import logging
import threading
import weakref
from collections.abc import Iterator

import pytest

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


_THREADS, _PER_THREAD = 4, 25
"""the number of threads logging at once, and the number of messages each logs"""


@pytest.fixture
def logger_and_handler() -> Iterator[tuple[logging.Logger, MemoryLogHandler]]:
    """:return: a logger of this test only, handing its records to a handler that keeps every message"""
    handler = MemoryLogHandler(max_messages=None)
    logger = logging.getLogger("test.memory_log_handler.integration")
    logger.propagate = False
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    yield logger, handler
    logger.removeHandler(handler)
    handler.close()


@pytest.fixture
def messages_logged_from_many_threads(logger_and_handler: tuple[logging.Logger, MemoryLogHandler]) -> list[str]:
    """:return: the handler's messages once ``_THREADS`` threads each logged ``_PER_THREAD`` and its callback saw all"""
    logger, handler = logger_and_handler
    all_seen = threading.Event()
    seen: list[str] = []

    def on_emit(message: str) -> None:
        seen.append(message)
        if len(seen) == _THREADS * _PER_THREAD:
            all_seen.set()

    handler.add_emit_callback(on_emit)
    workers = [
        threading.Thread(target=lambda index=index: [logger.info("thread %d message %d", index, number) for number in range(_PER_THREAD)])
        for index in range(_THREADS)
    ]
    for thread in workers:
        thread.start()
    for thread in workers:
        thread.join(timeout=2)
    assert all_seen.wait(timeout=2)
    return handler.get_log_messages().messages


def test_memory_log_handler_buffers_every_record_a_logger_hands_it_from_many_threads(messages_logged_from_many_threads: list[str]) -> None:
    assert sorted(message.split(" - ", 1)[-1] for message in messages_logged_from_many_threads) == sorted(
        f"thread {index} message {number}" for index in range(_THREADS) for number in range(_PER_THREAD)
    )


def test_memory_log_handler_formats_the_records_a_logger_hands_it_from_many_threads(messages_logged_from_many_threads: list[str]) -> None:
    assert all(message.startswith("INFO") for message in messages_logged_from_many_threads)


def test_memory_log_handler_closed_twice_queues_one_stop() -> None:
    handler = MemoryLogHandler()
    worker = handler.worker_thread

    handler.close()
    handler.close()
    worker.join(timeout=2)

    assert not worker.is_alive()
    assert handler._log_queue.qsize() == 0, "a second close must not queue a stop no worker takes"


def test_memory_log_handler_runs_every_callback_after_one_that_raises() -> None:
    handler = MemoryLogHandler()
    seen: list[str] = []
    both_seen = threading.Event()

    def failing(_: str) -> None:
        raise RuntimeError("callback failure")

    def recording(message: str) -> None:
        seen.append(message)
        if len(seen) == 2:
            both_seen.set()

    handler.add_emit_callback(failing)
    handler.add_emit_callback(recording)
    try:
        for text in ("first", "second"):
            handler.emit(logging.LogRecord("test", logging.INFO, __file__, 1, text, (), None))
        assert both_seen.wait(timeout=2)
        assert [message.rsplit(" - ", 1)[-1] for message in handler.get_log_messages().messages] == ["first", "second"]
    finally:
        handler.close()

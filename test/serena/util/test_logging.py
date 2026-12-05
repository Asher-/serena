# SPDX-License-Identifier: GPL-3.0-or-later

import gc
import io
import logging
import threading
import time
import weakref
from collections.abc import Iterator
from pathlib import Path

import pytest

from serena.util.logging import MemoryLogHandler, QueuedLogDelivery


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


class _RecordingSink(logging.Handler):
    """
    A sink recording the messages it is handed, whose writes wait while it is held.
    """

    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []
        self.released = threading.Event()
        self.released.set()
        self.received = threading.Event()

    def emit(self, record: logging.LogRecord) -> None:
        self.released.wait(timeout=2)
        self.messages.append(record.getMessage())
        self.received.set()


def _delivery_logger(name: str, delivery: "QueuedLogDelivery") -> logging.Logger:
    logger = logging.getLogger(name)
    logger.propagate = False
    logger.handlers = [delivery.handler]
    logger.setLevel(logging.INFO)
    return logger


def test_queued_log_delivery_log_call_returns_while_sink_write_is_blocked() -> None:
    sink = _RecordingSink()
    sink.released.clear()
    delivery = QueuedLogDelivery([sink])
    logger = _delivery_logger("test.queued.blocked", delivery)
    try:
        start = time.perf_counter()
        logger.info("first")
        logger.info("second")
        elapsed = time.perf_counter() - start

        assert elapsed < 0.2
        assert sink.messages == []
    finally:
        sink.released.set()
        delivery.stop()
    assert sink.messages == ["first", "second"]


def test_queued_log_delivery_delivers_every_record_to_every_sink_in_emission_order() -> None:
    sinks = [_RecordingSink(), _RecordingSink()]
    delivery = QueuedLogDelivery(sinks)
    logger = _delivery_logger("test.queued.order", delivery)
    per_thread = {f"t{i}": [f"t{i}-{n}" for n in range(_PER_THREAD)] for i in range(_THREADS)}

    def log_all(messages: list[str]) -> None:
        for message in messages:
            logger.info(message)

    threads = [threading.Thread(target=log_all, args=(messages,)) for messages in per_thread.values()]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=2)
    delivery.stop()

    assert sinks[0].messages == sinks[1].messages
    assert len(sinks[0].messages) == _THREADS * _PER_THREAD
    for prefix, messages in per_thread.items():
        assert [m for m in sinks[0].messages if m.startswith(prefix + "-")] == messages


@pytest.mark.parametrize("stderr_is_log_file", [True, False])
def test_queued_log_delivery_writes_a_record_to_the_operator_log_once(tmp_path: Path, stderr_is_log_file: bool) -> None:
    log_path = tmp_path / "serena.log"
    log_path.touch()
    with open(log_path, "a") if stderr_is_log_file else io.StringIO() as stderr:
        delivery = QueuedLogDelivery.to_operator_log(
            formatter=logging.Formatter("%(message)s"),
            memory_log_handler=None,
            stderr=stderr,
            log_path=log_path,
            max_bytes=1 << 20,
            backup_count=1,
        )
        logger = _delivery_logger("test.queued.operator", delivery)
        try:
            logger.info("operator message")
        finally:
            delivery.stop()
            stderr.flush()
        stderr_text = "" if stderr_is_log_file else stderr.getvalue()

    file_text = log_path.read_text()
    assert (file_text + stderr_text).count("operator message") == (1 if stderr_is_log_file else 2)


def test_queued_log_delivery_delivers_no_record_its_handler_filter_rejects() -> None:
    sink = _RecordingSink()
    delivery = QueuedLogDelivery([sink])
    delivery.handler.addFilter(lambda record: record.getMessage() != "rejected")
    logger = _delivery_logger("test.queued.filtered", delivery)
    try:
        logger.info("kept")
        logger.info("rejected")
        logger.info("kept again")
    finally:
        delivery.stop()

    assert sink.messages == ["kept", "kept again"]

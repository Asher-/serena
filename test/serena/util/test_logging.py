# SPDX-License-Identifier: GPL-3.0-or-later

import gc
import logging
import os
import subprocess
import sys
import threading
import time
import weakref
from collections.abc import Iterator
from pathlib import Path

import pytest

from serena.util.logging import AppendingLogHandler, LogRotation, MemoryLogHandler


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


def test_memory_log_handler_log_call_returns_while_another_thread_holds_the_handlers_lock() -> None:
    handler = MemoryLogHandler()
    logger = _appending_logger("test.memory.unlocked", handler)
    handler.acquire()
    try:
        logging_call = threading.Thread(target=lambda: logger.info("logged past the lock"))
        logging_call.start()
        logging_call.join(timeout=2)
        returned = not logging_call.is_alive()
    finally:
        handler.release()
        handler.close()
    handler.worker_thread.join(timeout=2)

    assert returned, "the log call waited for the handler's lock"
    assert handler.get_log_messages().messages[0].endswith("logged past the lock")


def test_memory_log_handler_does_not_buffer_a_record_its_filter_rejects() -> None:
    handler = MemoryLogHandler()
    handler.addFilter(lambda record: record.getMessage() != "rejected")
    logger = _appending_logger("test.memory.filtered", handler)
    for message in ("kept", "rejected"):
        logger.info(message)
    handler.close()
    handler.worker_thread.join(timeout=2)

    assert [message.rsplit(" - ", 1)[-1] for message in handler.get_log_messages().messages] == ["kept"]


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


def _appending_logger(name: str, handler: logging.Handler) -> logging.Logger:
    logger = logging.getLogger(name)
    logger.propagate = False
    logger.handlers = [handler]
    logger.setLevel(logging.INFO)
    return logger


def test_a_record_is_in_the_log_file_once_its_log_call_returns(tmp_path: Path) -> None:
    log_path = tmp_path / "serena.log"
    handler = AppendingLogHandler.to_file(log_path)
    handler.setFormatter(logging.Formatter("%(message)s"))
    try:
        _appending_logger("test.appending.written", handler).info("written at once")

        assert log_path.read_text() == "written at once\n"
    finally:
        handler.close()


def test_a_record_logged_before_a_hard_crash_is_in_the_log_file(tmp_path: Path) -> None:
    log_path = tmp_path / "serena.log"
    crashing = (
        "import logging, os, sys\n"
        "from pathlib import Path\n"
        "from serena.util.logging import AppendingLogHandler\n"
        "logger = logging.getLogger('crash')\n"
        "logger.addHandler(AppendingLogHandler.to_file(Path(sys.argv[1])))\n"
        "logger.warning('the last record before the crash')\n"
        "os._exit(1)\n"
    )

    crash = subprocess.run(
        [sys.executable, "-c", crashing, str(log_path)], env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}, timeout=5, check=False
    )

    assert crash.returncode == 1

    assert log_path.read_text() == "the last record before the crash\n"


def test_concurrent_records_reach_the_log_file_whole_and_each_in_its_threads_order(tmp_path: Path) -> None:
    log_path = tmp_path / "serena.log"
    handler = AppendingLogHandler.to_file(log_path)
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger = _appending_logger("test.appending.concurrent", handler)
    per_thread = {f"t{i}": [f"t{i}-{n}-" + "x" * 200 for n in range(_PER_THREAD)] for i in range(_THREADS)}
    threads = [threading.Thread(target=lambda messages=messages: [logger.info(m) for m in messages]) for messages in per_thread.values()]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=2)
    finally:
        handler.close()

    lines = log_path.read_text().splitlines()
    assert sorted(lines) == sorted(m for messages in per_thread.values() for m in messages)
    for prefix, messages in per_thread.items():
        assert [line for line in lines if line.startswith(prefix + "-")] == messages


def test_a_log_call_returns_while_another_thread_holds_the_handlers_lock(tmp_path: Path) -> None:
    log_path = tmp_path / "serena.log"
    handler = AppendingLogHandler.to_file(log_path)
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger = _appending_logger("test.appending.unlocked", handler)
    handler.acquire()
    try:
        logging_call = threading.Thread(target=lambda: logger.info("logged past the lock"))
        logging_call.start()
        logging_call.join(timeout=2)
        returned = not logging_call.is_alive()
    finally:
        handler.release()
        handler.close()

    assert returned, "the log call waited for the handler's lock"
    assert log_path.read_text() == "logged past the lock\n"


def test_a_record_the_handlers_filter_rejects_is_not_written(tmp_path: Path) -> None:
    log_path = tmp_path / "serena.log"
    handler = AppendingLogHandler.to_file(log_path)
    handler.setFormatter(logging.Formatter("%(message)s"))
    handler.addFilter(lambda record: record.getMessage() != "rejected")
    logger = _appending_logger("test.appending.filtered", handler)
    try:
        for message in ("kept", "rejected", "kept again"):
            logger.info(message)
    finally:
        handler.close()

    assert log_path.read_text() == "kept\nkept again\n"


def test_a_log_file_opened_truncated_starts_empty(tmp_path: Path) -> None:
    log_path = tmp_path / "project-server.log"
    log_path.write_text("an earlier run\n")
    handler = AppendingLogHandler.to_file(log_path, truncate=True)
    handler.setFormatter(logging.Formatter("%(message)s"))
    try:
        _appending_logger("test.appending.truncated", handler).info("this run")
    finally:
        handler.close()

    assert log_path.read_text() == "this run\n"


@pytest.mark.parametrize("stderr_is_log_file", [True, False])
def test_a_record_is_written_to_the_operator_log_once(tmp_path: Path, stderr_is_log_file: bool) -> None:
    log_path = tmp_path / "serena.log"
    log_path.touch()
    stderr_path = log_path if stderr_is_log_file else tmp_path / "stderr.log"
    with open(stderr_path, "a") as stderr:
        handlers = AppendingLogHandler.to_operator_log(formatter=logging.Formatter("%(message)s"), stderr=stderr, log_path=log_path)
        logger = logging.getLogger("test.appending.operator")
        logger.propagate = False
        logger.handlers = list(handlers)
        logger.setLevel(logging.INFO)
        try:
            logger.info("operator message")
        finally:
            for handler in handlers:
                handler.close()

    written = log_path.read_text() + ("" if stderr_is_log_file else stderr_path.read_text())
    assert written.count("operator message") == (1 if stderr_is_log_file else 2)


def test_a_record_whose_write_fails_is_reported_and_the_log_call_returns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    handler = AppendingLogHandler.to_file(tmp_path / "serena.log")
    reported: list[logging.LogRecord] = []
    monkeypatch.setattr(handler, "handleError", reported.append)
    handler.close()

    _appending_logger("test.appending.failed", handler).info("not written")

    assert [record.getMessage() for record in reported] == ["not written"]


def test_closing_a_stderr_handler_leaves_the_stream_writable(tmp_path: Path) -> None:
    with open(tmp_path / "stderr.log", "a") as stderr:
        (handler,) = AppendingLogHandler.to_stderr(stderr)
        handler.close()

        stderr.write("still writable\n")

    assert (tmp_path / "stderr.log").read_text() == "still writable\n"


def _log_files_oldest_first(log_path: Path) -> list[Path]:
    rotated = sorted(log_path.parent.glob(log_path.name + ".*"), key=lambda path: int(path.suffix[1:]), reverse=True)
    return [*rotated, log_path]


def test_no_record_is_lost_across_rotations(tmp_path: Path) -> None:
    log_path = tmp_path / "serena.log"
    handler = AppendingLogHandler.to_file(log_path, rotation=LogRotation(max_bytes=2000, backup_count=1000))
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger = _appending_logger("test.appending.rotated", handler)
    per_thread = {f"t{i}": [f"t{i}-{n}-" + "x" * 200 for n in range(_PER_THREAD)] for i in range(_THREADS)}
    threads = [threading.Thread(target=lambda messages=messages: [logger.info(m) for m in messages]) for messages in per_thread.values()]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=2)
    finally:
        handler.close()

    log_files = _log_files_oldest_first(log_path)
    lines = [line for log_file in log_files for line in log_file.read_text().splitlines()]
    assert len(log_files) > 2
    assert sorted(lines) == sorted(m for messages in per_thread.values() for m in messages)
    for prefix, messages in per_thread.items():
        assert [line for line in lines if line.startswith(prefix + "-")] == messages


def _log_at_once(logger: logging.Logger, messages: list[str]) -> None:
    """Logs each message from a thread of its own, the threads released together by a barrier."""
    barrier = threading.Barrier(len(messages))
    threads = [threading.Thread(target=lambda m=m: (barrier.wait(), logger.info(m))) for m in messages]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=2)


def test_one_crossing_of_the_ceiling_makes_one_rotation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log_path = tmp_path / "serena.log"
    log_path.write_text("p" * 9999 + "\n")
    replace = os.replace
    # holds the rotator inside its rotation while the other crossing writers check the file's size
    monkeypatch.setattr(os, "replace", lambda source, target: (time.sleep(0.05), replace(source, target)))
    handler = AppendingLogHandler.to_file(log_path, rotation=LogRotation(max_bytes=10000, backup_count=5))
    handler.setFormatter(logging.Formatter("%(message)s"))
    messages = [f"crossing-{i}" for i in range(8)]
    try:
        _log_at_once(_appending_logger("test.appending.crossing", handler), messages)
    finally:
        handler.close()

    assert sorted(path.name for path in tmp_path.iterdir()) == ["serena.log", "serena.log.1"]
    lines = [line for log_file in _log_files_oldest_first(log_path) for line in log_file.read_text().splitlines()]
    assert sorted(line for line in lines if line.startswith("crossing-")) == messages


def test_no_more_rotated_files_are_kept_than_the_rotation_keeps(tmp_path: Path) -> None:
    log_path = tmp_path / "serena.log"
    handler = AppendingLogHandler.to_file(log_path, rotation=LogRotation(max_bytes=100, backup_count=5))
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger = _appending_logger("test.appending.kept", handler)
    try:
        for n in range(20):
            logger.info(f"{n:02d}-{'y' * 100}")
    finally:
        handler.close()

    assert sorted(path.name for path in tmp_path.iterdir()) == ["serena.log", *[f"serena.log.{i}" for i in range(1, 6)]]
    assert (tmp_path / "serena.log.1").read_text().startswith("19-")


def _is_open(descriptor: int) -> bool:
    try:
        os.fstat(descriptor)
    except OSError:
        return False
    return True


def test_closing_a_file_handler_closes_its_log_files_descriptor(tmp_path: Path) -> None:
    handler = AppendingLogHandler.to_file(tmp_path / "serena.log")
    descriptor = handler._log.descriptor

    handler.close()

    assert not _is_open(descriptor)


def test_the_descriptor_a_rotation_supersedes_is_closed_once_its_last_record_is_written(tmp_path: Path) -> None:
    handler = AppendingLogHandler.to_file(tmp_path / "serena.log", rotation=LogRotation(max_bytes=100, backup_count=5))
    handler.setFormatter(logging.Formatter("%(message)s"))
    superseded = handler._log.descriptor
    try:
        _appending_logger("test.appending.superseded", handler).info("z" * 100)

        assert handler._log.descriptor != superseded
        assert not _is_open(superseded)
    finally:
        handler.close()


def test_a_writer_whose_generation_a_rotation_supersedes_as_it_starts_writes_to_the_new_generation(tmp_path: Path) -> None:
    log_path = tmp_path / "serena.log"
    handler = AppendingLogHandler.to_file(log_path, rotation=LogRotation(max_bytes=10**6, backup_count=5))
    handler.setFormatter(logging.Formatter("%(message)s"))
    superseded = handler._log

    class _RotatedAsMarked(dict):
        """the writers of the generation, which a rotation supersedes as the first writer marks itself on it"""

        def __setitem__(self, writer: object, value: None) -> None:
            super().__setitem__(writer, value)
            if superseded.rotator.held() is None:
                handler._rotate(superseded)

    superseded.writers = _RotatedAsMarked()
    try:
        _appending_logger("test.appending.superseded.writer", handler).info("written after the rotation")
    finally:
        handler.close()

    assert log_path.read_text() == "written after the rotation\n"
    assert (tmp_path / "serena.log.1").read_text() == ""
    assert not _is_open(superseded.descriptor)

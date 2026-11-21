"""
Readiness decisions a request thread makes while the message dispatch thread handles progress concurrently.

Each test interposes the dispatch thread's progress handling right after the request thread has observed that no
progress is running, and before it records that observation; events, not sleeps, order the two threads.
"""

import threading
from collections.abc import Callable

from solidlsp.language_servers.scala_language_server import IndexingOutcome, MetalsProgressTracker
from solidlsp.language_servers.typescript_language_server import TypeScriptLanguageServer
from solidlsp.settings import SolidLSPSettings

_SETTLING_SNAPSHOT_READ = 2
"""
the read of the outstanding progress after which the interleaving runs: the first read finds no progress, the second is the
settling step's observation, which precedes its recording
"""


class _InterposingSet(set):
    """
    A set that, on the settling snapshot's read of its size, runs a progress interleaving on a dispatch thread before
    answering.
    """

    def __init__(self, interleave: Callable[[], None]) -> None:
        super().__init__()
        self._interleave = interleave
        self._reads = 0

    def __len__(self) -> int:
        size = super().__len__()
        if threading.current_thread() is threading.main_thread():
            self._reads += 1
            if self._reads == _SETTLING_SNAPSHOT_READ:
                _run_on_dispatch_thread(self._interleave)
        return size


class _InterposingDict(dict):
    """
    A dict that, on the settling snapshot's read of its size, runs a progress interleaving on a dispatch thread before
    answering.
    """

    def __init__(self, interleave: Callable[[], None]) -> None:
        super().__init__()
        self._interleave = interleave
        self._reads = 0

    def __len__(self) -> int:
        size = super().__len__()
        if threading.current_thread() is threading.main_thread():
            self._reads += 1
            if self._reads == _SETTLING_SNAPSHOT_READ:
                _run_on_dispatch_thread(self._interleave)
        return size


def _run_on_dispatch_thread(interleave: Callable[[], None]) -> None:
    done = threading.Event()

    def dispatch() -> None:
        try:
            interleave()
        finally:
            done.set()

    threading.Thread(target=dispatch, name="test-dispatch").start()
    assert done.wait(timeout=1)


def _bare_ts_server(interleave: Callable[[TypeScriptLanguageServer], None]) -> TypeScriptLanguageServer:
    server = object.__new__(TypeScriptLanguageServer)
    server._active_progress_tokens = _InterposingSet(lambda: interleave(server))
    server._progress_generation = 0
    server._indexing_complete = threading.Event()
    server._crash_message = None
    server._custom_settings = SolidLSPSettings.CustomLSSettings(None)
    return server


class TestTypeScriptReadinessWithoutProgress:
    def test_a_token_beginning_and_ending_meanwhile_leaves_indexing_complete(self) -> None:
        interleaved = threading.Event()

        def begin_and_end(server: TypeScriptLanguageServer) -> None:
            server._on_progress_begin("t")
            server._on_progress_end("t")
            interleaved.set()

        server = _bare_ts_server(begin_and_end)

        assert server._wait_for_indexing_start_or_completion(timeout=1.0, start_grace=0.0) is True
        assert interleaved.is_set()
        assert "complete=True" in server.describe_indexing_state()

    def test_a_token_beginning_meanwhile_is_waited_for(self) -> None:
        began = threading.Event()

        def begin(server: TypeScriptLanguageServer) -> None:
            server._on_progress_begin("t")
            began.set()

        def end_after_begin() -> None:
            began.wait(timeout=1)
            server._on_progress_end("t")

        server = _bare_ts_server(begin)
        threading.Thread(target=end_after_begin, name="test-dispatch-end").start()

        assert server._wait_for_indexing_start_or_completion(timeout=1.0, start_grace=0.0) is True
        assert "complete=True" in server.describe_indexing_state()


class TestMetalsReadinessWithoutWork:
    def _tracker(self, interleave: Callable[[MetalsProgressTracker], None]) -> MetalsProgressTracker:
        tracker = MetalsProgressTracker()
        tracker._active = _InterposingDict(lambda: interleave(tracker))
        tracker.expect_work()
        return tracker

    def test_a_token_beginning_and_ending_meanwhile_is_counted_and_leaves_the_tracker_idle(self) -> None:
        interleaved = threading.Event()

        def begin_and_end(tracker: MetalsProgressTracker) -> None:
            tracker.on_progress({"token": "t", "value": {"kind": "begin", "title": "compiling"}})
            tracker.on_progress({"token": "t", "value": {"kind": "end"}})
            interleaved.set()

        tracker = self._tracker(begin_and_end)

        assert tracker.wait_until_idle(timeout=1.0, start_grace=0.0, quiet_period=0.05) == IndexingOutcome.IDLE
        assert interleaved.is_set()
        assert "idle=True" in tracker.describe()

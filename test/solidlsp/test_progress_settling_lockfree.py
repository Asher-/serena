"""
Readiness decisions a request thread makes while the message dispatch thread handles progress concurrently.

The dispatch thread's progress handling runs on a thread of its own; events, not sleeps, order it with the request thread.
"""

import threading
from collections.abc import Callable

from solidlsp.language_servers.scala_language_server import IndexingOutcome, MetalsProgressTracker
from solidlsp.language_servers.typescript_language_server import TypeScriptLanguageServer
from solidlsp.settings import SolidLSPSettings

_BOUND = 1.0
"""the seconds within which every wait in these tests ends"""


def _on_dispatch_thread(handling: Callable[[], None]) -> None:
    """
    Runs progress handling on a dispatch thread of its own and waits for it.

    :param handling: the progress handling
    """
    thread = threading.Thread(target=handling, name="test-dispatch")
    thread.start()
    thread.join(timeout=_BOUND)
    assert not thread.is_alive()


class _Waiter:
    """
    A readiness wait running on a request thread of its own.
    """

    def __init__(self, wait: Callable[[], object]) -> None:
        """
        :param wait: the wait, whose result is kept
        """
        self.result: object = None
        self.returned = threading.Event()

        def run() -> None:
            self.result = wait()
            self.returned.set()

        threading.Thread(target=run, name="test-request", daemon=True).start()


def _ts_server() -> TypeScriptLanguageServer:
    server = object.__new__(TypeScriptLanguageServer)
    server._active_progress_tokens = set()
    server._indexing_complete = threading.Event()
    server._indexing_complete.set()
    server._indexing_began = threading.Event()
    server._indexing_began.set()
    server._crash_message = None
    server._custom_settings = SolidLSPSettings.CustomLSSettings(None)
    return server


class TestTypeScriptReadiness:
    def test_progress_beginning_and_ending_after_the_expectation_leaves_indexing_complete(self) -> None:
        server = _ts_server()
        server.expect_indexing()

        def begin_and_end() -> None:
            server._on_progress_begin("t")
            server._on_progress_end("t")

        _on_dispatch_thread(begin_and_end)

        assert server._wait_for_indexing_start_or_completion(timeout=_BOUND, start_grace=_BOUND) is True
        assert "complete=True" in server.describe_indexing_state()

    def test_progress_beginning_after_the_expectation_is_waited_for_until_it_ends(self) -> None:
        server = _ts_server()
        server.expect_indexing()
        _on_dispatch_thread(lambda: server._on_progress_begin("t"))

        waiter = _Waiter(lambda: server._wait_for_indexing_start_or_completion(timeout=_BOUND, start_grace=_BOUND))
        _on_dispatch_thread(lambda: server._on_progress_end("t"))

        assert waiter.returned.wait(timeout=_BOUND)
        assert waiter.result is True

    def test_progress_running_from_before_the_expectation_is_waited_for_until_it_ends(self) -> None:
        server = _ts_server()
        _on_dispatch_thread(lambda: server._on_progress_begin("t"))
        server.expect_indexing()

        waiter = _Waiter(lambda: server._wait_for_indexing_start_or_completion(timeout=_BOUND, start_grace=0.0))
        _on_dispatch_thread(lambda: server._on_progress_end("t"))

        assert waiter.returned.wait(timeout=_BOUND)
        assert waiter.result is True
        assert "complete=True" in server.describe_indexing_state()

    def test_progress_absent_throughout_the_grace_is_readiness(self) -> None:
        server = _ts_server()
        server.expect_indexing()

        assert server._wait_for_indexing_start_or_completion(timeout=_BOUND, start_grace=0.0) is True

    def test_the_wait_for_additional_workspace_indexing_waits_for_the_indexing_it_expected(self) -> None:
        server = _ts_server()
        server._signal_expect_indexing()

        waiter = _Waiter(server._wait_for_additional_workspace_indexing)

        assert not waiter.returned.wait(timeout=0.5), "the wait returned before the indexing it expected began"
        _on_dispatch_thread(lambda: server._on_progress_begin("t"))
        assert not waiter.returned.wait(timeout=0.5), "the wait returned while the indexing it expected was running"
        _on_dispatch_thread(lambda: server._on_progress_end("t"))
        assert waiter.returned.wait(timeout=_BOUND)


class TestMetalsReadiness:
    def test_work_announced_and_ended_after_the_expectation_leaves_the_tracker_idle(self) -> None:
        tracker = MetalsProgressTracker()
        tracker.expect_work()

        def begin_and_end() -> None:
            tracker.on_progress({"token": "t", "value": {"kind": "begin", "title": "compiling"}})
            tracker.on_progress({"token": "t", "value": {"kind": "end"}})

        _on_dispatch_thread(begin_and_end)

        assert tracker.wait_until_idle(timeout=_BOUND, start_grace=_BOUND, quiet_period=0.0) == IndexingOutcome.IDLE
        assert "idle=True" in tracker.describe()

    def test_work_running_from_before_the_expectation_is_waited_for_until_it_ends(self) -> None:
        tracker = MetalsProgressTracker()
        _on_dispatch_thread(lambda: tracker.on_progress({"token": "t", "value": {"kind": "begin", "title": "indexing"}}))
        tracker.expect_work()

        waiter = _Waiter(lambda: tracker.wait_until_idle(timeout=_BOUND, start_grace=0.0, quiet_period=0.0))
        _on_dispatch_thread(lambda: tracker.on_progress({"token": "t", "value": {"kind": "end"}}))

        assert waiter.returned.wait(timeout=_BOUND)
        assert waiter.result == IndexingOutcome.IDLE

    def test_no_work_announced_within_the_grace_is_no_work(self) -> None:
        tracker = MetalsProgressTracker()
        tracker.expect_work()

        assert tracker.wait_until_idle(timeout=_BOUND, start_grace=0.0, quiet_period=0.0) == IndexingOutcome.NO_WORK

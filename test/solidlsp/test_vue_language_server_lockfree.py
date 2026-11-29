# SPDX-License-Identifier: MIT
"""The Vue language server's operational warm-up, exercised without language-server processes."""

import itertools
import threading
from concurrent.futures import Future, ThreadPoolExecutor, wait
from typing import Any

import pytest

from solidlsp.language_servers import vue_language_server
from solidlsp.language_servers.vue_language_server import VueLanguageServer
from solidlsp.ls_config import LanguageServerId
from solidlsp.ls_exceptions import SolidLSPException


class _WarmUpServer(VueLanguageServer):
    """Minimal server whose Vue file indexing fails on its first run and succeeds afterwards."""

    def __init__(self) -> None:
        self.ls_id = LanguageServerId.VUE
        self.server_started = True
        self._has_waited_for_cross_file_references = True
        self._ls_operational_ready_event = threading.Event()
        self._ls_operational_attempts = {}
        self._ls_operational_attempt = 0
        self._runs = itertools.count()
        self.num_runs = 0

    def _ensure_vue_files_indexed_on_ts_server(self) -> None:
        self.num_runs = next(self._runs) + 1
        if self.num_runs == 1:
            raise RuntimeError("indexing failed")

    def start_warm_up(self) -> None:
        wait([self._begin_ls_operational_warm_up(0)])


def test_requests_after_a_failed_warm_up_start_exactly_one_fresh_warm_up() -> None:
    server = _WarmUpServer()
    server.start_warm_up()
    num_requests = 16
    start = threading.Barrier(num_requests)

    def request(_: int) -> None:
        start.wait()
        server._ensure_ls_operational()

    with ThreadPoolExecutor(max_workers=num_requests) as executor:
        list(executor.map(request, range(num_requests)))

    assert server.num_runs == 2


class _ObservedFuture(Future):
    """a future that tells when a caller first waits on its outcome"""

    def __init__(self) -> None:
        super().__init__()
        self.waiting = threading.Event()

    def result(self, timeout: float | None = None) -> Any:
        self.waiting.set()
        return super().result(timeout)


class _HeldWarmUpServer(_WarmUpServer):
    """Server whose first Vue file indexing is held until released, then fails."""

    def __init__(self) -> None:
        super().__init__()
        self.indexing, self.release = threading.Event(), threading.Event()

    def _ensure_vue_files_indexed_on_ts_server(self) -> None:
        if self.num_runs == 0:
            self.indexing.set()
            assert self.release.wait(1)
        super()._ensure_vue_files_indexed_on_ts_server()


def test_a_request_waiting_on_a_failed_warm_up_receives_its_failure_and_only_a_later_request_warms_up_anew(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(vue_language_server, "Future", _ObservedFuture)
    server = _HeldWarmUpServer()
    attempt = server._begin_ls_operational_warm_up(0)
    assert server.indexing.wait(1)
    waiting = ThreadPoolExecutor(max_workers=1).submit(server._ensure_ls_operational)
    assert attempt.waiting.wait(1)

    server.release.set()

    failure = waiting.exception(timeout=1)
    assert isinstance(failure, SolidLSPException)
    assert isinstance(failure.__cause__, RuntimeError)
    assert server.num_runs == 1
    server._ensure_ls_operational()
    assert server.num_runs == 2


def test_a_caller_asking_for_an_attempt_already_started_receives_that_attempt() -> None:
    server = _HeldWarmUpServer()
    attempt = server._begin_ls_operational_warm_up(0)

    assert server._begin_ls_operational_warm_up(0) is attempt
    server.release.set()
    wait([attempt])
    assert server.num_runs == 1


class _UnstartableWarmUpThread(threading.Thread):
    """a thread that cannot start when it is a warm-up thread"""

    def start(self) -> None:
        if self.name.startswith("vue-ls-operational-warmup-"):
            raise RuntimeError("can't start new thread")
        super().start()


def test_an_attempt_whose_thread_cannot_start_fails_and_a_later_request_warms_up_anew(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _WarmUpServer()
    server._runs = itertools.count(1)
    with monkeypatch.context() as patched:
        patched.setattr(threading, "Thread", _UnstartableWarmUpThread)
        with pytest.raises(RuntimeError, match="can't start new thread"):
            server._begin_ls_operational_warm_up(0)

    assert isinstance(server._ls_operational_attempts[0].exception(), RuntimeError)
    server._ensure_ls_operational()
    assert server.num_runs == 2
    server._ensure_ls_operational()
    assert sorted(server._ls_operational_attempts) == [0, 1]


class _FailingWarmUpServer(_WarmUpServer):
    """Server whose Vue file indexing always fails with a language-server error."""

    def _ensure_vue_files_indexed_on_ts_server(self) -> None:
        raise SolidLSPException("indexing failed")


def test_a_language_server_error_of_a_warm_up_reaches_the_request_unwrapped() -> None:
    server = _FailingWarmUpServer()
    server.start_warm_up()

    with pytest.raises(SolidLSPException, match="indexing failed") as failure:
        server._ensure_ls_operational()

    assert failure.value.__cause__ is None
    assert sorted(server._ls_operational_attempts) == [0, 1]


def test_a_warm_up_of_a_stopping_server_fails_and_a_request_is_refused() -> None:
    server = _WarmUpServer()
    server.server_started = False
    server.start_warm_up()

    assert isinstance(server._ls_operational_attempts[0].exception(), SolidLSPException)
    with pytest.raises(SolidLSPException, match="Language Server not started"):
        server._ensure_ls_operational()
    assert server.num_runs == 0


def test_a_request_before_any_warm_up_is_refused() -> None:
    with pytest.raises(SolidLSPException, match="Language Server not started"):
        _WarmUpServer()._ensure_ls_operational()


class _FirstWarmUpServer(_WarmUpServer):
    """Server that has not yet waited for cross-file reference readiness, and needs no time for it."""

    def __init__(self) -> None:
        super().__init__()
        self._has_waited_for_cross_file_references = False
        self._runs = itertools.count(1)

    def _get_wait_time_for_cross_file_referencing(self) -> float:
        return 0


def test_a_first_warm_up_waits_for_cross_file_references_once() -> None:
    server = _FirstWarmUpServer()
    server.start_warm_up()

    server._ensure_ls_operational()

    assert server._has_waited_for_cross_file_references
    assert server._ls_operational_ready_event.is_set()

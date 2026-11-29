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

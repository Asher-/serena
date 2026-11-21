# SPDX-License-Identifier: MIT
"""The Vue language server's operational warm-up, exercised without language-server processes."""

import itertools
import threading
from concurrent.futures import ThreadPoolExecutor

from solidlsp.language_servers.vue_language_server import VueLanguageServer
from solidlsp.ls_config import LanguageServerId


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
        self._begin_ls_operational_warm_up(0).wait()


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

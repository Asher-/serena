"""
The waits of a call journal's resumes, observed at the future each waits on.
"""

import queue
import threading
from concurrent.futures import Future
from typing import Any

import pytest

from serena import call_journal


def observed_waits(monkeypatch: pytest.MonkeyPatch) -> "queue.SimpleQueue[threading.Thread]":
    """
    :param monkeypatch: gives the journal's calls the observed futures, for the calling test alone
    :return: the threads that begin to wait for the end of a call received or claimed from now on, as each begins
    """
    waits: queue.SimpleQueue[threading.Thread] = queue.SimpleQueue()

    class _ObservedFuture(Future):
        def result(self, timeout: float | None = None) -> Any:
            if not self.done():
                waits.put(threading.current_thread())
            return super().result(timeout)

    monkeypatch.setattr(call_journal, "Future", _ObservedFuture)
    return waits

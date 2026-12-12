"""
The waits on the events of a module, observed as each begins.
"""

import queue
import threading
from types import ModuleType

import pytest


def observed_event_waits(monkeypatch: pytest.MonkeyPatch, module: ModuleType) -> "queue.SimpleQueue[threading.Thread]":
    """
    :param monkeypatch: gives the module the observed events, for the calling test alone
    :param module: a module that makes its events as ``Event()``; those it makes from now on are observed
    :return: the threads that begin to wait on an observed event not yet set, as each begins
    """
    waits: queue.SimpleQueue[threading.Thread] = queue.SimpleQueue()

    class _ObservedEvent(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            if not self.is_set():
                waits.put(threading.current_thread())
            return super().wait(timeout)

    monkeypatch.setattr(module, "Event", _ObservedEvent)
    return waits

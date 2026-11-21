"""
A bridge that is garbage collected stops the process it started, which no signal that ends serena reaches. The stop is
done on the bridge's own thread, since a collection may run on any thread and must not wait on another.
"""

import threading

import pytest

from solidlsp.structural.bridge_process import StructuralBridge

_GATE_TIMEOUT = 5.0
"""the seconds the test waits for the stop; a bound on a hang, never the ordering under test"""


def test_a_collected_bridge_closes(monkeypatch: pytest.MonkeyPatch) -> None:
    closed = threading.Event()
    monkeypatch.setattr(StructuralBridge, "_close", lambda _self: closed.set())
    bridge = StructuralBridge(["true"], "test")

    del bridge

    assert closed.wait(timeout=_GATE_TIMEOUT), "the collected bridge was never stopped"

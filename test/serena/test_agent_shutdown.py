"""
The agent's shutdown frees its resources and signals its process to end, even when freeing them fails.
"""

import errno
import os
import signal
import threading
from collections.abc import Iterator

import pytest

from serena.agent import SerenaAgent
from serena.config.serena_config import SerenaConfig
from solidlsp.structural.bridge_process import StructuralBridge


@pytest.fixture
def agent() -> Iterator[SerenaAgent]:
    a = SerenaAgent(serena_config=SerenaConfig(gui_log_window=False, web_dashboard=False))
    yield a
    SerenaAgent.on_shutdown(a, timeout=0.5)


@pytest.fixture
def signals(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, int]]:
    """The signals the process sends, recorded rather than delivered."""
    sent: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "kill", lambda process_id, signal_number: sent.append((process_id, signal_number)))
    return sent


def test_shutdown_tears_the_agent_down_and_signals_the_process_to_end(agent: SerenaAgent, signals: list[tuple[int, int]]) -> None:
    agent.shutdown()

    assert signals == [(os.getpid(), signal.SIGTERM)]


def test_a_shutdown_ending_the_process_releases_the_structural_bridges(agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch) -> None:
    released: list[bool] = []
    release_every = StructuralBridge.release_every
    # each release of every bridge of the process is recorded, then made
    monkeypatch.setattr(StructuralBridge, "release_every", lambda: released.append(True) or release_every())

    agent.on_shutdown(timeout=0.5, ending_process=True)

    assert released == [True]


def test_shutdown_signals_the_process_to_end_even_when_teardown_raises(
    agent: SerenaAgent, signals: list[tuple[int, int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing_teardown(timeout: float = 2.0) -> None:
        raise RuntimeError("a project's language server would not stop")

    monkeypatch.setattr(agent, "on_shutdown", failing_teardown)

    with pytest.raises(RuntimeError):
        agent.shutdown()

    assert signals == [(os.getpid(), signal.SIGTERM)]


@pytest.fixture
def first_signal(monkeypatch: pytest.MonkeyPatch) -> tuple[list[tuple[int, int]], threading.Event]:
    """The signals the process sends, recorded rather than delivered, and an event set once the first is sent."""
    sent: list[tuple[int, int]] = []
    sent_once = threading.Event()

    def record(process_id: int, signal_number: int) -> None:
        sent.append((process_id, signal_number))
        sent_once.set()

    monkeypatch.setattr(os, "kill", record)
    return sent, sent_once


def test_an_agent_ends_its_process_on_descriptor_exhaustion_until_it_has_shut_down(
    agent: SerenaAgent, first_signal: tuple[list[tuple[int, int]], threading.Event]
) -> None:
    """
    Descriptor exhaustion reported while the agent is live ends its process through the agent's shutdown, which runs
    off the reporting thread; once the agent has shut down, a further exhaustion ends nothing through it.
    """
    from solidlsp.util.descriptor_exhaustion import DescriptorExhaustion

    signals, sent_once = first_signal
    DescriptorExhaustion.report(OSError(errno.EMFILE, "Too many open files"), "a site")
    DescriptorExhaustion.report(OSError(errno.EMFILE, "Too many open files"), "a site")

    assert sent_once.wait(timeout=10.0), "the process was never signalled to end"
    assert signals == [(os.getpid(), signal.SIGTERM)]


def test_descriptor_exhaustion_reported_after_the_agent_shut_down_ends_nothing(
    agent: SerenaAgent, signals: list[tuple[int, int]]
) -> None:
    """Descriptor exhaustion reported once the agent has shut down ends nothing through it."""
    from solidlsp.util.descriptor_exhaustion import DescriptorExhaustion

    SerenaAgent.on_shutdown(agent, timeout=0.5)
    DescriptorExhaustion.report(OSError(errno.EMFILE, "Too many open files"), "a site")

    assert signals == []

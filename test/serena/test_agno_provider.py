"""
The agno agent provider's creation of its one agent: an agent created is returned to every later caller, of callers
asking at once exactly one creates it while the others wait for it, and a failed creation withdraws the election, so
that a caller waiting on it, or a later one, creates anew. The agent's real creation, which loads a Serena agent, is
replaced in a subclass of the provider.
"""

import threading
from collections.abc import Callable
from concurrent.futures import Future
from types import SimpleNamespace
from typing import Any

import pytest

from serena import agno
from serena.agno import SerenaAgnoAgentProvider

_MODEL: Any = object()


class _ObservedEvent(threading.Event):
    """an event that tells when a caller first waits on it"""

    def __init__(self) -> None:
        super().__init__()
        self.waiting = threading.Event()

    def wait(self, timeout: float | None = None) -> bool:
        self.waiting.set()
        return super().wait(timeout)


def _in_thread(call: Callable[[], Any]) -> Future:
    future: Future = Future()

    def run() -> None:
        try:
            future.set_result(call())
        except BaseException as e:
            future.set_exception(e)

    threading.Thread(target=run, daemon=True).start()
    return future


@pytest.fixture(autouse=True)
def elections(monkeypatch: pytest.MonkeyPatch) -> dict:
    """
    The provider's elections, empty for each test, and its events observed. The module's threading is replaced rather
    than the event given to the provider: a parameter for it would be production surface that nothing but these tests uses.
    """
    creations: dict = {}
    monkeypatch.setattr(SerenaAgnoAgentProvider, "_creations", creations)
    monkeypatch.setattr(agno, "threading", SimpleNamespace(Event=_ObservedEvent))
    return creations


def _provider(create: Callable[[Any], Any]) -> type[SerenaAgnoAgentProvider]:
    """
    :param create: the creation of the agent, given the model.
    :return: a provider with no agent yet, whose creation is the given one.
    """

    class Provider(SerenaAgnoAgentProvider):
        _agent = None

        @classmethod
        def _create_agent(cls, model: Any) -> Any:
            return create(model)

    return Provider


def test_an_agent_created_is_returned_to_a_later_caller_without_creating_again() -> None:
    created: list[Any] = []
    provider = _provider(lambda model: created.append(model) or SimpleNamespace(model=model))

    agent = provider.get_agent(_MODEL)

    assert provider.get_agent(_MODEL) is agent
    assert agent.model is _MODEL
    assert created == [_MODEL]


def test_of_callers_asking_at_once_one_creates_the_agent_and_the_other_waits_and_receives_it(elections: dict) -> None:
    creating, release = threading.Event(), threading.Event()
    created: list[Any] = []

    def create(model: Any) -> Any:
        creating.set()
        assert release.wait(1)
        created.append(SimpleNamespace())
        return created[-1]

    provider = _provider(create)
    creator = _in_thread(lambda: provider.get_agent(_MODEL))
    assert creating.wait(1)
    waiter = _in_thread(lambda: provider.get_agent(_MODEL))
    assert elections[SerenaAgnoAgentProvider].waiting.wait(1)

    release.set()

    assert creator.result(timeout=1) is created[0]
    assert waiter.result(timeout=1) is created[0]
    assert len(created) == 1


def test_a_failed_creation_reaches_its_caller_and_the_caller_waiting_on_it_creates_anew(elections: dict) -> None:
    creating, release = threading.Event(), threading.Event()
    error = RuntimeError("the language server failed to start")
    created: list[Any] = []

    def create(model: Any) -> Any:
        if not creating.is_set():
            creating.set()
            assert release.wait(1)
            raise error
        created.append(SimpleNamespace())
        return created[-1]

    provider = _provider(create)
    failing = _in_thread(lambda: provider.get_agent(_MODEL))
    assert creating.wait(1)
    waiter = _in_thread(lambda: provider.get_agent(_MODEL))
    assert elections[SerenaAgnoAgentProvider].waiting.wait(1)

    release.set()

    assert failing.exception(timeout=1) is error
    assert waiter.result(timeout=1) is created[0]
    assert provider.get_agent(_MODEL) is created[0]
    assert len(created) == 1

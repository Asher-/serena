"""
The agno agent provider's creation of its one agent: an agent created is returned to every later caller, of callers
asking at once exactly one creates it while the others wait for it, and a failed creation reaches every caller waiting
on it and withdraws the election, so that only a later caller creates anew. The agent's real creation, which loads a
Serena agent, is replaced in a subclass of the provider.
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


class _ObservedFuture(Future):
    """a future that tells when a caller first waits on it"""

    def __init__(self) -> None:
        super().__init__()
        self.waiting = threading.Event()

    def result(self, timeout: float | None = None) -> Any:
        self.waiting.set()
        return super().result(timeout)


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
    The provider's elections, empty for each test, and their futures observed. The module's Future is replaced rather
    than the future given to the provider: a parameter for it would be production surface that nothing but these tests uses.
    """
    creations: dict = {}
    monkeypatch.setattr(SerenaAgnoAgentProvider, "_creations", creations)
    monkeypatch.setattr(agno, "Future", _ObservedFuture)
    return creations


def _creator_and_waiter(provider: type[SerenaAgnoAgentProvider], creating: threading.Event, elections: dict) -> tuple[Future, Future]:
    """
    :param provider: the provider to ask for its agent.
    :param creating: the event its creation sets once it has begun.
    :param elections: the provider's elections.
    :return: the outcomes of a caller that creates the agent and of a caller that, asking once the creation has begun,
        waits for it.
    """
    creator = _in_thread(lambda: provider.get_agent(_MODEL))
    assert creating.wait(1)
    waiter = _in_thread(lambda: provider.get_agent(_MODEL))
    assert elections[SerenaAgnoAgentProvider].waiting.wait(1)
    return creator, waiter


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

    creator, waiter = _creator_and_waiter(_provider(create), creating, elections)
    release.set()

    assert creator.result(timeout=1) is created[0]
    assert waiter.result(timeout=1) is created[0]
    assert len(created) == 1


def test_a_failed_creation_reaches_its_caller_and_the_caller_waiting_on_it_and_only_a_later_caller_creates_anew(
    elections: dict,
) -> None:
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
    failing, waiter = _creator_and_waiter(provider, creating, elections)
    release.set()

    assert failing.exception(timeout=1) is error
    assert waiter.exception(timeout=1) is error
    assert created == []
    assert provider.get_agent(_MODEL) is created[0]
    assert len(created) == 1

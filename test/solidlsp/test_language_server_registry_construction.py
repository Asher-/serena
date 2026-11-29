"""
The language-server registry singleton: a construction that fails reaches every caller waiting on it and is not kept,
so that only the next call constructs it anew.
"""

import threading
from collections.abc import Callable
from concurrent.futures import Future
from typing import Any

import pytest

from solidlsp import ls_config
from solidlsp.ls_config import LanguageServerRegistry


class _ObservedFuture(Future):
    """a future that tells when a caller first waits on it"""

    def __init__(self) -> None:
        super().__init__()
        self.waiting = threading.Event()

    def result(self, timeout: float | None = None) -> Any:
        self.waiting.set()
        return super().result(timeout)


@pytest.fixture(autouse=True)
def elections(monkeypatch: pytest.MonkeyPatch) -> dict:
    """
    The registry's elections, empty for each test with no singleton yet, and their futures observed. The module's Future
    is replaced rather than the future given to the registry: a parameter for it would be production surface that nothing
    but these tests uses.
    """
    constructions: dict = {}
    monkeypatch.setattr(LanguageServerRegistry, "_instance", None)
    monkeypatch.setattr(LanguageServerRegistry, "_constructions", constructions)
    monkeypatch.setattr(ls_config, "Future", _ObservedFuture)
    return constructions


def _construct_failing_first(
    monkeypatch: pytest.MonkeyPatch, error: BaseException, constructing: threading.Event, release: threading.Event
) -> list[bool]:
    """
    Replaces the registry's construction with one whose first run sets ``constructing``, waits for ``release`` and raises
    ``error``, and whose later runs construct the registry.

    :return: the constructions run, appended to as each begins
    """
    construct = LanguageServerRegistry.__init__
    constructions: list[bool] = []

    def construct_failing_first(registry: LanguageServerRegistry, _singleton: bool) -> None:
        constructions.append(_singleton)
        if len(constructions) == 1:
            constructing.set()
            assert release.wait(1)
            raise error
        construct(registry, _singleton)

    monkeypatch.setattr(LanguageServerRegistry, "__init__", construct_failing_first)
    return constructions


def _in_thread(call: Callable[[], Any]) -> Future:
    future: Future = Future()

    def run() -> None:
        try:
            future.set_result(call())
        except BaseException as e:
            future.set_exception(e)

    threading.Thread(target=run, daemon=True).start()
    return future


def test_a_call_after_a_failed_construction_constructs_the_registry_anew(monkeypatch: pytest.MonkeyPatch) -> None:
    released = threading.Event()
    released.set()
    constructions = _construct_failing_first(monkeypatch, RuntimeError("the first construction failed"), threading.Event(), released)

    with pytest.raises(RuntimeError, match="the first construction failed"):
        LanguageServerRegistry.get_instance()
    registry = LanguageServerRegistry.get_instance()

    assert isinstance(registry, LanguageServerRegistry)
    assert LanguageServerRegistry.get_instance() is registry
    assert len(constructions) == 2


def test_a_failed_construction_reaches_the_caller_waiting_on_it_and_only_a_later_call_constructs_anew(
    monkeypatch: pytest.MonkeyPatch, elections: dict
) -> None:
    constructing, release = threading.Event(), threading.Event()
    error = RuntimeError("the first construction failed")
    constructions = _construct_failing_first(monkeypatch, error, constructing, release)
    failing = _in_thread(LanguageServerRegistry.get_instance)
    assert constructing.wait(1)
    waiter = _in_thread(LanguageServerRegistry.get_instance)
    assert elections[LanguageServerRegistry].waiting.wait(1)

    release.set()

    assert failing.exception(timeout=1) is error
    assert waiter.exception(timeout=1) is error
    assert len(constructions) == 1
    assert isinstance(LanguageServerRegistry.get_instance(), LanguageServerRegistry)
    assert len(constructions) == 2


def test_a_discovery_failing_once_the_singleton_exists_keeps_the_singleton_and_its_failed_election(
    monkeypatch: pytest.MonkeyPatch, elections: dict
) -> None:
    error = RuntimeError("the discovery failed")

    def discover_failing() -> None:
        raise error

    monkeypatch.setattr(LanguageServerRegistry, "_discover_language_server_registrations_from_entry_points", discover_failing)

    with pytest.raises(RuntimeError, match="the discovery failed"):
        LanguageServerRegistry.get_instance()

    assert elections[LanguageServerRegistry].exception() is error
    assert LanguageServerRegistry.get_instance() is LanguageServerRegistry._instance
    assert isinstance(LanguageServerRegistry._instance, LanguageServerRegistry)

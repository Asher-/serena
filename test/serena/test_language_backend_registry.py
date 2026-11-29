"""
Behaviour of :class:`LanguageBackendRegistry` when many threads ask for it first at once.
"""

import importlib.metadata
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any
from unittest.mock import MagicMock

import pytest

from serena import language_backend
from serena.language_backend import LanguageBackendRegistry


@pytest.fixture
def discovered(monkeypatch: pytest.MonkeyPatch) -> tuple[type[LanguageBackendRegistry], MagicMock, MagicMock]:
    """
    :return: a registry type no other test has instantiated, the backend its discovery finds, and the registration
        function, discovered at an entry point, that registers the backend through the registry
    """

    class FreshRegistry(LanguageBackendRegistry):
        """A registry type no other test has instantiated."""

    backend = MagicMock(get_key=MagicMock(return_value="plugin-backend"))
    registration = MagicMock(side_effect=lambda: FreshRegistry.get_instance().register(backend))
    entry_point = MagicMock(load=MagicMock(return_value=registration))
    monkeypatch.setattr(importlib.metadata, "entry_points", lambda group: [entry_point])
    return FreshRegistry, backend, registration


def test_threads_asking_for_the_registry_at_once_share_one_registry_holding_the_discovered_backends(
    discovered: tuple[type[LanguageBackendRegistry], MagicMock, MagicMock],
) -> None:
    fresh_registry, backend, registration = discovered
    thread_count = 16
    start = threading.Barrier(thread_count)

    def ask(_: int) -> LanguageBackendRegistry:
        start.wait()
        registry = fresh_registry.get_instance()
        assert registry.resolve("plugin-backend") is backend
        return registry

    with ThreadPoolExecutor(max_workers=thread_count) as pool:
        registries = list(pool.map(ask, range(thread_count)))

    assert isinstance(registries[0], fresh_registry)
    assert all(registry is registries[0] for registry in registries)
    registration.assert_called_once_with()


def test_a_registration_function_can_register_through_the_registry_it_is_discovered_by(
    discovered: tuple[type[LanguageBackendRegistry], MagicMock, MagicMock],
) -> None:
    fresh_registry, backend, _ = discovered

    assert fresh_registry.get_instance().resolve("plugin-backend") is backend


class _ObservedFuture(Future):
    """a future that tells when a request first waits on it"""

    def __init__(self) -> None:
        super().__init__()
        self.waiting = threading.Event()

    def result(self, timeout: float | None = None) -> Any:
        self.waiting.set()
        return super().result(timeout)


def test_a_request_during_a_creation_waits_for_it_and_receives_the_created_registry(
    monkeypatch: pytest.MonkeyPatch, discovered: tuple[type[LanguageBackendRegistry], MagicMock, MagicMock]
) -> None:
    fresh_registry, backend, registration = discovered
    discovering, release = threading.Event(), threading.Event()
    register = registration.side_effect
    registration.side_effect = lambda: (discovering.set(), release.wait(1), register())
    monkeypatch.setattr(language_backend, "Future", _ObservedFuture)
    with ThreadPoolExecutor(max_workers=2) as pool:
        creator = pool.submit(fresh_registry.get_instance)
        assert discovering.wait(1)
        waiter = pool.submit(fresh_registry.get_instance)
        assert LanguageBackendRegistry._instances_by_type[fresh_registry].waiting.wait(1)
        release.set()

        assert waiter.result(timeout=1) is creator.result(timeout=1)
    assert waiter.result().resolve("plugin-backend") is backend
    registration.assert_called_once_with()


def test_a_failed_creation_reaches_its_request_and_a_later_request_creates_anew() -> None:
    error = RuntimeError("the registry could not be created")

    class FailingOnceRegistry(LanguageBackendRegistry):
        failed = False

        def __init__(self, _singleton: bool) -> None:
            if not FailingOnceRegistry.failed:
                FailingOnceRegistry.failed = True
                raise error
            super().__init__(_singleton)

    with pytest.raises(RuntimeError, match="the registry could not be created"):
        FailingOnceRegistry.get_instance()

    assert FailingOnceRegistry not in LanguageBackendRegistry._instances_by_type
    assert isinstance(FailingOnceRegistry.get_instance(), FailingOnceRegistry)

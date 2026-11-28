"""
Behaviour of :class:`LanguageBackendRegistry` when many threads ask for it first at once.
"""

import importlib.metadata
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock

import pytest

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

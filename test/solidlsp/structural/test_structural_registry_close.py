"""
The structural backends end at an explicit close of their registry, never at collection
(decision://serena/lock_removal/backend_close_and_store_read_your_writes).
"""

from __future__ import annotations

import importlib
import inspect
from unittest.mock import MagicMock

import pytest

from solidlsp.structural.registry import StructuralBackendRegistry


def _closable() -> MagicMock:
    backend = MagicMock()
    backend.close = MagicMock()
    return backend


def test_close_closes_every_backend_made_and_a_second_close_closes_none_again() -> None:
    registry = StructuralBackendRegistry()
    go, rust = _closable(), _closable()
    registry.register("go", [".go"], lambda: go)
    registry.register("rust", [".rs"], lambda: rust)
    registry.register("json", [".json"], _closable)
    assert registry.for_language("go") is go
    assert registry.for_language("rust") is rust

    registry.close()
    registry.close()

    go.close.assert_called_once_with()
    rust.close.assert_called_once_with()


def test_a_backend_without_close_is_left_as_it_is() -> None:
    registry = StructuralBackendRegistry()
    plain = object()
    registry.register("plain", [".plain"], lambda: plain)  # type: ignore[arg-type,return-value]
    assert registry.for_language("plain") is plain

    registry.close()


@pytest.mark.parametrize("module", ["csharp", "go", "java", "ruby", "rust", "swift", "typescript"])
def test_no_bridge_backend_ends_its_bridge_at_collection(module: str) -> None:
    backend_module = importlib.import_module(f"solidlsp.structural.backends.{module}")
    backends = [cls for _, cls in inspect.getmembers(backend_module, inspect.isclass) if cls.__module__ == backend_module.__name__]
    assert backends
    assert not [cls.__name__ for cls in backends if "__del__" in vars(cls)]


def test_a_bridge_ends_only_at_its_close() -> None:
    from solidlsp.structural.bridge_process import StructuralBridge

    assert "__del__" not in vars(StructuralBridge)
    assert not hasattr(StructuralBridge, "close_soon")


def test_a_registration_replacing_a_made_backend_closes_it() -> None:
    registry = StructuralBackendRegistry()
    first, second = _closable(), _closable()
    registry.register("go", [".go"], lambda: first)
    assert registry.for_language("go") is first

    registry.register("go", [".go"], lambda: second)

    first.close.assert_called_once_with()
    assert registry.for_language("go") is second
    second.close.assert_not_called()


def test_a_registry_of_a_real_backend_replaces_and_closes_it_and_makes_it_anew_after() -> None:
    from solidlsp.structural.backends.json import JsonStructuralLanguage

    registry = StructuralBackendRegistry()
    registry.register("json", [".json"], JsonStructuralLanguage)
    made = registry.for_relative_path("config/settings.json")
    assert isinstance(made, JsonStructuralLanguage)

    registry.register("JSON", [".JSON"], JsonStructuralLanguage)
    remade = registry.for_relative_path("other.json")
    registry.close()

    assert isinstance(remade, JsonStructuralLanguage) and remade is not made
    assert registry.for_language("json") is not remade

"""
The language-server registry singleton: a construction that fails is not kept, so that the next call constructs it anew.
"""

import pytest

from solidlsp.ls_config import LanguageServerRegistry


def test_a_call_after_a_failed_construction_constructs_the_registry_anew(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(LanguageServerRegistry, "_instance", None)
    monkeypatch.setattr(LanguageServerRegistry, "_constructions", {})
    construct = LanguageServerRegistry.__init__
    constructions: list[bool] = []

    def construct_failing_first(registry: LanguageServerRegistry, _singleton: bool) -> None:
        constructions.append(_singleton)
        if len(constructions) == 1:
            raise RuntimeError("the first construction failed")
        construct(registry, _singleton)

    monkeypatch.setattr(LanguageServerRegistry, "__init__", construct_failing_first)

    with pytest.raises(RuntimeError, match="the first construction failed"):
        LanguageServerRegistry.get_instance()
    registry = LanguageServerRegistry.get_instance()

    assert isinstance(registry, LanguageServerRegistry)
    assert LanguageServerRegistry.get_instance() is registry
    assert len(constructions) == 2

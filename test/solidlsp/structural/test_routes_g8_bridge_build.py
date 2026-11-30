"""
Routes of :mod:`solidlsp.structural.bridge_build` that no other test reaches in the test's own process: a build whose
claim another process holds, a claim taken once that build was published, a toolchain command writing no product and
the abstract build. The claim file and the toolchain command are stand-ins; nothing is built and no process is started.
"""

from pathlib import Path
from types import SimpleNamespace

import pytest

from solidlsp.structural import bridge_build
from solidlsp.structural.bridge_build import ArtifactBuilder, PublishedArtifact, ToolchainBuilder
from solidlsp.structural.errors import ParseError


class _Builder(ArtifactBuilder):
    def __init__(self) -> None:
        super().__init__("test")
        self.builds = 0

    def build(self, path: Path) -> None:
        self.builds += 1
        path.touch()


def _claim_file(took: bool, publish_on_claim: bool, publish_on_await: bool) -> type:
    """:return: a stand-in for :class:`ClaimFile` whose claim is taken or held by process 7, as given."""

    class _ClaimFile:
        def __init__(self, path: Path, signalled: bool) -> None:
            self._ready = path.with_name(path.name.removesuffix(".build") + ".ready")

        def claim(self) -> SimpleNamespace:
            if publish_on_claim:
                self._ready.touch()
            return SimpleNamespace(took=took, holder_tag="7")

        def await_holder(self, outcome: SimpleNamespace) -> None:
            if publish_on_await:
                self._ready.touch()

        def release(self) -> None:
            pass

    return _ClaimFile


def test_a_build_published_by_the_process_holding_its_claim_is_used(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bridge_build, "ClaimFile", _claim_file(took=False, publish_on_claim=False, publish_on_await=True))
    builder = _Builder()

    assert PublishedArtifact(tmp_path / "product", builder).ensure() == tmp_path / "product"
    assert builder.builds == 0


def test_a_build_whose_claim_holder_ended_unpublished_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bridge_build, "ClaimFile", _claim_file(took=False, publish_on_claim=False, publish_on_await=False))

    with pytest.raises(ParseError, match="by process 7 failed or its process ended"):
        PublishedArtifact(tmp_path / "product", _Builder()).ensure()


def test_a_claim_taken_once_the_product_was_published_builds_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bridge_build, "ClaimFile", _claim_file(took=True, publish_on_claim=True, publish_on_await=False))
    builder = _Builder()

    assert PublishedArtifact(tmp_path / "product", builder).ensure() == tmp_path / "product"
    assert builder.builds == 0


class _Toolchain(ToolchainBuilder):
    def build(self, path: Path) -> None:
        self._run(["make", "product"], path.parent, path)


def test_a_toolchain_command_writing_no_product_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bridge_build.supervise, "run", lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout="", stderr=""))

    with pytest.raises(ParseError, match="reported success but wrote no product"):
        _Toolchain("test").build(tmp_path / "product")


class _Abstract(ArtifactBuilder):
    def build(self, path: Path) -> None:
        super().build(path)  # type: ignore[safe-super]


def test_the_abstract_build_does_nothing(tmp_path: Path) -> None:
    _Abstract("test").build(tmp_path / "product")

    assert not (tmp_path / "product").exists()

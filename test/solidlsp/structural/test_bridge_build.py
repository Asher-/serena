"""
A bridge's build product, ensured by concurrent sessions that each find it absent, ends as the one complete product of a
single build, and every session uses that product.
"""

import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from solidlsp.structural.bridge_build import ArtifactBuilder, PublishedArtifact

_SESSIONS = 8


class _OverlappingBuilder(ArtifactBuilder):
    """A build that writes its product in two parts, the second only once every session's build has written its first."""

    def __init__(self, identity: int, all_started: threading.Barrier, directory: bool) -> None:
        self._identity = identity
        self._all_started = all_started
        self._directory = directory

    def build(self, staging: Path) -> Path:
        product = staging / "product"
        content_file = product / "content" if self._directory else product
        content_file.parent.mkdir(parents=True, exist_ok=True)

        content_file.write_text(f"first part of build {self._identity}\n")
        self._all_started.wait(timeout=5)
        with content_file.open("a") as written:
            written.write(f"second part of build {self._identity}\n")
        return product


@pytest.mark.parametrize("directory", [False, True], ids=["file", "directory"])
def test_concurrent_sessions_end_with_the_one_complete_product_of_a_single_build(tmp_path: Path, directory: bool) -> None:
    published = tmp_path / "bridge" / "out" / "product"
    all_started = threading.Barrier(_SESSIONS)

    def session(identity: int) -> str:
        path = PublishedArtifact(published, _OverlappingBuilder(identity, all_started, directory)).ensure()
        return ((path / "content") if directory else path).read_text()

    with ThreadPoolExecutor(max_workers=_SESSIONS) as pool:
        seen = list(pool.map(session, range(_SESSIONS)))

    complete = {f"first part of build {i}\nsecond part of build {i}\n" for i in range(_SESSIONS)}
    assert len(set(seen)) == 1
    assert seen[0] in complete


def test_a_session_finding_the_product_published_uses_it_without_building(tmp_path: Path) -> None:
    published = tmp_path / "product"
    published.write_text("published\n")

    class _UnexpectedBuilder(ArtifactBuilder):
        def build(self, staging: Path) -> Path:
            raise AssertionError("built although the product was published")

    assert PublishedArtifact(published, _UnexpectedBuilder()).ensure().read_text() == "published\n"

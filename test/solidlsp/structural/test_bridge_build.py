"""
A bridge's build product, ensured by concurrent first uses that each find it absent, is built once, by one of them,
and every use gets it; a builder that ends mid-build is taken over by one of the uses that waited for it.
"""

import multiprocessing
import os
import select
import signal
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from solidlsp.structural.bridge_build import ArtifactBuilder, PublishedArtifact

_BOUND = 1.0
"""the seconds within which every wait in these tests ends"""

_SESSIONS = 8


class _CountingBuilder(ArtifactBuilder):
    """A build that records itself and writes a file or a directory product."""

    def __init__(self, builds: list[int], identity: int, directory: bool) -> None:
        self._builds = builds
        self._identity = identity
        self._directory = directory

    def build(self, path: Path) -> None:
        self._builds.append(self._identity)
        content_file = path / "content" if self._directory else path
        content_file.parent.mkdir(parents=True, exist_ok=True)
        content_file.write_text(f"build {self._identity}\n")


@pytest.mark.parametrize("directory", [False, True], ids=["file", "directory"])
def test_concurrent_first_uses_in_one_process_run_one_build_and_all_get_its_product(tmp_path: Path, directory: bool) -> None:
    published = tmp_path / "bridge" / "out" / "product"
    builds: list[int] = []
    all_ready = threading.Barrier(_SESSIONS, timeout=_BOUND)

    def use(identity: int) -> str:
        all_ready.wait()
        path = PublishedArtifact(published, _CountingBuilder(builds, identity, directory)).ensure()
        return ((path / "content") if directory else path).read_text()

    with ThreadPoolExecutor(max_workers=_SESSIONS) as pool:
        seen = list(pool.map(use, range(_SESSIONS)))

    assert len(builds) == 1
    assert seen == [f"build {builds[0]}\n"] * _SESSIONS


def test_a_use_finding_the_product_published_uses_it_without_building(tmp_path: Path) -> None:
    published = tmp_path / "product"
    PublishedArtifact(published, _CountingBuilder([], 0, directory=False)).ensure()

    class _UnexpectedBuilder(ArtifactBuilder):
        def build(self, path: Path) -> None:
            raise AssertionError("built although the product was published")

    assert PublishedArtifact(published, _UnexpectedBuilder()).ensure().read_text() == "build 0\n"


def test_a_product_left_by_a_build_that_did_not_complete_is_built_again(tmp_path: Path) -> None:
    published = tmp_path / "product"
    published.write_text("partial\n")
    builds: list[int] = []

    assert PublishedArtifact(published, _CountingBuilder(builds, 1, directory=False)).ensure().read_text() == "build 1\n"
    assert builds == [1]


class _HeldBuilder(ArtifactBuilder):
    """A build in a process of its own that reports its start and writes its product only once released."""

    def __init__(self, started: int, release: int) -> None:
        self._started = started
        self._release = release

    def build(self, path: Path) -> None:
        os.write(self._started, f"{os.getpid()}\n".encode())
        os.read(self._release, 1)
        path.write_text(f"build {os.getpid()}\n")


class _ColdStart:
    """Processes that each ensure one absent product at once, reporting the builds that start and the uses that end."""

    def __init__(self, published: Path, count: int) -> None:
        self._started_read, started_write = os.pipe()
        release_read, self._release_write = os.pipe()
        self._done_read, done_write = os.pipe()

        def use() -> None:
            path = PublishedArtifact(published, _HeldBuilder(started_write, release_read)).ensure()
            os.write(done_write, path.read_text().encode())

        context = multiprocessing.get_context("fork")
        self.processes = [context.Process(target=use) for _ in range(count)]
        for process in self.processes:
            process.start()

    def started_build(self) -> int:
        """:return: the pid of the next process whose build started"""
        assert select.select([self._started_read], [], [], _BOUND)[0], "no build started"
        return int(os.read(self._started_read, 64).decode().split()[0])

    def release_build(self) -> None:
        os.write(self._release_write, b"x")

    def uses_ended(self, count: int) -> list[str]:
        """:return: the product each of the given number of uses got, as they end"""
        seen = b""
        while seen.count(b"\n") < count:
            assert select.select([self._done_read], [], [], _BOUND)[0], "a use did not end"
            seen += os.read(self._done_read, 4096)
        return seen.decode().splitlines()

    def no_other_build_started(self) -> bool:
        return not select.select([self._started_read], [], [], 0)[0]

    def reap(self, pid: int) -> None:
        """Waits for the process of the given pid to end, as its parent does, so that it no longer counts as running."""
        process = next(process for process in self.processes if process.pid == pid)
        process.join(timeout=_BOUND)
        assert process.exitcode is not None

    def join(self) -> None:
        for process in self.processes:
            process.join(timeout=_BOUND)


def test_processes_racing_a_cold_start_run_one_build_and_all_get_its_product(tmp_path: Path) -> None:
    cold_start = _ColdStart(tmp_path / "product", 3)

    builder = cold_start.started_build()
    cold_start.release_build()
    seen = cold_start.uses_ended(3)
    cold_start.join()

    assert seen == [f"build {builder}"] * 3
    assert cold_start.no_other_build_started()


@pytest.mark.parametrize("reaped", [True, False], ids=["reaped", "unreaped"])
def test_a_builder_killed_mid_build_is_taken_over_by_one_waiting_process(tmp_path: Path, reaped: bool) -> None:
    """
    A killed builder that its parent has not reaped is still reported as running; the waiting processes observe its end
    nonetheless, and one of them takes over within the bound.
    """
    cold_start = _ColdStart(tmp_path / "product", 3)

    killed = cold_start.started_build()
    os.kill(killed, signal.SIGKILL)
    if reaped:
        cold_start.reap(killed)
    taker = cold_start.started_build()
    cold_start.release_build()
    seen = cold_start.uses_ended(2)
    cold_start.join()

    assert taker != killed
    assert seen == [f"build {taker}"] * 2
    assert cold_start.no_other_build_started()
    assert list(tmp_path.glob(f"*{killed}-*.held")) == []

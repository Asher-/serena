"""
A bridge's build product, ensured by concurrent first uses that each find it absent, is built once, by one of them,
and every use gets it; a build that fails or whose builder ends fails the uses that waited for it, and the next use
builds.
"""

import logging
import multiprocessing
import os
import select
import signal
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from solidlsp.structural.bridge_build import ArtifactBuilder, PublishedArtifact
from solidlsp.structural.errors import ParseError

_BOUND = 1.0
"""the seconds within which every wait in these tests ends"""

_SESSIONS = 8


class _CountingBuilder(ArtifactBuilder):
    """A build that records itself and writes a file or a directory product."""

    def __init__(self, builds: list[int], identity: int, directory: bool) -> None:
        super().__init__("test")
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

    assert PublishedArtifact(published, _UnexpectedBuilder("test")).ensure().read_text() == "build 0\n"


def test_a_product_left_by_a_build_that_did_not_complete_is_built_again(tmp_path: Path) -> None:
    published = tmp_path / "product"
    published.write_text("partial\n")
    builds: list[int] = []

    assert PublishedArtifact(published, _CountingBuilder(builds, 1, directory=False)).ensure().read_text() == "build 1\n"
    assert builds == [1]


_FAILED = "failed"
"""what a use that got no product reports"""


class _HeldBuilder(ArtifactBuilder):
    """A build in a process of its own that reports its start and writes its product, or fails, only once told to."""

    FAIL = b"f"
    """the byte telling the build to fail"""

    def __init__(self, started: int, release: int) -> None:
        super().__init__("test")
        self._started = started
        self._release = release

    def build(self, path: Path) -> None:
        os.write(self._started, f"{os.getpid()}\n".encode())
        if os.read(self._release, 1) == self.FAIL:
            raise ParseError(language_key=self.language_key, source_preview="", detail="told to fail")
        path.write_text(f"build {os.getpid()}\n")


class _ReportWaiting(logging.Handler):
    """Reports, as a line on the descriptor, a use that logs that it waits for the build of another process."""

    def __init__(self, descriptor: int) -> None:
        super().__init__()
        self._descriptor = descriptor

    def emit(self, record: logging.LogRecord) -> None:
        if "is awaited" in record.msg:
            os.write(self._descriptor, b"waiting\n")


class _ColdStart:
    """Processes that each ensure one absent product at once, reporting the builds that start and the uses that end."""

    def __init__(self, published: Path, count: int) -> None:
        self._started_read, started_write = os.pipe()
        release_read, self._release_write = os.pipe()
        self._done_read, done_write = os.pipe()
        self._waiting_read, waiting_write = os.pipe()

        def use() -> None:
            logger = logging.getLogger("solidlsp.structural.bridge_build")
            logger.setLevel(logging.INFO)
            logger.addHandler(_ReportWaiting(waiting_write))
            try:
                report = PublishedArtifact(published, _HeldBuilder(started_write, release_read)).ensure().read_text()
            except ParseError:
                report = f"{_FAILED}\n"
            os.write(done_write, report.encode())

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

    def fail_build(self) -> None:
        os.write(self._release_write, _HeldBuilder.FAIL)

    def uses_waiting(self, count: int) -> None:
        """Waits until the given number of uses have lost the claim of the build and wait for it."""
        self._lines(self._waiting_read, count, "a use did not wait")

    def uses_ended(self, count: int) -> list[str]:
        """:return: the product each of the given number of uses got, as they end"""
        return self._lines(self._done_read, count, "a use did not end")

    @staticmethod
    def _lines(descriptor: int, count: int, failure: str) -> list[str]:
        """:return: the given number of lines, as they can be read from the descriptor"""
        seen = b""
        while seen.count(b"\n") < count:
            assert select.select([descriptor], [], [], _BOUND)[0], failure
            seen += os.read(descriptor, 4096)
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
def test_a_builder_killed_mid_build_fails_the_processes_waiting_for_it_and_the_next_use_builds(tmp_path: Path, reaped: bool) -> None:
    """A killed builder its parent has not reaped still counts as running; the waiting processes and the next use see it end."""
    published = tmp_path / "product"
    cold_start = _ColdStart(published, 3)

    killed = cold_start.started_build()
    cold_start.uses_waiting(2)
    os.kill(killed, signal.SIGKILL)
    if reaped:
        cold_start.reap(killed)
    waited = cold_start.uses_ended(2)

    builds: list[int] = []
    product = PublishedArtifact(published, _CountingBuilder(builds, 1, directory=False)).ensure()
    cold_start.join()

    assert waited == [_FAILED] * 2
    assert cold_start.no_other_build_started()
    assert product.read_text() == "build 1\n"
    assert builds == [1]
    assert list(tmp_path.glob(f"*{killed}-*.held")) == []


def test_a_failed_build_fails_the_processes_waiting_for_it_and_the_next_use_builds(tmp_path: Path) -> None:
    published = tmp_path / "product"
    cold_start = _ColdStart(published, 3)

    cold_start.started_build()
    cold_start.uses_waiting(2)
    cold_start.fail_build()
    seen = cold_start.uses_ended(3)
    cold_start.join()

    assert seen == [_FAILED] * 3
    assert cold_start.no_other_build_started()
    assert PublishedArtifact(published, _CountingBuilder([], 1, directory=False)).ensure().read_text() == "build 1\n"

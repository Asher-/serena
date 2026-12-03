"""
The killed-builder interleaving of decision://serena/lock_removal/residue_rulings_207_208
(killed_builder_candidate_interleaving), made deterministic: this process reads the claim file's holder
before any process has created the claim file; a builder process then claims the build, starts it and is
killed and reaped; this process's take then finds the claim held by an ended process and takes it over.
Neither the killed builder's signal nor anything else of its build may remain.

The holder read is wrapped (FileTakeover.holder) because no public route places a whole process's claim,
build and death between that read and the take that follows it.
"""

import multiprocessing
import os
import select
import signal
from pathlib import Path

import pytest

from solidlsp.structural.bridge_build import ArtifactBuilder, PublishedArtifact
from solidlsp.util.file_takeover import FileTakeover

_BOUND = 5.0
"""the seconds within which every wait in this test ends"""


class _Builder(ArtifactBuilder):
    """Writes a product naming the building process; optionally reports its start and blocks until killed."""

    def __init__(self, started: int | None = None, release: int | None = None) -> None:
        super().__init__("test")
        self._started = started
        self._release = release

    def build(self, path: Path) -> None:
        if self._started is not None and self._release is not None:
            os.write(self._started, f"{os.getpid()}\n".encode())
            os.read(self._release, 1)
        path.write_text(f"build {os.getpid()}\n")


def _fork_gated_builder(published: Path) -> tuple[multiprocessing.process.BaseProcess, int, int]:
    """
    Forks a builder process that, once its go pipe is written, builds ``published``, reports its pid as its build starts
    and blocks in the build until killed.

    :return: the process, the write end of its go pipe, and the read end its build reports its start on
    """
    started_read, started_write = os.pipe()
    release_read, _release_write = os.pipe()
    go_read, go_write = os.pipe()

    def builder_process() -> None:
        os.read(go_read, 1)
        PublishedArtifact(published, _Builder(started_write, release_read)).ensure()

    # forked before this process's use begins, so that it shares none of that use's state
    process = multiprocessing.get_context("fork").Process(target=builder_process)
    process.start()
    return process, go_write, started_read


def _kill_started_builder(process: multiprocessing.process.BaseProcess, started_read: int, reaped: bool) -> int:
    """
    Kills the builder process once its build has started, and reaps it if ``reaped``.

    :return: the killed builder's pid
    """
    assert select.select([started_read], [], [], _BOUND)[0], "no build started"
    pid = int(os.read(started_read, 64).decode().split()[0])
    assert pid == process.pid
    os.kill(pid, signal.SIGKILL)
    # the sentinel becomes readable as the process ends, before and without its reaping
    assert select.select([process.sentinel], [], [], _BOUND)[0], "the killed builder did not end"
    if reaped:
        process.join(timeout=_BOUND)
        assert process.exitcode == -signal.SIGKILL
    return pid


def _kill_builder_at_first_holder_read(
    monkeypatch: pytest.MonkeyPatch, process: multiprocessing.process.BaseProcess, go_write: int, started_read: int, reaped: bool
) -> list[int]:
    """
    Makes this process's first read of the claim file's holder, which finds no claim, let the builder process claim and
    start its build and then kill it, before the read returns.

    :return: the pid of the killed builder, once it has been killed
    """
    killed: list[int] = []
    original_holder = FileTakeover.holder

    def holder_then_killed_builder(self: FileTakeover) -> object:
        previous = original_holder(self)
        if killed:
            return previous
        assert previous is None, "the claim file existed before the builder started"
        os.write(go_write, b"g")
        killed.append(_kill_started_builder(process, started_read, reaped))
        return previous

    monkeypatch.setattr(FileTakeover, "holder", holder_then_killed_builder)
    return killed


@pytest.mark.parametrize("reaped", [True, False], ids=["reaped", "unreaped"])
def test_a_builder_killed_between_a_takers_holder_read_and_its_take_leaves_no_signal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reaped: bool
) -> None:
    published = tmp_path / "product"
    process, go_write, started_read = _fork_gated_builder(published)
    killed = _kill_builder_at_first_holder_read(monkeypatch, process, go_write, started_read, reaped)
    try:
        product = PublishedArtifact(published, _Builder()).ensure()
    finally:
        process.join(timeout=_BOUND)

    assert killed, "the builder process did not run between the holder read and the take"
    assert product.read_text() == f"build {os.getpid()}\n"
    left = sorted(p.name for p in tmp_path.iterdir())
    assert list(tmp_path.glob(f"*{killed[0]}-*.held")) == [], left
    # nothing of the killed build is left beside the product but the claim and the marker
    assert [
        name for name in left if name.startswith(".product.") and not name.startswith(".product.build") and name != ".product.ready"
    ] == [], left

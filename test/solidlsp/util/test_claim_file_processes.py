import os
import select
import signal
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from solidlsp.util import claim_file
from solidlsp.util.claim_file import ClaimFile
from solidlsp.util.file_takeover import FileTakeover


def test_a_claim_held_by_a_live_process_is_refused_naming_it_and_taken_over_once_it_ends(tmp_path: Path) -> None:
    path = tmp_path / "resource.claim"
    took_read, took_write = os.pipe()
    end_read, end_write = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(took_read)
        os.close(end_write)
        os.write(took_write, b"1" if ClaimFile(path).try_claim() else b"0")
        os.read(end_read, 1)
        os._exit(0)
    os.close(took_write)
    os.close(end_read)
    try:
        assert os.read(took_read, 1) == b"1"

        refused = ClaimFile(path).claim()
        assert not refused.took and refused.ended_tags == ()
        assert refused.holder_tag == f"{pid}-{psutil.Process(pid).create_time()!r}"
        assert not ClaimFile(path).try_claim()
    finally:
        os.close(end_write)
        assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 0
        os.close(took_read)

    taken = ClaimFile(path).claim()
    assert taken.took and taken.holder_tag is None
    assert taken.ended_tags == (refused.holder_tag,)


def test_a_signalled_claim_whose_holder_was_killed_and_not_reaped_is_taken_after_the_wait_for_its_end(tmp_path: Path) -> None:
    """
    A killed holder that its parent has not reaped is still reported as running; the wait for it ends at its end, and
    any claim made after that takes over.
    """
    path = tmp_path / "resource.claim"
    took_read, took_write = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(took_read)
        os.write(took_write, b"1" if ClaimFile(path, signalled=True).try_claim() else b"0")
        select.select([], [], [])
        os._exit(0)
    os.close(took_write)
    claim = ClaimFile(path, signalled=True)
    try:
        assert os.read(took_read, 1) == b"1"
        refused = claim.claim()
        os.kill(pid, signal.SIGKILL)
        claim.await_holder(refused)

        assert not refused.took
        assert claim.claim().took
        assert psutil.pid_exists(pid)
    finally:
        claim.release()
        os.waitpid(pid, 0)
        os.close(took_read)


@pytest.mark.parametrize(
    ("generation", "taking_over", "follows"),
    [(0, True, True), (1, True, False), (0, False, False)],
    ids=["overtaken", "held-and-ended-before-a-later-claim", "a-holder"],
)
def test_a_wait_is_for_another_process_only_where_the_awaited_one_was_overtaken_and_never_held_the_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, generation: int, taking_over: bool, follows: bool
) -> None:
    """
    The awaited claimer, named at generation 0, has ended; the process that holds the claim now took it over at the given
    generation, the next one only if nothing was held in between.
    """
    path = tmp_path / "resource.claim"
    path.write_text(f"{generation} released\n1 0.0")
    took_read, took_write = os.pipe()
    waiting_read, waiting_write = os.pipe()
    pid = os.fork()
    if pid == 0:
        claim = ClaimFile(path, signalled=True)
        os.write(took_write, b"1" if claim.try_claim() else b"0")
        os.read(waiting_read, 1)
        claim.release()
        os._exit(0)
    waits: list[list[int]] = []

    def wait(descriptors: list[int], *others: list[int]) -> tuple[list[int], list[int], list[int]]:
        """Lets the holder release the claim once it is waited for, so that the wait ends."""
        waits.append(descriptors)
        os.write(waiting_write, b"w")
        return select.select(descriptors, *others, 5.0)

    try:
        assert os.read(took_read, 1) == b"1"
        monkeypatch.setattr(claim_file, "select", SimpleNamespace(select=wait))
        awaited = ClaimFile.Outcome(took=False, holder_tag="1-0.0", holder_generation=0, taking_over=taking_over)

        ClaimFile(path, signalled=True).await_holder(awaited)

        assert len(waits) == (1 if follows else 0)
    finally:
        os.write(waiting_write, b"w")
        os.waitpid(pid, 0)


def test_a_claimers_signal_is_open_before_its_claim_is_made(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "resource.claim"
    open_when_taking: list[bool] = []
    take = FileTakeover.take

    def observe(takeover: FileTakeover, *args: object) -> object:
        """Reads the claimer's signal as any other claimer does: a read finds no end while the signal is open for writing."""
        (signal_path,) = tmp_path.glob("*.held")
        descriptor = os.open(signal_path, os.O_RDONLY | os.O_NONBLOCK)
        try:
            open_when_taking.append(os.read(descriptor, 1) != b"")
        except BlockingIOError:
            open_when_taking.append(True)
        finally:
            os.close(descriptor)
        return take(takeover, *args)

    monkeypatch.setattr(FileTakeover, "take", observe)
    claim = ClaimFile(path, signalled=True)

    assert claim.try_claim()

    claim.release()
    assert open_when_taking == [True]

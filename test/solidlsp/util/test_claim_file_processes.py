import os
import select
import signal
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from solidlsp.util import claim_file
from solidlsp.util.claim_file import ClaimFile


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
        assert not refused.took
        assert refused.holder_tag == f"{pid}-{psutil.Process(pid).create_time()!r}"
        assert not ClaimFile(path).try_claim()
    finally:
        os.close(end_write)
        assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 0
        os.close(took_read)

    taken = ClaimFile(path).claim()
    assert taken.took and taken.holder_tag is None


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


def test_the_wait_for_a_claimer_that_was_overtaken_is_for_the_process_that_took_the_claim_instead(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "resource.claim"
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
        overtaken = ClaimFile.Outcome(took=False, holder_tag="1-0.0", holder_generation=0, taking_over=True)

        ClaimFile(path, signalled=True).await_holder(overtaken)

        assert len(waits) == 1
    finally:
        os.write(waiting_write, b"w")
        os.waitpid(pid, 0)

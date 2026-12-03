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


def _fork_holder(path: Path, signalled: bool, release: bool) -> tuple[int, bytes, int]:
    """
    :return: the pid of a forked process that claims the path and, once the returned descriptor is written to or closed,
        releases the claim if it is to and ends; ``b"1"`` if its claim took, else ``b"0"``; and that descriptor.
    """
    took_read, took_write = os.pipe()
    end_read, end_write = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(took_read)
        os.close(end_write)
        claim = ClaimFile(path, signalled=signalled)
        os.write(took_write, b"1" if claim.try_claim() else b"0")
        os.read(end_read, 1)
        if release:
            claim.release()
        os._exit(0)
    os.close(took_write)
    os.close(end_read)
    took = os.read(took_read, 1)
    os.close(took_read)
    return pid, took, end_write


def test_a_claim_held_by_a_live_process_is_refused_naming_it_and_taken_over_once_it_ends(tmp_path: Path) -> None:
    path = tmp_path / "resource.claim"
    pid, took, end = _fork_holder(path, signalled=False, release=False)
    try:
        assert took == b"1"

        refused = ClaimFile(path).claim()
        assert not refused.took and refused.ended_tags == ()
        assert refused.holder_tag == f"{pid}-{psutil.Process(pid).create_time()!r}"
        assert not ClaimFile(path).try_claim()
    finally:
        os.close(end)
        assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 0

    taken = ClaimFile(path).claim()
    assert taken.took and taken.holder_tag is None
    assert taken.ended_tags == (refused.holder_tag,)


def test_a_signalled_claim_whose_holder_was_killed_and_not_reaped_is_taken_after_the_wait_for_its_end(tmp_path: Path) -> None:
    """
    A killed holder that its parent has not reaped is still reported as running; the wait for it ends at its end, and
    any claim made after that takes over.
    """
    path = tmp_path / "resource.claim"
    pid, took, end = _fork_holder(path, signalled=True, release=False)
    claim = ClaimFile(path, signalled=True)
    try:
        assert took == b"1"
        refused = claim.claim()
        os.kill(pid, signal.SIGKILL)
        claim.await_holder(refused)

        assert not refused.took
        assert claim.claim().took
        assert psutil.pid_exists(pid)
    finally:
        claim.release()
        os.close(end)
        os.waitpid(pid, 0)


def _waits_awaiting(path: Path, monkeypatch: pytest.MonkeyPatch, generation: int, taking_over: bool) -> list[list[int]]:
    """
    :return: the waits of an await for a claimer named at generation 0 that has ended, where the process that holds the
        claim now took it over at the given generation; that holder releases the claim once it is waited for.
    """
    path.write_text(f"{generation} released\n1 0.0")
    pid, took, end = _fork_holder(path, signalled=True, release=True)
    waits: list[list[int]] = []

    def wait(descriptors: list[int], *others: list[int]) -> tuple[list[int], list[int], list[int]]:
        waits.append(descriptors)
        os.write(end, b"w")
        return select.select(descriptors, *others, 5.0)

    try:
        assert took == b"1"
        monkeypatch.setattr(claim_file, "select", SimpleNamespace(select=wait))
        awaited = ClaimFile.Outcome(took=False, holder_tag="1-0.0", holder_generation=0, taking_over=taking_over)
        ClaimFile(path, signalled=True).await_holder(awaited)
    finally:
        os.close(end)
        os.waitpid(pid, 0)
    return waits


def test_a_wait_is_for_another_process_where_the_awaited_one_was_overtaken_and_never_held_the_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The holder took the claim over at generation 0, the awaited claimer's, so nothing was held in between."""
    assert len(_waits_awaiting(tmp_path / "resource.claim", monkeypatch, generation=0, taking_over=True)) == 1


@pytest.mark.parametrize(("generation", "taking_over"), [(1, True), (0, False)], ids=["held-and-ended-before-a-later-claim", "a-holder"])
def test_a_wait_is_for_no_other_process_where_the_awaited_one_held_the_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, generation: int, taking_over: bool
) -> None:
    """The holder took the claim over at a later generation than the awaited claimer's, or did not take it over at all."""
    assert len(_waits_awaiting(tmp_path / "resource.claim", monkeypatch, generation, taking_over)) == 0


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


def test_a_takeover_from_a_signalled_holder_that_ended_removes_its_signal_and_keeps_the_takers_own(tmp_path: Path) -> None:
    path = tmp_path / "resource.claim"
    pid, took, end = _fork_holder(path, signalled=True, release=False)
    assert took == b"1"
    (held,) = tmp_path.glob(f"*.{pid}-*.held")
    os.kill(pid, signal.SIGKILL)
    os.waitpid(pid, 0)
    os.close(end)

    claim = ClaimFile(path, signalled=True)
    try:
        assert claim.claim().took
        assert not held.exists()
        assert list(tmp_path.glob(f"*.{ClaimFile.own_tag()}.held")) != []
    finally:
        claim.release()


def test_a_process_claiming_again_after_its_release_keeps_its_own_signal(tmp_path: Path) -> None:
    claim = ClaimFile(tmp_path / "resource.claim", signalled=True)
    assert claim.claim().took
    claim.release()

    try:
        assert claim.claim().took
        assert list(tmp_path.glob(f"*.{ClaimFile.own_tag()}.held")) != []
    finally:
        claim.release()

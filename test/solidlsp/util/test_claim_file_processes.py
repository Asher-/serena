import os
import select
import signal
from pathlib import Path

import psutil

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


def test_a_signalled_claim_whose_holder_was_killed_and_not_reaped_is_taken_after_one_wait(tmp_path: Path) -> None:
    """
    A killed holder that its parent has not reaped is still reported as running; the wait for it ends at its end, and
    the claim that follows the wait takes over.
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
        os.kill(pid, signal.SIGKILL)

        attempts = [claim.claim()]
        while not attempts[-1].took and len(attempts) < 3:
            attempts.append(claim.claim(claim.await_holder(attempts[-1])))

        assert [attempt.took for attempt in attempts] == [False, True]
        assert psutil.pid_exists(pid)
    finally:
        claim.release()
        os.waitpid(pid, 0)
        os.close(took_read)

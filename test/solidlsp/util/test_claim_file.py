import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psutil

from solidlsp.util.claim_file import ClaimFile


def _claim_in_ended_process(path: Path) -> int:
    """
    :param path: the claim file
    :return: the exit status of a forked child that claimed the file and ended without releasing it
    """
    pid = os.fork()
    if pid == 0:
        os._exit(0 if ClaimFile(path).try_claim() else 1)
    return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])


def _claim_concurrently(path: Path, num_claimers: int) -> list[bool]:
    start = threading.Barrier(num_claimers)

    def claim(_: int) -> bool:
        start.wait()
        return ClaimFile(path).try_claim()

    with ThreadPoolExecutor(max_workers=num_claimers) as executor:
        return list(executor.map(claim, range(num_claimers)))


class TestClaimFile:
    def test_of_concurrent_claimers_exactly_one_wins(self, tmp_path: Path) -> None:
        results = _claim_concurrently(tmp_path / "resource.claim", 16)

        assert results.count(True) == 1

    def test_a_stale_claim_of_an_ended_process_is_taken_over_by_exactly_one(self, tmp_path: Path) -> None:
        path = tmp_path / "resource.claim"
        assert _claim_in_ended_process(path) == 0

        results = _claim_concurrently(path, 16)

        assert results.count(True) == 1

    def test_a_refused_claim_names_the_holder_by_its_tag(self, tmp_path: Path) -> None:
        path = tmp_path / "resource.claim"
        held = ClaimFile(path).claim()
        assert held.took and held.holder_tag is None

        # within one process the claim is held by the process as a whole, so a second claim names this process
        refused = ClaimFile(path).claim()

        assert not refused.took
        assert refused.holder_tag == f"{os.getpid()}-{psutil.Process().create_time()!r}"

    def test_the_holders_release_lets_the_next_claim_succeed(self, tmp_path: Path) -> None:
        path = tmp_path / "resource.claim"
        holder = ClaimFile(path)
        assert holder.try_claim()
        assert not ClaimFile(path).try_claim()

        holder.release()

        assert ClaimFile(path).try_claim()

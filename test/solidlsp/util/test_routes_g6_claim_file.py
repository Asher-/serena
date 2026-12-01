"""
Routes of the claim file that the claim tests do not take: a signalled holder whose signal is not there, a claim file
naming no process, a holder whose start time cannot be read, and a wait on a holder that has already closed its signal.
"""

import os
from pathlib import Path

import psutil
import pytest

from solidlsp.util.claim_file import ClaimFile


def test_a_signalled_holder_whose_signal_is_not_there_keeps_its_claim(tmp_path: Path) -> None:
    holder = psutil.Process(os.getppid())
    claim_path = tmp_path / "claim"
    claim_path.write_text(f"{holder.pid} {holder.create_time()!r}")
    assert not ClaimFile(claim_path, signalled=True).try_claim()


def test_a_claim_file_naming_no_process_is_taken_over(tmp_path: Path) -> None:
    claim_path = tmp_path / "claim"
    claim_path.write_text("not an owner")
    claim = ClaimFile(claim_path)
    assert claim.try_claim()
    claim.release()


def test_a_holder_whose_start_time_cannot_be_read_keeps_its_claim(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    claim_path = tmp_path / "claim"
    claim_path.write_text("1 0.0")
    process = psutil.Process

    def denied_for_the_holder(pid: int | None = None) -> psutil.Process:
        if pid == 1:
            raise psutil.AccessDenied(pid)
        return process(pid)

    monkeypatch.setattr(psutil, "Process", denied_for_the_holder)
    assert not ClaimFile(claim_path).try_claim()


def test_a_wait_on_a_holder_that_has_closed_its_signal_returns_at_once(tmp_path: Path) -> None:
    holder = psutil.Process(os.getppid())
    start_time = holder.create_time()
    claim_path = tmp_path / "claim"
    claim_path.write_text(f"{holder.pid} {start_time!r}")
    claim = ClaimFile(claim_path, signalled=True)
    refused = claim.claim()
    assert not refused.took

    # the holder's signal, a FIFO no process holds open for writing any more
    os.mkfifo(claim_path.with_name(f"{claim_path.name}.{holder.pid}-{start_time!r}.held"))
    claim.await_holder(refused)

"""
Routes of the claim file that the claim tests do not take: an owner whose signal is not there, owner text that does not
parse, a process whose start time cannot be read, and a wait on a holder that has already closed its signal.
"""

import os
from pathlib import Path

import psutil
import pytest

from solidlsp.util.claim_file import ClaimFile


def test_an_owner_whose_signal_is_not_there_has_not_closed_it(tmp_path: Path) -> None:
    owner = ClaimFile._Owner(pid=os.getpid(), start_time=0.0, signal=tmp_path / "absent.held")
    assert not owner._signal_closed()


def test_owner_text_that_does_not_parse_names_no_process() -> None:
    assert ClaimFile._Owner.parse("not an owner") == ClaimFile._Owner(pid=0, start_time=0.0)


def test_a_process_whose_start_time_cannot_be_read_counts_as_alive(monkeypatch: pytest.MonkeyPatch) -> None:
    def denied(pid: int) -> psutil.Process:
        raise psutil.AccessDenied(pid)

    monkeypatch.setattr(psutil, "Process", denied)
    assert ClaimFile._Owner(pid=1, start_time=0.0).is_alive()


def test_a_wait_on_a_holder_that_has_closed_its_signal_returns_at_once(tmp_path: Path) -> None:
    claim = ClaimFile(tmp_path / "claim", signalled=True)
    os.mkfifo(claim._signal("ended"))
    claim._await_signal("ended")

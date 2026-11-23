"""
The check that a test ends every owner thread it started: an owner is a :class:`SerialExecutor`, which ends only at its
retire, so one a test leaves unretired stays alive for the rest of the test process.
"""

import threading

import pytest

from solidlsp.util.serial_executor import SerialExecutor


def fail_on_owners_left_alive(before: frozenset[threading.Thread]) -> None:
    """
    Fails the running test if an owner thread started since ``before`` was read is still alive and unretired. It reads
    the executors' record of unretired owner threads as it stands, without waiting on any thread.

    :param before: the unretired owner threads read before the test started
    """
    left_alive = SerialExecutor.unretired() - before
    if left_alive:
        names = sorted(thread.name for thread in left_alive)
        pytest.fail(f"the test left {len(names)} owner thread(s) unretired: {', '.join(names)}", pytrace=False)

"""
The check that a test ends every owner thread it started: an owner is a :class:`SerialExecutor`, which ends only at its
retire, so one a test leaves unretired stays alive for the rest of the test process.
"""

import pytest

from solidlsp.util.serial_executor import SerialExecutor


def fail_on_owners_left_alive(before: frozenset[SerialExecutor]) -> None:
    """
    Fails the running test if an executor constructed since ``before`` was read is still unretired. It reads the executors'
    record of who is unretired as it stands, without waiting on any thread.

    :param before: the unretired executors read before the test started
    """
    left_alive = SerialExecutor.unretired() - before
    if left_alive:
        names = sorted(executor.name for executor in left_alive)
        pytest.fail(f"the test left {len(names)} owner thread(s) unretired: {', '.join(names)}", pytrace=False)

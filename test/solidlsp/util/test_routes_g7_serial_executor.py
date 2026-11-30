"""
The routes of the serial executor that no other test runs: its name, and work submitted from another thread that raises.
"""

import pytest

from solidlsp.util.serial_executor import SerialExecutor


def test_the_name_of_an_executor_is_the_name_of_its_owner_thread() -> None:
    executor = SerialExecutor("test-routes-g7-name")
    try:
        assert executor.name == "test-routes-g7-name"
    finally:
        executor.retire()


def test_work_submitted_from_another_thread_that_raises_fails_its_caller_with_that() -> None:
    executor = SerialExecutor("test-routes-g7-raised")

    def work() -> None:
        raise ValueError("raised by the work")

    try:
        with pytest.raises(ValueError, match="raised by the work"):
            executor.run(work)
    finally:
        executor.retire()

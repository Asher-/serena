"""
A test's work directory lies in the scratch directory of the process running it.
"""

from pathlib import Path

from test.conftest import SCRATCH_ROOT


def test_a_work_dir_lies_in_the_scratch_directory_of_the_process_running_the_test(work_dir: Path) -> None:
    assert work_dir.is_dir()
    assert work_dir.parent == SCRATCH_ROOT

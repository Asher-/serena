"""
The scratch directory of one test process, which holds every file the process and the processes it starts make, and
which goes when the process ends.
"""

import atexit
import os
import shutil
import tempfile
from pathlib import Path

_SYSTEM_TEMP_DIRECTORIES = tuple(Path(prefix, directory) for prefix in ("/", "/private") for directory in ("tmp", "var/tmp", "var/folders"))
"""the system temp directories, in which no scratch base may lie (convention://global/organization/script/project/temp)"""


def scratch_base(default: Path) -> Path:
    """
    Determines the scratch base and names it, absolute, in SERENA_TEST_SCRATCH_BASE, so that every process this one starts
    takes the same base whatever its working directory.

    :param default: the scratch base when the environment names none
    :return: the resolved directory under which the tests keep their files: the directory SERENA_TEST_SCRATCH_BASE names
        when it is set and not blank, and the default otherwise
    :raises ValueError: when that directory lies in a system temp directory
    """
    base = Path(os.environ.get("SERENA_TEST_SCRATCH_BASE", "").strip() or default).resolve()
    if any(base.is_relative_to(directory) for directory in _SYSTEM_TEMP_DIRECTORIES):
        raise ValueError(f"the scratch base {base} lies in a system temp directory")
    os.environ["SERENA_TEST_SCRATCH_BASE"] = str(base)
    return base


class ProcessScratch:
    """
    A directory of one process's own under the scratch base, which is the temp directory of the process and of every
    process it starts.

    The directory is made when the instance is made: inside the scratch directory of the process that started this one
    when this process inherits one under the scratch base, so that whatever a process that is killed leaves goes with the
    process that started it, and directly under the scratch base otherwise. It is removed with all it holds by
    :meth:`remove`, or when the process's interpreter exits. Only the process that made the directory removes it, so a
    process forked from that process leaves it in place.
    """

    def __init__(self, base: Path) -> None:
        """
        :param base: the resolved directory under which the tests keep their files, made if absent
        """
        # the directory, in the scratch directory this process inherits when there is one
        base.mkdir(parents=True, exist_ok=True)
        inherited = Path(os.environ.get("TMPDIR") or base).resolve()
        parent = inherited if inherited.is_relative_to(base) and inherited.is_dir() else base
        self._directory = Path(tempfile.mkdtemp(prefix="p", dir=parent))
        self._owner = os.getpid()
        atexit.register(self.remove)

        # the temp directory of this process and of every process it starts
        tempfile.tempdir = str(self._directory)
        os.environ["TMPDIR"] = str(self._directory)

    @property
    def directory(self) -> Path:
        """The directory of this process's own."""
        return self._directory

    def remove(self) -> None:
        """
        Removes the directory with all it holds, unless this process did not make it.
        """
        if os.getpid() == self._owner:
            shutil.rmtree(self._directory, ignore_errors=True)

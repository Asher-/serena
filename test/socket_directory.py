"""
The directories that tests bind AF_UNIX sockets in, inside the scratch directory of the process running them.
"""

import os
import tempfile
from pathlib import Path

from test.conftest import SCRATCH_ROOT


def socket_directory() -> Path:
    """
    :return: a new directory in this process's scratch directory, as a path relative to the working directory. A socket
        path may be at most 104 bytes on macOS, which an absolute path in the scratch directory can exceed; the relative
        path stays short while the process keeps its working directory, the scratch base or the directory that holds it.
    """
    return Path(os.path.relpath(tempfile.mkdtemp(prefix="s", dir=SCRATCH_ROOT)))

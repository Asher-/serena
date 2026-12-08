"""
The restart root of the test processes, kept apart from the restart root of the serena daemon, which takes over every
kept process it finds there each time it starts.
"""

import os
import tempfile
from pathlib import Path

from solidlsp.util import supervise


def isolate_restart_root(scratch_base: Path, directory: Path) -> None:
    """
    Points the restart root of this process, and of every process it starts, at an absolute directory under the scratch
    base: the root it inherits, resolved, when that lies under the scratch base, as one a test hands a process it starts
    does, and a fresh directory in the given directory otherwise.

    :param scratch_base: the resolved directory under which the tests keep their files.
    :param directory: the directory under the scratch base in which to make a fresh root.
    """
    root = supervise.restart_root().resolve()
    if not root.is_relative_to(scratch_base):
        root = Path(tempfile.mkdtemp(prefix="restart-", dir=directory))
    os.environ[supervise.ROOT_ENV] = str(root)

"""
The restart root of the test processes, kept apart from the restart root of the serena daemon, which takes over every
kept process it finds there each time it starts.
"""

import os
import tempfile
from pathlib import Path

from solidlsp.util import supervise


def isolate_restart_root(scratch_root: Path) -> None:
    """
    Points the restart root of this process, and of every process it starts, at an absolute directory under the scratch
    root: the root it inherits, resolved, when that lies under the scratch root, as one a test hands a process it starts
    does, and a fresh directory under the scratch root otherwise.

    :param scratch_root: the resolved directory under which the tests keep their files.
    """
    root = supervise.restart_root().resolve()
    if not root.is_relative_to(scratch_root):
        root = Path(tempfile.mkdtemp(prefix="restart-", dir=scratch_root))
    os.environ[supervise.ROOT_ENV] = str(root)

"""
The pytest sessions that some tests run in a subprocess, on probe tests, to observe what a whole session does.
"""

import sys
from pathlib import Path

import pytest


def probe_session_command(pytestconfig: pytest.Config, rootdir: Path, *arguments: str) -> list[str]:
    """
    :param pytestconfig: the configuration of the running session, whose ini file the probe session uses
    :param rootdir: the root directory of the probe session
    :param arguments: the further arguments of the probe session: its options, then its probe tests
    :return: the command that runs the probe session quietly and without the cache provider
    """
    return [
        sys.executable,
        "-m",
        "pytest",
        "-c",
        str(pytestconfig.inipath),
        "--rootdir",
        str(rootdir),
        "-p",
        "no:cacheprovider",
        "-q",
        *arguments,
    ]

"""
A socket directory is a new directory in the process's scratch directory, named relative to the working directory.
"""

import socket
from pathlib import Path

from test.conftest import SCRATCH_ROOT
from test.socket_directory import socket_directory


def test_a_socket_directory_is_a_relative_name_of_a_new_directory_in_the_scratch_directory() -> None:
    directory = socket_directory()

    assert not directory.is_absolute()
    assert directory.is_dir()
    assert directory.resolve().parent == SCRATCH_ROOT.resolve()


def test_a_socket_binds_in_a_socket_directory() -> None:
    path = socket_directory() / "probe.sock"
    listener = socket.socket(socket.AF_UNIX)
    try:
        listener.bind(str(path))
        assert Path(path).exists()
    finally:
        listener.close()

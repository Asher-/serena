"""
The gate that enables the Nextflow language-server tests only where the server finds a JDK it can run on.
"""

import os
import shutil
from pathlib import Path

import pytest

from solidlsp.util import supervise
from test.conftest import _is_nextflow_jdk_available, is_windows

pytestmark = [
    pytest.mark.skipif(is_windows, reason="the fake java executables are POSIX shell scripts"),
    pytest.mark.skipif(
        not (os.environ.get(supervise.PROGRAM_ENV) or shutil.which("brain-supervise")),
        reason="the server runs java through brain-supervise, which is neither named by BRAIN_SUPERVISE nor on PATH",
    ),
]

_STUB_OUTPUT = "The operation couldn't be completed. Unable to locate a Java Runtime."
"""what macOS's /usr/bin/java prints when no JDK is installed."""


def _java(home: Path, script: str) -> Path:
    """
    :param home: the directory to hold ``bin/java``
    :param script: the shell commands ``java`` runs
    :return: ``home``, whose ``bin/java`` runs the commands
    """
    java = home / "bin" / "java"
    java.parent.mkdir(parents=True)
    java.write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
    java.chmod(0o755)
    return home


def _jdk(home: Path, version: str) -> Path:
    """:return: ``home``, holding a ``bin/java`` that reports itself as the JDK of the given version"""
    return _java(home, f"echo '    java.home = {home}' >&2\necho 'openjdk version \"{version}\" 2024-01-16' >&2")


def _environment(monkeypatch: pytest.MonkeyPatch, java_home: Path | None, path: Path) -> None:
    """
    Sets JAVA_HOME (or removes it) and makes ``path`` the only directory on PATH, naming the brain-supervise program the
    server runs java through by BRAIN_SUPERVISE first, since the new PATH no longer reaches it.
    """
    monkeypatch.setenv(supervise.PROGRAM_ENV, supervise.program())
    if java_home is None:
        monkeypatch.delenv("JAVA_HOME", raising=False)
    else:
        monkeypatch.setenv("JAVA_HOME", str(java_home))
    monkeypatch.setenv("PATH", str(path))


def test_a_recent_jdk_at_java_home_enables_the_tests(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _environment(monkeypatch, _jdk(tmp_path / "jdk", "21.0.2"), tmp_path / "empty")

    assert _is_nextflow_jdk_available()


def test_a_jdk_older_than_the_server_needs_disables_the_tests(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _environment(monkeypatch, _jdk(tmp_path / "jdk", "11.0.21"), tmp_path / "empty")

    assert not _is_nextflow_jdk_available()


def test_a_java_stub_without_a_jdk_disables_the_tests(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stub_home = _java(tmp_path / "stub", f"echo '{_STUB_OUTPUT}' >&2\nexit 1")
    _environment(monkeypatch, None, stub_home / "bin")

    assert not _is_nextflow_jdk_available()


def test_no_java_disables_the_tests(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    _environment(monkeypatch, None, empty)

    assert not _is_nextflow_jdk_available()


def test_a_java_home_without_java_falls_back_to_the_jdk_on_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    jdk_home = _jdk(tmp_path / "jdk", "17.0.9")
    _environment(monkeypatch, tmp_path / "no-jdk", jdk_home / "bin")

    assert _is_nextflow_jdk_available()

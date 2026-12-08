"""
A process's scratch directory lies inside the one it inherits under the scratch base, or directly under the base, and
only the process that made it removes it.
"""

import os
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from test.conftest import REPOSITORY_ROOT
from test.process_scratch import ProcessScratch, scratch_base


@pytest.fixture
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """
    :return: a scratch base of the test's own; the temp directory of this process is restored after the test
    """
    monkeypatch.setattr(tempfile, "tempdir", tempfile.tempdir)
    monkeypatch.setenv("TMPDIR", os.environ.get("TMPDIR", ""))
    return (tmp_path / "base").resolve()


def test_a_process_that_inherits_no_scratch_directory_under_the_base_makes_its_own_directly_under_the_base(
    base: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TMPDIR", str(tmp_path))

    scratch = ProcessScratch(base)

    assert scratch.directory.parent == base
    assert scratch.directory.is_dir()
    assert os.environ["TMPDIR"] == str(scratch.directory)
    assert tempfile.gettempdir() == str(scratch.directory)


def test_a_process_that_inherits_a_scratch_directory_under_the_base_makes_its_own_inside_it(
    base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inherited = base / "inherited"
    inherited.mkdir(parents=True)
    monkeypatch.setenv("TMPDIR", str(inherited))

    scratch = ProcessScratch(base)

    assert scratch.directory.parent == inherited


def test_a_process_whose_inherited_scratch_directory_is_gone_makes_its_own_directly_under_the_base(
    base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TMPDIR", str(base / "gone"))

    scratch = ProcessScratch(base)

    assert scratch.directory.parent == base


def test_the_process_that_made_the_directory_removes_it_with_all_it_holds(base: Path) -> None:
    scratch = ProcessScratch(base)
    (scratch.directory / "held").mkdir()
    (scratch.directory / "held" / "file").write_text("content")

    scratch.remove()

    assert not scratch.directory.exists()


def test_a_process_forked_from_the_one_that_made_the_directory_leaves_it_in_place(base: Path) -> None:
    scratch = ProcessScratch(base)

    child = os.fork()
    if child == 0:
        scratch.remove()
        os._exit(0)
    _, status = os.waitpid(child, 0)

    assert os.waitstatus_to_exitcode(status) == 0
    assert scratch.directory.is_dir()


def test_a_pytest_session_that_unconfigures_removes_its_processs_scratch_directory(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from test import conftest

    scratch = ProcessScratch(base)
    monkeypatch.setattr(conftest, "_PROCESS_SCRATCH", scratch)

    conftest.pytest_unconfigure(SimpleNamespace())  # type: ignore[arg-type]

    assert not scratch.directory.exists()


def test_the_scratch_base_is_the_directory_the_environment_names(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SERENA_TEST_SCRATCH_BASE", f" {tmp_path / 'named'} ")

    assert scratch_base(tmp_path / "default") == (tmp_path / "named").resolve()


@pytest.mark.parametrize("named", [None, "", "  "])
def test_the_scratch_base_is_the_default_when_the_environment_names_none(
    named: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if named is None:
        monkeypatch.delenv("SERENA_TEST_SCRATCH_BASE", raising=False)
    else:
        monkeypatch.setenv("SERENA_TEST_SCRATCH_BASE", named)

    assert scratch_base(tmp_path / "default") == (tmp_path / "default").resolve()


def test_a_relative_scratch_base_is_named_absolute_for_the_processes_this_one_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SERENA_TEST_SCRATCH_BASE", "relative")

    base = scratch_base(tmp_path / "default")

    assert base == (tmp_path / "relative").resolve()
    assert os.environ["SERENA_TEST_SCRATCH_BASE"] == str(base)


@pytest.mark.parametrize("named", ["/tmp/x", "/private/tmp/x", "/var/tmp/x", "/var/folders/xy/scratch"])
def test_a_scratch_base_in_a_system_temp_directory_is_refused(named: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SERENA_TEST_SCRATCH_BASE", named)

    with pytest.raises(ValueError, match="system temp directory"):
        scratch_base(tmp_path / "default")


def test_a_scratch_base_under_the_repositorys_build_directory_is_taken(monkeypatch: pytest.MonkeyPatch) -> None:
    named = REPOSITORY_ROOT / "build" / "test" / "named"
    monkeypatch.setenv("SERENA_TEST_SCRATCH_BASE", str(named))

    assert scratch_base(REPOSITORY_ROOT / "build" / "test") == named.resolve()

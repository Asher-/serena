"""
Each pytest session in one checkout gets a base directory of tmp_path of its own (decision://serena/lock_removal/residue_rulings_207_208,
the shared-basetemp collision), so that no session removes the tmp_path of another still running.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from test import conftest


def _config() -> SimpleNamespace:
    """:return: a stand-in for the configuration of a session started with no --basetemp"""
    return SimpleNamespace(option=SimpleNamespace(basetemp=None), stash=pytest.Stash())


def test_two_sessions_get_base_directories_of_their_own_and_each_removes_only_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(conftest, "SERENA_HOME", tmp_path / "serena-home")
    first, second = _config(), _config()

    conftest.pytest_configure(first)  # type: ignore[arg-type]
    conftest.pytest_configure(second)  # type: ignore[arg-type]
    first_base, second_base = Path(first.option.basetemp), Path(second.option.basetemp)
    try:
        assert first_base != second_base
        assert first_base.parent == second_base.parent == conftest.SCRATCH_ROOT
        assert first_base.is_dir() and second_base.is_dir()

        conftest.pytest_unconfigure(first)  # type: ignore[arg-type]

        assert not first_base.exists()
        assert second_base.is_dir()
    finally:
        conftest.pytest_unconfigure(second)  # type: ignore[arg-type]


def test_a_session_given_a_base_directory_keeps_it_and_it_is_not_removed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(conftest, "SERENA_HOME", tmp_path / "serena-home")
    given = _config()
    given.option.basetemp = str(tmp_path / "given")

    conftest.pytest_configure(given)  # type: ignore[arg-type]
    conftest.pytest_unconfigure(given)  # type: ignore[arg-type]

    assert given.option.basetemp == str(tmp_path / "given")

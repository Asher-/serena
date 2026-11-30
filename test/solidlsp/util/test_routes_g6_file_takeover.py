"""
Routes of the file takeover that the contention tests do not take one at a time: the owner protocol's declarations, the
default file operations, a release by an owner that does not hold the resource, and a holder file removed mid-take.
"""

from dataclasses import dataclass
from pathlib import Path

import pytest

from solidlsp.util.file_takeover import FileTakeover, TakeoverError, TakeoverFiles, TakeoverOwner


@dataclass(frozen=True)
class _Owner:
    name: str

    @property
    def tag(self) -> str:
        return self.name

    def is_alive(self) -> bool:
        return True

    def format(self) -> str:
        return self.name


def _parse(text: str) -> _Owner:
    return _Owner(text.strip())


class _LinkFindsAFile(TakeoverFiles):
    """file operations under which every link meets a file of the target name, though none is there to read"""

    def link(self, source: Path, target: Path) -> None:
        raise FileExistsError(target)


def test_the_owner_protocol_declares_tag_aliveness_and_format_without_defining_them() -> None:
    owner = _Owner("a")
    assert TakeoverOwner.tag.fget(owner) is None  # type: ignore[attr-defined]
    assert TakeoverOwner.is_alive(owner) is None  # type: ignore[func-returns-value]
    assert TakeoverOwner.format(owner) is None  # type: ignore[func-returns-value]


def test_a_takeover_given_no_file_operations_takes_and_releases_through_the_real_files(tmp_path: Path) -> None:
    holder = tmp_path / "holder"
    takeover = FileTakeover(holder, _Owner("a"), _parse)
    assert takeover.holding() is None
    assert takeover.holder() is None
    assert takeover.take().took
    assert holder.read_text(encoding="utf-8") == "0 held\na"
    assert takeover.holder() == _Owner("a")
    takeover.release()
    assert holder.read_text(encoding="utf-8") == "1 released\na"


def test_a_takeover_given_file_operations_performs_them(tmp_path: Path) -> None:
    takeover = FileTakeover(tmp_path / "holder", _Owner("a"), _parse, _LinkFindsAFile())
    with pytest.raises(TakeoverError, match="was removed while it was taken"):
        takeover.take()


def test_a_release_by_an_owner_that_does_not_hold_the_resource_leaves_the_holder_file(tmp_path: Path) -> None:
    holder = tmp_path / "holder"
    FileTakeover(holder, _Owner("b"), _parse).release()
    assert not holder.exists()
    FileTakeover(holder, _Owner("a"), _parse).take()
    FileTakeover(holder, _Owner("b"), _parse).release()
    assert holder.read_text(encoding="utf-8") == "0 held\na"

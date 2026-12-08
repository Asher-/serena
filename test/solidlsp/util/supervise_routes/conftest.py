"""The fixtures of the routes of :mod:`solidlsp.util.supervise`."""

import signal
from pathlib import Path
from typing import Any

import pytest

from solidlsp.util import supervise
from test.solidlsp.util.supervise_routes.support import _Go, _SilentChild, _Wakeups, starts_killed_with_test


@pytest.fixture
def go(tmp_path: Path) -> Any:
    """The FIFO the test's processes wait on, closed after the test."""
    fifo = _Go(tmp_path)
    yield fifo
    fifo.close()


@pytest.fixture
def wakeups() -> _Wakeups:
    """The wakeups made by the readers and waits a test gives this factory, each signalling when it waits."""
    return _Wakeups()


@pytest.fixture(autouse=True)
def root(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The records' root; each process the test starts is ended after it whatever it left running."""
    directory = tmp_path / "restart"
    monkeypatch.setenv(supervise.ROOT_ENV, str(directory))
    starts_killed_with_test(request, monkeypatch)
    return directory


@pytest.fixture
def silent_child(tmp_path: Path) -> Any:
    """A silent child, a small program spawned afresh, killed after the test whatever the test did with it."""
    child = _SilentChild(tmp_path)
    yield child
    child.end(signal.SIGKILL)


@pytest.fixture
def silent_supervisor(tmp_path: Path) -> Any:
    """A second silent child, in a directory of its own, to be named as a supervisor; killed after the test whatever it did."""
    (tmp_path / "supervisor").mkdir()
    supervisor = _SilentChild(tmp_path / "supervisor")
    yield supervisor
    supervisor.end(signal.SIGKILL)

"""
The ends a test registers for the things it built, run as the test ends (by the autouse fixture in this package's
conftest), before the owner-leak guard reads which owner threads are still unretired.
"""

import contextlib
from collections.abc import Callable

from serena.ls_manager import LanguageServerManager

_ends: list[Callable[[], None]] = []
"""the ends the running test registered, run in reverse order of registration"""


def end_with_test(end: Callable[[], None]) -> None:
    """:param end: the public end of something the running test built, run as the test ends"""
    _ends.append(end)


def run_test_ends() -> None:
    """Runs the ends the test registered, latest first."""
    while _ends:
        _ends.pop()()


def manager_closed_with_test(manager: LanguageServerManager) -> LanguageServerManager:
    """
    :param manager: a manager the running test built
    :return: the manager, closed as the test ends; a stop that fails by design is the subject of some tests, and close
        retires the manager's owners even then
    """

    def close() -> None:
        with contextlib.suppress(Exception):
            manager.close(timeout=0.1)

    end_with_test(close)
    return manager

"""
The check that every owner thread ends with the scope that made it: an owner is a :class:`SerialExecutor`, which ends only
at its retire, so one left unretired stays alive for the rest of the test process
(decision://serena/lock_removal/owner_thread_leak_fixture).

An owner is charged to the test during which it started, unless a fixture wider than a function made it: such an owner,
started at once or on its first work during some later test, is charged to that fixture and checked at its teardown.
An owner charged to a test is excused if it replaces one: each owner alive at the test's start that ended during the test
excuses one new owner of its kind, an owner's kind being its thread's name
(decision://serena/lock_removal/owner_guard_replacement_rule).
The suite's conftest installs the guard by importing :func:`_owner_threads_end_with_their_test` and
:func:`pytest_fixture_setup`.
"""

import threading
from collections import Counter
from collections.abc import Iterator

import pytest

from solidlsp.util.serial_executor import SerialExecutor

_made_by_fixture: list[set[threading.Thread]] = []
"""for each wider-scoped fixture being set up, innermost last, the owner threads made during its setup"""

_charged_to_fixtures: set[threading.Thread] = set()
"""the owner threads made during the setup of a wider-scoped fixture that has not yet been torn down"""

_make = SerialExecutor.__init__


def _made(executor: SerialExecutor, *args: object, **kwargs: object) -> None:
    """
    Makes the executor, charging its owner thread to the innermost wider-scoped fixture being set up, if any. An owner
    started on its first work has no thread alive when it is made, so the charge is read at its making, not its start.
    """
    _make(executor, *args, **kwargs)  # type: ignore[arg-type]
    if _made_by_fixture:
        # the executor's thread object, made with it whether or not it is started yet: the identity the unretired
        # record holds, which the executor exposes no other way
        thread = executor._thread
        _made_by_fixture[-1].add(thread)
        _charged_to_fixtures.add(thread)


SerialExecutor.__init__ = _made  # type: ignore[method-assign]


def _fail_on(left_alive: "set[threading.Thread] | frozenset[threading.Thread]", whose: str) -> None:
    """
    :param left_alive: the owner threads left unretired
    :param whose: who left them
    """
    if left_alive:
        names = sorted(thread.name for thread in left_alive)
        pytest.fail(f"{whose} left {len(names)} owner thread(s) unretired: {', '.join(names)}", pytrace=False)


def fail_on_owners_left_alive(before: frozenset[threading.Thread]) -> None:
    """
    Fails the running test if an owner thread started since ``before`` was read is still alive and unretired, but for
    those charged to a wider-scoped fixture and those that replace an owner ended since ``before`` was read. It reads the executors' record of unretired owner threads as it stands,
    without waiting on any thread.

    :param before: the unretired owner threads read before the test started
    """
    unretired = SerialExecutor.unretired()
    replaceable = Counter(thread.name for thread in before - unretired)
    beyond_replacements = set()
    for thread in unretired - before - _charged_to_fixtures:
        if replaceable[thread.name]:
            replaceable[thread.name] -= 1
        else:
            beyond_replacements.add(thread)
    _fail_on(beyond_replacements, "the test")


def _fail_on_fixture_owners_left_alive(name: str, made: set[threading.Thread]) -> None:
    """
    Fails the teardown of a wider-scoped fixture if an owner thread made during its setup is still alive and unretired
    once the fixture's own teardown has run, and stops charging those owners to it.

    :param name: the fixture's name
    :param made: the owner threads made during its setup
    """
    _charged_to_fixtures.difference_update(made)
    _fail_on(SerialExecutor.unretired() & made, f"fixture {name!r}")


@pytest.fixture(autouse=True)
def _owner_threads_end_with_their_test() -> Iterator[None]:
    """
    Fails a test that leaves an owner thread it started unretired. It runs before and after every other function-scoped
    fixture of the test, so an owner a fixture ends at its teardown counts as ended; owners of wider-scoped fixtures are
    checked at their own teardown.
    """
    before = SerialExecutor.unretired()
    yield
    fail_on_owners_left_alive(before)


@pytest.hookimpl(wrapper=True)
def pytest_fixture_setup(fixturedef: pytest.FixtureDef, request: pytest.FixtureRequest) -> Iterator[object]:
    """
    Charges the owner threads made during the setup of a fixture wider than a function to that fixture, and checks them at
    its teardown. The check is added before the fixture runs, so it runs after the fixture's own teardown.
    """
    if fixturedef.scope == "function":
        return (yield)
    made: set[threading.Thread] = set()
    fixturedef.addfinalizer(lambda: _fail_on_fixture_owners_left_alive(fixturedef.argname, made))
    _made_by_fixture.append(made)
    try:
        return (yield)
    finally:
        _made_by_fixture.pop()

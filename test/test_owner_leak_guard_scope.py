"""
The owner-leak guard charges an owner thread to the scope that made it: an owner made by a module- or session-scoped
fixture is exempt from the check after each test, and the same check runs at that fixture's teardown, so a wider
fixture's leak still fails, at its own scope (decision://serena/lock_removal/owner_thread_leak_fixture).

Each test runs a small pytest session of its own, in this process, whose conftest installs the guard as the suite's does.
"""

import functools
import importlib
import textwrap
from collections.abc import Callable
from pathlib import Path

import pytest

from solidlsp.util.serial_executor import SerialExecutor

_CONFTEST = """
from test.owner_leak_guard import _owner_threads_end_with_their_test, pytest_fixture_setup
"""

_HEAD = """
import pytest

from solidlsp.util.serial_executor import SerialExecutor

leaked = []
\"\"\"the executors the session's tests leave unretired, retired by the test that ran the session\"\"\"
"""

_QUIET_OPTIONS = ["-p", "no:cacheprovider", "-p", "no:unraisableexception", "-p", "no:terminal", "--assert=plain"]
"""
the options of a session: it loads no cache plugin, nor pytest's unraisable-exception plugin, whose collections of this
process's whole heap at the session's end would take most of its time; it prints nothing and rewrites no assertion, its
outcomes being read by a plugin of this module
"""


class _Outcomes:
    """The outcome of each phase of each test of a session, by test name."""

    def __init__(self) -> None:
        self.failed: dict[str, list[str]] = {}
        """the phases that failed, by test name, each with its failure text"""
        self.passed: set[str] = set()
        """the names of the tests whose call passed"""

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        name = report.nodeid.rsplit("::", 1)[-1]
        if report.failed:
            self.failed.setdefault(name, []).append(f"{report.when}: {report.longreprtext}")
        elif report.when == "call" and report.passed:
            self.passed.add(name)

    def teardown_failure(self, name: str) -> str:
        """:return: the one failure of the named test, asserted to be a failure of its teardown"""
        [failure] = self.failed[name]
        assert failure.startswith("teardown: ")
        return failure


def _run(tmp_path: Path, name: str, body: str) -> _Outcomes:
    """
    Runs a session and then retires every executor its tests put in the module's ``leaked``.

    :param tmp_path: the directory to run the session in
    :param name: the name of the test module, unique to the calling test
    :param body: the tests of the session, after the imports of _HEAD
    :return: the outcomes of the session's tests
    """
    session = tmp_path / "session"
    session.mkdir()
    (session / "pytest.ini").write_text("[pytest]\n")
    (session / "conftest.py").write_text(_CONFTEST)
    (session / f"{name}.py").write_text(_HEAD + textwrap.dedent(body))
    outcomes = _Outcomes()
    try:
        location = [str(session), "-c", str(session / "pytest.ini"), "--rootdir", str(session), "--basetemp", str(tmp_path / "basetemp")]
        pytest.main([*location, *_QUIET_OPTIONS], plugins=[outcomes])
    finally:
        executor: SerialExecutor
        for executor in importlib.import_module(name).leaked:
            executor.retire()
    return outcomes


_Runner = Callable[[str], _Outcomes]
"""a runner of a session of the given tests, returning their outcomes"""


@pytest.fixture
def run_session(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Runner:
    """
    :return: a runner of a session of the given tests (see :func:`_run`) in a test module named after the calling test,
        which loads no plugin of an installed package
    """
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    return functools.partial(_run, tmp_path, f"test_session_of_{request.node.name}")


def test_an_owner_a_module_fixture_made_and_a_test_started_is_charged_to_the_fixture_which_ends_it(run_session: _Runner) -> None:
    outcomes = run_session("""
        @pytest.fixture(scope="module")
        def owner():
            executor = SerialExecutor("module-owner-ended", starts_on_first_work=True)
            yield executor
            executor.retire()

        def test_first(owner):
            owner.run(lambda: None)

        def test_second(owner):
            owner.run(lambda: None)
        """)

    assert outcomes.failed == {}
    assert outcomes.passed == {"test_first", "test_second"}


def test_an_owner_a_module_fixture_leaves_unretired_fails_at_that_fixtures_teardown(run_session: _Runner) -> None:
    outcomes = run_session("""
        @pytest.fixture(scope="module")
        def owner():
            executor = SerialExecutor("module-owner-leaked", starts_on_first_work=True)
            leaked.append(executor)
            yield executor

        def test_first(owner):
            owner.run(lambda: None)

        def test_second(owner):
            owner.run(lambda: None)
        """)

    assert outcomes.passed == {"test_first", "test_second"}
    assert list(outcomes.failed) == ["test_second"]
    failure = outcomes.teardown_failure("test_second")
    assert "fixture 'owner'" in failure
    assert "module-owner-leaked" in failure


def test_an_owner_a_test_leaves_unretired_fails_that_test_while_a_module_fixture_is_alive(run_session: _Runner) -> None:
    outcomes = run_session("""
        @pytest.fixture(scope="module")
        def owner():
            executor = SerialExecutor("module-owner-alongside")
            yield executor
            executor.retire()

        def test_leaking(owner):
            leaked.append(SerialExecutor("test-owner-leaked"))

        def test_after(owner):
            pass
        """)

    assert outcomes.passed == {"test_leaking", "test_after"}
    assert list(outcomes.failed) == ["test_leaking"]
    failure = outcomes.teardown_failure("test_leaking")
    assert "test-owner-leaked" in failure
    assert "module-owner-alongside" not in failure


def test_an_owner_that_replaces_one_of_its_kind_ended_during_the_test_is_excused(run_session: _Runner) -> None:
    outcomes = run_session("""
        @pytest.fixture(scope="module")
        def holder():
            holder = [SerialExecutor("restarted-owner")]
            yield holder
            holder[0].retire()

        def test_restarting(holder):
            holder[0].retire()
            holder[0] = SerialExecutor("restarted-owner")

        def test_after(holder):
            holder[0].run(lambda: None)
        """)

    assert outcomes.failed == {}
    assert outcomes.passed == {"test_restarting", "test_after"}


def test_one_owner_beyond_the_replacements_of_its_kind_fails_the_test_and_names_the_kind(run_session: _Runner) -> None:
    outcomes = run_session("""
        @pytest.fixture(scope="module")
        def holder():
            holder = [SerialExecutor("replaced-kind"), SerialExecutor("other-kind")]
            yield holder
            for executor in holder:
                executor.retire()

        def test_leaking(holder):
            holder[0].retire()
            holder[1].retire()
            holder[:] = [SerialExecutor("replaced-kind"), SerialExecutor("replaced-kind")]
        """)

    assert outcomes.passed == {"test_leaking"}
    assert "1 owner thread(s) unretired: replaced-kind" in outcomes.teardown_failure("test_leaking")


def test_a_per_call_owner_that_accumulates_in_a_module_fixture_fails_each_test_that_adds_one(run_session: _Runner) -> None:
    outcomes = run_session("""
        @pytest.fixture(scope="module")
        def calls():
            calls = []
            yield calls
            for executor in calls:
                executor.retire()

        def test_first(calls):
            calls.append(SerialExecutor("per-call-owner"))

        def test_second(calls):
            calls.append(SerialExecutor("per-call-owner"))

        def test_third(calls):
            pass
        """)

    assert outcomes.passed == {"test_first", "test_second", "test_third"}
    assert sorted(outcomes.failed) == ["test_first", "test_second"]
    for name in outcomes.failed:
        outcomes.teardown_failure(name)

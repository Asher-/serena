"""
The owner-leak guard charges an owner thread to the scope that made it: an owner made by a module- or session-scoped
fixture is exempt from the check after each test, and the same check runs at that fixture's teardown, so a wider
fixture's leak still fails, at its own scope (decision://serena/lock_removal/owner_thread_leak_fixture).

Each test runs a small pytest session of its own, in this process, whose conftest installs the guard as the suite's does.
"""

import importlib
import textwrap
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


def _run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, body: str) -> _Outcomes:
    """
    Runs a session and then retires every executor its tests put in the module's ``leaked``. The session loads no plugin
    of an installed package, nor pytest's unraisable-exception plugin, whose collections of this process's whole heap at
    the session's end would take most of its time; it prints nothing and rewrites no assertion, its outcomes being read by
    a plugin of this module.

    :param tmp_path: the directory to run the session in
    :param monkeypatch: sets the session's environment for the calling test alone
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
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    try:
        pytest.main(
            [
                str(session),
                "-c",
                str(session / "pytest.ini"),
                "--rootdir",
                str(session),
                "--basetemp",
                str(tmp_path / "basetemp"),
                "-p",
                "no:cacheprovider",
                "-p",
                "no:unraisableexception",
                "-p",
                "no:terminal",
                "--assert=plain",
            ],
            plugins=[outcomes],
        )
    finally:
        module = importlib.import_module(name)
        executor: SerialExecutor
        for executor in module.leaked:
            executor.retire()
    return outcomes


def test_an_owner_a_module_fixture_made_and_a_test_started_is_charged_to_the_fixture_which_ends_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outcomes = _run(
        tmp_path,
        monkeypatch,
        "test_guard_scope_ended",
        """
        @pytest.fixture(scope="module")
        def owner():
            executor = SerialExecutor("module-owner-ended", starts_on_first_work=True)
            yield executor
            executor.retire()

        def test_first(owner):
            owner.run(lambda: None)

        def test_second(owner):
            owner.run(lambda: None)
        """,
    )

    assert outcomes.failed == {}
    assert outcomes.passed == {"test_first", "test_second"}


def test_an_owner_a_module_fixture_leaves_unretired_fails_at_that_fixtures_teardown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outcomes = _run(
        tmp_path,
        monkeypatch,
        "test_guard_scope_leaked",
        """
        @pytest.fixture(scope="module")
        def owner():
            executor = SerialExecutor("module-owner-leaked", starts_on_first_work=True)
            leaked.append(executor)
            yield executor

        def test_first(owner):
            owner.run(lambda: None)

        def test_second(owner):
            owner.run(lambda: None)
        """,
    )

    assert outcomes.passed == {"test_first", "test_second"}
    assert list(outcomes.failed) == ["test_second"]
    [failure] = outcomes.failed["test_second"]
    assert failure.startswith("teardown: ")
    assert "fixture 'owner'" in failure
    assert "module-owner-leaked" in failure


def test_an_owner_a_test_leaves_unretired_fails_that_test_while_a_module_fixture_is_alive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outcomes = _run(
        tmp_path,
        monkeypatch,
        "test_guard_scope_test_leak",
        """
        @pytest.fixture(scope="module")
        def owner():
            executor = SerialExecutor("module-owner-alongside")
            yield executor
            executor.retire()

        def test_leaking(owner):
            leaked.append(SerialExecutor("test-owner-leaked"))

        def test_after(owner):
            pass
        """,
    )

    assert outcomes.passed == {"test_leaking", "test_after"}
    assert list(outcomes.failed) == ["test_leaking"]
    [failure] = outcomes.failed["test_leaking"]
    assert failure.startswith("teardown: ")
    assert "test-owner-leaked" in failure
    assert "module-owner-alongside" not in failure

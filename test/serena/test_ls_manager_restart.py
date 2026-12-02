"""unit tests for the replacement of a language server by :class:`LanguageServerManager`.

a restart must stop the server it replaces, including a replacement whose own start failed, and several callers that
find a language's server not running at the same time must share one replacement, so that the only language-server
process a manager has started and not stopped is the one it holds for that language. Orderings are proven on gates;
the timeouts below only bound how long a broken implementation can hang a test.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from serena.ls_manager import LanguageServerFactory, LanguageServerManager, LanguageUnavailableError
from solidlsp import SolidLanguageServer
from solidlsp.ls_config import LanguageServerId
from test.serena.ends import manager_closed_with_test

_GATE_TIMEOUT = 10.0
"""the seconds a test waits on a gate before failing; a bound on a hang, never the ordering under test"""


class _GatedLanguageServerFactory(LanguageServerFactory):
    """
    A factory double whose servers are mocks that report running. Once :meth:`hold_starts` has been called, the
    ``start`` of every server it creates signals :attr:`start_entered` and waits on :attr:`start_gate`; once
    :attr:`start_failure` is set, that ``start`` raises it.
    """

    def __init__(self) -> None:
        # the base constructor is deliberately not invoked: it validates paths and builds file filters, neither of
        # which is needed here
        self.created: list[SolidLanguageServer] = []
        self.start_entered = threading.Event()
        self.start_gate = threading.Event()
        self.start_failure: Exception | None = None
        self._held: set[LanguageServerId] | None = set()

    def hold_starts(self, *languages: LanguageServerId) -> None:
        """
        Makes the ``start`` of every server started from now on wait on :attr:`start_gate`, or only of the given
        languages' servers if any are given.
        """
        self._held = set(languages) if languages else None

    def create_language_server(self, language: LanguageServerId) -> SolidLanguageServer:  # type: ignore[override]
        server = MagicMock(spec=SolidLanguageServer)
        server.language = language
        server.ls_id = language
        server.is_running.return_value = True
        server.start.side_effect = lambda: self._start(language)
        self.created.append(server)
        return server

    def _start(self, language: LanguageServerId) -> None:
        # hold on the gate when asked to, then fail when asked to
        if self._held is None or language in self._held:
            self.start_entered.set()
            assert self.start_gate.wait(timeout=_GATE_TIMEOUT), "the test never released the start gate"
        if self.start_failure is not None:
            raise self.start_failure


def _python_manager(factory: _GatedLanguageServerFactory) -> LanguageServerManager:
    """
    :param factory: the factory double the manager creates its servers with
    :return: a manager holding one running Python server, ``factory.created[0]``
    """
    manager = manager_closed_with_test(LanguageServerManager.from_languages([LanguageServerId.PYTHON], factory, project=None))
    assert factory.created and manager.get_active_language_server_ids() == [LanguageServerId.PYTHON]
    return manager


class TestConcurrentRestart:
    """verifies that callers finding a language's server not running at the same time share one replacement."""

    def test_two_callers_finding_the_server_not_running_share_one_replacement(self) -> None:
        # a manager whose Python server then reports not running, counting every check of it
        factory = _GatedLanguageServerFactory()
        manager = _python_manager(factory)
        stale = factory.created[0]
        stale_checks = threading.Semaphore(0)

        def stale_is_running() -> bool:
            stale_checks.release()
            return False

        stale.is_running.side_effect = stale_is_running
        factory.hold_starts()

        # the first caller finds the server not running and holds in its replacement's start
        results: dict[str, SolidLanguageServer] = {}

        def request(caller: str) -> None:
            results[caller] = manager.get_language_server("module.py")

        first = threading.Thread(target=request, args=("first",), daemon=True)
        first.start()
        assert factory.start_entered.wait(timeout=_GATE_TIMEOUT)
        assert stale_checks.acquire(timeout=_GATE_TIMEOUT)

        # the second caller finds the same server not running while that replacement is still starting
        second = threading.Thread(target=request, args=("second",), daemon=True)
        second.start()
        assert stale_checks.acquire(timeout=_GATE_TIMEOUT)

        # release the start and let both callers return
        factory.start_gate.set()
        first.join(timeout=_GATE_TIMEOUT)
        second.join(timeout=_GATE_TIMEOUT)
        assert not first.is_alive() and not second.is_alive()

        # one replacement was created, both callers received it, and the manager holds it
        assert len(factory.created) == 2
        replacement = factory.created[1]
        assert results == {"first": replacement, "second": replacement}
        assert list(manager.iter_language_servers()) == [replacement]


class TestRestartStopsReplacedServer:
    """verifies that a restart stops the server it replaces."""

    def test_restart_of_a_running_server_stops_it(self) -> None:
        # restart a language whose server is running
        factory = _GatedLanguageServerFactory()
        manager = _python_manager(factory)
        replaced = factory.created[0]

        replacement = manager.restart_language_server(LanguageServerId.PYTHON)

        # the replaced server was stopped and the manager holds the replacement
        replaced.stop.assert_called_once()
        assert replacement is factory.created[1]
        assert list(manager.iter_language_servers()) == [replacement]

    def test_replacement_of_a_server_whose_save_fails_stops_it_and_holds_the_replacement(self) -> None:
        factory = _GatedLanguageServerFactory()
        manager = _python_manager(factory)
        replaced = factory.created[0]
        replaced.is_running.return_value = False
        replaced.save_cache.side_effect = OSError("disk full")  # type: ignore[attr-defined]

        replacement = manager.restart_language_server(LanguageServerId.PYTHON)

        replaced.stop.assert_called_once()  # type: ignore[attr-defined]
        assert list(manager.iter_language_servers()) == [replacement]

    def test_removing_a_language_whose_save_fails_stops_its_server(self) -> None:
        factory = _GatedLanguageServerFactory()
        manager = _python_manager(factory)
        removed = factory.created[0]
        removed.save_cache.side_effect = OSError("disk full")  # type: ignore[attr-defined]

        with pytest.raises(OSError):
            manager.remove_language_server(LanguageServerId.PYTHON, save_cache=True)

        removed.stop.assert_called_once()  # type: ignore[attr-defined]
        assert manager.get_active_language_server_ids() == []

    def test_replacement_of_a_server_found_not_running_stops_it(self) -> None:
        # a caller finds the held server not running
        factory = _GatedLanguageServerFactory()
        manager = _python_manager(factory)
        replaced = factory.created[0]
        replaced.is_running.return_value = False

        server = manager.get_language_server("module.py")

        # the replaced server was stopped and the caller received the replacement
        replaced.stop.assert_called_once()
        assert server is factory.created[1]

    def test_replacement_whose_start_fails_is_stopped(self) -> None:
        # restart a language whose replacement then fails to start
        factory = _GatedLanguageServerFactory()
        manager = _python_manager(factory)
        factory.start_failure = OSError(24, "Too many open files")

        with pytest.raises(LanguageUnavailableError):
            manager.restart_language_server(LanguageServerId.PYTHON)

        # the replacement that failed to start was stopped
        assert len(factory.created) == 2
        factory.created[1].stop.assert_called_once()

    def test_restart_whose_replaced_server_fails_to_stop_raises_that_failure_and_keeps_the_replacement(self) -> None:
        # restart a language whose running server then fails to stop
        factory = _GatedLanguageServerFactory()
        manager = _python_manager(factory)
        failure = OSError(24, "Too many open files")
        factory.created[0].stop.side_effect = failure

        with pytest.raises(OSError) as raised:
            manager.restart_language_server(LanguageServerId.PYTHON)

        # the stop's failure was raised, and the manager holds the replacement
        assert raised.value is failure
        assert list(manager.iter_language_servers()) == [factory.created[1]]

    def test_restart_whose_installation_raises_raises_that_failure(self) -> None:
        """
        The refusing mapping is given to the manager's constructor, the seam :meth:`LanguageServerManager.from_languages`
        uses for the slots.
        """
        # a manager over a mapping that refuses to take a new server for any language
        factory = _GatedLanguageServerFactory()
        held = factory.create_language_server(LanguageServerId.PYTHON)
        failure = RuntimeError("slot refused")

        class _RefusingMapping(dict):
            def __setitem__(self, key: object, value: object) -> None:
                raise failure

        manager = manager_closed_with_test(LanguageServerManager(_RefusingMapping({LanguageServerId.PYTHON: held}), factory))

        with pytest.raises(RuntimeError) as raised:
            manager.restart_language_server(LanguageServerId.PYTHON)

        # the refusal reached the caller, and the manager still holds the server it held
        assert raised.value is failure
        assert list(manager.iter_language_servers()) == [held]


class TestSlotsChangeIndependently:
    """verifies that the changes of one language's slot wait on no change of another language's slot."""

    def test_a_restart_held_in_one_language_s_start_holds_no_restart_of_another_language(self) -> None:
        # a restart of Python holds in its replacement's start
        factory = _GatedLanguageServerFactory()
        manager = manager_closed_with_test(
            LanguageServerManager.from_languages([LanguageServerId.PYTHON, LanguageServerId.TYPESCRIPT], factory, project=None)
        )
        factory.hold_starts(LanguageServerId.PYTHON)
        python_restart = threading.Thread(target=manager.restart_language_server, args=(LanguageServerId.PYTHON,), daemon=True)
        python_restart.start()
        assert factory.start_entered.wait(timeout=_GATE_TIMEOUT)

        # a restart of TypeScript ends meanwhile
        results: list[SolidLanguageServer] = []
        typescript_restart = threading.Thread(
            target=lambda: results.append(manager.restart_language_server(LanguageServerId.TYPESCRIPT)), daemon=True
        )
        typescript_restart.start()
        typescript_restart.join(timeout=_GATE_TIMEOUT)
        assert not typescript_restart.is_alive() and python_restart.is_alive()
        assert results == [factory.created[-1]]

        factory.start_gate.set()
        python_restart.join(timeout=_GATE_TIMEOUT)
        assert not python_restart.is_alive()


class TestSlotChangedDuringRestart:
    """
    verifies the outcome of a restart whose slot no longer holds the server the start began from. The slots are the
    mapping given to the manager's constructor, the seam :meth:`LanguageServerManager.from_languages` uses; the test
    changes that mapping while the start is held, since slot changes made through the manager wait for the start to end.
    """

    @pytest.fixture
    def held(self) -> tuple[_GatedLanguageServerFactory, dict[LanguageServerId, SolidLanguageServer], LanguageServerManager]:
        """:return: a factory whose next server start is held, a mapping the test keeps, and a manager over that mapping"""
        factory = _GatedLanguageServerFactory()
        servers = {LanguageServerId.PYTHON: factory.create_language_server(LanguageServerId.PYTHON)}
        manager = manager_closed_with_test(LanguageServerManager(servers, factory))
        factory.hold_starts()
        return factory, servers, manager

    @staticmethod
    def _restart_changing(
        factory: _GatedLanguageServerFactory, manager: LanguageServerManager, change: Callable[[], object]
    ) -> list[object]:
        """:return: what a restart of Python on a thread of its own, held in its start while ``change`` is made, returned or raised"""
        outcomes: list[object] = []

        def restart_python() -> None:
            try:
                outcomes.append(manager.restart_language_server(LanguageServerId.PYTHON))
            except BaseException as e:
                outcomes.append(e)

        restart = threading.Thread(target=restart_python, daemon=True)
        restart.start()
        assert factory.start_entered.wait(timeout=_GATE_TIMEOUT)
        change()
        factory.start_gate.set()
        restart.join(timeout=_GATE_TIMEOUT)
        assert not restart.is_alive()
        return outcomes

    def test_restart_whose_slot_took_another_server_while_starting_keeps_that_server_and_stops_its_own(
        self, held: tuple[_GatedLanguageServerFactory, dict[LanguageServerId, SolidLanguageServer], LanguageServerManager]
    ) -> None:
        factory, servers, manager = held
        other = factory.create_language_server(LanguageServerId.PYTHON)

        # the slot is given another server while the restart's start is held
        results = self._restart_changing(factory, manager, lambda: servers.update({LanguageServerId.PYTHON: other}))

        # the caller received the server the slot took, which the manager holds, and the started replacement was stopped
        started = factory.created[2]
        assert results == [other]
        assert list(manager.iter_language_servers()) == [other]
        started.stop.assert_called_once()

    def test_restart_whose_slot_was_emptied_while_starting_raises_and_stops_its_own_server(
        self, held: tuple[_GatedLanguageServerFactory, dict[LanguageServerId, SolidLanguageServer], LanguageServerManager]
    ) -> None:
        factory, servers, manager = held

        # the slot is emptied while the restart's start is held
        outcomes = self._restart_changing(factory, manager, lambda: servers.pop(LanguageServerId.PYTHON))

        # the caller was told the language was removed, and the started replacement was stopped
        (error,) = outcomes
        assert isinstance(error, LanguageUnavailableError) and "removed while starting" in str(error)
        assert manager.get_active_language_server_ids() == []
        factory.created[1].stop.assert_called_once()


class TestCloseEndsTheOwners:
    """verifies decision://serena/lock_removal/manager_close_ends_slot_owners: stop_all leaves the manager usable, and close
    stops its servers and the watch for file changes and ends the owner of each slot's changes.
    """

    def test_an_idle_stop_leaves_the_manager_usable_and_its_next_use_replaces_the_stopped_server(self) -> None:
        factory = _GatedLanguageServerFactory()
        manager = _python_manager(factory)
        held = factory.created[0]
        manager.restart_language_server(LanguageServerId.PYTHON)  # a slot change, which starts the slot's owner
        replacement = factory.created[1]

        manager.stop_all()
        replacement.is_running.return_value = False

        assert manager.get_language_server("a.py") is factory.created[2]
        held.stop.assert_called()

    def test_close_stops_the_servers_and_the_watch_and_ends_the_slot_owner(self, tmp_path: Path) -> None:
        factory = _GatedLanguageServerFactory()
        server = factory.create_language_server(LanguageServerId.PYTHON)
        project = MagicMock()
        project.project_root = str(tmp_path)
        project.path_to_serena_data_folder.return_value = str(tmp_path / ".serena")
        project.gather_source_files.return_value = []
        manager = manager_closed_with_test(LanguageServerManager({LanguageServerId.PYTHON: server}, factory, project=project))
        manager.restart_language_server(LanguageServerId.PYTHON)  # a slot change, which starts the slot's owner
        slot_owner = manager._slot_owner(LanguageServerId.PYTHON).run(threading.current_thread)
        notifier = manager._file_change_notifier
        assert notifier is not None
        watch_owner = notifier._owner

        manager.close()

        slot_owner.join(_GATE_TIMEOUT)
        assert not slot_owner.is_alive()
        assert not watch_owner.is_alive()
        factory.created[1].stop.assert_called_once()
        # a second close stops nothing again and raises nothing
        manager.close()


class TestStopAllStartsNoServer:
    """verifies that stopping a manager, or saving its caches, starts no server and stops every server it holds."""

    def test_stop_all_of_a_server_found_not_running_starts_no_replacement_and_stops_it(self) -> None:
        # the held server reports not running
        factory = _GatedLanguageServerFactory()
        manager = _python_manager(factory)
        held = factory.created[0]
        held.is_running.return_value = False

        manager.stop_all()

        # no replacement was created and the held server was stopped
        assert factory.created == [held]
        held.stop.assert_called_once()

    def test_stop_all_whose_first_stop_raises_stops_every_other_server_and_raises(self) -> None:
        # the first held server's stop raises
        factory = _GatedLanguageServerFactory()
        manager = manager_closed_with_test(
            LanguageServerManager.from_languages([LanguageServerId.PYTHON, LanguageServerId.TYPESCRIPT], factory, project=None)
        )
        first, second = factory.created
        failure = OSError(24, "Too many open files")
        first.stop.side_effect = failure

        with pytest.raises(OSError) as raised:
            manager.stop_all()

        # that failure was raised once the other server had been stopped
        assert raised.value is failure
        second.stop.assert_called_once()

    def test_stop_all_saving_caches_saves_the_cache_of_a_running_and_of_a_stopped_server(self) -> None:
        # one held server runs, the other reports not running
        factory = _GatedLanguageServerFactory()
        manager = manager_closed_with_test(
            LanguageServerManager.from_languages([LanguageServerId.PYTHON, LanguageServerId.TYPESCRIPT], factory, project=None)
        )
        running, stopped = factory.created
        stopped.is_running.return_value = False

        manager.stop_all(save_cache=True)

        # both servers' caches were saved, a stopped server's caches being still held in memory, and both were stopped
        running.save_cache.assert_called_once()
        stopped.save_cache.assert_called_once()
        running.stop.assert_called_once()
        stopped.stop.assert_called_once()

    def test_stop_all_whose_cache_save_raises_still_stops_that_server_and_raises(self) -> None:
        # the held server's cache save raises
        factory = _GatedLanguageServerFactory()
        manager = _python_manager(factory)
        held = factory.created[0]
        failure = OSError(24, "Too many open files")
        held.save_cache.side_effect = failure

        with pytest.raises(OSError) as raised:
            manager.stop_all(save_cache=True)

        # the server was stopped all the same, and the failure was raised
        held.stop.assert_called_once()
        assert raised.value is failure

    def test_stop_all_whose_cache_save_and_later_stop_raise_raises_the_stop_failure(self) -> None:
        # the first held server's cache save raises, and the second server's stop raises
        factory = _GatedLanguageServerFactory()
        manager = manager_closed_with_test(
            LanguageServerManager.from_languages([LanguageServerId.PYTHON, LanguageServerId.TYPESCRIPT], factory, project=None)
        )
        first, second = factory.created
        first.save_cache.side_effect = OSError(24, "Too many open files")
        stop_failure = RuntimeError("stop failed")
        second.stop.side_effect = stop_failure

        with pytest.raises(RuntimeError) as raised:
            manager.stop_all(save_cache=True)

        # the stop's failure was raised, after both servers' stops were attempted
        assert raised.value is stop_failure
        first.stop.assert_called_once()

    def test_save_all_caches_of_a_server_found_not_running_starts_no_replacement(self) -> None:
        # the held server reports not running
        factory = _GatedLanguageServerFactory()
        manager = _python_manager(factory)
        held = factory.created[0]
        held.is_running.return_value = False

        manager.save_all_caches()

        # no replacement was created and no cache was saved
        assert factory.created == [held]
        held.save_cache.assert_not_called()

    def test_save_all_caches_of_a_running_server_saves_its_cache(self) -> None:
        # the held server runs
        factory = _GatedLanguageServerFactory()
        manager = _python_manager(factory)
        held = factory.created[0]

        manager.save_all_caches()

        # its cache was saved and no replacement was created
        held.save_cache.assert_called_once()
        assert factory.created == [held]


class TestConcurrentAdd:
    """verifies that callers adding one language at the same time leave one server for it running."""

    def test_caller_adding_a_language_while_it_is_being_added_is_refused(self) -> None:
        # a manager holding Python, whose next server start is held
        factory = _GatedLanguageServerFactory()
        manager = _python_manager(factory)
        factory.hold_starts()
        errors: dict[str, Exception] = {}

        def add(caller: str) -> None:
            try:
                manager.add_language_server(LanguageServerId.TYPESCRIPT)
            except Exception as e:
                errors[caller] = e

        # the first caller adds TypeScript and holds in its server's start; the second caller adds it meanwhile
        first = threading.Thread(target=add, args=("first",), daemon=True)
        first.start()
        assert factory.start_entered.wait(timeout=_GATE_TIMEOUT)
        second = threading.Thread(target=add, args=("second",), daemon=True)
        second.start()
        second.join(timeout=0.5)

        # release the start and let both callers return
        factory.start_gate.set()
        first.join(timeout=_GATE_TIMEOUT)
        second.join(timeout=_GATE_TIMEOUT)
        assert not first.is_alive() and not second.is_alive()

        # the second caller was refused, and every created server the manager does not hold was stopped
        assert set(errors) == {"second"} and isinstance(errors["second"], ValueError)
        held = list(manager.iter_language_servers())
        assert len(held) == 2
        for server in factory.created:
            assert server in held or server.stop.called


class TestConcurrentRemove:
    """verifies that a language removed while its server is being restarted stays removed."""

    def test_language_removed_during_its_restart_holds_no_server_and_every_created_server_is_stopped(self) -> None:
        # a manager holding Python, whose next server start is held
        factory = _GatedLanguageServerFactory()
        manager = _python_manager(factory)
        factory.hold_starts()

        # a restart of Python holds in its replacement's start; Python is removed meanwhile
        restart = threading.Thread(target=manager.restart_language_server, args=(LanguageServerId.PYTHON,), daemon=True)
        restart.start()
        assert factory.start_entered.wait(timeout=_GATE_TIMEOUT)
        remove = threading.Thread(target=manager.remove_language_server, args=(LanguageServerId.PYTHON,), daemon=True)
        remove.start()
        remove.join(timeout=0.5)

        # release the start and let both callers return
        factory.start_gate.set()
        restart.join(timeout=_GATE_TIMEOUT)
        remove.join(timeout=_GATE_TIMEOUT)
        assert not restart.is_alive() and not remove.is_alive()

        # the manager holds no Python server, and every server created for it was stopped
        assert manager.get_active_language_server_ids() == []
        assert len(factory.created) == 2
        for server in factory.created:
            server.stop.assert_called()

    def test_removing_a_language_the_manager_does_not_hold_is_refused(self) -> None:
        manager = _python_manager(_GatedLanguageServerFactory())

        with pytest.raises(ValueError):
            manager.remove_language_server(LanguageServerId.TYPESCRIPT)


class TestIterationDuringSlotChange:
    """verifies that iterating the held servers survives a slot change made meanwhile."""

    def test_removing_a_language_while_iterating_the_servers_raises_nothing(self) -> None:
        # a manager holding running Python and TypeScript servers
        factory = _GatedLanguageServerFactory()
        manager = manager_closed_with_test(
            LanguageServerManager.from_languages([LanguageServerId.PYTHON, LanguageServerId.TYPESCRIPT], factory, project=None)
        )

        # each server is visited, and TypeScript is removed during the first visit
        visited = []
        for server in manager.iter_language_servers():
            visited.append(server)
            if len(visited) == 1:
                manager.remove_language_server(LanguageServerId.TYPESCRIPT)

        # both servers held when the iteration started were visited
        assert visited == factory.created

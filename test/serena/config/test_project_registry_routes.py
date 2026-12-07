import itertools
import logging
import os
import sys
import threading
from collections.abc import Callable
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from serena.config import serena_config
from serena.config.serena_config import ProjectRegistry, RegisteredProject, _ProjectInstanceSlot
from solidlsp.util.elected_slot import ElectedSlot
from solidlsp.util.serial_executor import SerialExecutor
from test.serena.ends import end_with_test, owner_taken


def _project(root: Path) -> RegisteredProject:
    return RegisteredProject(str(root), SimpleNamespace(project_name=root.name))  # type: ignore[arg-type]


def _in_thread(call: Callable[[], Any]) -> Future:
    future: Future = Future()

    def run() -> None:
        try:
            future.set_result(call())
        except BaseException as e:
            future.set_exception(e)

    threading.Thread(target=run, daemon=True).start()
    return future


@pytest.fixture
def awaiting(monkeypatch: pytest.MonkeyPatch) -> threading.Event:
    """
    An event set when a caller of get_or_register starts awaiting another caller's registration. The claim's wait is
    patched rather than given to the registry: a constructor parameter for the claim would be production surface that
    nothing but these tests uses.
    """
    entered = threading.Event()
    original = serena_config._RegistrationClaim.await_project

    def await_project(self: Any) -> RegisteredProject:
        entered.set()
        return original(self)

    monkeypatch.setattr(serena_config._RegistrationClaim, "await_project", await_project)
    return entered


class TestProjectRegistryGetOrRegister:
    def test_a_registered_root_returns_its_project_without_registering(self, tmp_path: Path) -> None:
        project = _project(tmp_path)
        registry = ProjectRegistry([project])
        end_with_test(registry.close)

        assert registry.get_or_register(tmp_path, lambda: pytest.fail("registered again")) is project

    def test_the_claimant_registers_the_project(self, tmp_path: Path) -> None:
        registry = ProjectRegistry()
        end_with_test(registry.close)
        project = _project(tmp_path)

        assert registry.get_or_register(tmp_path, lambda: registry.register(project)) is project
        assert registry.find_by_root(tmp_path) is project

    def test_the_claimant_finds_a_registration_ended_since_its_lookup(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """
        The claim's construction is patched to end another registration between the caller's lookup and its claim: that
        instant is reached only there, and a constructor parameter for the claim would be production surface that nothing
        but this test uses.
        """
        registry = ProjectRegistry()
        end_with_test(registry.close)
        project = _project(tmp_path)
        original_init = serena_config._RegistrationClaim.__init__

        def init_after_another_registration(self: Any) -> None:
            # another registration of the root ends after the caller's lookup and before its claim
            registry.register(project)
            original_init(self)

        monkeypatch.setattr(serena_config._RegistrationClaim, "__init__", init_after_another_registration)

        assert registry.get_or_register(tmp_path, lambda: pytest.fail("registered again")) is project

    def test_a_caller_waits_for_the_claimants_registration_and_receives_its_project(
        self, tmp_path: Path, awaiting: threading.Event
    ) -> None:
        registry = ProjectRegistry()
        end_with_test(registry.close)
        project = _project(tmp_path)
        registering, release = threading.Event(), threading.Event()

        def register() -> RegisteredProject:
            registering.set()
            release.wait()
            return registry.register(project)

        claimant = _in_thread(lambda: registry.get_or_register(tmp_path, register))
        assert registering.wait(1)
        waiter = _in_thread(lambda: registry.get_or_register(tmp_path, lambda: pytest.fail("registered twice")))
        assert awaiting.wait(1)

        release.set()
        assert claimant.result(timeout=1) is project
        assert waiter.result(timeout=1) is project

    def test_a_failed_registration_reaches_its_waiters_and_a_later_call_registers_anew(
        self, tmp_path: Path, awaiting: threading.Event
    ) -> None:
        registry = ProjectRegistry()
        end_with_test(registry.close)
        failing, release = threading.Event(), threading.Event()
        error = OSError("project.yml unreadable")

        def fail() -> RegisteredProject:
            failing.set()
            release.wait()
            raise error

        claimant = _in_thread(lambda: registry.get_or_register(tmp_path, fail))
        assert failing.wait(1)
        waiter = _in_thread(lambda: registry.get_or_register(tmp_path, lambda: pytest.fail("registered while claimed")))
        assert awaiting.wait(1)

        release.set()
        assert claimant.exception(timeout=1) is error
        assert waiter.exception(timeout=1) is error
        project = _project(tmp_path)
        assert registry.get_or_register(tmp_path, lambda: registry.register(project)) is project


class _HeldPersistence:
    """
    A persistence that records its name and holds its caller until released, so that another change of the same root
    overlaps it.
    """

    def __init__(self, name: str, persisted: list[str]) -> None:
        self._name = name
        self._persisted = persisted
        self.entered = threading.Event()
        self.release = threading.Event()
        end_with_test(self.release.set)

    def __call__(self) -> None:
        self.entered.set()
        assert self.release.wait(1)
        self._persisted.append(self._name)


class TestProjectRegistryChangesOfOneRoot:
    """
    The registration and removal of one root apply one at a time, in the order they were made, each persisted before its
    caller is answered, and changes of different roots do not wait on each other
    (decision://serena/lock_removal/registry_per_root_owner_ordering_user_ruled); the reindex of a renamed project applies
    on the same root's owner.
    """

    def test_a_registration_overlapping_the_removal_of_its_root_waits_for_it_and_its_project_stays_registered(
        self, tmp_path: Path
    ) -> None:
        registry = ProjectRegistry()
        end_with_test(registry.close)
        removed, again = _project(tmp_path), _project(tmp_path)
        registry.register(removed)
        persisted: list[str] = []
        held = _HeldPersistence("removed", persisted)

        remover = _in_thread(lambda: registry.unregister(removed, held))
        assert held.entered.wait(1)
        registrant = _in_thread(lambda: registry.register(again, lambda: persisted.append("registered")))
        assert not registrant.done()
        held.release.set()

        assert remover.result(timeout=1) is True
        assert registrant.result(timeout=1) is again
        assert persisted == ["removed", "registered"]
        assert registry.find_by_root(tmp_path) is again
        assert registry.find_by_name(tmp_path.name) == [again]
        assert registry.unregister(again)
        assert registry.find_by_name(tmp_path.name) == []

    def test_a_removal_overlapping_the_registration_of_its_project_waits_for_it_and_removes_the_project(self, tmp_path: Path) -> None:
        registry = ProjectRegistry()
        end_with_test(registry.close)
        project = _project(tmp_path)
        persisted: list[str] = []
        held = _HeldPersistence("registered", persisted)

        registrant = _in_thread(lambda: registry.register(project, held))
        assert held.entered.wait(1)
        remover = _in_thread(lambda: registry.unregister(project, lambda: persisted.append("removed")))
        assert not remover.done()
        held.release.set()

        assert registrant.result(timeout=1) is project
        assert remover.result(timeout=1) is True
        assert persisted == ["registered", "removed"]
        assert registry.find_by_root(tmp_path) is None
        assert registry.find_by_name(tmp_path.name) == []

    def test_a_rename_overlapping_the_removal_of_its_project_leaves_the_project_out_of_the_name_index(self, tmp_path: Path) -> None:
        registry = ProjectRegistry()
        end_with_test(registry.close)
        project = _project(tmp_path)
        registry.register(project)
        held = _HeldPersistence("removed", [])
        slot = project._slot
        renamed = _ProjectInstanceSlot(SimpleNamespace(project_name="renamed"))  # type: ignore[arg-type]

        remover = _in_thread(lambda: registry.unregister(project, held))
        assert held.entered.wait(1)
        replacer = _in_thread(lambda: project._replace_slot(slot, renamed))
        held.release.set()

        assert remover.result(timeout=1) is True
        assert replacer.result(timeout=1) is True
        assert registry.find_by_name(tmp_path.name) == []
        assert registry.find_by_name("renamed") == []
        assert project.owner is not None
        owner_taken(project.owner)

    def test_a_reindex_reaching_the_root_after_the_projects_removal_changes_no_name(self, tmp_path: Path) -> None:
        """
        The reindex is called directly: a rename reaches it only when the removal is applied between the rename's reading of
        the project's registries and its turn on the root's owner, an instant no public operation ends at.
        """
        registry = ProjectRegistry()
        end_with_test(registry.close)
        project = _project(tmp_path)
        registry.register(project)
        registry.unregister(project)
        project._slot = _ProjectInstanceSlot(SimpleNamespace(project_name="renamed"))  # type: ignore[arg-type]

        registry._reindex_name(project)

        assert registry.find_by_name(tmp_path.name) == []
        assert registry.find_by_name("renamed") == []
        assert project.owner is not None
        owner_taken(project.owner)

    def test_a_rename_returns_while_its_root_is_busy_and_the_new_name_is_indexed_once_the_root_has_run(self, tmp_path: Path) -> None:
        """decision://serena/lock_removal/reindex_posted_to_root_owner_coordinator_ruled: the old name may show until then."""
        registry = ProjectRegistry()
        end_with_test(registry.close)
        project = _project(tmp_path)
        held = _HeldPersistence("registered", [])
        registrant = _in_thread(lambda: registry.register(project, held))
        assert held.entered.wait(1)
        slot = project._slot
        renamed = _ProjectInstanceSlot(SimpleNamespace(project_name="renamed"))  # type: ignore[arg-type]

        assert _in_thread(lambda: project._replace_slot(slot, renamed)).result(timeout=1) is True

        held.release.set()
        assert registrant.result(timeout=1) is project
        # a later change of the same root is applied after the reindex
        assert not registry.unregister(_project(tmp_path))
        assert registry.find_by_name("renamed") == [project]
        assert registry.find_by_name(tmp_path.name) == []

    def test_a_change_of_one_root_does_not_wait_for_a_change_of_another(self, tmp_path: Path) -> None:
        registry = ProjectRegistry()
        end_with_test(registry.close)
        first_root, second_root = tmp_path / "first", tmp_path / "second"
        first_root.mkdir()
        second_root.mkdir()
        held = _HeldPersistence("first", [])
        registrant = _in_thread(lambda: registry.register(_project(first_root), held))
        assert held.entered.wait(1)
        second = _project(second_root)

        assert _in_thread(lambda: registry.register(second)).result(timeout=1) is second

        held.release.set()
        registrant.result(timeout=1)


class _GatedRootOwner:
    """
    The lookup of a registry's root owners, where the next registration, once elected, goes on to its root's owner only once
    released. The window is gated at this lookup because no public operation ends between a registration's election and its
    publication.
    """

    def __init__(self, registry: ProjectRegistry) -> None:
        self._root_owner = registry._root_owner
        self.elected = threading.Event()
        self.release = threading.Event()
        end_with_test(self.release.set)
        registry._root_owner = self  # type: ignore[method-assign]

    def __call__(self, project: RegisteredProject) -> Any:
        if not self.elected.is_set():
            self.elected.set()
            assert self.release.wait(1)
        return self._root_owner(project)


def _drained(owner: SerialExecutor) -> None:
    """Returns once the owner has run the work posted to it before, or has ended."""
    try:
        owner.run(lambda: None)
    except SerialExecutor.Ended:
        pass


class TestProjectRegistryRemovalBetweenElectionAndIndex:
    """
    A registration anew after a removal gets a fresh owner and fresh holds
    (decision://serena/lock_removal/reregistration_fresh_owner_and_holds), even when the removal lands between the
    registration's election and its index.
    """

    def test_a_project_whose_removal_lands_between_its_registration_anew_and_its_index_is_registered_under_a_fresh_owner(
        self, tmp_path: Path
    ) -> None:
        registry, project = ProjectRegistry(), _project(tmp_path)
        end_with_test(registry.close)
        removed = registry.register(project).ownership
        assert removed is not None
        gate = _GatedRootOwner(registry)

        registrant = _in_thread(lambda: registry.register(project))
        assert gate.elected.wait(1)
        assert registry.unregister(project)
        # the removal's end of the holds has run before the registration anew is indexed
        _drained(removed.owner)
        gate.release.set()

        assert registrant.result(timeout=1) is project
        assert project.ownership is not removed
        assert project.holds is not None and not project.holds.removed
        assert project.owner is not None and project.owner.run(lambda: project.holds.refusal()) is None
        assert registry.find_by_root(tmp_path) is project
        assert removed.holds.removed
        with pytest.raises(SerialExecutor.Ended):
            removed.owner.run(lambda: None)


class TestProjectRegistryUnregister:
    def test_a_project_no_registry_elected_is_not_unregistered(self, tmp_path: Path) -> None:
        registry = ProjectRegistry()
        end_with_test(registry.close)
        project = _project(tmp_path)

        assert not registry.unregister(project)
        with pytest.raises(ValueError):
            registry.remove(project)

    def test_a_project_registered_in_another_registry_is_not_unregistered_here_and_stays_there(self, tmp_path: Path) -> None:
        other, registry = ProjectRegistry(), ProjectRegistry()
        end_with_test(other.close)
        end_with_test(registry.close)
        project = _project(tmp_path)
        other.register(project)

        assert not registry.unregister(project)

        assert other.find_by_root(tmp_path) is project
        assert project._registries == [other]

    def test_a_project_of_two_registries_removed_from_one_keeps_its_owner_for_the_other(self, tmp_path: Path) -> None:
        first, second = ProjectRegistry(), ProjectRegistry()
        end_with_test(first.close)
        end_with_test(second.close)
        project = _project(tmp_path)
        first.register(project)
        owner = project.owner

        assert second.register(project) is project
        assert project.owner is owner
        assert second.unregister(project)
        owner_taken(owner)

        assert project._registries == [first]
        assert not project.holds.removed
        assert project.owner.run(lambda: "running") == "running"


class _RemovalInRegistrationWindow:
    """
    The window of a registration in one registry between its check that its election is current and its index, in which
    the removal of the same project from another registry is made, and from which the registration goes on once that
    removal has been applied or is queued behind the registration on the owner the registration runs on. The window is
    gated at the registration's root key lookup, and the owners are observed at the registries' root owner lookups, because
    no public operation ends inside the window.
    """

    def __init__(self, registering: ProjectRegistry, removing: ProjectRegistry, project: RegisteredProject) -> None:
        self._removing = removing
        self._project = project
        self._root_key = registering._root_key
        self._registration_owner = self._observed_root_owner(registering)
        self._removal_owner = self._observed_root_owner(removing)
        self.removal: Future | None = None
        registering._root_key = self  # type: ignore[method-assign]

    @staticmethod
    def _observed_root_owner(registry: ProjectRegistry) -> Future:
        observed: Future = Future()
        root_owner = registry._root_owner

        def observe(project: RegisteredProject) -> Any:
            owner = root_owner(project)
            if not observed.done():
                observed.set_result(owner)
            return owner

        registry._root_owner = observe  # type: ignore[method-assign]
        return observed

    def __call__(self, resolved_root: Path) -> Any:
        if self.removal is None:
            self.removal = _in_thread(lambda: self._removing.unregister(self._project))
            if self._removal_owner.result(timeout=1) is not self._registration_owner.result(timeout=1):
                self.removal.result(timeout=1)
        return self._root_key(resolved_root)


class TestProjectRegistryChangesOfOneRootInTwoRegistries:
    """
    The registration and removal of one root apply one at a time, in the order they were made, even when made in different
    registries (decision://serena/lock_removal/registry_per_root_owner_ordering_user_ruled).
    """

    def test_a_project_removed_from_one_registry_while_registered_in_another_stays_registered_there_under_a_live_owner(
        self, tmp_path: Path
    ) -> None:
        first, second = ProjectRegistry(), ProjectRegistry()
        end_with_test(first.close)
        end_with_test(second.close)
        project = _project(tmp_path)
        first.register(project)
        ownership = project.ownership
        assert ownership is not None
        window = _RemovalInRegistrationWindow(second, first, project)

        assert second.register(project) is project
        assert window.removal is not None and window.removal.result(timeout=1) is True
        # the end of the holds a removal posts has run
        _drained(ownership.owner)

        assert first.find_by_root(tmp_path) is None
        assert second.find_by_root(tmp_path) is project
        assert second.find_by_name(tmp_path.name) == [project]
        assert project.holds is not None and not project.holds.removed
        assert project.owner is not None and project.owner.run(lambda: project.holds.refusal()) is None


def _occupy(owner: SerialExecutor) -> threading.Event:
    """
    Occupies the owner with work that runs until the returned event is set, which the test sets at its end at the latest.
    """
    occupied, freed = threading.Event(), threading.Event()

    def occupy() -> None:
        occupied.set()
        freed.wait(5)

    owner.post(occupy)
    assert occupied.wait(1)
    end_with_test(freed.set)
    return freed


class TestProjectRegistryChangesWaitOnNoOwner:
    """
    A change of a registry returns without waiting for its registration's owner, which is shared with every session
    holding the project (task://lock_removal.15).
    """

    def test_a_registration_returns_while_its_owner_is_occupied_indexed_and_persisted(self, tmp_path: Path) -> None:
        first, second = ProjectRegistry(), ProjectRegistry()
        end_with_test(first.close)
        end_with_test(second.close)
        project = _project(tmp_path)
        first.register(project)
        owner = project.owner
        assert owner is not None
        owner_taken(owner)
        _occupy(owner)
        persisted = threading.Event()

        assert _in_thread(lambda: second.register(project, persisted.set)).result(timeout=1) is project

        assert persisted.is_set()
        assert second.find_by_name(tmp_path.name) == [project]

    def test_an_unregistration_returns_while_its_owner_is_occupied_unindexed_and_persisted_and_ends_the_holds_once_it_runs(
        self, tmp_path: Path
    ) -> None:
        registry = ProjectRegistry()
        end_with_test(registry.close)
        project = _project(tmp_path)
        registry.register(project)
        owner = project.owner
        assert owner is not None
        owner_taken(owner)
        freed = _occupy(owner)
        persisted = threading.Event()

        assert _in_thread(lambda: registry.unregister(project, persisted.set)).result(timeout=1) is True

        assert persisted.is_set()
        assert registry.find_by_root(tmp_path) is None
        assert registry.find_by_name(tmp_path.name) == []
        freed.set()
        owner_taken(owner)
        assert project.holds is not None and project.holds.removed

    def test_an_unregistration_under_way_makes_a_second_one_report_the_project_unregistered(self, tmp_path: Path) -> None:
        registry = ProjectRegistry()
        end_with_test(registry.close)
        project = _project(tmp_path)
        registry.register(project)
        owner = project.owner
        assert owner is not None
        owner_taken(owner)
        freed = _occupy(owner)

        assert registry.unregister(project)
        assert not registry.unregister(project)

        freed.set()
        owner_taken(owner)

    def test_a_root_removed_and_registered_again_by_one_caller_is_registered_and_persisted_in_that_order(
        self, tmp_path: Path
    ) -> None:
        registry = ProjectRegistry()
        end_with_test(registry.close)
        removed = _project(tmp_path)
        registry.register(removed)
        owner = removed.owner
        assert owner is not None
        owner_taken(owner)
        freed = _occupy(owner)
        persisted: list[str] = []
        again = _project(tmp_path)

        assert registry.unregister(removed, lambda: persisted.append("removed"))
        assert registry.register(again, lambda: persisted.append("registered")) is again

        freed.set()
        closed = registry.close()
        assert closed.result(timeout=1) is None
        assert persisted == ["removed", "registered"]
        assert registry.find_by_name(tmp_path.name) == [again]

    def test_an_unregistration_whose_owner_has_ended_is_applied_by_its_caller(self, tmp_path: Path) -> None:
        first, second = ProjectRegistry(), ProjectRegistry()
        end_with_test(second.close)
        project = _project(tmp_path)
        first.register(project)
        second.register(project)
        owner = project.owner
        assert owner is not None
        first.close().result(timeout=1)
        second.close().result(timeout=1)
        persisted = threading.Event()

        assert second.unregister(project, persisted.set)

        assert persisted.is_set()
        assert second.find_by_name(tmp_path.name) == []

    def test_a_project_registered_again_before_its_removals_end_runs_is_registered_under_a_fresh_owner(self, tmp_path: Path) -> None:
        registry = ProjectRegistry()
        end_with_test(registry.close)
        project = _project(tmp_path)
        registry.register(project)
        removed = project.ownership
        assert removed is not None
        owner_taken(removed.owner)
        freed = _occupy(removed.owner)

        assert registry.unregister(project)
        # the election leaves the removed pair's held instances on its owner, after the removal's end there
        registrant = _in_thread(lambda: registry.register(project))
        freed.set()

        assert registrant.result(timeout=1) is project
        assert project.ownership is not removed
        assert project.holds is not None and not project.holds.removed
        assert removed.holds.removed
        assert registry.find_by_name(tmp_path.name) == [project]
        with pytest.raises(SerialExecutor.Ended):
            removed.owner.run(lambda: None)

    def test_a_close_returns_while_an_owner_is_occupied_and_completes_once_the_owner_ran_its_end(self, tmp_path: Path) -> None:
        registry = ProjectRegistry()
        project = _project(tmp_path)
        registry.register(project)
        owner = project.owner
        assert owner is not None
        owner_taken(owner)
        freed = _occupy(owner)

        closed = _in_thread(registry.close).result(timeout=1)

        assert not closed.done()
        freed.set()
        assert closed.result(timeout=1) is None
        assert project.holds is not None and project.holds.closed


class TestProjectRegistryCloseAndAwait:
    def test_a_close_awaited_returns_once_every_owner_took_its_end(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        registry = ProjectRegistry()
        project = registry.register(_project(tmp_path))

        with caplog.at_level(logging.WARNING, logger="serena.config.serena_config"):
            registry.close_and_await(timeout=1)

        assert project.holds is not None and project.holds.closed
        assert caplog.records == []

    def test_a_close_awaited_past_its_timeout_returns_and_says_so(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        registry = ProjectRegistry()
        project = registry.register(_project(tmp_path))
        assert project.owner is not None
        freed = _occupy(project.owner)

        with caplog.at_level(logging.WARNING, logger="serena.config.serena_config"):
            registry.close_and_await(timeout=0.05)

        assert [record.getMessage() for record in caplog.records] == [
            "The registrations of the closed Serena configuration did not all end within 0.05 s"
        ]
        freed.set()
        owner_taken(project.owner)
        assert project.holds is not None and project.holds.closed


class TestProjectRegistryCloseRoutes:
    def test_a_second_close_ends_nothing_more(self, tmp_path: Path) -> None:
        registry = ProjectRegistry([_project(tmp_path)])
        registry.close().result(timeout=5)

        registry.close().result(timeout=5)

        with pytest.raises(SerialExecutor.Ended):
            next(iter(registry)).owner.run(lambda: None)

    @staticmethod
    def _remove_once_listed(registry: ProjectRegistry, project: RegisteredProject) -> None:
        """Replaces the registry's root index so that the project is removed as soon as the registry's projects are listed."""
        by_root = registry._by_root

        class RemovedOnceListed(dict):
            def values(self) -> Any:
                listed = list(super().values())
                registry._by_root = by_root
                registry.remove(project)
                return listed

        registry._by_root = RemovedOnceListed(by_root)

    def test_a_close_overtaken_by_the_removal_of_a_held_project_leaves_its_owner_to_the_last_holder(self, tmp_path: Path) -> None:
        """
        The registry's root index is replaced so that the removal runs between the close's listing of the projects and its
        end of the project's registration: that instant is reached only there.
        """
        registry = ProjectRegistry()
        project = _project(tmp_path)
        registry.register(project)
        ownership = project.ownership
        assert ownership is not None
        ownership.owner.run(lambda: ownership.holds.hold(project))
        self._remove_once_listed(registry, project)

        registry.close().result(timeout=5)

        assert ownership.holds.removed and not ownership.holds.closed
        assert ownership.owner.run(lambda: ownership.holds.unhold(project)) is False
        ownership.owner.retire()


class TestRegisteredProjectLeaveHeldInstances:
    """
    A registration anew leaves the instances that holders of its removed pair still hold to that pair. The removed pair
    is made here, with an owner of its own, rather than reached through a registration: the instants at which nothing
    holds it, or another change replaces the slot, are reached only by a race with the pair's holders.
    """

    @staticmethod
    def _removed_pair(held: object | None = None) -> serena_config.RegistrationOwnership:
        holds = serena_config.ProjectHolds()
        if held is not None:
            holds.hold(held)
        holds.removed = True
        pair = serena_config.RegistrationOwnership(SerialExecutor("removed", starts_on_first_work=True), holds)
        end_with_test(pair.owner.retire)
        return pair

    def test_a_pair_nothing_holds_is_left_nothing(self, tmp_path: Path) -> None:
        project = _project(tmp_path)
        slot = project._slot

        assert project._leave_slot(self._removed_pair(), slot) is None
        assert project._slot is slot

    def test_a_slot_no_longer_in_effect_is_not_left(self, tmp_path: Path) -> None:
        project = _project(tmp_path)
        stale = project._slot
        project._slot = _ProjectInstanceSlot(stale.project_config)

        assert project._leave_slot(self._removed_pair(held=project), stale) is False
        assert project._slot is not stale

    def test_a_slot_replaced_while_it_was_left_is_left_once_its_replacement_is_read(self, tmp_path: Path) -> None:
        project = _project(tmp_path)
        pair = self._removed_pair(held=project)
        leave_slot = project._leave_slot
        offered: list[_ProjectInstanceSlot] = []

        def leave_slot_replaced_first(removed: Any, slot: _ProjectInstanceSlot) -> bool | None:
            offered.append(slot)
            if len(offered) == 1:
                project._slot = _ProjectInstanceSlot(slot.project_config)
            return leave_slot(removed, slot)

        project._leave_slot = leave_slot_replaced_first  # type: ignore[method-assign]

        project._leave_held_instances(pair)

        assert len(offered) == 2 and offered[0] is not offered[1]
        assert project._slot is not offered[1]
        assert offered[1].claim_for_replacement()


class TestRegisteredProjectReplaceSlot:
    @staticmethod
    def _register_anew_and_remove_on_first_run(registry: ProjectRegistry, project: RegisteredProject, owner: SerialExecutor) -> list[bool]:
        """
        Patches the owner's run to register the project anew and remove it again on the run's first call.

        :return: the list that holds one True once that has happened
        """
        run = owner.run
        reregistered: list[bool] = []

        def run_once_registered_anew_and_removed(work: Callable[[], Any]) -> Any:
            if not reregistered:
                reregistered.append(True)
                registry.register(project)
                registry.remove(project)
            return run(work)

        owner.run = run_once_registered_anew_and_removed  # type: ignore[method-assign]
        return reregistered

    def test_a_replacement_whose_fresh_owner_ended_too_says_that_the_project_is_gone(self, tmp_path: Path) -> None:
        """
        The ended owner's run is patched to register the project anew and remove it again before it refuses the
        replacement: that instant is reached only there.
        """
        registry = ProjectRegistry()
        end_with_test(registry.close)
        project = _project(tmp_path)
        registry.register(project)
        registry.remove(project)
        assert project.owner is not None
        owner_taken(project.owner)
        ended = project.owner
        assert ended is not None
        reregistered = self._register_anew_and_remove_on_first_run(registry, project, ended)
        slot = project._slot

        with pytest.raises(serena_config.ProjectGoneError):
            project._replace_slot(slot, _ProjectInstanceSlot(slot.project_config))

        assert reregistered == [True]
        assert project.owner is not ended


class _ObservedEvent(threading.Event):
    """an event that tells when a caller first waits on it"""

    def __init__(self) -> None:
        super().__init__()
        self.waiting = threading.Event()

    def wait(self, timeout: float | None = None) -> bool:
        self.waiting.set()
        return super().wait(timeout)


class TestProjectInstanceSlotGet:
    def test_a_settled_slot_returns_its_instance_without_building(self) -> None:
        instance = object()
        slot = _ProjectInstanceSlot(SimpleNamespace(), instance=instance)  # type: ignore[arg-type]

        assert slot.get(lambda config, replaced: pytest.fail("built again")) is instance

    def test_the_claimant_builds_the_instance_from_the_config_and_the_replaced_instance(self) -> None:
        config, replaced, built = SimpleNamespace(), object(), object()
        slot = _ProjectInstanceSlot(config, replaced=replaced)  # type: ignore[arg-type]
        calls = []

        def build(c: Any, r: Any) -> Any:
            calls.append((c, r))
            return built

        assert slot.get(build) is built
        assert calls == [(config, replaced)]
        assert slot.instance is built

    def test_a_failed_build_raises_to_its_caller_and_to_every_later_caller(self) -> None:
        slot = _ProjectInstanceSlot(SimpleNamespace())  # type: ignore[arg-type]
        error = RuntimeError("language server failed to start")

        def build(config: Any, replaced: Any) -> Any:
            raise error

        with pytest.raises(RuntimeError) as first:
            slot.get(build)
        with pytest.raises(RuntimeError) as later:
            slot.get(lambda config, replaced: pytest.fail("built again"))
        assert first.value is error and later.value is error

    def _contend(self, build: Callable[[Any, Any], Any]) -> tuple[Future, Future, threading.Event]:
        """
        :return: a build held until the returned event is set, and a second caller known to be waiting for it. The slot's
            settlement event is replaced rather than given to the slot, to tell when the second caller waits: a
            constructor parameter for it would be production surface that nothing but these tests uses.
        """
        slot = _ProjectInstanceSlot(SimpleNamespace())  # type: ignore[arg-type]
        settled = _ObservedEvent()
        slot._settled = settled
        building, release = threading.Event(), threading.Event()

        def held_build(config: Any, replaced: Any) -> Any:
            building.set()
            release.wait()
            return build(config, replaced)

        builder = _in_thread(lambda: slot.get(held_build))
        assert building.wait(1)
        waiter = _in_thread(lambda: slot.get(lambda config, replaced: pytest.fail("built twice")))
        assert settled.waiting.wait(1)
        return builder, waiter, release

    def test_a_caller_waits_for_anothers_build_and_receives_its_instance(self) -> None:
        built = object()
        builder, waiter, release = self._contend(lambda config, replaced: built)

        release.set()
        assert builder.result(timeout=1) is built
        assert waiter.result(timeout=1) is built

    def test_a_caller_waiting_for_anothers_build_receives_its_error(self) -> None:
        error = RuntimeError("language server failed to start")

        def build(config: Any, replaced: Any) -> Any:
            raise error

        builder, waiter, release = self._contend(build)

        release.set()
        assert builder.exception(timeout=1) is error
        assert waiter.exception(timeout=1) is error


class _IndexedOnRootOwner:
    """
    The configuration of a project whose name, once read on a root owner's thread, which its index in a registry does,
    sets an event: no public operation ends with one project of a registry's initial projects indexed and not another.
    """

    def __init__(self, project_name: str) -> None:
        self._project_name = project_name
        self.indexed = threading.Event()

    @property
    def project_name(self) -> str:
        if threading.current_thread().name.startswith("serena-project-root["):
            self.indexed.set()
        return self._project_name


class TestProjectRegistryInitialProjects:
    """
    The initial projects of a registry at different roots are registered without waiting on each other
    (decision://serena/lock_removal/registry_per_root_owner_ordering_user_ruled: "Different roots do not wait on each
    other").
    """

    def test_a_project_at_a_second_root_is_registered_while_the_first_roots_owner_is_held(self, tmp_path: Path) -> None:
        first_root, second_root = tmp_path / "first", tmp_path / "second"
        first_root.mkdir()
        second_root.mkdir()
        holding = ProjectRegistry()
        end_with_test(holding.close)
        held = _HeldPersistence("held", [])
        holder = _in_thread(lambda: holding.register(_project(first_root), held))
        assert held.entered.wait(1)
        second_config = _IndexedOnRootOwner(second_root.name)
        first, second = _project(first_root), RegisteredProject(str(second_root), second_config)  # type: ignore[arg-type]

        constructed = _in_thread(lambda: ProjectRegistry([first, second]))
        assert second_config.indexed.wait(1)

        held.release.set()
        registry = constructed.result(timeout=1)
        end_with_test(registry.close)
        holder.result(timeout=1)
        assert registry.find_by_root(first_root) is first
        assert registry.find_by_root(second_root) is second

    def test_an_initial_project_whose_removal_from_another_registry_was_queued_first_is_registered_under_a_fresh_owner(
        self, tmp_path: Path
    ) -> None:
        """The election is observed, a private hook: no public operation ends between a construction's election and submission."""
        other, project = ProjectRegistry(), _project(tmp_path)
        end_with_test(other.close)
        removed = other.register(project).ownership
        held = _HeldPersistence("removed", [])
        remover = _in_thread(lambda: other.unregister(project, held))
        assert held.entered.wait(1)
        elected, elect = threading.Event(), project._elect_owner
        project._elect_owner = lambda: (elect(), elected.set())[0]  # type: ignore[method-assign]

        constructed = _in_thread(lambda: ProjectRegistry([project]))
        assert elected.wait(1)
        held.release.set()

        registry = constructed.result(timeout=1)
        end_with_test(registry.close)
        assert remover.result(timeout=1) is True and other.find_by_root(tmp_path) is None
        assert registry.find_by_root(tmp_path) is project and project.ownership is not removed
        assert project.holds is not None and not project.holds.removed


class TestProjectRegistryLen:
    def test_len_counts_each_filled_slot_when_a_root_is_made_anew_at_its_path(self, tmp_path: Path) -> None:
        registry = ProjectRegistry()
        end_with_test(registry.close)
        (root := tmp_path / "root").mkdir()
        registry.register(_project(root))
        root.rename(tmp_path / "moved")
        root.mkdir()
        newer = registry.register(_project(root))

        assert len(registry) == len(list(registry)) == 2
        assert registry.unregister(newer)
        assert len(registry) == len(list(registry)) == 1


def _held_root(root: Path) -> _HeldPersistence:
    """
    Holds the owner of the root, by the registration of another project there in a registry of its own, held at its
    persistence until released.
    """
    holding, held = ProjectRegistry(), _HeldPersistence("held", [])
    end_with_test(holding.close)
    _in_thread(lambda: holding.register(_project(root), held))
    assert held.entered.wait(1)
    return held


def _queued_removal(project: RegisteredProject) -> _HeldPersistence:
    """
    Registers the project in a registry of its own and starts its removal from it, held at its persistence on the owner of
    the project's root until released.
    """
    other = ProjectRegistry()
    end_with_test(other.close)
    other.register(project)
    held = _HeldPersistence("removed", [])
    _in_thread(lambda: other.unregister(project, held))
    assert held.entered.wait(1)
    return held


def _observed_election(project: RegisteredProject) -> threading.Event:
    """
    :return: an event set once the project has been elected: a private hook, since no public operation ends between a
        registry construction's election of its projects and their submission to their roots' owners
    """
    elected, elect = threading.Event(), project._elect_owner
    project._elect_owner = lambda: (elect(), elected.set())[0]  # type: ignore[method-assign]
    return elected


def _held_from_reelection(project: RegisteredProject) -> _HeldPersistence:
    """
    Holds the owner of the project's root, by the held registration of another project there, from the project's second
    election on, before that election's registration is submitted: a private hook, since no public operation ends between
    a stale registration's return and the project's election anew.
    """
    holding, held, elect, elections = ProjectRegistry(), _HeldPersistence("held", []), project._elect_owner, itertools.count()
    end_with_test(holding.close)

    def elect_then_hold() -> Any:
        election = elect()
        if next(elections) == 1:
            _in_thread(lambda: holding.register(_project(project.project_root), held))
            assert held.entered.wait(1)
        return election

    project._elect_owner = elect_then_hold  # type: ignore[method-assign]
    return held


def _unfilled_slots(registry: ProjectRegistry) -> list[Any]:
    """
    :return: the keys of the registry's root slots that no project fills: a private read, since every public lookup, the
        iteration and len() pass over an unfilled slot
    """
    return [key for key, slot in list(registry._by_root.items()) if slot.held() is None]


def _failing_election(project: RegisteredProject, error: Exception) -> None:
    """Makes the project's election raise the given error, a private hook: no public operation fails a registry's registration."""

    def fail() -> Any:
        raise error

    project._elect_owner = fail  # type: ignore[method-assign]


def _releases_met(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Makes the reads of a slot's holder that ProjectRegistry._release_reservation makes wait for each other in pairs, so
    that two releases of one root's slot, on two roots' owners, each read the slot before either removes it: a private
    hook, since no public operation ends between a release's read of the slot and its removal.
    """
    met, held, release = threading.Barrier(2, timeout=1), ElectedSlot.held, ProjectRegistry._release_reservation.__code__

    def held_once_met(slot: Any) -> Any:
        if sys._getframe(1).f_code is release:
            met.wait()
        return held(slot)

    monkeypatch.setattr(ElectedSlot, "held", held_once_met)


class TestProjectRegistryInitialProjectsOrder:
    def test_the_initial_projects_keep_their_order_when_a_later_one_is_registered_first(self, tmp_path: Path) -> None:
        (first_root := tmp_path / "first").mkdir()
        (second_root := tmp_path / "second").mkdir()
        holding, held = ProjectRegistry(), _HeldPersistence("held", [])
        end_with_test(holding.close)
        _in_thread(lambda: holding.register(_project(first_root), held))
        assert held.entered.wait(1)
        second_config = _IndexedOnRootOwner(second_root.name)
        first, second = _project(first_root), RegisteredProject(str(second_root), second_config)  # type: ignore[arg-type]

        constructed = _in_thread(lambda: ProjectRegistry([first, second]))
        assert second_config.indexed.wait(1)
        held.release.set()

        registry = constructed.result(timeout=1)
        end_with_test(registry.close)
        assert list(registry) == [first, second]

    def test_a_lookup_during_construction_does_not_see_a_root_reserved_for_a_registration_not_yet_applied(self, tmp_path: Path) -> None:
        """The registry under construction is reached through the indexed project's registries, a private hook."""
        (first_root := tmp_path / "first").mkdir()
        (second_root := tmp_path / "second").mkdir()
        holding, held = ProjectRegistry(), _HeldPersistence("held", [])
        end_with_test(holding.close)
        _in_thread(lambda: holding.register(_project(first_root), held))
        assert held.entered.wait(1)
        second_config = _IndexedOnRootOwner(second_root.name)
        first, second = _project(first_root), RegisteredProject(str(second_root), second_config)  # type: ignore[arg-type]
        constructed = _in_thread(lambda: ProjectRegistry([first, second]))
        assert second_config.indexed.wait(1)
        _drained(second.owner)  # type: ignore[arg-type]

        under_construction = second._registries[0]
        assert under_construction.find_by_root(first_root) is None and under_construction.find_by_name(first_root.name) == []
        assert list(under_construction) == [second] and len(under_construction) == 1
        held.release.set()
        end_with_test(constructed.result(timeout=1).close)

    def test_no_root_stays_reserved_for_an_initial_project_whose_registration_failed(self, tmp_path: Path) -> None:
        """The election of the failing project raises, a private hook: no public operation fails a registry's registration."""
        (first_root := tmp_path / "first").mkdir()
        (second_root := tmp_path / "second").mkdir()
        failing, second = _project(first_root), _project(second_root)
        error = RuntimeError("election failed")

        def fail() -> Any:
            raise error

        failing._elect_owner = fail  # type: ignore[method-assign]

        with pytest.raises(RuntimeError) as raised:
            ProjectRegistry([failing, second])

        assert raised.value is error
        constructed = second._registries[0]
        assert list(constructed) == [second] and _unfilled_slots(constructed) == []
        # the discarded registry is closed: the end of its registration has run on the registration's owner
        assert second.holds is not None and second.holds.closed

    def test_an_initial_project_at_the_root_of_one_whose_registration_failed_stays_registered(self, tmp_path: Path) -> None:
        """The election of the failing project raises, a private hook: no public operation fails a registry's registration."""
        failing, namesake = _project(tmp_path), _project(tmp_path)
        error = RuntimeError("election failed")

        def fail() -> Any:
            raise error

        failing._elect_owner = fail  # type: ignore[method-assign]

        with pytest.raises(RuntimeError):
            ProjectRegistry([failing, namesake])

        constructed = namesake._registries[0]
        assert constructed.find_by_root(tmp_path) is namesake and list(constructed) == [namesake]

    @pytest.mark.skipif(not os.path.exists(str(Path(__file__)).swapcase()), reason="needs a case-insensitive file system")
    def test_of_two_initial_projects_at_two_spellings_of_one_directory_one_owns_its_slot(self, tmp_path: Path) -> None:
        """The spellings differ in case, so their roots' owners, one per path, differ while the directory is one."""
        (tmp_path / "Proj").mkdir()
        upper, lower = _project(tmp_path / "Proj"), _project(tmp_path / "proj")

        registry = ProjectRegistry([upper, lower])
        end_with_test(registry.close)

        owner = registry.find_by_root(tmp_path / "Proj")
        assert owner in (upper, lower) and list(registry) == [owner] and len(registry) == 1
        assert {upper in registry, lower in registry} == {True, False}

    @pytest.mark.skipif(not os.path.exists(str(Path(__file__)).swapcase()), reason="needs a case-insensitive file system")
    def test_of_two_initial_projects_at_two_spellings_of_one_directory_whose_registrations_failed_the_error_is_raised(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """
        Both elections raise, and the two releases of the directory's slot, on the two spellings' owners, each read the slot
        before either removes it: private hooks, since no public operation fails a registration or ends inside a release.
        """
        (tmp_path / "Proj").mkdir()
        (other_root := tmp_path / "other").mkdir()
        upper, lower, other = _project(tmp_path / "Proj"), _project(tmp_path / "proj"), _project(other_root)
        error = RuntimeError("election failed")
        _failing_election(upper, error)
        _failing_election(lower, error)
        _releases_met(monkeypatch)

        with pytest.raises(RuntimeError) as raised:
            ProjectRegistry([upper, lower, other])

        assert raised.value is error
        # the discarded registry is closed: the end of its registration has run on the registration's owner
        assert other.holds is not None and other.holds.closed
    def test_a_root_whose_directory_is_made_after_its_slot_leaves_no_unfilled_slot(self, tmp_path: Path) -> None:
        """The election is observed, a private hook: no public operation ends between a construction's slots and its submissions."""
        root = tmp_path / "made"
        held, project = _held_root(root), _project(root)
        elected = _observed_election(project)

        constructed = _in_thread(lambda: ProjectRegistry([project]))
        assert elected.wait(1)
        root.mkdir()
        held.release.set()

        registry = constructed.result(timeout=1)
        end_with_test(registry.close)
        assert list(registry) == [project] and _unfilled_slots(registry) == []

    def test_of_two_initial_projects_at_one_root_the_first_is_registered(self, tmp_path: Path) -> None:
        first, second = _project(tmp_path), _project(tmp_path)

        registry = ProjectRegistry([first, second])
        end_with_test(registry.close)

        assert list(registry) == [first]


class TestProjectRegistryInitialProjectsElectedAnew:
    """
    Initial projects whose elections went stale are elected anew and registered without different roots waiting on each
    other (task://lock_removal.22).
    """

    def test_a_stale_project_at_a_second_root_is_registered_anew_while_the_first_roots_owner_is_held(self, tmp_path: Path) -> None:
        (first_root := tmp_path / "first").mkdir()
        (second_root := tmp_path / "second").mkdir()
        second_config = _IndexedOnRootOwner(second_root.name)
        first, second = _project(first_root), RegisteredProject(str(second_root), second_config)  # type: ignore[arg-type]
        removals = [_queued_removal(first), _queued_removal(second)]
        held, second_elected = _held_from_reelection(first), _observed_election(second)
        second_config.indexed.clear()

        constructed = _in_thread(lambda: ProjectRegistry([first, second]))
        assert second_elected.wait(1)
        for removal in removals:
            removal.release.set()

        assert second_config.indexed.wait(1)
        held.release.set()
        registry = constructed.result(timeout=1)
        end_with_test(registry.close)
        # no root stays reserved once the stale registrations have been made anew
        assert list(registry) == [first, second] and _unfilled_slots(registry) == []

    def test_a_stale_project_is_registered_anew_while_another_roots_owner_is_held_from_the_first_election_on(self, tmp_path: Path) -> None:
        (first_root := tmp_path / "first").mkdir()
        (second_root := tmp_path / "second").mkdir()
        second_config = _IndexedOnRootOwner(second_root.name)
        first, second = _project(first_root), RegisteredProject(str(second_root), second_config)  # type: ignore[arg-type]
        removal, second_elected = _queued_removal(second), _observed_election(second)
        second_config.indexed.clear()
        held = _held_root(first_root)

        constructed = _in_thread(lambda: ProjectRegistry([first, second]))
        assert second_elected.wait(1)
        removal.release.set()

        assert second_config.indexed.wait(1)
        held.release.set()
        registry = constructed.result(timeout=1)
        end_with_test(registry.close)
        assert list(registry) == [first, second]

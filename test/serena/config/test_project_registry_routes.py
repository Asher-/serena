import threading
from collections.abc import Callable
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from serena.config import serena_config
from serena.config.serena_config import ProjectRegistry, RegisteredProject, _ProjectInstanceSlot
from test.serena.ends import end_with_test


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


class TestProjectRegistryRemoveRacingRegister:
    def test_a_project_removed_after_its_publication_and_before_its_index_stays_removed(self, tmp_path: Path) -> None:
        """
        The registration's owner is patched to hold the registering thread between the project's publication and the
        submission of its index: that instant is reached only there, and a parameter for it would be production surface
        that nothing but this test uses.
        """
        registry = ProjectRegistry()
        end_with_test(registry.close)
        project = _project(tmp_path)
        published, removed = threading.Event(), threading.Event()
        elect_owner = project._elect_owner

        def elect_held_owner() -> Any:
            election = elect_owner()
            owner = election.owner
            run = owner.run

            def run_once_removed(work: Callable[[], Any]) -> Any:
                if threading.current_thread() is registrant_thread[0] and not published.is_set():
                    published.set()
                    assert removed.wait(1)
                return run(work)

            owner.run = run_once_removed  # type: ignore[method-assign]
            return election

        project._elect_owner = elect_held_owner  # type: ignore[method-assign]
        registrant_thread: list[threading.Thread] = []

        def register() -> RegisteredProject:
            registrant_thread.append(threading.current_thread())
            return registry.register(project)

        registrant = _in_thread(register)
        assert published.wait(1)
        assert registry.find_by_root(tmp_path) is project
        try:
            registry.remove(project)
        finally:
            removed.set()
        registrant.result(timeout=1)

        assert registry.find_by_root(tmp_path) is None
        assert registry.find_by_name(tmp_path.name) == []
        assert len(registry) == 0
        assert project._registries == []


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

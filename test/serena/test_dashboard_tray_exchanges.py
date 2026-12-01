"""
Tests of a dashboard manager's exchanges with the tray manager, in tray-manager mode, as its shutdown meets an update of the
active project.
"""

import threading

import pytest

from serena.agent import DashboardManager
from serena.dashboard.dashboard_tray_manager import SerenaDashboardTrayManager

_WAIT = 5.0
"""the seconds a test waits for an exchange before failing; a bound on a hang, never the ordering under test"""


class _TrayManager:
    """
    A stand-in for the tray manager process, which records the exchanges it receives; its unregistration of an instance
    waits until the test lets it end.
    """

    def __init__(self) -> None:
        self.exchanges: list[str] = []
        self.registered = threading.Event()
        self.unregistering = threading.Event()
        self.end_unregistration = threading.Event()

    def install(self, monkeypatch: pytest.MonkeyPatch) -> "_TrayManager":
        """
        :param monkeypatch: the test's monkeypatch, through which the tray manager's exchanges reach this stand-in
        :return: this stand-in
        """
        monkeypatch.setattr(SerenaDashboardTrayManager, "is_current_platform_supported", classmethod(lambda cls: True))
        monkeypatch.setattr(SerenaDashboardTrayManager, "ensure_running", classmethod(lambda cls: None))
        monkeypatch.setattr(SerenaDashboardTrayManager, "register_instance", classmethod(lambda cls, **kwargs: self._register()))
        monkeypatch.setattr(
            SerenaDashboardTrayManager, "update_project", classmethod(lambda cls, **kwargs: self.exchanges.append("update"))
        )
        monkeypatch.setattr(SerenaDashboardTrayManager, "unregister_instance", classmethod(lambda cls, **kwargs: self._unregister()))
        return self

    def _register(self) -> None:
        self.exchanges.append("register")
        self.registered.set()

    def _unregister(self) -> None:
        self.unregistering.set()
        assert self.end_unregistration.wait(_WAIT)
        self.exchanges.append("unregister")


def _update_in_a_thread(manager: DashboardManager, failures: list[BaseException]) -> threading.Thread:
    """
    :param manager: the dashboard manager whose active project to update.
    :param failures: the list to append what the update raises to.
    :return: the started thread that updates the manager's active project
    """

    def update() -> None:
        try:
            manager.update_active_project(None)
        except BaseException as failure:
            failures.append(failure)

    updater = threading.Thread(target=update, daemon=True)
    updater.start()
    return updater


def test_an_update_meeting_the_shutdown_raises_nothing_and_reaches_no_unregistered_instance(monkeypatch: pytest.MonkeyPatch) -> None:
    tray = _TrayManager().install(monkeypatch)
    manager = DashboardManager(open_dashboard_on_launch=False, mode_str="tray_manager")
    manager.serve_on(1, "localhost")
    registration = manager.start()
    assert registration is not None and tray.registered.wait(_WAIT)
    shutdown = threading.Thread(target=manager.shutdown, daemon=True)
    shutdown.start()
    assert tray.unregistering.wait(_WAIT)
    failures: list[BaseException] = []

    updater = _update_in_a_thread(manager, failures)
    tray.end_unregistration.set()
    shutdown.join(_WAIT)
    updater.join(_WAIT)
    registration.join(_WAIT)

    assert not shutdown.is_alive() and not updater.is_alive() and not registration.is_alive()
    assert failures == []
    assert tray.exchanges[-1] == "unregister"

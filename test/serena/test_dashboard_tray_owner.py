"""
The owner of the exchanges with the tray manager ends at the dashboard manager's shutdown, after the unregistration; a
later update exchanges nothing (decision://serena/lock_removal/owner_end_events_and_registry_rulings).
"""

import threading

import pytest

from serena.agent import DashboardManager
from serena.dashboard.dashboard_tray_manager import SerenaDashboardTrayManager
from solidlsp.util.serial_executor import SerialExecutor


def test_shutdown_ends_the_tray_owner_after_the_unregistration_and_a_later_update_exchanges_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exchanges: list[str] = []
    monkeypatch.setattr(SerenaDashboardTrayManager, "unregister_instance", staticmethod(lambda port: exchanges.append(f"unregister {port}")))
    monkeypatch.setattr(SerenaDashboardTrayManager, "update_project", staticmethod(lambda port, project: exchanges.append("update")))
    # built without its constructor, which would spawn the tray manager; only the fields the shutdown reads are set
    manager = object.__new__(DashboardManager)
    manager._port = 4242
    manager._mode = DashboardManager.Mode.TRAY_MANAGER
    manager._active_project = None
    manager._stopped = threading.Event()
    manager._dashboard_viewer_process = None
    manager._tray_manager_work = SerialExecutor("DashboardTrayManager")
    owner = manager._tray_manager_work.run(threading.current_thread)

    manager.shutdown()
    manager.update_active_project(None)

    owner.join(5.0)
    assert not owner.is_alive()
    assert exchanges == ["unregister 4242"]

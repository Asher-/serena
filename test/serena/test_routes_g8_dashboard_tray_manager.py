"""
The tray manager's routes, its tray menu and its alive check, run in the test process. pystray is replaced by a module
whose menu items record their arguments, no tray icon is created (a stand-in records the manager's calls on it), no
dashboard is opened, the alive check does not sleep and its heartbeat requests reach a stand-in for urlopen.
"""

import os
import sys
import types
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

import psutil
import pytest

from serena.dashboard import dashboard_tray_manager
from serena.dashboard.dashboard_tray_manager import SerenaDashboardTrayManager, TrayManagedInstance


class _Item:
    """a pystray menu item, recording its arguments"""

    def __init__(self, text: str, action: Callable | None, **options: Any) -> None:
        self.text, self.action, self.options = text, action, options


class _Icon:
    """a stand-in for the tray icon, recording the manager's calls on it"""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def update_menu(self) -> None:
        self.calls.append("update_menu")

    def stop(self) -> None:
        self.calls.append("stop")


class _Process:
    """a parent process whose is_running answers come from the given answers, an exception being raised"""

    def __init__(self, *answers: bool | BaseException) -> None:
        self._answers = list(answers)

    def is_running(self) -> bool:
        answer = self._answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer


@pytest.fixture(autouse=True)
def _no_tray_no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    pystray = types.ModuleType("pystray")
    pystray.MenuItem = _Item  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pystray", pystray)
    monkeypatch.setattr(dashboard_tray_manager, "time", types.SimpleNamespace(sleep=lambda seconds: None))
    monkeypatch.setattr(SerenaDashboardTrayManager, "_run_in_ui_thread", staticmethod(lambda fn: fn()))


@pytest.fixture
def manager() -> SerenaDashboardTrayManager:
    """:return: a tray manager whose opened dashboards are recorded in its attribute ``opened``"""
    tray_manager = SerenaDashboardTrayManager()
    opened: list[TrayManagedInstance] = []
    tray_manager._open_dashboard = opened.append  # type: ignore[method-assign]
    tray_manager.opened = opened  # type: ignore[attr-defined]
    return tray_manager


def _instance(port: int, started_at: str = "t", project: str | None = None, process: Any = None) -> TrayManagedInstance:
    return TrayManagedInstance(port=port, parent_process=process, dashboard_url=f"u{port}", project=project, started_at=started_at)


def _register(manager: SerenaDashboardTrayManager, port: int, open_viewer: bool = False) -> dict:
    data = {"port": port, "pid": os.getpid(), "dashboard_url": f"u{port}", "project": "p", "started_at": "t", "open_viewer": open_viewer}
    return manager._app.test_client().post("/register", json=data).get_json()


def test_a_new_manager_has_no_instances_and_serves_its_four_routes() -> None:
    manager = SerenaDashboardTrayManager()
    rules = {rule.rule for rule in manager._app.url_map.iter_rules()}

    assert manager._instances == {}
    assert {"/health", "/register", "/update_project", "/unregister"} <= rules
    assert manager._app.test_client().get("/health").get_json() == {"status": "alive"}


def test_a_registration_without_a_viewer_adds_the_instance_and_opens_nothing(manager: SerenaDashboardTrayManager) -> None:
    manager._tray_icon = _Icon()  # type: ignore[assignment]

    assert _register(manager, 4242) == {"status": "registered"}

    instance = manager._instances[4242]
    assert (instance.dashboard_url, instance.project, instance.parent_process.pid) == ("u4242", "p", os.getpid())
    assert manager._tray_icon.calls == ["update_menu"]  # type: ignore[union-attr]
    assert manager.opened == []  # type: ignore[attr-defined]


def test_a_registration_asking_for_a_viewer_opens_the_instances_dashboard(manager: SerenaDashboardTrayManager) -> None:
    _register(manager, 4242, open_viewer=True)

    assert manager.opened == [manager._instances[4242]]  # type: ignore[attr-defined]


def test_a_project_update_changes_a_registered_instances_project_and_ignores_an_unknown_port(manager: SerenaDashboardTrayManager) -> None:
    manager._instances[1] = _instance(1, project="old")
    client = manager._app.test_client()

    assert client.post("/update_project", json={"port": 1, "project": "new"}).get_json() == {"status": "updated"}
    assert client.post("/update_project", json={"port": 2, "project": "other"}).get_json() == {"status": "updated"}

    assert manager._instances[1].project == "new"
    assert list(manager._instances) == [1]


def test_an_unregistration_removes_the_instance(manager: SerenaDashboardTrayManager) -> None:
    manager._instances[1] = _instance(1)

    assert manager._app.test_client().post("/unregister", json={"port": 1}).get_json() == {"status": "unregistered"}

    assert manager._instances == {}


def test_the_menu_without_instances_is_one_disabled_item(manager: SerenaDashboardTrayManager) -> None:
    (item,) = manager._build_menu_items()

    assert (item.text, item.action, item.options) == ("No instances", None, {"enabled": False})


def test_the_menu_of_one_instance_makes_it_the_default_action(manager: SerenaDashboardTrayManager) -> None:
    manager._instances[1] = _instance(1, started_at="t1", project="p")

    (item,) = manager._build_menu_items()
    item.action(None, item)

    assert (item.text, item.options) == ("p (t1)", {"default": True})
    assert manager.opened == [manager._instances[1]]  # type: ignore[attr-defined]


def test_the_menu_of_several_instances_lists_them_by_start_under_a_hidden_default(manager: SerenaDashboardTrayManager) -> None:
    manager._instances[1] = _instance(1, started_at="t2", project="p")
    manager._instances[2] = _instance(2, started_at="t1")

    hidden, first, second = manager._build_menu_items()

    assert (hidden.text, hidden.options) == ("Instances", {"default": True, "visible": False})
    assert [(first.text, first.options), (second.text, second.options)] == [
        ("SerenaAgent (t1)", {"default": False}),
        ("p (t2)", {"default": False}),
    ]


def test_the_alive_check_keeps_a_running_instance_and_stops_the_icon_once_its_process_ends(manager: SerenaDashboardTrayManager) -> None:
    manager._tray_icon = icon = _Icon()  # type: ignore[assignment]
    manager._instances[1] = _instance(1, process=_Process(True, False))

    manager._alive_check_loop()

    assert manager._instances == {}
    assert icon.calls == ["update_menu", "stop"]


def test_the_alive_check_removes_an_instance_whose_process_is_gone_and_ends_without_an_icon(manager: SerenaDashboardTrayManager) -> None:
    manager._instances[1] = _instance(1, process=_Process(psutil.NoSuchProcess(1)))

    manager._alive_check_loop()

    assert manager._instances == {}


def test_the_alive_check_by_heartbeat_keeps_an_answering_instance_and_removes_it_once_it_fails(
    manager: SerenaDashboardTrayManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    answers: list[BaseException | None] = [None, urllib.error.URLError("refused")]
    requested: list[str] = []

    def urlopen(req: urllib.request.Request, timeout: float) -> None:
        requested.append(req.full_url)
        answer = answers.pop(0)
        if answer is not None:
            raise answer

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    manager._alive_check_use_pid = False
    manager._instances[7] = _instance(7)

    manager._alive_check_loop()

    assert requested == ["http://127.0.0.1:7/heartbeat"] * 2
    assert manager._instances == {}


class _FailingOnceInstances(dict):
    """registered instances whose first listing fails"""

    failed = False

    def items(self) -> Any:
        if not self.failed:
            self.failed = True
            raise RuntimeError("listing failed")
        return super().items()


def test_the_alive_check_survives_a_failing_check_and_checks_again(manager: SerenaDashboardTrayManager) -> None:
    instances = _FailingOnceInstances({1: _instance(1, process=_Process(False))})
    manager._instances = instances

    manager._alive_check_loop()

    assert instances.failed and instances == {}


def test_the_menu_follows_registration_project_update_and_unregistration_through_the_routes(manager: SerenaDashboardTrayManager) -> None:
    client = manager._app.test_client()

    _register(manager, 4242)
    registered = [item.text for item in manager._build_menu_items()]
    client.post("/update_project", json={"port": 4242, "project": "q"})
    updated = [item.text for item in manager._build_menu_items()]
    client.post("/unregister", json={"port": 4242})

    assert (registered, updated) == (["p (t)"], ["q (t)"])
    assert [item.text for item in manager._build_menu_items()] == ["No instances"]


def test_an_instance_registered_through_the_route_is_removed_by_a_failed_heartbeat_and_leaves_the_menu_empty(
    manager: SerenaDashboardTrayManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    def urlopen(req: urllib.request.Request, timeout: float) -> None:
        raise urllib.error.URLError("refused")

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    manager._alive_check_use_pid = False
    _register(manager, 4242)

    manager._alive_check_loop()

    assert [item.text for item in manager._build_menu_items()] == ["No instances"]

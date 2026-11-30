"""Route tests of the plugin client manager's port scan, run against fake clients that open no connection."""

from pathlib import Path
from typing import Any

import pytest

from serena.jetbrains import jetbrains_plugin_client as jpc


class _FakeClient:
    BASE_PORT = 1000

    def __init__(self, port: int) -> None:
        self.port = port
        self.project_root = f"/root{port}"

    def matches(self, project_root: Path) -> bool:
        return str(project_root) == self.project_root


@pytest.fixture
def fake_clients(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jpc, "JetBrainsPluginClient", _FakeClient)


def _fresh_manager(ports: int = 0) -> Any:
    """:return: a manager of its own, built past the module's singleton wrapper, scanning the given number of ports"""
    cls = type(jpc.JetBrainsPluginClientManager())
    manager = cls.__new__(cls)
    manager.__init__()
    manager.NUM_PORTS_TO_SCAN = ports
    return manager


def test_a_new_manager_has_no_clients_and_no_matched_clients() -> None:
    manager = _fresh_manager()
    assert manager._clients == {}
    assert manager._matched_clients == []


def test_a_scan_makes_and_records_one_client_per_port(fake_clients: None) -> None:
    manager = _fresh_manager(3)
    ports = [future.result().port for future in manager._submit_scan()]
    assert ports == [1000, 1001, 1002]
    assert sorted(manager._clients) == ports


def test_finding_a_client_returns_the_scanned_client_that_matches_the_root(fake_clients: None) -> None:
    client = _fresh_manager(2).find_client(Path("/root1001"))
    assert client.port == 1001

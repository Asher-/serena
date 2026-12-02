from collections.abc import Callable
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from serena.config.context_mode import SerenaAgentContext
from serena.config.serena_config import AgentInterface
from serena.dashboard.dashboard_api import SerenaDashboardAPI
from serena.language_backend import BuiltinLanguageBackend
from serena.ls_manager import FileChangeEventsLost
from solidlsp.ls_config import LanguageServerId


class _DummyMemoryLogHandler:
    def get_log_messages(self, from_idx: int = 0):  # pragma: no cover - simple stub
        return SimpleNamespace(messages=[], max_idx=-1)

    def clear_log_messages(self) -> None:  # pragma: no cover - simple stub
        pass


class _DummyAgent:
    def __init__(
        self,
        project: SimpleNamespace | None,
        active_lsp_languages: list[LanguageServerId] | None = None,
        unavailable_lsp_languages: dict[LanguageServerId, Exception] | None = None,
        file_change_watch_failure: Exception | None = None,
        file_change_events_lost: FileChangeEventsLost | None = None,
    ) -> None:
        self._project = project
        self._active_lsp_languages = active_lsp_languages or []
        self._unavailable_lsp_languages = unavailable_lsp_languages or {}
        self._file_change_watch_failure = file_change_watch_failure
        self._file_change_events_lost = file_change_events_lost

    def register_config_changed_callback(self, callback: Callable[[], None]) -> None:
        pass

    def execute_task(self, func, *, logged: bool | None = None, name: str | None = None):
        del logged, name
        return func()

    def get_active_project(self):
        return self._project

    def get_configured_lsp_languages(self) -> list[LanguageServerId]:
        return list(self._project.project_config.language_servers) if self._project is not None else []

    def get_active_language_server_ids(self) -> list[LanguageServerId]:
        return list(self._active_lsp_languages)

    def get_unavailable_lsp_languages(self) -> dict[LanguageServerId, Exception]:
        return dict(self._unavailable_lsp_languages)

    def get_file_change_watch_failure(self) -> Exception | None:
        return self._file_change_watch_failure

    def get_file_change_events_lost(self) -> FileChangeEventsLost | None:
        return self._file_change_events_lost


def _make_dashboard(
    project_languages: list[LanguageServerId] | None,
    active_lsp_languages: list[LanguageServerId] | None = None,
    unavailable_lsp_languages: dict[LanguageServerId, Exception] | None = None,
    file_change_watch_failure: Exception | None = None,
    file_change_events_lost: FileChangeEventsLost | None = None,
) -> SerenaDashboardAPI:
    project = None
    if project_languages is not None:
        project = SimpleNamespace(project_config=SimpleNamespace(language_servers=project_languages))
    agent = _DummyAgent(
        project,
        active_lsp_languages=active_lsp_languages,
        unavailable_lsp_languages=unavailable_lsp_languages,
        file_change_watch_failure=file_change_watch_failure,
        file_change_events_lost=file_change_events_lost,
    )
    return SerenaDashboardAPI(memory_log_handler=_DummyMemoryLogHandler(), tool_names=[], agent=agent, tool_usage_stats=None)


def test_available_languages_include_experimental_when_no_active_project():
    dashboard = _make_dashboard(project_languages=None)
    response = dashboard._get_available_languages()
    expected = sorted(lang.value for lang in LanguageServerId.iter_all(include_experimental=True))
    assert response.languages == expected


def test_available_languages_exclude_project_languages():
    dashboard = _make_dashboard(project_languages=[LanguageServerId.PYTHON, LanguageServerId.MARKDOWN])
    response = dashboard._get_available_languages()
    available = set(response.languages)
    assert LanguageServerId.PYTHON.value not in available
    assert LanguageServerId.MARKDOWN.value not in available
    # ensure experimental languages remain available for selection
    assert LanguageServerId.ANSIBLE.value in available


def test_language_server_status_empty_when_no_manager_state():
    dashboard = _make_dashboard(
        project_languages=[LanguageServerId.PYTHON],
        active_lsp_languages=[],
        unavailable_lsp_languages={},
    )
    response = dashboard._get_language_server_status()
    assert response.active == []
    assert response.unavailable == {}
    assert response.file_change_watch_failure is None
    assert response.file_change_events_lost is None


def test_language_server_status_reports_the_events_the_file_change_watch_lost():
    dashboard = _make_dashboard(
        project_languages=[LanguageServerId.PYTHON],
        active_lsp_languages=[LanguageServerId.PYTHON],
        file_change_events_lost=FileChangeEventsLost(count=2, last_time=0.0),
    )
    response = dashboard._get_language_server_status()
    assert response.file_change_events_lost == {"count": 2, "last_time": "1970-01-01T00:00:00+00:00"}


def test_language_server_status_reports_a_failed_file_change_watch():
    dashboard = _make_dashboard(
        project_languages=[LanguageServerId.PYTHON],
        active_lsp_languages=[LanguageServerId.PYTHON],
        file_change_watch_failure=OSError("inotify watch limit reached"),
    )
    response = dashboard._get_language_server_status()
    assert response.file_change_watch_failure == "inotify watch limit reached"


def test_language_server_status_reports_active_and_unavailable():
    boom = RuntimeError("Metals crashed on startup")
    dashboard = _make_dashboard(
        project_languages=[LanguageServerId.PYTHON, LanguageServerId.SCALA],
        active_lsp_languages=[LanguageServerId.PYTHON],
        unavailable_lsp_languages={LanguageServerId.SCALA: boom},
    )
    response = dashboard._get_language_server_status()
    assert response.configured == [LanguageServerId.PYTHON.value, LanguageServerId.SCALA.value]
    assert response.active == [LanguageServerId.PYTHON.value]
    assert response.unavailable == {LanguageServerId.SCALA.value: "Metals crashed on startup"}


def test_language_server_status_sorts_active_languages():
    dashboard = _make_dashboard(
        project_languages=[LanguageServerId.PYTHON, LanguageServerId.TYPESCRIPT, LanguageServerId.MARKDOWN],
        active_lsp_languages=[LanguageServerId.TYPESCRIPT, LanguageServerId.MARKDOWN, LanguageServerId.PYTHON],
        unavailable_lsp_languages={},
    )
    response = dashboard._get_language_server_status()
    assert response.active == sorted([LanguageServerId.TYPESCRIPT.value, LanguageServerId.MARKDOWN.value, LanguageServerId.PYTHON.value])


@pytest.mark.parametrize("open_on_launch", [True, False, None])
@pytest.mark.parametrize("trusted", [True, False, None])
def test_config_overview_reports_project_trust(monkeypatch: pytest.MonkeyPatch, trusted: bool | None, open_on_launch: bool | None) -> None:
    # isolate background network work and provide the configuration used by the overview
    monkeypatch.setattr(SerenaDashboardAPI, "_fetch_news", lambda self: None)
    monkeypatch.setattr(SerenaDashboardAPI, "_determine_newer_serena_version", lambda self: None)
    agent = MagicMock()
    agent.version = "2.0.0"
    agent.get_context.return_value = SerenaAgentContext.load_default()
    agent.get_active_modes.return_value.get_modes.return_value = []
    agent.get_active_tool_names.return_value = []
    agent.serena_config.projects = []
    agent.serena_config.web_dashboard_open_on_launch = open_on_launch
    agent._all_tools = {}
    agent.is_tool_function_available.return_value = False
    agent.get_agent_interface.return_value = AgentInterface.TOOLS
    agent.get_language_backend.return_value = BuiltinLanguageBackend.LSP.get_instance()
    project = None
    if trusted is not None:
        project = MagicMock()
        project.project_name = "example"
        project.project_root = "/example"
        project.project_config.language_servers = []
        project.project_config.encoding = "utf-8"
        project.is_trusted.return_value = trusted
    agent.get_active_project.return_value = project
    dashboard = SerenaDashboardAPI(memory_log_handler=_DummyMemoryLogHandler(), tool_names=[], agent=agent)

    # expose a boolean for active projects and no trust status without a project
    response = dashboard._compute_config_overview().model_dump()
    assert response["web_dashboard_open_on_launch"] is open_on_launch
    assert response["active_project"]["is_trusted"] is trusted
    assert response["active_project"]["name"] == ("example" if project is not None else None)

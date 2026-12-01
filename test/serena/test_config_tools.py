"""unit tests for config-style tools in :mod:`serena.tools.config_tools`.

the :class:`GetLanguageServerStatusTool` tests here are the MCP-tool counterpart of
``test_dashboard.py::test_language_server_status_reports_active_and_unavailable`` — both
exercise the same agent accessors (``get_active_language_server_ids`` / ``get_unavailable_lsp_languages``)
through different front-doors (the dashboard HTTP endpoint vs. the MCP tool), so keeping the
shape assertions parallel guards against the two surfaces drifting apart.
"""

from __future__ import annotations

import json

from serena.ls_manager import FileChangeEventsLost
from serena.tools.config_tools import GetLanguageServerStatusTool
from solidlsp.ls_config import LanguageServerId


class _DummyAgent:
    """the smallest surface a :class:`Tool` actually needs when invoked via ``apply()`` directly:

    the tool does not go through ``apply_ex`` in these tests, so we can skip the task-executor,
    tool-registry, and project-state machinery and just expose the two accessors the tool reads.
    """

    def __init__(
        self,
        active_lsp_languages: list[LanguageServerId] | None = None,
        unavailable_lsp_languages: dict[LanguageServerId, Exception] | None = None,
        file_change_watch_failure: Exception | None = None,
        file_change_events_lost: FileChangeEventsLost | None = None,
    ) -> None:
        self._active_lsp_languages = list(active_lsp_languages or [])
        self._unavailable_lsp_languages = dict(unavailable_lsp_languages or {})
        self._file_change_watch_failure = file_change_watch_failure
        self._file_change_events_lost = file_change_events_lost

    def get_configured_lsp_languages(self) -> list[LanguageServerId]:
        return list(self._active_lsp_languages) + list(self._unavailable_lsp_languages)

    def get_active_language_server_ids(self) -> list[LanguageServerId]:
        return list(self._active_lsp_languages)

    def get_unavailable_lsp_languages(self) -> dict[LanguageServerId, Exception]:
        return dict(self._unavailable_lsp_languages)

    def get_file_change_watch_failure(self) -> Exception | None:
        return self._file_change_watch_failure

    def get_file_change_events_lost(self) -> FileChangeEventsLost | None:
        return self._file_change_events_lost


def _make_tool(
    active_lsp_languages: list[LanguageServerId] | None = None,
    unavailable_lsp_languages: dict[LanguageServerId, Exception] | None = None,
    file_change_watch_failure: Exception | None = None,
    file_change_events_lost: FileChangeEventsLost | None = None,
) -> GetLanguageServerStatusTool:
    agent = _DummyAgent(
        active_lsp_languages=active_lsp_languages,
        unavailable_lsp_languages=unavailable_lsp_languages,
        file_change_watch_failure=file_change_watch_failure,
        file_change_events_lost=file_change_events_lost,
    )
    # Tool's base constructor only stores ``agent`` on self — SimpleNamespace-style duck typing is
    # enough for apply() because it never touches tool_registry, execute_task, or project state.
    return GetLanguageServerStatusTool(agent=agent)


def test_get_language_server_status_returns_empty_when_no_manager_state() -> None:
    tool = _make_tool(active_lsp_languages=[], unavailable_lsp_languages={})

    payload = json.loads(tool.apply())

    assert payload == {
        "configured": [],
        "active": [],
        "unavailable": {},
        "file_change_watch_failure": None,
        "file_change_events_lost": None,
    }


def test_get_language_server_status_reports_active_and_unavailable() -> None:
    # mirrors test_dashboard.test_language_server_status_reports_active_and_unavailable: Python is
    # up, Scala is down with an exception — the tool must serialize both shape-for-shape the same
    # way the dashboard's /get_language_server_status endpoint does
    boom = RuntimeError("Metals crashed on startup")
    tool = _make_tool(
        active_lsp_languages=[LanguageServerId.PYTHON],
        unavailable_lsp_languages={LanguageServerId.SCALA: boom},
    )

    payload = json.loads(tool.apply())

    assert payload == {
        "configured": sorted([LanguageServerId.PYTHON.value, LanguageServerId.SCALA.value]),
        "active": [LanguageServerId.PYTHON.value],
        "unavailable": {LanguageServerId.SCALA.value: "Metals crashed on startup"},
        "file_change_watch_failure": None,
        "file_change_events_lost": None,
    }


def test_get_language_server_status_sorts_active_languages() -> None:
    # agents should be able to rely on a stable ordering of ``active`` so diffs between snapshots
    # are meaningful; this mirrors the dashboard's sort-by-value contract
    tool = _make_tool(
        active_lsp_languages=[LanguageServerId.TYPESCRIPT, LanguageServerId.MARKDOWN, LanguageServerId.PYTHON],
        unavailable_lsp_languages={},
    )

    payload = json.loads(tool.apply())

    assert payload["active"] == sorted([LanguageServerId.TYPESCRIPT.value, LanguageServerId.MARKDOWN.value, LanguageServerId.PYTHON.value])


def test_get_language_server_status_serializes_language_keys_as_values() -> None:
    # unavailable is a dict keyed by Language enum in-process; the serialized form must key by the
    # enum's .value string (not its repr) so the dashboard JS and MCP clients see the same shape
    tool = _make_tool(
        active_lsp_languages=[LanguageServerId.PYTHON],
        unavailable_lsp_languages={LanguageServerId.SCALA: RuntimeError("boom"), LanguageServerId.GO: ValueError("nope")},
    )

    payload = json.loads(tool.apply())

    assert set(payload["unavailable"].keys()) == {LanguageServerId.SCALA.value, LanguageServerId.GO.value}
    assert payload["unavailable"][LanguageServerId.SCALA.value] == "boom"
    assert payload["unavailable"][LanguageServerId.GO.value] == "nope"


def test_get_language_server_status_reports_a_failed_file_change_watch() -> None:
    tool = _make_tool(active_lsp_languages=[LanguageServerId.PYTHON], file_change_watch_failure=OSError("inotify watch limit reached"))

    payload = json.loads(tool.apply())

    assert payload["file_change_watch_failure"] == "inotify watch limit reached"


def test_get_language_server_status_reports_the_events_the_file_change_watch_lost() -> None:
    tool = _make_tool(active_lsp_languages=[LanguageServerId.PYTHON], file_change_events_lost=FileChangeEventsLost(count=2, last_time=0.0))

    payload = json.loads(tool.apply())

    assert payload["file_change_events_lost"] == {"count": 2, "last_time": "1970-01-01T00:00:00+00:00"}

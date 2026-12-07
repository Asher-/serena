# SPDX-License-Identifier: GPL-3.0-or-later

from typing import TYPE_CHECKING, Any, cast

from sensai.util.helper import mark_used

from serena.tools import Tool, ToolMarkerDoesNotRequireActiveProject, ToolMarkerOptional
from serena.tools.tools_base import record_call_root

if TYPE_CHECKING:
    from serena.repl.api.cfg_api import ConfigApi


class ConfigApiMixin:
    """
    Mixin for tools which delegate to the configuration API.
    The API is imported locally, since the API module refers to the tools (as corresponding tools).
    """

    def _api(self) -> "ConfigApi":
        from serena.repl.api.cfg_api import ConfigApi

        tool = cast(Tool, cast(object, self))
        return ConfigApi(tool.agent)


class GetLanguageServerStatusTool(Tool, ToolMarkerOptional, ToolMarkerDoesNotRequireActiveProject):
    """
    Reports a JSON snapshot of the active project's per-language language-server state,
    mirroring the dashboard's ``/get_language_server_status`` response. Useful for checking
    which LSPs actually started (and which failed) without having to reactivate the project.
    """

    def apply(self) -> str:
        """
        Returns a JSON object with five keys:
          * ``configured``: sorted list of language servers (by key) the active project is configured to use.
          * ``active``: sorted list of language servers (by key) whose servers are currently running.
          * ``unavailable``: mapping from language server key to a short description of the exception that keeps that
            configured language's server from running (its failed start or restart, or the manager's failed construction).
          * ``file_change_watch_failure``: a short description of the exception that kept the watch for file changes from
            starting, or null; while there is one, the servers are not told of changes made on disk outside of Serena.
          * ``file_change_events_lost``: the count and last time (ISO 8601) of the watch's reports that the kernel lost
            events, each answered by a rescan of the project, or null.

        All collections are empty when there is no active project.
        """
        configured = sorted(ls_id.get_key() for ls_id in self.agent.get_configured_lsp_languages())
        active = sorted(ls_id.get_key() for ls_id in self.agent.get_active_language_server_ids())
        unavailable = {ls_id.get_key(): str(exc) for ls_id, exc in self.agent.get_unavailable_lsp_languages().items()}
        watch_failure, events_lost = self.agent.get_file_change_watch_failure(), self.agent.get_file_change_events_lost()
        status: dict[str, Any] = {"configured": configured, "active": active, "unavailable": unavailable}
        status["file_change_watch_failure"] = None if watch_failure is None else str(watch_failure)
        status["file_change_events_lost"] = None if events_lost is None else events_lost.to_json_dict()
        return self._to_json(status)


class OpenDashboardTool(Tool, ToolMarkerOptional, ToolMarkerDoesNotRequireActiveProject, ConfigApiMixin):
    """
    Opens the Serena web dashboard in the default web browser.
    The dashboard provides logs, session information, and tool usage statistics.
    """

    def apply(self) -> str:
        """
        Opens the Serena web dashboard in the default web browser.
        """
        return self._api().open_dashboard()


class ActivateProjectTool(Tool, ToolMarkerDoesNotRequireActiveProject):
    """
    Activates a project based on the project name or path.
    """

    def apply(self, project: str) -> str:
        """
        Activates the project with the given name or path.

        :param project: the name of a registered project to activate or a path to a project directory
        """
        is_new_activation = self.agent.activate_project_from_path_or_name(project)
        mark_used(is_new_activation)
        result = self.agent.get_project_activation_message(self.agent.get_calling_session_id())
        activated = self.agent.get_active_project()
        if activated is not None:
            record_call_root(activated.project_root)
        return result


class RemoveProjectTool(Tool, ToolMarkerDoesNotRequireActiveProject, ToolMarkerOptional):
    """
    Removes a project from the Serena configuration.
    """

    def apply(self, project_name: str) -> str:
        """
        Removes a project from the Serena configuration.

        :param project_name: Name of the project to remove
        """
        self.agent.serena_config.remove_project(project_name)
        return f"Successfully removed project '{project_name}' from configuration."


class GetCurrentConfigTool(Tool, ConfigApiMixin):
    """
    Prints the current configuration of the agent, including the active and available projects, tools, contexts, and modes.
    """

    def apply(self) -> str:
        """
        Print the current configuration of the agent, including the active and available projects, tools, contexts, and modes.
        """
        return self._api().get_current_config()

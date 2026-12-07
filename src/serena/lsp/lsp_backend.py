# SPDX-License-Identifier: GPL-3.0-or-later
import logging
from typing import TYPE_CHECKING

from overrides import override
from sensai.util.logging import LogTime

from serena.language_backend import BuiltinLanguageBackend, LanguageBackend
from serena.util.file_proxy import FileProxy, LocalProjectFileProxy

if TYPE_CHECKING:
    from serena.agent import SerenaAgent
    from serena.code_editor import LanguageServerCodeEditor
    from serena.ls_manager import LanguageServerManager
    from serena.project import Project
    from serena.repl.facade import ApiScope, Facade
    from serena.tools import Tool
    from serena.util.file_lifecycle import WritePrecondition

log = logging.getLogger(__name__)


class LSPLanguageBackend(LanguageBackend):
    def __init__(self):
        super().__init__(BuiltinLanguageBackend.LSP.value)

    @override
    def get_lsp_tool_class_replacements(self) -> "dict[type[Tool], type[Tool]]":
        return {}

    @override
    def create_facades(self, agent: "SerenaAgent", api_scope: "ApiScope") -> list["Facade"]:
        from ..repl.api.lsp_api import LspApi
        from ..repl.facade import Facade

        return [Facade.from_api(LspApi(agent), api_scope)]

    @override
    def init_active_project(self, agent: "SerenaAgent") -> None:
        with LogTime("Language server initialization", logger=log):
            agent.reset_language_server_manager()

    @override
    def shutdown_active_project(self, project: "Project", timeout: float) -> None:
        # nothing to do; the language server manager is already shut down by the project itself
        pass

    @override
    def get_project_activation_statement(self, project: "Project") -> str:
        # with no language server configured there is none to report as starting, active or failed
        if not project.project_config.language_servers:
            return "Programming languages: none. No language servers are configured for this project.\n"

        language_servers_str = ", ".join(ls.get_key() for ls in project.project_config.language_servers)
        statement = f"Programming languages: {language_servers_str}.\n"

        # activation does not wait for the language servers: their start-up runs in the background, and a tool call
        # that needs a server waits on the project's manager readiness (:meth:`Project.get_language_server_manager_or_raise`)
        ls_manager = project.language_server_manager
        if ls_manager is None:
            return statement + self._statement_before_construction(project, language_servers_str)
        return statement + self._statement_of_manager(ls_manager)

    @staticmethod
    def _statement_before_construction(project: "Project", language_servers_str: str) -> str:
        """
        :param project: a project whose language server manager is not constructed
        :param language_servers_str: the project's configured language servers, comma-separated
        :return: the activation statement's part on the configured languages: their failure, when the manager's
            construction failed, or else their start-up
        """
        # a manager whose construction failed is reported with that failure for each configured language
        construction_failures = project.get_unavailable_languages()
        if construction_failures:
            failures = "; ".join(f"{ls_id.get_key()}: {exc}" for ls_id, exc in construction_failures.items())
            return (
                f"Language servers could not be started: {failures}. Tools that target these languages will raise a "
                "LanguageUnavailableError until the servers are restarted (use restart_language_server).\n"
            )
        return (
            f"Language servers ({language_servers_str}) are starting. A tool call that needs one waits until it is "
            "up; query get_current_config or check logs for the latest status.\n"
        )

    @staticmethod
    def _statement_of_manager(ls_manager: "LanguageServerManager") -> str:
        """
        :param ls_manager: a project's constructed language server manager
        :return: the activation statement's part naming the manager's active language servers and those that failed
            to start
        """
        statement = ""
        active = ls_manager.get_active_language_server_ids()
        if active:
            statement += f"Active language servers: {', '.join(ls_id.get_key() for ls_id in active)}.\n"
        unavailable = ls_manager.get_unavailable_languages()
        if unavailable:
            failures = "; ".join(f"{ls_id.get_key()}: {exc}" for ls_id, exc in unavailable.items())
            statement += (
                f"Language servers that failed to start: {failures}. Tools that target these languages will raise a "
                "LanguageUnavailableError until the servers are restarted (use restart_language_server).\n"
            )
        return statement

    @override
    def get_config_overview_statement(self, project: "Project") -> str:
        return f"Language server status: {project.get_language_server_manager_status()}\n"

    @override
    def create_code_editor(self, project: "Project", write_precondition: "WritePrecondition | None" = None) -> "LanguageServerCodeEditor":
        from serena.code_editor import LanguageServerCodeEditor
        from serena.symbol import LanguageServerSymbolRetriever

        symbol_retriever = LanguageServerSymbolRetriever(project)
        return LanguageServerCodeEditor(symbol_retriever, write_precondition=write_precondition)

    @override
    def is_source_file(self, abs_path: str, project: "Project") -> bool:
        is_file_in_supported_languages = False
        for language in project.project_config.language_servers:
            fn_matcher = language.get_source_fn_matcher()
            if fn_matcher.is_relevant_filename(abs_path):
                is_file_in_supported_languages = True
                break
        return is_file_in_supported_languages

    @override
    def is_external_path(self, relative_path: str) -> bool:
        # LSP backend currently uses only true project-relative paths
        return False

    @override
    def create_file_proxy(self, relative_path: str, project: "Project") -> FileProxy:
        return LocalProjectFileProxy(relative_path, project)

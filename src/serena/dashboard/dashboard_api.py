# SPDX-License-Identifier: GPL-3.0-or-later

import errno
import json
import os
import pickle
import selectors
import socket
import threading
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from collections.abc import Callable
from html import escape
from typing import TYPE_CHECKING, Any, Self

from flask import Flask, Response, redirect, request, send_from_directory
from pydantic import BaseModel
from sensai.util import logging
from sensai.util.pickle import dump_pickle
from werkzeug.serving import ThreadedWSGIServer

from serena.analytics import ToolUsageStats
from serena.config.serena_config import SerenaConfig, SerenaPaths
from serena.constants import SERENA_DASHBOARD_DIR, SerenaPorts
from serena.task_executor import TaskExecutor
from serena.tools import ReadMemoryTool
from serena.util.logging import MemoryLogHandler
from serena.util.pypi import PyPIPackageInfo
from serena.util.version import Version
from solidlsp.ls_config import LanguageServerRegistry

if TYPE_CHECKING:
    from serena.agent import SerenaAgent

log = logging.getLogger(__name__)

# disable Werkzeug's logging to avoid cluttering the output
logging.getLogger("werkzeug").setLevel(logging.WARNING)


class RequestLog(BaseModel):
    start_idx: int = 0


class ResponseLog(BaseModel):
    messages: list[str]
    max_idx: int
    active_project: str | None = None


class ResponseToolNames(BaseModel):
    tool_names: list[str]


class ResponseToolStats(BaseModel):
    stats: dict[str, dict[str, int]]


class ResponseFacadeMethod(BaseModel):
    name: str
    is_enabled: bool


class ResponseFacade(BaseModel):
    name: str
    is_enabled: bool
    methods: list[ResponseFacadeMethod]


class ResponseConfigOverview(BaseModel):
    web_dashboard_open_on_launch: bool | None
    active_project: dict[str, str | bool | None]
    context: dict[str, str]
    modes: list[dict[str, str]]
    active_tools: list[str]
    agent_interface: str
    language_backend: str
    facades: list[ResponseFacade] | None
    tool_stats_summary: dict[str, dict[str, int]]
    registered_projects: list[dict[str, str | bool]]
    available_tools: list[dict[str, str | bool]]
    available_modes: list[dict[str, str | bool]]
    available_contexts: list[dict[str, str | bool]]
    available_memories: list[str] | None
    jetbrains_mode: bool
    languages: list[str]
    encoding: str | None
    current_client: str | None
    serena_version: str
    newer_serena_version: str | None


class ResponseAvailableLanguages(BaseModel):
    languages: list[str]


class ResponseLanguageServerStatus(BaseModel):
    configured: list[str]
    active: list[str]
    unavailable: dict[str, str]
    file_change_watch_failure: str | None = None
    file_change_events_lost: dict[str, Any] | None = None


class RequestAddLanguage(BaseModel):
    language: str


class RequestRemoveLanguage(BaseModel):
    language: str


class RequestGetMemory(BaseModel):
    memory_name: str


class ResponseGetMemory(BaseModel):
    content: str
    memory_name: str


class RequestSaveMemory(BaseModel):
    memory_name: str
    content: str


class RequestDeleteMemory(BaseModel):
    memory_name: str


class RequestRenameMemory(BaseModel):
    old_name: str
    new_name: str


class ResponseGetSerenaConfig(BaseModel):
    content: str


class RequestSaveSerenaConfig(BaseModel):
    content: str


class RequestCancelTaskExecution(BaseModel):
    task_id: int


class QueuedExecution(BaseModel):
    task_id: int
    is_running: bool
    name: str
    finished_successfully: bool
    logged: bool

    @classmethod
    def from_task_info(cls, task_info: TaskExecutor.TaskInfo) -> Self:
        return cls(
            task_id=task_info.task_id,
            is_running=task_info.is_running,
            name=task_info.name,
            finished_successfully=task_info.finished_successfully(),
            logged=task_info.logged,
        )


class ReadNews:
    def __init__(self, read_ids: list[str], legacy_last_read_id: str | None = None):
        self._read_ids = set(read_ids)
        self._legacy_last_read_id = legacy_last_read_id

    @staticmethod
    def load() -> "ReadNews":
        read_news_path = SerenaPaths().news_read_items_file
        legacy_last_read_id_path = SerenaPaths().news_legacy_last_read_id_file

        def load_legacy_last_read_id() -> str | None:
            if not os.path.exists(legacy_last_read_id_path):
                return None
            with open(legacy_last_read_id_path, encoding="utf-8") as f:
                last_read_news_id = f.read().strip()
                if last_read_news_id == "20262103":
                    last_read_news_id = "20260321"  # fix originally misnamed news id
                return last_read_news_id

        class RemappingUnpickler(pickle.Unpickler):
            def find_class(self, module, name):
                if (module, name) == ("serena.dashboard", "ReadNews"):
                    return ReadNews
                return super().find_class(module, name)

        if os.path.exists(read_news_path):
            with open(read_news_path, "rb") as f:
                return RemappingUnpickler(f).load()
        else:
            instance = ReadNews(read_ids=[], legacy_last_read_id=load_legacy_last_read_id())
            instance._save()
            try:
                os.unlink(legacy_last_read_id_path)
            except:
                pass
            return instance

    def _save(self) -> None:
        dump_pickle(self, SerenaPaths().news_read_items_file)

    def is_read(self, identifier: str) -> bool:
        if identifier in self._read_ids:
            return True
        if self._legacy_last_read_id is not None and identifier <= self._legacy_last_read_id:
            return True
        return False

    def mark_read(self, identifier: str) -> None:
        """
        Marks the given news snippet as read, saving the new state to disk
        """
        self._read_ids.add(identifier)
        self._save()


class DashboardServingListener(ABC):
    """
    A listener for the outcome of binding the server of a dashboard started by
    :meth:`SerenaDashboardAPI.run_in_thread`, notified on the serving thread.
    """

    @abstractmethod
    def on_serving(self, port: int) -> None:
        """
        Notifies the listener that the server is bound and listening. Requests are served once this returns; if this
        raises, the server is closed without serving and the error is reported through :meth:`on_failed`.

        :param port: the port the server is bound to
        """

    @abstractmethod
    def on_failed(self, error: Exception) -> None:
        """
        Notifies the listener that the dashboard does not serve, because no port could be bound or because
        :meth:`on_serving` raised.

        :param error: the error that prevented serving
        """


class DashboardShutDownError(RuntimeError):
    """
    The failure reported for a dashboard whose bind ended after its shutdown began: the bound server is closed and the
    dashboard never serves.
    """


class _StoppableWSGIServer(ThreadedWSGIServer):
    """
    A threaded WSGI server that serves on the calling thread until it is stopped: its serving loop waits, with no
    timeout, until a connection arrives or its wake socket is closed, and :meth:`stop` closes that socket. Whoever stops
    it does not wait.
    """

    def __init__(self, host: str, port: int, app: Flask, fd: int) -> None:
        """
        :param host: the address to listen on
        :param port: the port the descriptor is bound to
        :param app: the app to serve
        :param fd: the descriptor of the bound, listening socket, which the server takes over
        """
        super().__init__(host, port, app, fd=fd)
        self._wake_reader, self._wake_writer = socket.socketpair()

    def serve_until_stopped(self) -> None:
        """
        Serves each connection it accepts until :meth:`stop` has closed the wake socket, returning at once if it has.
        """
        with selectors.DefaultSelector() as selector:
            selector.register(self, selectors.EVENT_READ)
            selector.register(self._wake_reader, selectors.EVENT_READ)
            while all(key.fileobj is not self._wake_reader for key, _ in selector.select()):
                self._handle_request_noblock()

    def stop(self) -> None:
        """
        Closes the wake socket, which ends the serving loop.
        """
        self._wake_writer.close()

    def close(self) -> None:
        """
        Closes the server's listening socket, releasing its port, and both ends of its wake socket pair.
        """
        self.server_close()
        self._wake_writer.close()
        self._wake_reader.close()


ThreadStart = Callable[[threading.Thread], None]
"""
Starts a thread it is given.
"""


class _DashboardServing:
    """
    The serving of a dashboard's app on a thread of its own: the thread binds the first port from a base port on that
    accepts the bind, reports the outcome to a :class:`DashboardServingListener` and, once the listener has accepted the
    bound port, serves until :meth:`shutdown`.
    """

    def __init__(self, app: Flask, host: str, base_port: int) -> None:
        """
        :param app: the app to serve
        :param host: the address to listen on
        :param base_port: the first port to try to bind
        """
        self._app = app
        self._host = host
        self._base_port = base_port
        self._server: _StoppableWSGIServer | None = None
        self._bind_ended = threading.Event()
        # set by shutdown before it stops the bound server; the serving thread reads it before it serves
        self._stopping = threading.Event()

    def start(self, listener: DashboardServingListener, start_thread: ThreadStart) -> threading.Thread:
        """
        :param listener: the listener notified, on the serving thread, of the bound port or of the failure to serve
        :param start_thread: starts the serving thread
        :return: the serving thread, started
        """
        thread = threading.Thread(target=self._serve, args=(listener,), daemon=True)
        start_thread(thread)
        return thread

    def _serve(self, listener: DashboardServingListener) -> None:
        """
        Binds the server, reports the bound port to the listener and serves until :meth:`shutdown`, then closes the
        server. A failed bind, a listener raising on the bound port, or a bind ending after :meth:`shutdown` began, is
        reported to the listener as a failure; the server is then closed and never serves.

        :param listener: the listener notified of the bound port or of the failure to serve
        """
        try:
            server = self._bind_first_free_port()
            self._report_serving(listener, server)
        except Exception as e:
            self._bind_ended.set()
            listener.on_failed(e)
            return
        self._server = server
        self._bind_ended.set()
        # a stop posted before this read is not served; one posted later wakes the serving loop on this thread
        if not self._stopping.is_set():
            server.serve_until_stopped()
        server.close()

    def _report_serving(self, listener: DashboardServingListener, server: _StoppableWSGIServer) -> None:
        """
        Reports the server's port to the listener, closing the server if the listener raises.

        :param listener: the listener to notify
        :param server: the bound server
        :raises DashboardShutDownError: if :meth:`shutdown` began before the report, in which case the server is closed
            and the listener is not notified of the port
        """
        log.info("Dashboard bound (listen_address=%s, port=%d)", self._host, server.port)
        try:
            if self._stopping.is_set():
                raise DashboardShutDownError(f"the dashboard was shut down while binding port {server.port}")
            listener.on_serving(server.port)
        except Exception:
            server.close()
            raise

    def _bind_first_free_port(self) -> _StoppableWSGIServer:
        """
        :return: a server bound to the first port from the base port on that can be bound and listened on
        :raises OSError: the error of the last port tried, if no port can be bound and listened on
        """
        error = OSError(errno.EINVAL, f"no port from {self._base_port} on exists")
        for port in range(self._base_port, 65536):
            try:
                return self._bind_port(port)
            except OSError as e:
                error = e
        raise error

    def _bind_port(self, port: int) -> _StoppableWSGIServer:
        """
        :param port: the port to bind
        :return: a server bound to the port and listening on it
        :raises OSError: if the port cannot be bound or listened on
        """
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind((self._host, port))
            sock.listen()
            # the server takes over a duplicate of the bound socket's descriptor, so werkzeug binds nothing itself
            return _StoppableWSGIServer(self._host, port, self._app, sock.fileno())

    def wait_until_serving(self, timeout: float | None) -> bool:
        """
        :param timeout: the longest time to wait for the bind to end, in seconds; None to wait without bound
        :return: whether the server accepts connections; False if the bind did not end within the timeout or
            :meth:`shutdown` began
        """
        return self._bind_ended.wait(timeout) and self._server is not None and not self._stopping.is_set()

    def shutdown(self) -> None:
        """
        Posts the stop and closes the bound server's wake socket, which ends the serving loop at once, and returns without
        waiting. The serving thread then closes its server and releases the port, and ends; a bind still in flight is
        closed when it ends and never serves.
        """
        self._stopping.set()
        if (server := self._server) is not None:
            server.stop()


class SerenaDashboardAPI:
    BASE_PORT = SerenaPorts.DASHBOARD_API_BASE_PORT
    # the serving started by run_in_thread; None while the dashboard was never started
    _serving: _DashboardServing | None = None

    log = logging.getLogger(__qualname__)

    def __init__(
        self,
        memory_log_handler: MemoryLogHandler,
        tool_names: list[str],
        agent: "SerenaAgent",
        tool_usage_stats: ToolUsageStats | None = None,
        host: str = "127.0.0.1",
        trusted_hosts: list[str] | None = None,
    ) -> None:
        self._memory_log_handler = memory_log_handler
        self._tool_names = tool_names
        self._agent = agent
        self._host = host
        self._app = Flask(self.__class__.__name__)
        if trusted_hosts:
            self._app.config["TRUSTED_HOSTS"] = trusted_hosts
        self._tool_usage_stats = tool_usage_stats
        self._loaded_news: dict[str, str] = {}
        self._news_ready = threading.Event()
        self._setup_routes()
        self._read_news = ReadNews.load()
        self._newer_serena_version: str | None = None

        # register callback for config changes
        self._current_config_overview: dict[str, Any] | None = None
        self._agent.register_config_changed_callback(self._on_agent_config_changed)

        # start threads for background computations
        # * fetch remote news in background on startup (non-blocking)
        threading.Thread(target=self._fetch_news, daemon=True).start()
        # * determine if a newer Serena version is available
        threading.Thread(target=self._determine_newer_serena_version, daemon=True).start()

    @property
    def memory_log_handler(self) -> MemoryLogHandler:
        return self._memory_log_handler

    def _determine_newer_serena_version(self) -> str | None:
        """
        Checks for availability of a newer Serena version on PyPI and stores it in self._newer_serena_version if found.
        """
        try:
            # query PyPI for the latest released version
            latest_serena_version = PyPIPackageInfo("serena-agent").get_latest_version(timeout_secs=5)

            # compare against the running version
            latest_version = Version(latest_serena_version)
            current_version = Version(self._agent.version)
            log.debug("Latest available Serena version on PyPI: %s, current version: %s", latest_version, current_version)
            if not current_version.is_at_least(*latest_version.components):
                self._newer_serena_version = latest_serena_version
        except Exception as e:
            log.info("Failed to check for newer Serena version on PyPI: %s", e)

    def _setup_routes(self) -> None:
        @self._app.route("/")
        def redirect_to_dashboard() -> Response:
            return redirect("/dashboard/")  # type: ignore[return-value]

        # Static files
        @self._app.route("/dashboard/<path:filename>")
        def serve_dashboard(filename: str) -> Response:
            return send_from_directory(SERENA_DASHBOARD_DIR, filename)

        @self._app.route("/dashboard/")
        def serve_dashboard_index() -> Response:
            return send_from_directory(SERENA_DASHBOARD_DIR, "index.html")

        # API routes

        @self._app.route("/heartbeat", methods=["GET"])
        def get_heartbeat() -> dict[str, Any]:
            return {"status": "alive"}

        @self._app.route("/get_log_messages", methods=["POST"])
        def get_log_messages() -> dict[str, Any]:
            request_data = request.get_json()
            if not request_data:
                request_log = RequestLog()
            else:
                request_log = RequestLog.model_validate(request_data)

            result = self._get_log_messages(request_log)
            return result.model_dump()

        @self._app.route("/get_tool_names", methods=["GET"])
        def get_tool_names() -> dict[str, Any]:
            result = self._get_tool_names()
            return result.model_dump()

        @self._app.route("/get_tool_stats", methods=["GET"])
        def get_tool_stats_route() -> dict[str, Any]:
            result = self._get_tool_stats()
            return result.model_dump()

        @self._app.route("/clear_tool_stats", methods=["POST"])
        def clear_tool_stats_route() -> dict[str, str]:
            self._clear_tool_stats()
            return {"status": "cleared"}

        @self._app.route("/clear_logs", methods=["POST"])
        def clear_logs() -> dict[str, str]:
            self._memory_log_handler.clear_log_messages()
            return {"status": "cleared"}

        @self._app.route("/get_token_count_estimator_name", methods=["GET"])
        def get_token_count_estimator_name() -> dict[str, str]:
            estimator_name = self._tool_usage_stats.token_estimator_name if self._tool_usage_stats else "unknown"
            return {"token_count_estimator_name": estimator_name}

        @self._app.route("/get_config_overview", methods=["GET"])
        def get_config_overview() -> dict[str, Any]:
            result = self._current_config_overview
            if result is None:
                raise ValueError("Config overview not yet available")
            return result

        @self._app.route("/save_web_dashboard_open_on_launch", methods=["POST"])
        def save_web_dashboard_open_on_launch() -> dict[str, str]:
            # require an explicit boolean choice
            request_data = request.get_json()
            value = request_data.get("web_dashboard_open_on_launch") if isinstance(request_data, dict) else None
            if not isinstance(value, bool):
                return {"status": "error", "message": "web_dashboard_open_on_launch must be a boolean"}

            # persist the preference through the task executor
            def run() -> None:
                self._agent.serena_config.save_web_dashboard_open_on_launch(value)

            try:
                self._agent.issue_task(run, logged=True, name="SaveWebDashboardOpenOnLaunch")
                return {"status": "success"}
            except Exception as e:
                return {"status": "error", "message": str(e)}

        @self._app.route("/shutdown", methods=["PUT"])
        def shutdown() -> dict[str, str]:
            self._agent.shutdown()
            return {"status": "shutting down"}

        @self._app.route("/get_available_languages", methods=["GET"])
        def get_available_languages() -> dict[str, Any]:
            result = self._get_available_languages()
            return result.model_dump()

        @self._app.route("/get_language_server_status", methods=["GET"])
        def get_language_server_status() -> dict[str, Any]:
            result = self._get_language_server_status()
            return result.model_dump()

        @self._app.route("/add_language", methods=["POST"])
        def add_language() -> dict[str, str]:
            request_data = request.get_json()
            if not request_data:
                return {"status": "error", "message": "No data provided"}
            request_add_language = RequestAddLanguage.model_validate(request_data)
            try:
                self._add_language(request_add_language)
                return {"status": "success", "message": f"Language {request_add_language.language} added successfully"}
            except Exception as e:
                return {"status": "error", "message": str(e)}

        @self._app.route("/remove_language", methods=["POST"])
        def remove_language() -> dict[str, str]:
            request_data = request.get_json()
            if not request_data:
                return {"status": "error", "message": "No data provided"}
            request_remove_language = RequestRemoveLanguage.model_validate(request_data)
            try:
                self._remove_language(request_remove_language)
                return {"status": "success", "message": f"Language {request_remove_language.language} removed successfully"}
            except Exception as e:
                return {"status": "error", "message": str(e)}

        @self._app.route("/get_memory", methods=["POST"])
        def get_memory() -> dict[str, Any]:
            request_data = request.get_json()
            if not request_data:
                return {"status": "error", "message": "No data provided"}
            request_get_memory = RequestGetMemory.model_validate(request_data)
            try:
                result = self._get_memory(request_get_memory)
                return result.model_dump()
            except Exception as e:
                return {"status": "error", "message": str(e)}

        @self._app.route("/save_memory", methods=["POST"])
        def save_memory() -> dict[str, str]:
            request_data = request.get_json()
            if not request_data:
                return {"status": "error", "message": "No data provided"}
            request_save_memory = RequestSaveMemory.model_validate(request_data)
            try:
                self._save_memory(request_save_memory)
                return {"status": "success", "message": f"Memory {request_save_memory.memory_name} saved successfully"}
            except Exception as e:
                return {"status": "error", "message": str(e)}

        @self._app.route("/delete_memory", methods=["POST"])
        def delete_memory() -> dict[str, str]:
            request_data = request.get_json()
            if not request_data:
                return {"status": "error", "message": "No data provided"}
            request_delete_memory = RequestDeleteMemory.model_validate(request_data)
            try:
                self._delete_memory(request_delete_memory)
                return {"status": "success", "message": f"Memory {request_delete_memory.memory_name} deleted successfully"}
            except Exception as e:
                return {"status": "error", "message": str(e)}

        @self._app.route("/rename_memory", methods=["POST"])
        def rename_memory() -> dict[str, str]:
            request_data = request.get_json()
            if not request_data:
                return {"status": "error", "message": "No data provided"}
            request_rename_memory = RequestRenameMemory.model_validate(request_data)
            try:
                result_message = self._rename_memory(request_rename_memory)
                return {"status": "success", "message": result_message}
            except Exception as e:
                return {"status": "error", "message": str(e)}

        @self._app.route("/get_serena_config", methods=["GET"])
        def get_serena_config() -> dict[str, Any]:
            try:
                result = self._get_serena_config()
                return result.model_dump()
            except Exception as e:
                return {"status": "error", "message": str(e)}

        @self._app.route("/save_serena_config", methods=["POST"])
        def save_serena_config() -> dict[str, str]:
            request_data = request.get_json()
            if not request_data:
                return {"status": "error", "message": "No data provided"}
            request_save_config = RequestSaveSerenaConfig.model_validate(request_data)
            try:
                self._save_serena_config(request_save_config)
                return {"status": "success", "message": "Serena config saved successfully"}
            except Exception as e:
                return {"status": "error", "message": str(e)}

        @self._app.route("/queued_task_executions", methods=["GET"])
        def get_queued_executions() -> dict[str, Any]:
            try:
                current_executions = self._agent.get_current_tasks()
                response = [QueuedExecution.from_task_info(task_info).model_dump() for task_info in current_executions]
                return {"queued_executions": response, "status": "success"}
            except Exception as e:
                return {"status": "error", "message": str(e)}

        @self._app.route("/cancel_task_execution", methods=["POST"])
        def cancel_task_execution() -> dict[str, Any]:
            request_data = request.get_json()
            try:
                request_cancel_task = RequestCancelTaskExecution.model_validate(request_data)
                for task in self._agent.get_current_tasks():
                    if task.task_id == request_cancel_task.task_id:
                        task.cancel()
                        return {"status": "success", "was_cancelled": True}
                return {
                    "status": "success",
                    "was_cancelled": False,
                    "message": f"Task with id {escape(request_data.get('task_id'))} not found, maybe execution was already finished",
                }
            except Exception as e:
                return {"status": "error", "message": str(e), "was_cancelled": False}

        @self._app.route("/last_execution", methods=["GET"])
        def get_last_execution() -> dict[str, Any]:
            try:
                last_execution_info = self._agent.get_last_executed_task()
                response = QueuedExecution.from_task_info(last_execution_info).model_dump() if last_execution_info is not None else None
                return {"last_execution": response, "status": "success"}
            except Exception as e:
                return {"status": "error", "message": str(e)}

        @self._app.route("/fetch_unread_news", methods=["GET"])
        def fetch_unread_news() -> dict[str, dict[str, str] | str]:
            def _fetch_unread_news() -> dict[str, str]:
                """News ids are strings of format YYYYMMDD (publication dates)"""
                self._news_ready.wait()
                all_news = self._loaded_news

                serena_config_creation_date = SerenaConfig.get_config_file_creation_date()
                if serena_config_creation_date is None:
                    # should not normally happen, since config file should exist when the dashboard is started
                    # We assume a fresh installation in this case
                    log.error("Serena config file not found when starting the dashboard")
                    return {}
                serena_config_creation_date = serena_config_creation_date.strftime("%Y%m%d")

                # filter for news after the installation date
                post_installation_news = {k: v for k, v in all_news.items() if k >= serena_config_creation_date}

                # read unread news
                return {k: v for k, v in post_installation_news.items() if not self._read_news.is_read(k)}

            try:
                unread_news = _fetch_unread_news()
                return {"news": unread_news, "status": "success"}
            except Exception as e:
                return {"status": "error", "message": str(e)}

        @self._app.route("/mark_news_snippet_as_read", methods=["POST"])
        def mark_news_snippet_as_read() -> dict[str, str]:
            try:
                request_data = request.get_json()
                news_snippet_id = escape(str(request_data.get("news_snippet_id")))
                self._read_news.mark_read(news_snippet_id)
                return {"status": "success", "message": f"Marked news snippet {news_snippet_id} as read"}
            except Exception as e:
                return {"status": "error", "message": str(e)}

    def _get_log_messages(self, request_log: RequestLog) -> ResponseLog:
        messages = self._memory_log_handler.get_log_messages(from_idx=request_log.start_idx)
        project = self._agent.get_active_project()
        project_name = project.project_name if project else None
        return ResponseLog(messages=messages.messages, max_idx=messages.max_idx, active_project=project_name)

    def _get_tool_names(self) -> ResponseToolNames:
        return ResponseToolNames(tool_names=self._tool_names)

    def _get_tool_stats(self) -> ResponseToolStats:
        if self._tool_usage_stats is not None:
            return ResponseToolStats(stats=self._tool_usage_stats.get_tool_stats_dict())
        else:
            return ResponseToolStats(stats={})

    def _clear_tool_stats(self) -> None:
        if self._tool_usage_stats is not None:
            self._tool_usage_stats.clear()

    def _compute_config_overview(self) -> ResponseConfigOverview:
        from serena.config.context_mode import SerenaAgentContext, SerenaAgentMode
        from serena.tools.tools_base import Tool

        # Get active project info
        project = self._agent.get_active_project()
        active_project_name = project.project_name if project else None
        project_info: dict[str, str | bool | None] = {
            "name": active_project_name,
            "language": ", ".join([ls_id.get_key() for ls_id in project.project_config.language_servers]) if project else None,
            "path": str(project.project_root) if project else None,
            "is_trusted": project.is_trusted() if project else None,
        }

        # Get context info
        context = self._agent.get_context()
        context_info = {
            "name": context.name,
            "description": context.description,
            "path": SerenaAgentContext.get_path(context.name, instance=context),
        }

        # Get active modes
        modes = self._agent.get_active_modes().get_modes(include_background_base_modes=False)
        modes_info = [
            {"name": mode.name, "description": mode.description, "path": SerenaAgentMode.get_path(mode.name, instance=mode)}
            for mode in modes
        ]
        active_mode_names = [mode.name for mode in modes]

        # Get active tools
        active_tools = self._agent.get_active_tool_names()

        # Get registered projects
        registered_projects: list[dict[str, str | bool]] = []
        for proj in self._agent.serena_config.projects:
            registered_projects.append(
                {
                    "name": proj.project_name,
                    "path": str(proj.project_root),
                    "is_active": proj.project_name == active_project_name,
                }
            )

        # Get all available tools (excluding active ones)
        all_tool_names = sorted([tool.get_name_from_cls() for tool in self._agent._all_tools.values()])
        available_tools: list[dict[str, str | bool]] = []
        for tool_name in all_tool_names:
            if tool_name not in active_tools:
                available_tools.append(
                    {
                        "name": tool_name,
                        "is_active": False,
                    }
                )

        # Get all available modes
        all_mode_names = SerenaAgentMode.list_registered_mode_names()
        available_modes: list[dict[str, str | bool]] = []
        for mode_name in all_mode_names:
            try:
                mode_path = SerenaAgentMode.get_path(mode_name)
            except FileNotFoundError:
                # Skip modes that can't be found (shouldn't happen for registered modes)
                continue
            available_modes.append(
                {
                    "name": mode_name,
                    "is_active": mode_name in active_mode_names,
                    "path": mode_path,
                }
            )

        # Get all available contexts
        all_context_names = SerenaAgentContext.list_registered_context_names()
        available_contexts: list[dict[str, str | bool]] = []
        for context_name in all_context_names:
            try:
                context_path = SerenaAgentContext.get_path(context_name)
            except FileNotFoundError:
                # Skip contexts that can't be found (shouldn't happen for registered contexts)
                continue
            available_contexts.append(
                {
                    "name": context_name,
                    "is_active": context_name == context.name,
                    "path": context_path,
                }
            )

        # Get basic tool stats (just num_calls for overview)
        tool_stats_summary = {}
        if self._tool_usage_stats is not None:
            full_stats = self._tool_usage_stats.get_tool_stats_dict()
            tool_stats_summary = {name: {"num_calls": stats["num_times_called"]} for name, stats in full_stats.items()}

        # Get available memories if ReadMemoryTool is active
        available_memories = None
        if self._agent.is_tool_function_available(ReadMemoryTool) and project is not None:
            available_memories = project.memory_manager.list_memories().get_full_list()

        # Get the availability of the REPL's facades and their methods (REPL interface only)
        facades = None
        if self._agent.get_agent_interface().is_repl():
            availability_info = self._agent.get_repl().entrypoint.get_facade_availability_info()
            facades = [
                ResponseFacade(
                    name=facade_info.name,
                    is_enabled=facade_info.is_enabled,
                    methods=[ResponseFacadeMethod(name=m.name, is_enabled=m.is_enabled) for m in facade_info.methods],
                )
                for facade_info in availability_info.facades
            ]

        # Get list of languages for the active project
        ls_ids = []
        if project is not None:
            ls_ids = [ls_id.get_key() for ls_id in project.project_config.language_servers]

        # Get file encoding for the active project
        encoding = None
        if project is not None:
            encoding = project.project_config.encoding

        return ResponseConfigOverview(
            web_dashboard_open_on_launch=self._agent.serena_config.web_dashboard_open_on_launch,
            active_project=project_info,
            context=context_info,
            modes=modes_info,
            active_tools=active_tools,
            agent_interface=self._agent.get_agent_interface().value,
            language_backend=self._agent.get_language_backend().get_key(),
            facades=facades,
            tool_stats_summary=tool_stats_summary,
            registered_projects=registered_projects,
            available_tools=available_tools,
            available_modes=available_modes,
            available_contexts=available_contexts,
            available_memories=available_memories,
            jetbrains_mode=self._agent.get_language_backend().is_jetbrains(),
            languages=ls_ids,
            encoding=encoding,
            current_client=Tool.get_last_tool_call_client_str(),
            serena_version=self._agent.version,
            newer_serena_version=self._newer_serena_version,
        )

    def _on_agent_config_changed(self) -> None:
        self._current_config_overview = self._compute_config_overview().model_dump()

    def _get_available_languages(self) -> ResponseAvailableLanguages:
        def run() -> ResponseAvailableLanguages:
            all_languages = LanguageServerRegistry.get_instance().get_keys()

            # Filter out already added languages for the active project
            project = self._agent.get_active_project()
            if project:
                current_languages = [ls_id.get_key() for ls_id in project.project_config.language_servers]
                available_languages = [lang for lang in all_languages if lang not in current_languages]
            else:
                available_languages = all_languages

            return ResponseAvailableLanguages(languages=sorted(available_languages))

        return self._agent.execute_task(run, logged=False)

    def _get_language_server_status(self) -> ResponseLanguageServerStatus:
        """
        :return: a snapshot of the active project's language-server state, as GetLanguageServerStatusTool reports it:
            the configured languages, those whose servers are running, the failure that keeps each other one from
            running, the failure of the file-change watch to start, and its reports of lost events; empty without a project
        """

        def run() -> ResponseLanguageServerStatus:
            configured = sorted(ls_id.get_key() for ls_id in self._agent.get_configured_lsp_languages())
            active = sorted(ls_id.get_key() for ls_id in self._agent.get_active_language_server_ids())
            unavailable = {ls_id.get_key(): str(exc) for ls_id, exc in self._agent.get_unavailable_lsp_languages().items()}
            watch_failure, events_lost = self._agent.get_file_change_watch_failure(), self._agent.get_file_change_events_lost()
            return ResponseLanguageServerStatus(
                configured=configured,
                active=active,
                unavailable=unavailable,
                file_change_watch_failure=None if watch_failure is None else str(watch_failure),
                file_change_events_lost=None if events_lost is None else events_lost.to_json_dict(),
            )

        return self._agent.execute_task(run, logged=False)

    def _get_memory(self, request_get_memory: RequestGetMemory) -> ResponseGetMemory:
        def run() -> ResponseGetMemory:
            project = self._agent.get_active_project()
            if project is None:
                raise ValueError("No active project")

            content = project.memory_manager.load_memory(request_get_memory.memory_name)
            return ResponseGetMemory(content=content, memory_name=request_get_memory.memory_name)

        return self._agent.execute_task(run, logged=False)

    def _save_memory(self, request_save_memory: RequestSaveMemory) -> None:
        def run() -> None:
            project = self._agent.get_active_project()
            if project is None:
                raise ValueError("No active project")
            project.memory_manager.save_memory(request_save_memory.memory_name, request_save_memory.content, is_tool_context=False)

        self._agent.execute_task(run, logged=True, name="SaveMemory")

    def _delete_memory(self, request_delete_memory: RequestDeleteMemory) -> None:
        def run() -> None:
            project = self._agent.get_active_project()
            if project is None:
                raise ValueError("No active project")
            project.memory_manager.delete_memory(request_delete_memory.memory_name, is_tool_context=False)

        self._agent.execute_task(run, logged=True, name="DeleteMemory")

    def _rename_memory(self, request_rename_memory: RequestRenameMemory) -> str:
        def run() -> str:
            project = self._agent.get_active_project()
            if project is None:
                raise ValueError("No active project")

            return project.memory_manager.move_memory(request_rename_memory.old_name, request_rename_memory.new_name, is_tool_context=False)

        return self._agent.execute_task(run, logged=True, name="RenameMemory")

    def _get_serena_config(self) -> ResponseGetSerenaConfig:
        config_path = self._agent.serena_config.config_file_path
        if config_path is None or not os.path.exists(config_path):
            raise ValueError("Serena config file not found")

        with open(config_path, encoding="utf-8") as f:
            content = f.read()

        return ResponseGetSerenaConfig(content=content)

    def _save_serena_config(self, request_save_config: RequestSaveSerenaConfig) -> None:
        def run() -> None:
            config_path = self._agent.serena_config.config_file_path
            if config_path is None:
                raise ValueError("Serena config file path not set")

            with open(config_path, "w", encoding="utf-8") as f:
                f.write(request_save_config.content)

        self._agent.execute_task(run, logged=True, name="SaveSerenaConfig")

    # ===== Remote News Methods =====

    # The branch from which news are fetched. Change to a feature branch for testing.
    _NEWS_JSON_URL = "https://oraios-software.de/serena_news.json"

    def _fetch_news(self) -> None:
        """Fetch news.json from GitHub using ETag-based caching and store in memory. Silently ignores network errors."""
        paths = SerenaPaths()

        headers: dict[str, str] = {}
        # Load stored ETag if available
        if os.path.exists(paths.news_etag_file) and os.path.exists(paths.news_file):
            try:
                with open(paths.news_etag_file, encoding="utf-8") as f:
                    stored_etag = f.read().strip()
                if stored_etag:
                    headers["If-None-Match"] = stored_etag
            except Exception:
                log.warning("Failed to read stored news ETag at %s, proceeding without it", paths.news_etag_file, exc_info=True)

        fetched_news_dict = None
        try:
            req = urllib.request.Request(self._NEWS_JSON_URL, headers=headers)
            with urllib.request.urlopen(req, timeout=10) as response:
                etag = response.headers.get("ETag", "")
                body = response.read().decode("utf-8")
                # Validate JSON
                fetched_news_dict = json.loads(body)
                # Store news content and ETag
                with open(paths.news_file, "w", encoding="utf-8") as f:
                    f.write(body)
                if etag:
                    with open(paths.news_etag_file, "w", encoding="utf-8") as f:
                        f.write(etag)
                log.info("Remote news updated from %s", self._NEWS_JSON_URL)
        except urllib.error.HTTPError as e:
            if e.code == 304:
                log.debug("Remote news unchanged (304 Not Modified)")
            else:
                log.warning("Failed to fetch remote news (HTTP %d): %s", e.code, e.reason)
        except Exception as e:
            log.warning("Failed to fetch remote news: %s", e)
        if fetched_news_dict is None:
            fetched_news_dict = self._load_previously_fetched_news_data()
        self._loaded_news = fetched_news_dict
        self._news_ready.set()

    @staticmethod
    def _load_previously_fetched_news_data() -> dict[str, str]:
        """Return the news data dict. Uses local cache if available, otherwise falls back to local news files."""
        paths = SerenaPaths()

        if os.path.exists(paths.news_file):
            try:
                with open(paths.news_file, encoding="utf-8") as f:
                    return json.loads(f.read())
            except Exception:
                log.warning("Failed to read cached news data from %s", paths.news_file)
        return {}

    def _add_language(self, request_add_language: RequestAddLanguage) -> None:
        language = LanguageServerRegistry.get_instance().resolve(request_add_language.language)
        # add_language is already thread-safe
        self._agent.add_language_server(language)

    def _remove_language(self, request_remove_language: RequestRemoveLanguage) -> None:
        language = LanguageServerRegistry.get_instance().resolve(request_remove_language.language)
        # remove_language is already thread-safe
        self._agent.remove_language_server(language)

    def run_in_thread(self, listener: DashboardServingListener, start_thread: ThreadStart = threading.Thread.start) -> threading.Thread:
        """
        Starts the dashboard: a new thread binds the server to the first port from :attr:`BASE_PORT` on that accepts the
        bind, reports the outcome to the listener, and serves until :meth:`shutdown`; the caller's thread binds nothing.

        :param listener: the listener notified, on the serving thread, of the bound port or of the failure to serve
        :param start_thread: starts the serving thread; a caller passes another only to observe or refuse the start
        :return: the serving thread
        """
        serving = _DashboardServing(self._app, self._host, self.BASE_PORT)
        # set before the thread starts, so a shutdown the listener makes on the serving thread is never missed
        self._serving = serving
        try:
            return serving.start(listener, start_thread)
        except Exception:
            # a serving whose thread never started leaves the dashboard never started
            self._serving = None
            raise

    def wait_until_serving(self, timeout: float | None = None) -> bool:
        """
        :param timeout: the longest time to wait for the server started by :meth:`run_in_thread` to be bound, in
            seconds; None to wait without bound
        :return: whether the server accepts connections; False if it was not bound within the timeout or the dashboard
            was never started
        """
        return (serving := self._serving) is not None and serving.wait_until_serving(timeout)

    def shutdown(self) -> None:
        """
        Stops the dashboard started by :meth:`run_in_thread` without waiting: its serving thread stops the server,
        releases its port and then ends, and a bind still in flight never serves. A dashboard never started is left as
        it is.
        """
        if (serving := self._serving) is not None:
            serving.shutdown()

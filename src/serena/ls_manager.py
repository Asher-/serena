# SPDX-License-Identifier: GPL-3.0-or-later

import functools
import logging
import os.path
import queue
import sys
import tempfile
import threading
import time
import uuid
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from pathspec import PathSpec
from sensai.util.logging import LogTime
from watchdog.events import (
    EVENT_TYPE_CREATED,
    EVENT_TYPE_DELETED,
    EVENT_TYPE_EVENTS_LOST,
    EVENT_TYPE_MODIFIED,
    EVENT_TYPE_MOVED,
    FileSystemEvent,
    FileSystemEventHandler,
)
from watchdog.observers import Observer
from watchdog.observers.api import BaseObserver

from serena.config.serena_config import ProjectConfig, SerenaPaths
from solidlsp import SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig, LanguageServerIdLike
from solidlsp.lsp_protocol_handler.lsp_types import DidChangeWatchedFilesParams, FileChangeType, FileEvent
from solidlsp.settings import SolidLSPSettings
from solidlsp.util.descriptor_exhaustion import DescriptorExhaustion
from solidlsp.util.serial_executor import SerialExecutor

if TYPE_CHECKING:
    from .project import Project

log = logging.getLogger(__name__)

T = TypeVar("T")


class LanguageUnavailableError(Exception):
    """
    raised when a language server is requested for a language that is not currently running.

    :ivar language: the language whose server is unavailable (``None`` if the caller could not identify
        a specific language, e.g. when the manager has no running servers at all)
    :ivar cause: the original exception captured during the failed startup (if any)
    :ivar unavailable_languages: all languages whose servers are currently unavailable on the manager,
        mapped to the respective startup exception
    """

    def __init__(
        self,
        message: str,
        language: "LanguageServerIdLike | None" = None,
        cause: BaseException | None = None,
        unavailable_languages: "dict[LanguageServerIdLike, BaseException] | None" = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.language = language
        self.cause = cause
        self.unavailable_languages = unavailable_languages or {}


class LanguageServerFactory:
    def __init__(
        self,
        project_root: str,
        project_config: ProjectConfig,
        project_data_path: str,
        encoding: str,
        ignore_spec_of: Callable[[str], PathSpec],
        ls_timeout: float | None = None,
        ls_specific_settings: dict | None = None,
        trace_lsp_communication: bool = False,
        is_project_trusted: bool = True,
    ):
        self.project_root = project_root
        self.project_config = project_config
        self.project_data_path = project_data_path
        self.encoding = encoding
        self.ignore_spec_of = ignore_spec_of
        self.ls_timeout = ls_timeout
        self.ls_specific_settings = ls_specific_settings
        self.trace_lsp_communication = trace_lsp_communication
        self.is_project_trusted = is_project_trusted

    def create_language_server(self, ls_id: LanguageServerIdLike) -> SolidLanguageServer:
        ls_config = LanguageServerConfig(
            workspace_folders=self.project_config.ls_workspace_folders,
            additional_workspace_folders=self.project_config.ls_additional_workspace_folders,
            ls_id=ls_id,
            ignore_spec_of=self.ignore_spec_of,
            trace_lsp_communication=self.trace_lsp_communication,
            encoding=self.encoding,
            is_project_trusted=self.is_project_trusted,
        )

        log.info(f"Creating language server instance for {self.project_root}, language={ls_id}.")
        return SolidLanguageServer.create(
            ls_config,
            self.project_root,
            timeout=self.ls_timeout,
            solidlsp_settings=SolidLSPSettings(
                solidlsp_dir=SerenaPaths().serena_user_home_dir,
                project_data_path=self.project_data_path,
                ls_specific_settings=self.ls_specific_settings or {},
            ),
        )


class LanguageServerManager:
    """
    Manages one or more language servers for a project.
    """

    def __init__(
        self,
        language_servers: dict[LanguageServerIdLike, SolidLanguageServer],
        language_server_factory: LanguageServerFactory | None = None,
        project: "Project | None" = None,
        unavailable_languages: dict[LanguageServerIdLike, BaseException] | None = None,
    ) -> None:
        """
        :param language_servers: a mapping from language to language server; the servers are assumed to be already started.
            The first server in the iteration order is used as the default server.
            All servers are assumed to serve the same project root.
        :param language_server_factory: factory for language server creation; None if servers cannot be (re)created
        :param unavailable_languages: a mapping from language to the exception of a failed startup attempt; these languages
            are known but not served, and a request for one raises a :class:`LanguageUnavailableError`.
        """
        self._language_servers = language_servers
        self._language_server_factory = language_server_factory
        self._file_change_watch_failure: Exception | None = None
        self._file_change_notifier = self._watch_file_changes(project) if project is not None else None
        self._unavailable_languages: dict[LanguageServerIdLike, BaseException] = dict(unavailable_languages or {})
        self._slot_owners: dict[LanguageServerIdLike, SerialExecutor] = {}
        """the owner thread of each language's slot changes (see :meth:`_slot_owner`)"""
        self._closed = False
        """whether :meth:`close` has begun; set once, before it takes the slot owners"""

    def _watch_file_changes(self, project: "Project") -> "LanguageServerFileChangeNotifier | None":
        """
        :return: the notifier of the changes in the project's tree, or None if its watch fails to start (e.g. at the
            inotify watch limit), in which case the language servers serve the project without being told of changes
            and the failure is reported by :meth:`get_file_change_watch_failure`
        """
        try:
            return LanguageServerFileChangeNotifier(project, self)
        except Exception as e:
            log.error(f"Failed to watch {project.project_root} for file changes", exc_info=e)
            self._file_change_watch_failure = e
            return None

    def get_file_change_events_lost(self) -> "FileChangeEventsLost | None":
        """
        :return: the watch's reports that the kernel lost events of the project's tree, each answered by a rescan; None
            if it reported none or there is no watch
        """
        if self._file_change_notifier is None:
            return None
        return self._file_change_notifier.events_lost()

    def get_file_change_watch_failure(self) -> Exception | None:
        """
        :return: the exception that kept the watch for file changes in the project's tree from starting, if any; while
            there is one, the language servers are not told of changes made on disk other than through Serena's tools
        """
        return self._file_change_watch_failure

    @property
    def _default_language_server(self) -> SolidLanguageServer:
        """
        :return: the first running language server in iteration order
        :raises LanguageUnavailableError: if the manager has no running servers at all (every requested
            language is in ``_unavailable_languages`` or none were requested)
        """
        if len(self._language_servers) == 0:
            unavailable = dict(self._unavailable_languages)
            if unavailable:
                summary = ", ".join(f"{lang.get_key()}: {exc}" for lang, exc in unavailable.items())
                raise LanguageUnavailableError(
                    f"No language server is running. All requested languages failed to start ({summary}).",
                    unavailable_languages=unavailable,
                )
            raise LanguageUnavailableError(
                "No language servers available in the manager.",
                unavailable_languages=unavailable,
            )
        return next(iter(self._language_servers.values()))

    @staticmethod
    def from_languages(
        languages: list[LanguageServerIdLike], factory: LanguageServerFactory, project: "Project"
    ) -> "LanguageServerManager":
        """
        Creates a manager with language servers for the given languages using the given factory.
        The language servers are started in parallel threads. Languages that fail to start are
        tracked on the returned manager as unavailable rather than preventing construction; callers
        that attempt to use them receive a typed :class:`LanguageUnavailableError` at the point of
        use. This policy keeps partial-success working — a failing Scala server no longer tears
        down a functioning Python server — while making the failure loud at the point of use rather
        than silently degrading.

        :param languages: the languages for which to spawn language servers
        :param factory: the factory for language server creation
        :param project: the project for which the language servers are created
                :return: the instance, potentially with a subset of the requested languages served
        """

        class StartLSThread(threading.Thread):
            def __init__(self, ls_id: LanguageServerIdLike):
                super().__init__(target=self._start_language_server, name="StartLS:" + ls_id.get_key())
                self.ls_id = ls_id
                self.language_server: SolidLanguageServer | None = None
                self.exception: BaseException | None = None

            def _start_language_server(self) -> None:
                try:
                    with LogTime(f"Language server startup (ls_id={self.ls_id.get_key()})"):
                        self.language_server = factory.create_language_server(self.ls_id)
                        self.language_server.start()
                        if not self.language_server.is_running():
                            raise RuntimeError(f"Failed to start the language server {self.ls_id.get_key()}")
                except BaseException as e:
                    log.error(f"Error starting language server {self.ls_id.get_key()}: {e}", exc_info=e)
                    self.exception = e
                    DescriptorExhaustion.report(e, f"starting the language server {self.ls_id.get_key()}")

        # start language servers in parallel threads
        threads = []
        for language in languages:
            thread = StartLSThread(language)
            thread.start()
            threads.append(thread)

        # collect successfully-started servers and per-language startup exceptions
        language_servers: dict[LanguageServerIdLike, SolidLanguageServer] = {}
        unavailable: dict[LanguageServerIdLike, BaseException] = {}
        for thread in threads:
            thread.join()
            if thread.exception is not None:
                unavailable[thread.ls_id] = thread.exception
                # if a server was partially created before start() failed, stop it so we don't leak the process
                if thread.language_server is not None:
                    try:
                        thread.language_server.stop()
                    except Exception as cleanup_error:
                        log.debug(
                            f"Ignoring cleanup error while stopping partially-started {thread.ls_id.get_key()} server: {cleanup_error}"
                        )
            elif thread.language_server is not None:
                language_servers[thread.ls_id] = thread.language_server

        # surface a summary of what started and what did not; the manager is returned even when all languages fail so the
        # agent-facing APIs have a stable object and the escalation contract (typed error at the point of use) holds
        if unavailable:
            failure_summary = "; ".join(f"{lang.get_key()}: {e}" for lang, e in unavailable.items())
            log.warning(
                f"Language server manager constructed with degraded coverage "
                f"(running: {[lang.get_key() for lang in language_servers]}, "
                f"unavailable: {[lang.get_key() for lang in unavailable]}). Failures: {failure_summary}"
            )
        else:
            log.info(f"Language server manager started for languages: {[lang.get_key() for lang in language_servers]}")

        return LanguageServerManager(language_servers, factory, project, unavailable)

    def _ensure_functional_ls(self, ls: SolidLanguageServer) -> SolidLanguageServer:
        if ls.is_running():
            return ls
        return self._await_slot_change(ls.ls_id, lambda done: self._begin_replacement_unless_replaced(ls, done))

    def _slot_owner(self, ls_id: LanguageServerIdLike) -> SerialExecutor:
        """
        :param ls_id: a language
        :return: the owner thread of the changes of the language's slot, made on the first change; of concurrent first
            changes, the one whose owner a single setdefault keeps makes it, and the others retire theirs
        """
        owner = self._slot_owners.get(ls_id)
        if owner is None:
            candidate = SerialExecutor(f"LanguageServerSlotChanges:{ls_id.get_key()}")
            owner = self._slot_owners.setdefault(ls_id, candidate)
            if owner is not candidate:
                candidate.retire()
            # an owner elected after close took the owners ends here: close marks itself before it takes them
            if self._closed:
                if self._slot_owners.pop(ls_id, None) is owner:
                    owner.retire()
                raise SerialExecutor.Ended("the language server manager is closed")
        return owner

    def _await_slot_change(self, ls_id: LanguageServerIdLike, begin: "Callable[[Future[T]], None]") -> T:
        """
        Submits a change of a language's slot and waits for its outcome. The changes of one slot are begun on the slot's
        owner thread one at a time; the start or stop of a server a change needs runs on a thread of its own, and the
        slot's next change begins once the change has ended (see :meth:`SerialExecutor.hold_while`). The changes of
        other slots wait on none of them.

        :param ls_id: the language whose slot the change changes
        :param begin: begins the change on the slot's owner thread, and sets the outcome it is given once the change has
            ended
        :return: the outcome of the change
        :raises BaseException: what the change raised; :class:`SerialExecutor.Ended` if the manager closed before it began
        """
        done: Future[T] = Future()

        def begin_guarded() -> None:
            try:
                begin(done)
            except BaseException as e:
                if not done.done():
                    done.set_exception(e)

        self._slot_owner(ls_id).post(begin_guarded, on_ended=done.set_exception)
        return done.result()

    def _begin_replacement_unless_replaced(self, ls: SolidLanguageServer, done: "Future[SolidLanguageServer]") -> None:
        """
        Begins the replacement of a server found not running, unless a slot change before this one has put a running
        server in its place; to be run as a slot change.

        :param ls: a server found not running
        :param done: set to the running server put in the place of ``ls`` before, if any; else to the server newly
            started in its place
        """
        current = self._language_servers.get(ls.ls_id)
        if current is not None and current is not ls and current.is_running():
            done.set_result(current)
            return
        log.warning(f"Language server for language {ls.ls_id} is not running; restarting ...")
        self._begin_restart(ls.ls_id, done)

    def _begin_restart(self, ls_id: LanguageServerIdLike, done: "Future[SolidLanguageServer]") -> None:
        """
        Begins the restart of the server of a language; to be run as a slot change. The new server is started on a
        thread of its own and put in the slot once started, if the slot still holds the server the start began from; the
        server that is not kept is stopped on a thread of its own before the outcome is set.

        :param ls_id: the language server identifier
        :param done: set to the newly started server, or to the failure to start it
        """
        if ls_id not in self._language_servers and ls_id not in self._unavailable_languages:
            raise ValueError(f"No language server for language {ls_id.get_key()} is known to this manager; cannot restart")
        started = functools.partial(self._end_start, ls_id, self._language_servers.get(ls_id), done)
        self._slot_owner(ls_id).hold_while(f"StartLS:{ls_id.get_key()}", lambda: self._create_and_start_language_server(ls_id), started)

    def _end_start(
        self, ls_id: LanguageServerIdLike, replaced: SolidLanguageServer | None, done: "Future[SolidLanguageServer]", ls: SolidLanguageServer | None, error: BaseException | None
    ) -> None:
        """
        Ends the start of a restart (see :meth:`_begin_restart`): installs the started server in place of ``replaced``, or
        records the language as unavailable and fails ``done`` with what the start raised. Runs on the slot owner.
        """
        if ls is None:
            self._unavailable_languages[ls_id] = error  # type: ignore[assignment]
            failure = LanguageUnavailableError(
                f"Failed to (re)start language server for {ls_id.get_key()}: {error}",
                language=ls_id,
                cause=error,
                unavailable_languages=dict(self._unavailable_languages),
            )
            failure.__cause__ = error
            done.set_exception(failure)
            return
        try:
            self._install(ls_id, replaced, ls, done)
        except BaseException as e:
            done.set_exception(e)

    def _install(
        self, ls_id: LanguageServerIdLike, expected: SolidLanguageServer | None, started: SolidLanguageServer, done: "Future[SolidLanguageServer]"
    ) -> None:
        """
        Puts a newly started server in the slot of its language if the slot still holds the server its start began
        from, and stops the server not kept (see :meth:`_stop_not_kept`); to be run on the owner thread of slot changes.

        :param expected: the server the slot of language ``ls_id`` held when the start began, or None if it held none
        :param started: the newly started server
        :param done: the outcome of the slot change (see :meth:`_stop_not_kept`)
        """
        if self._language_servers.get(ls_id) is expected:
            self._language_servers[ls_id] = started
            # successful startup clears any prior unavailability for the language
            self._unavailable_languages.pop(ls_id, None)
            self._stop_not_kept(ls_id, started, expected, started, done)
        else:
            self._stop_not_kept(ls_id, started, started, self._language_servers.get(ls_id), done)

    def _stop_not_kept(
        self,
        ls_id: LanguageServerIdLike,
        started: SolidLanguageServer,
        not_kept: SolidLanguageServer | None,
        kept: SolidLanguageServer | None,
        done: "Future[SolidLanguageServer]",
    ) -> None:
        """
        Stops on a thread of its own the server a restart did not keep, and the started one too if the manager has closed;
        run on the slot owner after the slot was written. ``done`` is set to the server the slot holds once the one not kept
        has stopped, or to the failure to keep any; or, once both have stopped, failed with Ended if the manager closed.
        """
        # a close marks itself before it takes the slots, and the slot was written before this read, so a close that took
        # them first is seen; a server the close stops as well is stopped twice, which a stop tolerates
        if self._closed:
            servers = list(dict.fromkeys(server for server in (not_kept, started) if server is not None))
            threading.Thread(target=self._stop_after_close, args=(servers, done), name=f"StopLS:{ls_id.get_key()}", daemon=True).start()
            return
        if not_kept is None:
            done.set_result(started)
            return
        stopped = functools.partial(self._end_stop, ls_id, kept, done)
        self._slot_owner(ls_id).hold_while(f"StopLS:{ls_id.get_key()}", self._stop_of(not_kept, started), lambda _, error: stopped(error))

    def _stop_of(self, not_kept: SolidLanguageServer, started: SolidLanguageServer) -> Callable[[], None]:
        """
        :param not_kept: a server a slot change did not keep
        :param started: the server the slot change started
        :return: the stop of the server not kept: for the server a restart replaced, the save of its caches and then its
            stop (see :meth:`_save_and_stop_replaced`); for the started server, its stop
        """
        return not_kept.stop if not_kept is started else functools.partial(self._save_and_stop_replaced, not_kept)

    @staticmethod
    def _save_and_stop_replaced(replaced: SolidLanguageServer) -> None:
        """
        Saves the caches of a server a restart replaced, which it holds in memory whether or not its process still runs,
        then stops it, now that its replacement holds the slot; a save that raises is logged and does not keep it from
        being stopped. The replacement may have loaded a cache older than the one saved here.

        :param replaced: the replaced server
        """
        try:
            replaced.save_cache()
        except Exception as exception:
            log.error(f"Failed to save the cache of the replaced language server for {replaced.ls_id}: {exception}", exc_info=exception)
        replaced.stop()

    @staticmethod
    def _stop_after_close(servers: list[SolidLanguageServer], done: "Future[SolidLanguageServer]") -> None:
        """
        Stops the servers a slot change ended with once the manager had closed (see :meth:`_install`), then fails ``done``
        with :class:`SerialExecutor.Ended`; a stop that raises is logged and does not keep the next server from being stopped.

        :param servers: the servers to stop
        :param done: the outcome of the slot change
        """
        for server in servers:
            try:
                server.stop()
            except Exception as exception:
                log.error(f"Failed to stop the language server for language {server.ls_id}: {exception}", exc_info=exception)
        done.set_exception(SerialExecutor.Ended("the language server manager is closed"))

    @staticmethod
    def _end_stop(
        ls_id: LanguageServerIdLike, kept: SolidLanguageServer | None, done: "Future[SolidLanguageServer]", error: BaseException | None
    ) -> None:
        """
        Ends the stop of the server not kept (see :meth:`_install`): sets ``done`` to the server the slot holds, or to the
        failure of the stop, or to the failure to keep any if the slot was emptied meanwhile.
        """
        if error is not None:
            done.set_exception(error)
        elif kept is None:
            done.set_exception(LanguageUnavailableError(f"The language server for {ls_id.get_key()} was removed while starting", language=ls_id))
        else:
            done.set_result(kept)

    def _get_suitable_language_server(self, relative_path: str) -> SolidLanguageServer | None:
        """:param relative_path: relative path to a file"""
        for candidate in self._language_servers.values():
            if not candidate.is_ignored_path(relative_path, ignore_unsupported_files=True):
                return candidate
        return None

    def get_unavailability_of_file(self, relative_path: str) -> LanguageUnavailableError | None:
        """
        :param relative_path: relative path to a file
        :return: the error naming the unavailable language whose source file this is, with its startup failure as
            cause, if no running server serves the file; None if the file belongs to no unavailable language or a
            running server serves it
        """
        unavailable = dict(self._unavailable_languages)
        for language, cause in unavailable.items():
            if not language.get_source_fn_matcher().is_relevant_filename(relative_path):
                continue
            if self._get_suitable_language_server(relative_path) is not None:
                return None
            return LanguageUnavailableError(
                f"The language server for {language.get_key()}, the language of {relative_path}, is unavailable: {cause}",
                language=language,
                cause=cause,
                unavailable_languages=unavailable,
            )
        return None

    def get_language_server(self, relative_path: str) -> SolidLanguageServer:
        """
        :param relative_path: relative path to a file
        :return: the running server suitable for the file, or the default server if none is
        :raises LanguageUnavailableError: if the file is a source file of a language whose server is unavailable and
            no running server serves it, or if no server is running at all
        """
        ls: SolidLanguageServer | None = None
        if len(self._language_servers) > 1:
            if os.path.isdir(relative_path):
                raise ValueError(f"Expected a file path, but got a directory: {relative_path}")
            ls = self._get_suitable_language_server(relative_path)
        if ls is None:
            unavailability = self.get_unavailability_of_file(relative_path)
            if unavailability is not None:
                raise unavailability
            ls = self._default_language_server
        return self._ensure_functional_ls(ls)

    def _create_and_start_language_server(self, ls_id: LanguageServerIdLike) -> SolidLanguageServer:
        """
        :param ls_id: the language server id
        :return: a newly created and started server for the language; the manager does not hold it yet
        """
        if self._language_server_factory is None:
            raise ValueError(f"No language server factory available to create language server for {ls_id}")
        language_server = self._language_server_factory.create_language_server(ls_id)
        try:
            language_server.start()
        except BaseException:
            # stop a server whose start failed, so a partly started process is not left running
            language_server.stop()
            raise
        return language_server

    def restart_language_server(self, ls_id: LanguageServerIdLike) -> SolidLanguageServer:
        """
        Forces recreation and restart of the language server for the given language. Works for
        languages that are currently running (their LS is assumed to be no longer functional) as
        well as for languages that were recorded as unavailable after a failed startup. The server
        the restart replaces is stopped once its replacement is in place.

        :param ls_id: the language server identifier
        :return: the newly created language server
        :raises LanguageUnavailableError: if creation/startup fails; the language remains recorded
            as unavailable with the new failure cause
        :raises ValueError: if the language was never requested for this manager
        """
        return self._await_slot_change(ls_id, lambda done: self._begin_restart(ls_id, done))

    def add_language_server(self, ls_id: LanguageServerIdLike) -> SolidLanguageServer:
        """
        Dynamically adds a new language server for the given language.

        :param ls_id: the language server to add
        :return: the newly created language server
        :raises ValueError: if the manager already holds a server for the language
        """
        return self._await_slot_change(ls_id, lambda done: self._begin_addition(ls_id, done))

    def _begin_addition(self, ls_id: LanguageServerIdLike, done: "Future[SolidLanguageServer]") -> None:
        """
        Begins the addition of a server for a language; to be run as a slot change. The server is started on a thread of
        its own and put in the slot once started, if the slot is still empty.

        :param ls_id: the language server to add
        :param done: set to the newly started server, or to the failure to start it
        """
        if ls_id in self._language_servers:
            raise ValueError(f"Language server {ls_id.get_key()} already present")

        def started(ls: SolidLanguageServer | None, error: BaseException | None) -> None:
            if ls is None:
                done.set_exception(error)  # type: ignore[arg-type]
                return
            try:
                self._install(ls_id, None, ls, done)
            except BaseException as e:
                done.set_exception(e)

        self._slot_owner(ls_id).hold_while(f"StartLS:{ls_id.get_key()}", lambda: self._create_and_start_language_server(ls_id), started)

    def remove_language_server(self, ls_id: LanguageServerIdLike, save_cache: bool = False) -> None:
        """
        Removes the language server for the given language, stopping it if it is running.

        :param ls_id: the language
        """
        self._await_slot_change(ls_id, lambda done: self._begin_removal(ls_id, save_cache, done))

    def _begin_removal(self, ls_id: LanguageServerIdLike, save_cache: bool, done: "Future[None]") -> None:
        """
        Begins the removal of the server of a language; to be run as a slot change. The server leaves the slot at once and
        is stopped on a thread of its own.

        :param ls_id: the language
        :param save_cache: whether to save the cache of the server before stopping it
        :param done: set once the server has stopped, or to the failure to stop it
        """
        if ls_id not in self._language_servers:
            raise ValueError(f"No language server for language {ls_id.get_key()} present; cannot remove")
        ls = self._language_servers.pop(ls_id)

        def stopped(result: None, error: BaseException | None) -> None:
            if error is not None:
                done.set_exception(error)
            else:
                done.set_result(None)

        self._slot_owner(ls_id).hold_while(
            f"StopLS:{ls_id.get_key()}", lambda: self._stop_language_server(ls, save_cache=save_cache), stopped
        )

    def get_active_language_server_ids(self) -> list[LanguageServerIdLike]:
        """
        Returns the list of languages for which language servers are currently managed.

        :return: list of languages
        """
        return list(self._language_servers.keys())

    def get_unavailable_languages(self) -> dict[LanguageServerIdLike, BaseException]:
        """
        :return: a copy of the languages whose servers are currently not running, mapped to the
            exception captured when their startup (or last restart attempt) failed
        """
        return dict(self._unavailable_languages)

    def is_language_available(self, language: LanguageServerIdLike) -> bool:
        """
        :param language: the language
        :return: ``True`` if the manager has a running server for this language; ``False`` if the
            language was requested but failed to start or was never requested at all
        """
        return language in self._language_servers

    @staticmethod
    def _stop_language_server(ls: SolidLanguageServer, save_cache: bool = False, timeout: float = 2.0) -> None:
        # a server whose process has ended still holds its caches in memory, so it is saved and stopped all the same; a
        # save that raises does not keep it from being stopped
        try:
            if save_cache:
                ls.save_cache()
        finally:
            log.info(f"Stopping language server for language {ls.ls_id} ...")
            ls.stop(shutdown_timeout=timeout)

    def iter_language_servers(self) -> Iterator[SolidLanguageServer]:
        for ls in list(self._language_servers.values()):
            yield self._ensure_functional_ls(ls)

    def stop_all(self, save_cache: bool = False, timeout: float = 2.0, stop_file_change_watch: bool = True) -> None:
        """
        Stops every managed language server, running or not (releasing what is left of one that is not), and starts
        none. A failed stop or cache save keeps no other server from being stopped; the first failed stop, else the
        first failed save, is raised once every stop has been attempted. The watch for file changes, unless kept, is
        stopped first.

        :param save_cache: whether to save the cache of each server, running or not, before stopping it
        :param timeout: timeout for shutdown of each language server
        :param stop_file_change_watch: whether to stop the watch as well; False keeps it for servers started again
        """
        if stop_file_change_watch and self._file_change_notifier is not None:
            self._file_change_notifier.stop()

        # each server's save and stop are attempted whatever an earlier one raised
        save_failures: list[Exception | None] = []
        stop_failures: list[Exception | None] = []
        for ls in list(self._language_servers.values()):
            save_failures.append(self._save_cache_reporting_failure(ls) if save_cache else None)
            stop_failures.append(self._stop_reporting_failure(ls, timeout))
        # a failed stop is reported in preference to a failed cache save
        failure = next((f for f in stop_failures + save_failures if f is not None), None)
        if failure is not None:
            raise failure

    def close(self, save_cache: bool = False, timeout: float = 2.0) -> None:
        """
        Ends the manager, for a caller that discards it: stops every server and the watch for file changes (see
        :meth:`stop_all`), then ends the owner of each slot's changes, after the work submitted to it before. A slot
        change racing the close fails with :class:`SerialExecutor.Ended`. A manager whose servers are stopped to be used
        again is stopped with :meth:`stop_all` instead. A second close stops nothing again.

        :param save_cache: whether to save the cache of each running server before stopping it
        :param timeout: timeout for shutdown of each language server
        """
        if self._closed:
            return
        self._closed = True
        try:
            self.stop_all(save_cache=save_cache, timeout=timeout)
        finally:
            for ls_id in list(self._slot_owners):
                owner = self._slot_owners.pop(ls_id, None)
                if owner is not None:
                    owner.retire()

    @staticmethod
    def _save_cache_reporting_failure(ls: SolidLanguageServer) -> Exception | None:
        """
        :return: the exception the save of the server's cache raised, if any; a crashed server's cache is still held in
            memory and is saved as well
        """
        try:
            ls.save_cache()
        except Exception as exception:
            log.error(f"Failed to save the cache of the language server for language {ls.ls_id}: {exception}", exc_info=exception)
            return exception
        return None

    @staticmethod
    def _stop_reporting_failure(ls: SolidLanguageServer, timeout: float) -> Exception | None:
        """
        :return: the exception the server's stop raised, if any
        """
        try:
            log.info(f"Stopping language server for language {ls.ls_id} ...")
            ls.stop(shutdown_timeout=timeout)
        except Exception as exception:
            log.error(f"Failed to stop the language server for language {ls.ls_id}: {exception}", exc_info=exception)
            return exception
        return None

    def save_all_caches(self) -> None:
        """
        Saves the caches of all running managed language servers, and starts none.
        """
        for ls in list(self._language_servers.values()):
            if ls.is_running():
                ls.save_cache()

    def has_suitable_ls_for_file(self, relative_file_path: str) -> bool:
        return self._get_suitable_language_server(relative_file_path) is not None

    def sync_file_system_changes(self) -> int:
        """
        Notifies the language servers of the changes to source files on disk since the last call (particularly changes
        that happened outside of Serena's own file tools, which are not covered by the notifications sent by those
        tools/CodeEditor).

        :return: the number of individual file change events sent (0 if nothing changed).
        """
        if self._file_change_notifier is None:
            return 0
        num_changes = self._file_change_notifier.sync()
        log.info(f"{num_changes} file change events sent to language servers.")
        return num_changes

    def add_file_change_listener(self, listener: "FileChangeRecordListener") -> None:
        """
        Registers a listener to every change to a source file on disk recorded from now on (none without a project).
        """
        if self._file_change_notifier is not None:
            self._file_change_notifier.add_listener(listener)


@dataclass(frozen=True)
class FileChangeEventsLost:
    """
    The file-system watch's reports that the kernel lost events of the watched tree (e.g. at an inotify queue
    overflow), each answered by one rescan of the project's source files.
    """

    count: int
    """
    the number of reports
    """
    last_time: float
    """
    the time of the last report, in seconds since the epoch
    """

    def to_json_dict(self) -> dict[str, Any]:
        """
        :return: the reports as a JSON object: the count and the last report's time in ISO 8601 (UTC)
        """
        return {"count": self.count, "last_time": datetime.fromtimestamp(self.last_time, tz=UTC).isoformat()}


class FileChangeRecordListener(ABC):
    """
    A listener to the changes a :class:`LanguageServerFileChangeNotifier` records, called on the notifier's owner thread.
    """

    @abstractmethod
    def on_change_recorded(self, rel_path: str, change: FileChangeType) -> None:
        """
        :param rel_path: the path of the changed file, relative to the root of the watched tree
        :param change: the change as recorded
        """


class LanguageServerFileChangeNotifier:
    """
    Records the changes to a project's source files that the kernel reports (FSEvents on macOS, inotify on Linux) and
    notifies the project's language servers of the recorded changes on request.

    Serena's own file and symbol tools notify the language server inline (via didOpen/didChange/didClose) when they edit
    a file, but edits made through any other channel (another editor, a second agent, a git checkout, a build step) are
    otherwise invisible to a warm language server, causing symbolic queries to answer from a stale index.

    A change is recorded only for a file that :meth:`Project.gather_source_files` would include. The recorded changes
    are held by a single owner thread, which every other thread reaches through its inbox. A request is handed the
    changes recorded so far, which it sends; a change the watch has not reported yet goes to a later request.
    """

    _START_MARKER_PREFIX = ".serena-ls-watch-start-"

    @dataclass(frozen=True)
    class _SyncRequest:
        """
        A request for the changes recorded so far.
        """

        reply: "queue.SimpleQueue[list[tuple[str, FileChangeType]]]"
        """
        the queue that receives the changes
        """

    @dataclass(frozen=True)
    class _AddListener:
        """
        A request to register a listener.
        """

        listener: "FileChangeRecordListener"

    class _Stop:
        """
        The inbox item that ends the owner thread.
        """

    class _PendingChanges:
        """
        The changes recorded since the last request, one per path, in the order the paths first changed.

        Successive changes to one path coalesce into the change between the path's state at the last request and its
        current state.
        """

        def __init__(self) -> None:
            self._changes: dict[str, FileChangeType] = {}

        def record(self, rel_path: str, change: FileChangeType) -> None:
            previous = self._changes.get(rel_path)
            if previous is None:
                self._changes[rel_path] = change
            elif previous == FileChangeType.Created:
                if change == FileChangeType.Deleted:
                    del self._changes[rel_path]
            elif previous == FileChangeType.Deleted:
                # the path exists again, whether its reappearance is reported as a creation or a modification
                if change != FileChangeType.Deleted:
                    self._changes[rel_path] = FileChangeType.Changed
            elif change == FileChangeType.Deleted:
                self._changes[rel_path] = FileChangeType.Deleted

        def take(self) -> list[tuple[str, FileChangeType]]:
            """
            :return: the recorded changes, which are no longer recorded afterwards
            """
            changes = list(self._changes.items())
            self._changes = {}
            return changes

    class _KnownFiles:
        """
        The project's source files, as a tree of directories: enumerated once when the watch starts and kept up to date
        from the watch's events.
        """

        class _Directory:
            """
            A directory of the tree: the names of its known files and its subdirectories by name.
            """

            def __init__(self) -> None:
                self.names: set[str] = set()
                self.subdirs: dict[str, "LanguageServerFileChangeNotifier._KnownFiles._Directory"] = {}

            def files(self, rel_dir: str) -> Iterator[str]:
                """
                :return: the paths of the known files in this directory and below, given the directory's own path
                """
                yield from (os.path.join(rel_dir, name) for name in self.names)
                for name, subdir in self.subdirs.items():
                    yield from subdir.files(os.path.join(rel_dir, name))

        def __init__(self) -> None:
            self._root = self._Directory()

        def _directory(self, rel_dir: str, create: bool = False) -> "_Directory | None":
            """
            :return: the directory at the given path, created with its ancestors if requested; None if it is not known
            """
            directory = self._root
            for part in Path(rel_dir).parts:
                child = directory.subdirs.get(part)
                if child is None:
                    if not create:
                        return None
                    child = directory.subdirs[part] = self._Directory()
                directory = child
            return directory

        def __contains__(self, rel_path: str) -> bool:
            directory = self._directory(os.path.dirname(rel_path))
            return directory is not None and os.path.basename(rel_path) in directory.names

        def __iter__(self) -> Iterator[str]:
            return self._root.files("")

        def add(self, rel_path: str) -> None:
            directory = self._directory(os.path.dirname(rel_path), create=True)
            assert directory is not None
            directory.names.add(os.path.basename(rel_path))

        def discard(self, rel_path: str) -> None:
            directory = self._directory(os.path.dirname(rel_path))
            if directory is not None:
                directory.names.discard(os.path.basename(rel_path))

        def remove_tree(self, rel_dir: str) -> list[str]:
            """
            :return: the files under the given directory, which are no longer known afterwards
            """
            parent = self._directory(os.path.dirname(rel_dir))
            removed = parent.subdirs.pop(os.path.basename(rel_dir), None) if parent is not None else None
            return list(removed.files(rel_dir)) if removed is not None else []

    class _EventForwarder(FileSystemEventHandler):
        """
        Forwards every event of the file-system watch to the owner thread's inbox.
        """

        def __init__(self, inbox: "queue.SimpleQueue[object]") -> None:
            self._inbox = inbox

        def on_any_event(self, event: FileSystemEvent) -> None:
            self._inbox.put(event)

    def __init__(self, project: "Project", language_server_manager: LanguageServerManager) -> None:
        self._project = project
        self._language_server_manager = language_server_manager
        self._watched_root = os.path.realpath(project.project_root)
        self._marker_dir = self._choose_marker_dir()
        self._stopped = False

        # state owned by the owner thread
        self._pending = self._PendingChanges()
        self._known_files = self._KnownFiles()
        self._known_files_complete = True
        self._listeners: list[FileChangeRecordListener] = []

        # written by the owner thread only, read by any thread
        self._events_lost: FileChangeEventsLost | None = None

        # the watch, which fills the inbox, and the owner thread, which enumerates the known files before reading it
        self._inbox: queue.SimpleQueue[object] = queue.SimpleQueue()
        self._observer = self._create_observer()
        self._observer.daemon = True
        self._observer.schedule(self._EventForwarder(self._inbox), self._watched_root, recursive=True)
        self._watch_start_time = self._read_file_system_time()
        self._owner = threading.Thread(target=self._run_owner, name="ls-file-change-notifier", daemon=True)
        self._start_threads()

    def _start_threads(self) -> None:
        """
        Starts the watch and then the owner thread; if the owner thread fails to start, the watch is stopped again
        before the failure is raised, so that no event is put into an inbox no thread reads.
        """
        self._observer.start()
        try:
            self._owner.start()
        except BaseException:
            self._observer.stop()
            self._observer.join()
            raise

    @staticmethod
    def _create_observer() -> BaseObserver:
        """
        :return: the observer of the kernel's file-system events; on macOS, one whose FSEvents stream delivers each event
            without waiting to coalesce it with later ones, so that a change is recorded as soon as it is reported
        """
        if sys.platform == "darwin":
            from watchdog.observers.fsevents import FSEventsObserver

            return FSEventsObserver(latency=0.0)
        return Observer()

    def _choose_marker_dir(self) -> str:
        """
        :return: the project's data folder if it lies inside the watched tree, else the root of the watched tree
        """
        data_folder = os.path.realpath(self._project.path_to_serena_data_folder())
        if os.path.isdir(data_folder) and self._relative_to_root(data_folder) is not None:
            return data_folder
        return self._watched_root

    def _read_file_system_time(self) -> float:
        """
        :return: the time the file system stamps on a file created now, from the clock it stamps files with (which can
            lag the system clock); read from the temporary directory's file system if the marker directory is not
            writable
        """
        try:
            return self._stamp_marker(self._marker_dir)
        except OSError as e:
            log.warning(f"Cannot mark the watch's start in {self._marker_dir}; marking it in the temporary directory", exc_info=e)
            return self._stamp_marker(tempfile.gettempdir())

    def _stamp_marker(self, directory: str) -> float:
        """
        :return: the ctime of a marker file created in the given directory, which is removed again
        """
        marker_path = os.path.join(directory, self._START_MARKER_PREFIX + uuid.uuid4().hex)
        os.close(os.open(marker_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        try:
            return os.stat(marker_path).st_ctime
        finally:
            os.remove(marker_path)

    def _relative_to_root(self, abs_path: str) -> str | None:
        """
        :return: the path relative to the root of the watched tree, or None if it lies outside of it
        """
        rel_path = os.path.relpath(abs_path, self._watched_root)
        if rel_path == os.pardir or rel_path.startswith(os.pardir + os.sep):
            return None
        return rel_path

    def sync(self) -> int:
        """
        Notifies every language server managed for this project, via the LSP ``workspace/didChangeWatchedFiles``
        notification, of the changes on disk recorded since the last call. A change the watch has not reported yet goes
        to a later call.

        :return: the number of change events the language servers were notified of, counting a notification that failed
            (0 if nothing changed or once the notifier is stopped)
        """
        if self._stopped:
            return 0
        reply: queue.SimpleQueue[list[tuple[str, FileChangeType]]] = queue.SimpleQueue()
        self._inbox.put(self._SyncRequest(reply))
        if self._stopped:
            self._owner.join()
            self._release_queued_requests()
        return self._notify(reply.get())

    def add_listener(self, listener: FileChangeRecordListener) -> None:
        """
        Registers a listener to every change recorded from now on.
        """
        self._inbox.put(self._AddListener(listener))

    def stop(self) -> None:
        """
        Ends the file-system watch; every later request sends nothing.
        """
        if self._stopped:
            return
        self._stopped = True
        self._observer.stop()
        self._observer.join()
        self._inbox.put(self._Stop())
        self._owner.join()

    def _run_owner(self) -> None:
        try:
            self._enumerate_known_files()
        except Exception as e:
            # the owner still serves requests, delivering every change to an existing file as Changed, which a deletion
            # before the next sync does not cancel
            self._known_files_complete = False
            log.error(f"Failed to enumerate the source files of {self._watched_root}", exc_info=e)
        while True:
            item = self._inbox.get()
            if isinstance(item, self._Stop):
                self._release_queued_requests()
                return
            try:
                if isinstance(item, self._SyncRequest):
                    item.reply.put(self._pending.take())
                elif isinstance(item, self._AddListener):
                    self._listeners.append(item.listener)
                elif isinstance(item, FileSystemEvent):
                    self._on_event(item)
            except Exception as e:
                log.error(f"Failed to process {item!r} from the file-system watch of {self._watched_root}", exc_info=e)

    def _enumerate_known_files(self) -> None:
        """
        Enumerates the project's source files into the known files, leaving out a file whose creation time shows it was
        created after the watch started, which the watch reports. A file that cannot be shown to have been created after
        the watch started is known, so that its deletion is delivered: one gone before its creation time is read, one
        created in the clock tick in which the watch started, and every file on a file system that records no creation
        time.
        """
        for source_file in self._project.gather_source_files():
            try:
                stat = os.lstat(os.path.join(self._watched_root, source_file.rel_path))
            except OSError:
                self._known_files.add(source_file.rel_path)
                continue
            if getattr(stat, "st_birthtime", self._watch_start_time) <= self._watch_start_time:
                self._known_files.add(source_file.rel_path)

    def _release_queued_requests(self) -> None:
        """
        Answers every request left in the inbox with no changes; called by the owner thread as it ends, and by a sync
        that finds the notifier stopped once the owner thread has ended.
        """
        while True:
            try:
                item = self._inbox.get_nowait()
            except queue.Empty:
                return
            if isinstance(item, self._SyncRequest):
                item.reply.put([])

    def events_lost(self) -> "FileChangeEventsLost | None":
        """
        :return: the watch's reports of lost events so far, or None if it reported none
        """
        return self._events_lost

    def _on_event(self, event: FileSystemEvent) -> None:
        if event.event_type == EVENT_TYPE_EVENTS_LOST:
            self._on_events_lost()
            return
        src_path = os.fsdecode(event.src_path)
        if os.path.dirname(src_path) == self._marker_dir and os.path.basename(src_path).startswith(self._START_MARKER_PREFIX):
            return
        if event.is_directory:
            self._on_directory_event(event, src_path)
        else:
            self._on_file_event(event, src_path)

    def _on_events_lost(self) -> None:
        """
        Catches up with the changes whose events the kernel reports lost, by rescanning the project's source files
        once: a known file that is gone is recorded as Deleted, and a present file as
        :meth:`_change_since_watch_start` determines, so that a known file changed since the watch started is
        recorded as Changed (a change that cannot be ruled out rather than one missed).
        """
        count = 1 if self._events_lost is None else self._events_lost.count + 1
        self._events_lost = FileChangeEventsLost(count=count, last_time=time.time())
        log.warning(f"The file-system watch of {self._watched_root} lost events (report {count}); rescanning its source files")
        present = {source_file.rel_path for source_file in self._project.gather_source_files()}
        for rel_path in [known for known in self._known_files if known not in present]:
            self._known_files.discard(rel_path)
            self._publish(rel_path, FileChangeType.Deleted)
        for rel_path in sorted(present):
            change = self._change_since_watch_start(os.path.join(self._watched_root, rel_path))
            if change is not None:
                self._known_files.add(rel_path)
                self._publish(rel_path, change)

    def _on_directory_event(self, event: FileSystemEvent, src_path: str) -> None:
        # a removed or moved directory's known files are gone from its path; watchdog reports the files of a directory
        # moved within the tree as moved on their own, unless the directory is gone again before it lists them
        rel_dir = self._relative_to_root(src_path)
        if rel_dir is not None and event.event_type in (EVENT_TYPE_DELETED, EVENT_TYPE_MOVED):
            for rel_path in self._known_files.remove_tree(rel_dir):
                self._publish(rel_path, FileChangeType.Deleted)

    def _on_file_event(self, event: FileSystemEvent, src_path: str) -> None:
        if event.event_type in (EVENT_TYPE_CREATED, EVENT_TYPE_MODIFIED):
            change = self._change_since_watch_start(src_path)
            if change is not None:
                self._record(src_path, change)
        elif event.event_type == EVENT_TYPE_DELETED:
            self._record(src_path, FileChangeType.Deleted)
        elif event.event_type == EVENT_TYPE_MOVED:
            self._record(src_path, FileChangeType.Deleted)
            # a file moved over a known one, e.g. by an editor's atomic save, replaces its content
            dest_path = os.fsdecode(event.dest_path)
            dest_rel_path = self._relative_to_root(dest_path)
            known = dest_rel_path is not None and dest_rel_path in self._known_files
            self._record(dest_path, FileChangeType.Changed if known else FileChangeType.Created)

    def _change_since_watch_start(self, abs_path: str) -> FileChangeType | None:
        """
        Determines the change a reported creation or modification of a file made since the watch started. FSEvents
        carries a file's changes from shortly before the watch started into its first event after; watchdog reports the
        creation of a file that reuses an inode it saw as a modification only, and a file in a new directory as created twice.

        :param abs_path: the absolute path of the file
        :return: Created for an unknown file, which appeared after the enumeration, created or moved in with any ctime,
            whether or not it is gone again (Changed if the enumeration failed); None for a known file that is gone (a
            creation reported with its deletion is from before the watch started) or whose inode has not changed since
            the watch started; else Changed
        """
        rel_path = self._relative_to_root(abs_path)
        if rel_path is None or rel_path not in self._known_files:
            return FileChangeType.Created if self._known_files_complete else FileChangeType.Changed
        try:
            stat = os.lstat(abs_path)
        except FileNotFoundError:
            return None
        if stat.st_ctime < self._watch_start_time:
            return None
        return FileChangeType.Changed

    def _record(self, abs_path: str, change: FileChangeType) -> None:
        rel_path = self._relative_to_root(abs_path)
        # the link rule applies to a path that still exists: a gone path is no link
        if rel_path is None or not self._project.includes_source_file(rel_path, is_link=os.path.islink(abs_path)):
            return
        if change == FileChangeType.Deleted:
            self._known_files.discard(rel_path)
        else:
            self._known_files.add(rel_path)
        self._publish(rel_path, change)

    def _publish(self, rel_path: str, change: FileChangeType) -> None:
        """
        Records the change and tells every listener of it.
        """
        self._pending.record(rel_path, change)
        for listener in self._listeners:
            # a failing listener keeps neither the other listeners nor the changes recorded after this one from happening
            try:
                listener.on_change_recorded(rel_path, change)
            except Exception as e:
                log.error(f"File change listener {listener!r} failed on {change.name} of {rel_path}", exc_info=e)

    def _notify(self, events: list[tuple[str, FileChangeType]]) -> int:
        """
        Notifies every language server managed for this project of the given changes, and has each forget what it saved
        of the deleted files.

        :return: the number of change events notified, counting a notification that failed, which is logged
        """
        if not events:
            return 0
        changes: list[FileEvent] = [
            {"uri": Path(self._watched_root, rel_path).as_uri(), "type": change_type} for rel_path, change_type in events
        ]
        params: DidChangeWatchedFilesParams = {"changes": changes}
        created_paths = [rel_path for rel_path, change_type in events if change_type == FileChangeType.Created]
        deleted_paths = [rel_path for rel_path, change_type in events if change_type == FileChangeType.Deleted]
        for ls in self._language_server_manager.iter_language_servers():
            try:
                ls.server.notify.did_change_watched_files(params)
            except Exception as e:
                log.error("Failed to notify language server of watched file changes", exc_info=e)
            ls.forget_files(deleted_paths)
            self._refresh_created_files(ls, created_paths)
        return len(events)

    @staticmethod
    def _refresh_created_files(ls: SolidLanguageServer, created_paths: list[str]) -> None:
        """
        Makes the language server parse the given created files: a didChangeWatchedFiles(Created) notification alone is
        not enough for every backend (observed with pyright) to fold a brand-new file into its cross-file reference
        graph, while an open/close cycle forces the parse+bind that Serena's own file tools trigger.
        """
        # the project's ignore rules were applied when the changes were recorded; only the open/close cycle below reads
        # the created files
        relevant_created_paths = [p for p in created_paths if not ls.is_ignored_classified_path(p, is_file=True, is_dir=False)]
        if relevant_created_paths:
            try:
                ls.notify_files_created(relevant_created_paths)
            except Exception as e:
                log.error("Failed to notify language server of newly created files", exc_info=e)
        for rel_path in relevant_created_paths:
            try:
                with ls.open_file(rel_path):
                    pass
            except Exception as e:
                log.error(f"Failed to refresh newly created file {rel_path!r} in language server", exc_info=e)

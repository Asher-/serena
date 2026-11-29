# SPDX-License-Identifier: GPL-3.0-or-later

import functools
import logging
import os.path
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from pathlib import Path
from typing import TYPE_CHECKING, TypeVar

from pathspec import PathSpec
from sensai.util.logging import LogTime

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
        self._file_change_notifier = LanguageServerFileChangeNotifier(project, self) if project is not None else None
        self._unavailable_languages: dict[LanguageServerIdLike, BaseException] = dict(unavailable_languages or {})
        self._slot_owners: dict[LanguageServerIdLike, SerialExecutor] = {}
        """the owner thread of each language's slot changes (see :meth:`_slot_owner`)"""
        self._closed = False
        """whether :meth:`close` has begun; set once, before it takes the slot owners"""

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

    def stop_all(self, save_cache: bool = False, timeout: float = 2.0) -> None:
        """
        Stops every managed language server, running or not, and starts none: a server that is not running is
        stopped as well, so whatever of it is left is released. A stop that raises does not keep the servers after it
        from being stopped; the first such exception is raised once every server's stop has been attempted. A cache
        save that raises does not keep its server from being stopped; when no stop raised, the first such exception
        is raised instead.

        :param save_cache: whether to save the cache of each server, running or not (a crashed server's cache is still
            held in memory), before stopping it
        :param timeout: timeout for shutdown of each language server
        """
        save_failure: Exception | None = None
        stop_failure: Exception | None = None
        for ls in list(self._language_servers.values()):
            if save_cache:
                try:
                    ls.save_cache()
                except Exception as exception:
                    log.error(f"Failed to save the cache of the language server for language {ls.ls_id}: {exception}", exc_info=exception)
                    if save_failure is None:
                        save_failure = exception
            try:
                log.info(f"Stopping language server for language {ls.ls_id} ...")
                ls.stop(shutdown_timeout=timeout)
            except Exception as exception:
                log.error(f"Failed to stop the language server for language {ls.ls_id}: {exception}", exc_info=exception)
                if stop_failure is None:
                    stop_failure = exception

        # a failed stop is reported in preference to a failed cache save
        failure = stop_failure if stop_failure is not None else save_failure
        if failure is not None:
            raise failure

    def close(self, save_cache: bool = False, timeout: float = 2.0) -> None:
        """
        Ends the manager, for a caller that discards it: stops every server (see :meth:`stop_all`), then ends the owner of
        each slot's changes and the owner of the file-change baseline, each after the work submitted to it before. A slot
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
            if self._file_change_notifier is not None:
                self._file_change_notifier.close()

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
        Polls the file system for changes to source files and notifies the language servers of any changes
        (particularly changes that happened outside of Serena's own file tools, which are not covered by
        the notifications sent by those tools/CodeEditor).

        :return: the number of individual file change events detected (0 if nothing changed).
        """
        log.info("Polling file system for changes to source files ...")
        if self._file_change_notifier is None:
            return 0
        num_changes = self._file_change_notifier.poll_and_notify()
        log.info(f"File system polling complete; {num_changes} change events sent to language servers.")
        return num_changes


class LanguageServerFileChangeNotifier:
    """
    Detects changes to source files on disk and notifies language servers of those changes.
    """

    def __init__(self, project: "Project", language_server_manager: LanguageServerManager, initial_poll: bool = True) -> None:
        self._project = project
        self._language_server_manager = language_server_manager
        self._freshness_last_seen_mtimes: dict[str, float] | None = None
        self._baseline_exchanges = SerialExecutor("FileChangeBaselineExchanges", starts_on_first_work=True)

        if initial_poll:
            # the baseline of the first poll, set directly, since no other thread can reach the notifier yet
            with LogTime("Initialising file change notifier (polling for baseline)"):
                self._freshness_last_seen_mtimes = self._current_mtimes()

    def close(self) -> None:
        """
        Ends the owner of the baseline exchanges, after the exchanges submitted before; a poll racing the close fails with
        :class:`SerialExecutor.Ended`. Called by :meth:`LanguageServerManager.close`.
        """
        self._baseline_exchanges.retire()

    def _current_mtimes(self) -> dict[str, float]:
        """
        :return: the modification times of the source files the project tracks (see :meth:`Project.gather_source_files`),
            by relative path; a file that cannot be stat'ed is left out
        """
        current: dict[str, float] = {}
        for source_file in self._project.gather_source_files():
            try:
                stat = source_file.dir_entry.stat()
                current[source_file.rel_path] = stat.st_mtime
            except OSError:
                continue
        return current

    def _exchange_baseline(self, current: dict[str, float]) -> list[tuple[str, FileChangeType]]:
        """
        Makes the given modification times the baseline of the next comparison; to be run as a baseline exchange.

        :param current: the modification times of the tracked source files, by relative path
        :return: the events (created, changed, deleted) that lead from the previous baseline to ``current``; none if
            there was no previous baseline
        """
        previous = self._freshness_last_seen_mtimes
        self._freshness_last_seen_mtimes = current
        if previous is None:
            return []

        # the individual events (created, changed, deleted)
        events: list[tuple[str, FileChangeType]] = []
        for rel_path, mtime in current.items():
            prev_mtime = previous.get(rel_path)
            if prev_mtime is None:
                events.append((rel_path, FileChangeType.Created))
            elif mtime > prev_mtime:
                events.append((rel_path, FileChangeType.Changed))
        events.extend((rel_path, FileChangeType.Deleted) for rel_path in previous if rel_path not in current)
        return events

    def poll_and_notify(self) -> int:
        """
        Detects source files that were changed, created or deleted on disk since the last call
        and notifies every language server managed for this project via the LSP
        ``workspace/didChangeWatchedFiles`` notification.

        This exists because Serena's own file and symbol tools notify the language server inline
        (via didOpen/didChange/didClose) when they edit a file, but edits made through any other
        channel (another editor, a second agent, a git checkout, a build step) are otherwise
        invisible to a warm language server, causing symbolic queries to answer from a stale index.

        The set of files considered is exactly the set Serena itself tracks (see
        :meth:`gather_source_files`), so no separate file-discovery logic has to be kept in sync.
        The dominant cost is the directory walk plus one ``os.stat`` per tracked file; this is
        intended to be called before symbolic tool invocations rather than on a timer.

        :return: the number of change events sent (0 if nothing changed, if no language server is
            running yet, or on the first call, which only establishes the baseline).
        """
        current = self._current_mtimes()

        # only the comparison with the baseline is serialised; the filesystem walk above and the LSP notifications
        # below stay outside it so concurrent callers do not serialize on I/O
        events = self._baseline_exchanges.run(lambda: self._exchange_baseline(current))
        if not events:
            return 0

        # create the change didChangeWatchedFiles notification
        changes: list[FileEvent] = [
            {"uri": Path(self._project.project_root, rel_path).resolve().as_uri(), "type": change_type} for rel_path, change_type in events
        ]
        params: DidChangeWatchedFilesParams = {"changes": changes}
        created_paths = [rel_path for rel_path, change_type in events if change_type == FileChangeType.Created]

        for ls in self._language_server_manager.iter_language_servers():
            # send the didChangeWatchedFiles notification to the language server
            try:
                ls.server.notify.did_change_watched_files(params)
            except Exception as e:
                log.error("Failed to notify language server of watched file changes", exc_info=e)

            # A didChangeWatchedFiles(Created) notification alone is not enough for every backend
            # (observed with pyright) to fold a brand-new file into its cross-file reference graph;
            # an open/close cycle forces the parse+bind that Serena's own file tools trigger via
            # SolidLanguageServer.open_file().
            relevant_created_paths = [
                rel_path for rel_path in created_paths if not ls.is_ignored_path(rel_path, ignore_unsupported_files=True)
            ]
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

        return len(events)

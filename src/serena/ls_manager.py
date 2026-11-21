# SPDX-License-Identifier: GPL-3.0-or-later

import contextvars
import logging
import os.path
import queue
import threading
import weakref
from collections import deque
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from pathlib import Path
from typing import TYPE_CHECKING, TypeVar

from sensai.util.logging import LogTime

from serena.config.serena_config import ProjectConfig, SerenaPaths
from solidlsp import SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig, LanguageServerIdLike
from solidlsp.lsp_protocol_handler.lsp_types import DidChangeWatchedFilesParams, FileChangeType, FileEvent
from solidlsp.settings import SolidLSPSettings
from solidlsp.util.descriptor_exhaustion import DescriptorExhaustion

if TYPE_CHECKING:
    from .project import Project

log = logging.getLogger(__name__)

T = TypeVar("T")


class SerialExecutor:
    """
    A single owner thread that runs submitted work one piece at a time, in submission order. Work submitted from the
    owner thread itself runs at once, so a piece of work may submit further work without waiting on itself. A piece of
    work whose end lies on another thread holds back the work submitted after it until that thread resumes the executor
    (see :meth:`hold`), so the owner thread never waits on it. The owner thread ends once the executor has been
    garbage-collected.
    """

    class _Resumption:
        """
        The end of a hold (see :meth:`SerialExecutor.hold`), with the work that ends it.
        """

        def __init__(self, continuation: Callable[[], None]) -> None:
            """
            :param continuation: the work that ends the hold; it runs before any of the work held back
            """
            self.continuation = continuation

    class _Holding:
        """
        Whether the owner thread holds back the work submitted to it, and the work it holds back; touched by the owner
        thread alone.
        """

        def __init__(self) -> None:
            self.held = False
            self.backlog: deque[Callable[[], None]] = deque()

    def __init__(self, name: str) -> None:
        """
        :param name: the name of the owner thread
        """
        self._queue: queue.SimpleQueue[Callable[[], None] | SerialExecutor._Resumption | None] = queue.SimpleQueue()
        self._holding = SerialExecutor._Holding()
        self._thread = threading.Thread(target=self._serve, args=(self._queue, self._holding), name=name, daemon=True)
        self._thread.start()
        weakref.finalize(self, self._queue.put, None)

    @staticmethod
    def _serve(
        work_queue: "queue.SimpleQueue[Callable[[], None] | SerialExecutor._Resumption | None]", holding: "SerialExecutor._Holding"
    ) -> None:
        """
        Runs the pieces of work taken from the queue until it yields None; while a hold is in effect, the pieces taken are
        set aside, and run in order once the hold ends.

        :param work_queue: the queue the work is submitted to
        :param holding: the state of the holds
        """
        while True:
            item = work_queue.get()
            if item is None:
                return
            if isinstance(item, SerialExecutor._Resumption):
                holding.held = False
                item.continuation()
                while not holding.held and holding.backlog:
                    holding.backlog.popleft()()
            elif holding.held:
                holding.backlog.append(item)
            else:
                item()

            # drop the finished piece, so that it holds nothing alive while the next is awaited
            del item

    def hold_while(self, name: str, phase: Callable[[], T], then: Callable[[T | None, BaseException | None], None]) -> None:
        """
        Runs a phase of the piece of work now running on a thread of its own, and holds back the work submitted after
        that piece until the phase has ended; the owner thread waits on nothing meanwhile. Must be called by work running
        on the owner thread.

        :param name: the name of the phase's thread
        :param phase: the phase, which may take long, such as the start or the stop of a language server
        :param then: run on the owner thread once the phase has ended, with what the phase returned and None, or with None
            and what it raised, before any of the work held back; it may run another phase this way. An exception it
            raises is logged.
        """
        resume = self._hold()

        def run_phase() -> None:
            try:
                result = phase()
            except BaseException as e:
                resume(lambda error=e: then(None, error))  # type: ignore[misc]
            else:
                resume(lambda: then(result, None))

        threading.Thread(target=run_phase, name=name, daemon=True).start()

    def _hold(self) -> Callable[[Callable[[], None]], None]:
        """
        Holds back the work submitted after the piece now running, for a piece whose end is done by another thread. Must
        be called by work running on the owner thread. The owner thread waits on nothing meanwhile; it sets aside the work
        it takes until the returned resumption is called.

        :return: the resumption, to be called once, from any thread, with the work that ends the hold; that work runs on
            the owner thread before any of the work held back, and may hold again. An exception it raises is logged.
        """
        if threading.current_thread() is not self._thread:
            raise RuntimeError(f"Only work running on {self._thread.name} may hold it")
        self._holding.held = True
        work_queue = self._queue
        name = self._thread.name

        def resume(continuation: Callable[[], None]) -> None:
            context = contextvars.copy_context()

            def logged() -> None:
                try:
                    context.run(continuation)
                except Exception as e:
                    log.error(f"Error in work resuming {name}: {e}", exc_info=e)

            work_queue.put(SerialExecutor._Resumption(logged))

        return resume

    def run(self, work: Callable[[], T]) -> T:
        """
        Runs the work on the owner thread, after every piece submitted before it, in the context variables of the caller.

        :param work: the work to run
        :return: the value the work returned
        :raises BaseException: whatever the work raised
        """
        if threading.current_thread() is self._thread:
            return work()

        # the piece of work, handing its outcome to the caller
        future: Future[T] = Future()
        context = contextvars.copy_context()

        def item() -> None:
            try:
                future.set_result(context.run(work))
            except BaseException as e:
                future.set_exception(e)

        self._queue.put(item)
        return future.result()

    def post(self, work: Callable[[], None]) -> None:
        """
        Queues the work to run on the owner thread, after every piece submitted before it, in the context variables of the
        caller, and returns without waiting for it. An exception the work raises is logged on the owner thread.

        :param work: the work to run
        """
        context = contextvars.copy_context()

        def item() -> None:
            try:
                context.run(work)
            except Exception as e:
                log.error(f"Error in work posted to {self._thread.name}: {e}", exc_info=e)

        self._queue.put(item)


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
        ignored_patterns: list[str],
        ls_timeout: float | None = None,
        ls_specific_settings: dict | None = None,
        trace_lsp_communication: bool = False,
        is_project_trusted: bool = True,
    ):
        self.project_root = project_root
        self.project_config = project_config
        self.project_data_path = project_data_path
        self.encoding = encoding
        self.ignored_patterns = ignored_patterns
        self.ls_timeout = ls_timeout
        self.ls_specific_settings = ls_specific_settings
        self.trace_lsp_communication = trace_lsp_communication
        self.is_project_trusted = is_project_trusted

    def create_language_server(self, ls_id: LanguageServerIdLike) -> SolidLanguageServer:
        ls_config = LanguageServerConfig(
            workspace_folders=self.project_config.ls_workspace_folders,
            additional_workspace_folders=self.project_config.ls_additional_workspace_folders,
            ls_id=ls_id,
            ignored_paths=self.ignored_patterns,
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
        :param language_server_factory: factory for language server creation; if None, dynamic (re)creation of language servers
            is not supported
        :param unavailable_languages: a mapping from language to the exception captured during a failed startup attempt;
            these languages are known to the manager but not currently served. Callers that request them receive a
            typed :class:`LanguageUnavailableError` so the failure surface is loud rather than silent.
        """
        self._language_servers = language_servers
        self._language_server_factory = language_server_factory
        self._file_change_notifier = LanguageServerFileChangeNotifier(project, self) if project is not None else None
        self._unavailable_languages: dict[LanguageServerIdLike, BaseException] = dict(unavailable_languages or {})
        self._slot_changes = SerialExecutor("LanguageServerSlotChanges")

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
        return self._await_slot_change(lambda done: self._begin_replacement_unless_replaced(ls, done))

    def _await_slot_change(self, begin: "Callable[[Future[T]], None]") -> T:
        """
        Submits a slot change and waits for its outcome. Slot changes are begun on the owner thread of slot changes one
        at a time; the start or stop of a server a change needs runs on a thread of its own, and the next change begins
        once the change has ended (see :meth:`SerialExecutor.hold_while`).

        :param begin: begins the change on the owner thread of slot changes, and sets the outcome it is given once the
            change has ended
        :return: the outcome of the change
        :raises BaseException: what the change raised
        """
        done: Future[T] = Future()

        def begin_guarded() -> None:
            try:
                begin(done)
            except BaseException as e:
                if not done.done():
                    done.set_exception(e)

        self._slot_changes.post(begin_guarded)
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
        replaced = self._language_servers.get(ls_id)

        def started(ls: SolidLanguageServer | None, error: BaseException | None) -> None:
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

        self._slot_changes.hold_while(f"StartLS:{ls_id.get_key()}", lambda: self._create_and_start_language_server(ls_id), started)

    def _install(
        self,
        ls_id: LanguageServerIdLike,
        expected: SolidLanguageServer | None,
        started: SolidLanguageServer,
        done: "Future[SolidLanguageServer]",
    ) -> None:
        """
        Puts a newly started server in the slot of its language if the slot still holds the server its start began
        from, and stops on a thread of its own the server not kept: the one it replaces, or else the new one; to be run on
        the owner thread of slot changes.

        :param ls_id: the language
        :param expected: the server the slot held when the start began, or None if it held none
        :param started: the newly started server
        :param done: set, once the server not kept has stopped, to the server the slot holds, or to the failure to keep
            any
        """
        if self._language_servers.get(ls_id) is expected:
            self._language_servers[ls_id] = started
            # successful startup clears any prior unavailability for the language
            self._unavailable_languages.pop(ls_id, None)
            not_kept, kept = expected, started
        else:
            not_kept, kept = started, self._language_servers.get(ls_id)
        if not_kept is None:
            done.set_result(started)
            return

        def stopped(result: None, error: BaseException | None) -> None:
            if error is not None:
                done.set_exception(error)
            elif kept is None:
                done.set_exception(
                    LanguageUnavailableError(f"The language server for {ls_id.get_key()} was removed while starting", language=ls_id)
                )
            else:
                done.set_result(kept)

        self._slot_changes.hold_while(f"StopLS:{ls_id.get_key()}", not_kept.stop, stopped)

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
        return self._await_slot_change(lambda done: self._begin_restart(ls_id, done))

    def add_language_server(self, ls_id: LanguageServerIdLike) -> SolidLanguageServer:
        """
        Dynamically adds a new language server for the given language.

        :param ls_id: the language server to add
        :return: the newly created language server
        :raises ValueError: if the manager already holds a server for the language
        """
        return self._await_slot_change(lambda done: self._begin_addition(ls_id, done))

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

        self._slot_changes.hold_while(f"StartLS:{ls_id.get_key()}", lambda: self._create_and_start_language_server(ls_id), started)

    def remove_language_server(self, ls_id: LanguageServerIdLike, save_cache: bool = False) -> None:
        """
        Removes the language server for the given language, stopping it if it is running.

        :param ls_id: the language
        """
        self._await_slot_change(lambda done: self._begin_removal(ls_id, save_cache, done))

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

        self._slot_changes.hold_while(f"StopLS:{ls_id.get_key()}", lambda: self._stop_language_server(ls, save_cache=save_cache), stopped)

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
        if ls.is_running():
            if save_cache:
                ls.save_cache()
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

        :param save_cache: whether to save the cache of each running server before stopping it
        :param timeout: timeout for shutdown of each language server
        """
        save_failure: Exception | None = None
        stop_failure: Exception | None = None
        for ls in list(self._language_servers.values()):
            if save_cache:
                try:
                    if ls.is_running():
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
        self._baseline_exchanges = SerialExecutor("FileChangeBaselineExchanges")

        if initial_poll:
            # the baseline of the first poll, set directly, since no other thread can reach the notifier yet
            with LogTime("Initialising file change notifier (polling for baseline)"):
                self._freshness_last_seen_mtimes = self._current_mtimes()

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

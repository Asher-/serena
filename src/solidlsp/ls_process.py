# SPDX-License-Identifier: MIT

import asyncio
import itertools
import json
import logging
import os
import pathlib
import socket
import subprocess
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from queue import Empty, Queue
from typing import IO, Any, AnyStr, ClassVar

from sensai.util.string import ToStringMixin

from solidlsp.ls_config import LanguageServerIdLike
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.ls_request import LanguageServerRequest
from solidlsp.ls_survival import HOLDINGS, LANGUAGE_SERVER_KIND, LanguageServerState, LanguageServerStates, OpenDocument, text_digest
from solidlsp.lsp_protocol_handler.lsp_requests import LspNotification
from solidlsp.lsp_protocol_handler.lsp_types import ErrorCodes, LSPErrorCodes
from solidlsp.lsp_protocol_handler.server import (
    ENCODING,
    LSPError,
    PayloadLike,
    ProcessLaunchInfo,
    StringDict,
    content_length,
    create_message,
    make_error_response,
    make_notification,
    make_request,
    make_response,
)
from solidlsp.util import subprocess_util, supervise
from solidlsp.util.descriptor_exhaustion import DescriptorExhaustion
from solidlsp.util.serial_executor import SerialExecutor

log = logging.getLogger(__name__)


DEFAULT_LS_REQUEST_TIMEOUT: float = 300.0
"""
Default request timeout, in seconds, when callers do not pass an explicit timeout
"""

# Per the LSP spec, `ContentModified` (-32801) means the server discarded a stale, in-flight
# computation because the workspace changed underneath it, not that the request itself is
# invalid. A well-behaved client is expected to retry such requests -- but only requests it has
# declared, via `general.staleRequestSupport.retryOnContentModified` in its InitializeParams, that
# it will retry. We honor that contract: `send_request` only retries methods a given language
# server implementation has actually opted into via `set_content_modified_retry_methods` (see
# `SolidLanguageServer._create_initialize_params`), so this mechanism is a no-op for any server
# that hasn't declared such methods.
_CONTENT_MODIFIED_MAX_ATTEMPTS = 3


class LanguageServerTerminatedException(Exception):
    """
    Exception raised when the language server process has terminated unexpectedly.
    """

    def __init__(self, message: str, ls_id: LanguageServerIdLike, cause: BaseException | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.ls_id = ls_id
        self.cause = cause

    def __str__(self) -> str:
        return f"LanguageServerTerminatedException: {self.message}" + (f"; Cause: {self.cause}" if self.cause else "")


class Request(ToStringMixin):
    @dataclass
    class Result:
        payload: PayloadLike | None = None
        error: Exception | None = None

        def is_error(self) -> bool:
            return self.error is not None

    def __init__(self, request_id: int, method: str) -> None:
        self._request_id = request_id
        self._method = method
        self._status = "pending"
        self._result_queue: Queue[Request.Result] = Queue()

    @property
    def method(self) -> str:
        """The method the request calls."""
        return self._method

    def _tostring_includes(self) -> list[str]:
        return ["_request_id", "_status", "_method"]

    def on_result(self, params: PayloadLike) -> None:
        self._status = "completed"
        self._result_queue.put(Request.Result(payload=params))

    def on_error(self, err: Exception) -> None:
        """
        :param err: the error that occurred while processing the request (typically an LSPError
            for errors returned by the LS or LanguageServerTerminatedException if the error
            is due to the language server process terminating unexpectedly).
        """
        self._status = "error"
        self._result_queue.put(Request.Result(error=err))

    def get_result(self, timeout: float | None = None) -> Result:
        try:
            return self._result_queue.get(timeout=timeout)
        except Empty as e:
            if timeout is not None:
                raise TimeoutError(f"Request timed out ({timeout=})") from e
            raise e


class LanguageServerInterface(ABC):
    """
    Represents an interface to a language server, providing methods for communicating with it using the
    Language Server Protocol (LSP).

    It provides methods for sending requests, responses, and notifications to the server
    and for registering handlers for requests and notifications from the server.

    Uses JSON-RPC 2.0 for communication with the server over stdin/stdout.
    """

    def __init__(
        self,
        ls_id: LanguageServerIdLike,
        determine_log_level: Callable[[str], int],
        logger: Callable[[str, str, StringDict | str], None] | None = None,
        request_timeout: float | None = None,
    ) -> None:
        """
        :param ls_id: the language server identifier
        :param determine_log_level: a function for log lines read from stderr, which determines the log level
        :param logger: the trace logger function
        :param request_timeout: the timeout, in seconds, for all requests sent to the language server. If None, no timeout will be applied.
        """
        self.ls_id = ls_id
        self._determine_log_level = determine_log_level
        self.send = LanguageServerRequest(self)
        """
        an object that can be used to send requests to the server 
        """
        self.notify = LspNotification(self.send_notification)
        """
        an object that can be used to send notifications to the server
        """
        self._request_ids = itertools.count(1)
        """the ids of the requests to send, in order"""
        self._pending_requests: dict[Any, Request] = {}
        """maps request ids to Request objects that store the results or errors of the requests; a request is registered
        before it is sent, and taken out, with a single pop, by whichever of its response or a cancellation comes first"""
        self._owner = SerialExecutor(f"LSP-owner:{ls_id.get_key()}", starts_on_first_work=True)
        """the thread that writes to the server, in order, with the bookkeeping those writes depend on; started on its first
        work, so an interface whose language server's construction fails leaves nothing to end"""
        self._owner_ended = False
        """whether the owner has ended with the server (see :meth:`_end_owner`); read and set on the owner alone, but for
        :meth:`start`, which clears it as it puts a fresh owner in place of the ended one, before any work reaches that one"""
        self.on_request_handlers: dict[str, Callable[[Any], Any]] = {}
        self.on_notification_handlers: dict[str, Callable[[Any], None]] = {}
        """
        maps method names to callback functions that handle notifications from the server
        """
        self._notification_observers: list[Callable[[str, Any], None]] = []
        self._trace_log_fn = logger
        self.task_counter = 0
        self._is_stopping = False
        """
        Flag indicating whether the interface is in the process of stopping (or already stopped).
        Exception handlers should check this flag to avoid logging errors that are caused by the interface being stopped.
        """
        self._incoming_messages_queue: Queue[bytes] = Queue()
        self._request_timeout = request_timeout

        self._content_modified_retry_methods: frozenset[str] = frozenset()
        """
        The set of LSP method names for which `send_request` will retry a `ContentModified`
        (-32801) response instead of raising immediately. Empty by default, i.e. no retries,
        since retrying is only correct for methods this client has told the server (via
        `general.staleRequestSupport.retryOnContentModified`) that it will reissue; see
        `set_content_modified_retry_methods`.
        """
        self._content_modified_max_attempts = _CONTENT_MODIFIED_MAX_ATTEMPTS
        self._reset_server_work()

    def _reset_server_work(self) -> None:
        """Clears the record of the server's work in progress, for a server not yet started or started anew."""
        self._work_in_progress: set[Any] = set()
        """the tokens of the work the server has begun and not ended (see begin_work)"""
        self._work_ended_early: set[Any] = set()
        """the tokens whose end came before their begin, which is then not recorded"""
        self._work_ended = threading.Event()
        """set as the server ends a work-done progress, when the reader alone replaces it with a fresh one, or as the server
        stops; a waiter takes the current one before it reads _work_in_progress, so that no end escapes it"""
        self._work_wait_failure: Exception | None = None
        """why the server stopped, which ends every wait for its work; set before _work_ended is set for it"""

    def set_request_timeout(self, timeout: float | None) -> None:
        """
        :param timeout: the timeout, in seconds, for all requests sent to the language server.
        """
        self._request_timeout = timeout

    def set_content_modified_retry_methods(self, methods: Iterable[str]) -> None:
        """
        Declares the LSP method names for which `send_request` should retry `ContentModified`
        (-32801) responses. This should mirror whatever methods are declared in
        `general.staleRequestSupport.retryOnContentModified` of the InitializeParams sent to the
        server: that declaration is a promise to the server about which requests the client will
        reissue on cancellation, so retrying anything outside of it would contradict what the
        server was told.

        :param methods: LSP method names (e.g. ``"textDocument/hover"``) eligible for retry.
        """
        self._content_modified_retry_methods = frozenset(methods)

    def set_content_modified_max_attempts(self, max_attempts: int) -> None:
        """Set the bounded attempt count for declared stale requests, including the first attempt."""
        if max_attempts < 1:
            raise ValueError("ContentModified max_attempts must be at least 1")
        self._content_modified_max_attempts = max_attempts

    @property
    def adopted(self) -> bool:
        """
        :return: whether this client attached to a server an ended instance started, so that what a start waits to hear
            from a new server has been said, to that instance, and will not be said again.
        """
        return False

    def process_id(self) -> int | None:
        """
        :return: the id of the language server process this interface started, or None if it started none
        """
        return None

    @abstractmethod
    def is_running(self) -> bool:
        """
        Checks whether the language server interface is running
        """

    def start(self) -> None:
        """
        Starts communication with the language server. An interface whose owner ended with the server it last ran gets a
        fresh owner, started on its first work, so that it can be started again after a stop.
        """
        self._is_stopping = False
        self._reset_server_work()
        if self._owner_ended:
            # the ended owner is retired and its readers have ended, so no work reaches it any more
            self._owner = SerialExecutor(self._owner.name, starts_on_first_work=True)
            self._owner_ended = False
        self._start()

    @abstractmethod
    def _start(self) -> None:
        """
        Starts the actual communication mechanism with the language server, calling `_handle_body` for each message received from the
        language server
        """

    def stop(self, timeout: float = 5.0) -> None:
        """
        Terminates communication with the language server, freeing resources

        :param timeout: the maximum time, in seconds, to wait for the language server to terminate before forcefully killing it
            (if applicable)
        """
        if not self.is_running():
            log.debug("Server process not running, skipping shutdown.")
            return

        self._is_stopping = True

        log.info(f"Initiating shutdown with a {timeout}s timeout...")
        self._stop(timeout)

    @abstractmethod
    def _stop(self, timeout: float) -> None:
        pass

    def _end_owner(self) -> None:
        """
        Ends the owner with the server: on the owner, every pending request is cancelled and every request sent after
        it fails instead of being written; the owner then retires. A stop after one that ended it does nothing.
        """

        def end() -> None:
            self._owner_ended = True
            self._cancel_pending_requests(LanguageServerTerminatedException("Language server stopped", self.ls_id))

        try:
            self._owner.run(end)
        except SerialExecutor.Ended:
            return
        self._owner.retire()

    def _send_shutdown(self) -> None:
        """
        Signals shutdown to the server
        """
        log.info("Sending shutdown request to server")
        self.send.shutdown()
        log.info("Received shutdown response from server")
        log.info("Sending exit notification to server")
        self.notify.exit()

        # the exit notification written before the shutdown counts as sent, so the server is not closed on before it
        self._owner.run(lambda: None)
        log.info("Sent exit notification to server")

    def _send_shutdown_in_thread(self) -> bool:
        """
        Signals shutdown to the server in a separate thread (requests can hang),
        and waits for the thread to complete with a timeout.

        :return: whether the shutdown request and exit notification were sent and answered within the timeout; when
            not, the thread may still be writing to the server.
        """
        log.debug("Sending LSP shutdown request...")
        shutdown_thread = threading.Thread(target=self._send_shutdown)
        shutdown_thread.daemon = True
        shutdown_thread.start()
        shutdown_thread.join(timeout=2.0)
        if shutdown_thread.is_alive():
            log.debug("LSP shutdown request timed out, proceeding to terminate...")
            return False
        log.debug("LSP shutdown request completed.")
        return True

    def _trace(self, src: str, dest: str, message: str | StringDict) -> None:
        """
        Traces LS communication by logging the message with the source and destination of the message
        """
        if self._trace_log_fn is not None:
            self._trace_log_fn(src, dest, message)

    def _handle_body(self, body: bytes) -> None:
        """
        Parses the body text received from the language server process and invokes the appropriate handler
        """
        try:
            self._receive_payload(json.loads(body))
        except OSError as ex:
            log.error(f"Error processing payload: {ex}", exc_info=ex)
            DescriptorExhaustion.report(ex, f"the payload handling of language server {self.ls_id.get_key()}")
        except UnicodeDecodeError as ex:
            log.error(f"Decoding error for encoding={ENCODING}: {ex}")
        except json.JSONDecodeError as ex:
            log.error(f"JSON decoding error: {ex}")

    def _receive_payload(self, payload: StringDict) -> None:
        """
        Determine if the payload received from server is for a request, response, or notification and invoke the appropriate handler
        """
        self._trace("ls", "solidlsp", payload)
        try:
            if "method" in payload:
                if "id" in payload:
                    self._request_handler(payload)
                else:
                    self._notification_handler(payload)
            elif "id" in payload:
                self._response_handler(payload)
            else:
                log.error(f"Unknown payload type: {payload}")
        except Exception as err:
            log.error(f"Error handling server payload: {err}")
            DescriptorExhaustion.report(err, f"the payload dispatch of language server {self.ls_id.get_key()}")

    def send_notification(self, method: str, params: dict | None = None) -> None:
        """
        Send notification pertaining to the given method to the server with the given parameters. The notification is
        written by the owner thread after every message submitted before it, and before every message submitted after
        it; the caller does not wait for the write, so that no owner thread of another component waits on this one.
        """
        self._owner.post(lambda: self._deliver_notification(method, params))

    def _deliver_notification(self, method: str, params: dict | None) -> None:
        """
        Writes a notification to the server; runs on the owner thread.
        """
        self._send_payload(make_notification(method, params))

    def send_response(self, request_id: Any, params: PayloadLike) -> None:
        """
        Send response to the given request id to the server with the given parameters
        """
        self._owner.post(lambda: self._send_payload(make_response(request_id, params)))

    def send_error_response(self, request_id: Any, err: LSPError) -> None:
        """
        Send error response to the given request id to the server with the given error
        """
        self._owner.post(lambda: self._send_payload(make_error_response(request_id, err)))

    def _cancel_pending_requests(self, exception: Exception) -> None:
        """
        Cancel all pending requests by setting their results to an error
        """
        # a request waiting for the server's work in progress fails with the same cause
        self._work_wait_failure = exception
        self._work_ended.set()
        request_ids = list(self._pending_requests)
        log.info("Cancelling %d pending language server requests", len(request_ids))
        for request_id in request_ids:
            request = self._pending_requests.pop(request_id, None)
            if request is not None:
                log.info("Cancelling %s", request)
                request.on_error(exception)

    def _send_request_once(self, method: str, params: dict | None) -> Request.Result:
        """
        Sends a single request to the server (no retries) and waits for its response.
        """
        request_id = next(self._request_ids)
        request = Request(request_id=request_id, method=method)
        log.debug("Starting: %s", request)
        self._pending_requests[request_id] = request
        self._post_request(request_id, request, method, params)

        log.debug("Waiting for response to request %s with params:\n%s", method, params)
        result = request.get_result(timeout=self._request_timeout)
        log.debug("Completed: %s", request)
        return result

    def _post_request(self, request_id: int, request: Request, method: str, params: dict | None) -> None:
        """
        Posts the write of a registered request to the owner thread; a request the owner does not write, as it has ended
        with the server's stop, fails at once rather than awaiting a response.
        """

        def not_sent(failure: Exception) -> None:
            if self._pending_requests.pop(request_id, None) is not None:
                request.on_error(
                    LanguageServerTerminatedException(f"Language server stopped before {method} was sent: {failure}", self.ls_id)
                )

        def send() -> None:
            if self._owner_ended:
                not_sent(LanguageServerTerminatedException("Language server stopped", self.ls_id))
                return
            self._on_request_numbered(request_id)
            self._send_payload(make_request(method, request_id, params))

        self._owner.post(send, not_sent)

    def _on_request_numbered(self, request_id: int) -> None:
        """
        Called on the owner thread for each request, before the request is sent.

        :param request_id: the request's id.
        """

    def send_request(self, method: str, params: dict | None = None) -> PayloadLike:
        """
        Send request to the server, register the request id, and wait for the response.

        A `ContentModified` (-32801) response to a method registered via `set_content_modified_retry_methods` is resent
        a bounded number of times (see `_CONTENT_MODIFIED_MAX_ATTEMPTS`), once the server's work in progress, if any, has
        ended (see `_await_server_work`). Methods not registered are never retried, so none is retried behind the server's back.
        """
        result = self._send_request_once(method, params)
        if not result.is_error():
            log.debug("Returning result:\n%s", result.payload)
            return result.payload

        if method in self._content_modified_retry_methods:
            for attempt in range(2, self._content_modified_max_attempts + 1):
                is_content_modified = isinstance(result.error, LSPError) and result.error.code == LSPErrorCodes.ContentModified
                if not is_content_modified:
                    break
                log.info("Request %s got ContentModified (-32801); retrying (%d/%d)", method, attempt, self._content_modified_max_attempts)
                if (failure := self._await_server_work()) is not None:
                    raise SolidLSPException(f"Error processing request {method} with params:\n{params}", cause=failure) from failure
                result = self._send_request_once(method, params)
                if not result.is_error():
                    log.debug("Returning result:\n%s", result.payload)
                    return result.payload

        raise SolidLSPException(f"Error processing request {method} with params:\n{params}", cause=result.error) from result.error

    def _await_server_work(self) -> Exception | None:
        """
        Waits, on the server's events alone, until the work-done progress the server has in flight, if any, has ended: the
        server answered ContentModified because that work changed the content, and the spec has the client resend after.
        With no work in flight it returns at once. The wait also ends as the server stops.

        :return: why the server stopped, if it has; None once its work has ended
        """
        ended = self._work_ended
        if self._work_wait_failure is None and self._work_in_progress:
            ended.wait()
        return self._work_wait_failure

    def _track_progress(self, params: Any) -> None:
        """
        Records the begin and end of a work-done progress the server reports; an end wakes the requests awaiting it. Runs
        on the reader alone.

        :param params: the params of a ``$/progress`` notification
        """
        value = params.get("value") if isinstance(params, dict) else None
        kind = value.get("kind") if isinstance(value, dict) else None
        if kind == "begin":
            self.begin_work(params.get("token"))
        elif kind == "end":
            self.end_work(params.get("token"))

    def begin_work(self, token: Any) -> None:
        """
        Records work the server has begun, during which a ContentModified answer is resent only once the work has ended;
        work whose end came first is not begun.

        :param token: the work's token, unique to it
        """
        if token not in self._work_ended_early:
            self._work_in_progress.add(token)

    def end_work(self, token: Any) -> None:
        """
        Records the end of work the server began, waking the requests awaiting it; the end of work not begun changes no
        work in flight. Runs on the reader alone, which alone replaces _work_ended.

        :param token: the work's token
        """
        if token not in self._work_in_progress:
            self._work_ended_early.add(token)
            return
        self._work_in_progress.discard(token)
        ended, self._work_ended = self._work_ended, threading.Event()
        ended.set()

    @abstractmethod
    def _send_payload(self, payload: StringDict) -> None:
        """
        Send the given payload to the server
        """

    def on_request(self, method: str, cb: Callable[[Any], Any]) -> None:
        """
        Register the callback function to handle requests from the server to the client for the given method
        """
        self.on_request_handlers[method] = cb

    def on_notification(self, method: str, cb: Callable[[Any], None]) -> None:
        """
        Register the callback function to handle notifications from the server to the client for the given method
        """
        self.on_notification_handlers[method] = cb

    def on_any_notification(self, cb: Callable[[str, Any], None]) -> None:
        """
        Register an observer that is invoked for every notification received from the server.
        """
        self._notification_observers.append(cb)

    def _response_handler(self, response: StringDict) -> None:
        """
        Handle the response received from the server for a request, using the id to determine the request
        """
        response_id = response["id"]
        request = self._pending_requests.pop(response_id, None)
        if request is None and isinstance(response_id, str) and response_id.isdigit():
            request = self._pending_requests.pop(int(response_id), None)

        if request is None:  # need to convert response_id to the right type
            log.debug("Request interrupted by user or not found for ID %s", response_id)
            return

        if "result" in response and "error" not in response:
            request.on_result(response["result"])
        elif "result" not in response and "error" in response:
            request.on_error(LSPError.from_lsp(response["error"]))
        else:
            request.on_error(LSPError(ErrorCodes.InvalidRequest, ""))

    def _request_handler(self, response: StringDict) -> None:
        """
        Handle the request received from the server: call the appropriate callback function and return the result
        """
        method = response.get("method", "")
        params = response.get("params")
        request_id = response.get("id")
        handler = self.on_request_handlers.get(method)
        if not handler:
            self.send_error_response(
                request_id,
                LSPError(
                    ErrorCodes.MethodNotFound,
                    f"method '{method}' not handled on client.",
                ),
            )
            return
        try:
            self.send_response(request_id, handler(params))
        except LSPError as ex:
            self.send_error_response(request_id, ex)
        except Exception as ex:
            DescriptorExhaustion.report(ex, f"the handler of request '{method}' from language server {self.ls_id.get_key()}")
            self.send_error_response(request_id, LSPError(ErrorCodes.InternalError, str(ex)))

    def _notification_handler(self, response: StringDict) -> None:
        """Handle the notification received from the server: call the appropriate callback function"""
        method = response.get("method", "")
        params = response.get("params")
        if method == "$/progress":
            self._track_progress(params)

        for observer in self._notification_observers:
            try:
                observer(method, params)
            except asyncio.CancelledError:
                return
            except Exception as ex:
                if not self._is_stopping:
                    log.error("Error handling notification observer for method '%s': %s", method, ex, exc_info=ex)
                DescriptorExhaustion.report(ex, f"an observer of notification '{method}' from language server {self.ls_id.get_key()}")

        handler = self.on_notification_handlers.get(method)
        if not handler:
            log.warning("Unhandled method '%s'", method)
            return
        try:
            handler(params)
        except asyncio.CancelledError:
            return
        except Exception as ex:
            if not self._is_stopping:
                log.error("Error handling notification for method '%s': %s", method, ex, exc_info=ex)
            DescriptorExhaustion.report(ex, f"the handler of notification '{method}' from language server {self.ls_id.get_key()}")


class StdioLanguageServer(LanguageServerInterface):
    """
    Represents a language server interface where the language server is launched as a subprocess
    and communication takes place over the process' stdin/stdout streams.
    """

    _SEAMS: ClassVar[supervise.Seams] = supervise.Seams()
    """what the server process's waits, reads and FIFO writes go through, which a subclass replaces."""

    def __init__(
        self,
        process_launch_info: ProcessLaunchInfo,
        ls_id: LanguageServerIdLike,
        determine_log_level: Callable[[str], int],
        logger: Callable[[str, str, StringDict | str], None] | None = None,
        start_independent_lsp_process: bool = True,
        request_timeout: float | None = None,
    ) -> None:
        """
        :param process_launch_info: the information required to launch the language server process
        :param ls_id: the language
        :param determine_log_level: a function for log lines read from stderr, which determines the log level
        :param logger: the trace logger function
        :param start_independent_lsp_process: whether to start the language server process in an independent process group
        :param request_timeout: the timeout, in seconds, for all requests sent to the language server. If None, no timeout will be applied.
        """
        super().__init__(ls_id, determine_log_level, logger, request_timeout)

        self._process_launch_info = process_launch_info
        self._process: supervise.Popen | None = None
        # the state kept for an instance adopting the server; once the server is started, changed and saved on the owner alone
        self._state: LanguageServerState | None = None
        self._states: LanguageServerStates | None = None
        # the threads reading the server's stdout and stderr, from its start until its stop
        self._readers: tuple[threading.Thread, ...] = ()
        self._reclaimed, self._adopted = 0, False
        self._start_independent_lsp_process = start_independent_lsp_process

    @property
    def process(self) -> supervise.Popen | None:
        """
        :return: the supervised language server process, if it was started.
        """
        return self._process

    @property
    def adopted(self) -> bool:
        return self._adopted

    def is_running(self) -> bool:
        return self._process is not None and self._process.returncode is None

    def process_id(self) -> int | None:
        return self._process.pid if self._process is not None else None

    def _start(self) -> None:
        log.info("Starting language server process via command: %s", self._process_launch_info.cmd)
        # a live server this instance took over when it started or an ended instance held, or else a new one, which
        # outlives the call that starts it and so names none
        self._states = LanguageServerStates(self._process_launch_info.cmd, self._process_launch_info.cwd)
        adoptable = HOLDINGS.take(self._states) or self._states.take_over()
        self._reclaimed = 0
        if adoptable is not None:
            log.info("Adopting language server %s from its record", adoptable.record)
            process = supervise.Popen.adopt(pathlib.Path(adoptable.record), adoptable.stdout_offset, self._SEAMS)
            self._request_ids = itertools.count(adoptable.request_id)
            self._state, self._adopted = adoptable, True
        else:
            process = self._new_process()
            # its spec names this instance holder, as a take-over named the adopted one's, so the state names it alone
            self._state = LanguageServerState(record=str(process.record), instance_pid=0)
            self._state.take()
        self._process = process
        self._save_state()
        self._raise_if_ended(process)
        self._start_readers()

    def _new_process(self) -> supervise.Popen:
        """:return: a new server, held by this instance and kept for its next instance."""
        child_proc_env = os.environ.copy()
        child_proc_env.update(self._process_launch_info.env)
        kwargs = subprocess_util.subprocess_kwargs()
        kwargs.update(start_new_session=self._start_independent_lsp_process, seams=self._SEAMS)
        return supervise.Popen(
            subprocess_util.convert_shell_cmd(self._process_launch_info.cmd),
            stdout=subprocess.PIPE,
            stdin=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=child_proc_env,
            cwd=self._process_launch_info.cwd,
            shell=True,
            call_id="",
            waiting=supervise.Waiting.of(LANGUAGE_SERVER_KIND),
            keep=True,
            held=True,
            read_only_stdin=self._process_launch_info.read_only_stdin,
            **kwargs,
        )

    @staticmethod
    def _raise_if_ended(process: supervise.Popen) -> None:
        """:raises RuntimeError: when the server has already terminated, naming what it wrote to its stderr."""
        if process.returncode is not None:
            log.error("Language server has already terminated/could not be started")
            stderr_data = process.stderr.read() if process.stderr else b""
            error_message = stderr_data.decode("utf-8", errors="replace")
            raise RuntimeError(f"Process terminated immediately with code {process.returncode}. Error: {error_message}")

    def _start_readers(self) -> None:
        """Starts the threads reading the server's stdout and stderr."""
        self._readers = (
            threading.Thread(target=self._read_ls_process_stdout, name=f"LSP-stdout-reader:{self.ls_id.get_key()}", daemon=True),
            threading.Thread(target=self._read_ls_process_stderr, name=f"LSP-stderr-reader:{self.ls_id.get_key()}", daemon=True),
        )
        for reader in self._readers:
            reader.start()

    def stop(self, timeout: float = 5.0) -> None:
        try:
            super().stop(timeout)
        finally:
            # a server that had already ended is released here as well; its state goes before its row, so a crash
            # between leaves a row no state names, whose supervisor ends its process once no holder of it lives
            process = self._process
            self._process = None
            if self._states is not None and self._state is not None:
                self._states.remove(self._state)
            self._state = None
            try:
                if process is not None:
                    self._release_process(process)
            finally:
                self._readers = ()
                # the owner ends with the server, once the readers that post to it have read the server's end
                self._end_owner()

    def _release_process(self, process: supervise.Popen) -> None:
        """
        Releases the server's process and closes its streams, once the threads reading them have read the server's end.

        :param process: the server's process
        """
        try:
            # the release stops a server that still runs, which an interrupted stop leaves; a close of an output waits
            # on the thread reading it, whose read ends only as the server does, so the streams are closed after it
            process.release()
        finally:
            self._safely_close_pipe(process.stdin)
            # a reader waits inside a read until the server writes or ends, and a close of its stream waits on
            # that read: the streams are closed once the readers have read the server's end
            for reader in self._readers:
                if reader is not threading.current_thread():
                    reader.join()
            self._safely_close_pipe(process.stdout)
            self._safely_close_pipe(process.stderr)

    def _stop(self, timeout: float) -> None:
        if self._process is None:
            log.debug("Server process is None, cannot shutdown.")
            return

        # send LSP shutdown and close stdin to signal no more input; a shutdown still being written leaves stdin open,
        # since a close waits on that write, which a server that no longer reads never lets end, and stop closes it once
        # the process is gone
        try:
            if self._send_shutdown_in_thread():
                self._safely_close_pipe(self._process.stdin)
        except Exception as e:
            log.debug(f"Exception during graceful shutdown: {e}")
            # Ignore errors here, we are proceeding to terminate anyway.
        # terminate the process
        subprocess_util.terminate_process_tree_with_kill_fallback(
            self._process,  # type: ignore[arg-type]
            terminate_timeout=timeout,
            process_name=f"LS[{self.ls_id.get_key()}]",
        )

    @staticmethod
    def _safely_close_pipe(pipe: IO[AnyStr] | None) -> None:
        """Safely close a pipe, ignoring any exceptions."""
        if pipe and not pipe.closed:
            try:
                pipe.close()
            except Exception:
                pass

    def _read_bytes_from_process(self, process: supervise.Popen, stream: IO[bytes], num_bytes: int) -> bytes:
        """Read exactly num_bytes from process stdout"""
        data = b""
        while len(data) < num_bytes:
            chunk = stream.read(num_bytes - len(data))
            if not chunk:
                # a supervised process's output reads end of file only once it has ended, or every process its record
                # names has exited: the end is the one the reader kept, or is waited for on the kernel's exit events of
                # the processes its record named when its readers were made, with no retry
                process.wait()
                raise LanguageServerTerminatedException(
                    f"Process terminated while trying to read response (read {len(data)} of {num_bytes} bytes before termination)",
                    ls_id=self.ls_id,
                )
            data += chunk
        return data

    def _read_ls_process_stdout(self) -> None:
        """
        Continuously read from the language server process stdout and handle the messages
        invoking the registered response and notification handlers
        """
        exception: Exception | None = None
        try:
            while self._process and self._process.stdout:
                if self._process.poll() is not None:  # process has terminated
                    break
                line = self._process.stdout.readline()
                if not line:
                    continue
                consumed = len(line)
                try:
                    num_bytes = content_length(line)
                except ValueError:
                    num_bytes = None
                if num_bytes is None:
                    self._mark_consumed(consumed)
                    continue
                while line and line.strip():
                    line = self._process.stdout.readline()
                    consumed += len(line)
                if not line:
                    continue
                body = self._read_bytes_from_process(self._process, self._process.stdout, num_bytes)

                self._mark_consumed(consumed + num_bytes)
                self._handle_body(body)
        except LanguageServerTerminatedException as e:
            exception = e
        except (BrokenPipeError, ConnectionResetError) as e:
            exception = LanguageServerTerminatedException("Language server process terminated while reading stdout", self.ls_id, cause=e)
        except BaseException as e:
            exception = LanguageServerTerminatedException(
                "Unexpected error while reading stdout from language server process", self.ls_id, cause=e
            )
            DescriptorExhaustion.report(e, f"the stdout reader of language server {self.ls_id.get_key()}")
        log.info("Language server stdout reader thread has terminated")
        if not self._is_stopping:
            if exception is None:
                exception = LanguageServerTerminatedException("Language server stdout read process terminated unexpectedly", self.ls_id)
            log.error(str(exception))
            # after every response read before the end, which the owner thread delivers
            self._owner.post(lambda: self._cancel_pending_requests(exception))

    def _read_ls_process_stderr(self) -> None:
        """
        Continuously read from the language server process stderr and log the messages
        """
        try:
            while self._process and self._process.stderr:
                if self._process.poll() is not None:
                    # process has terminated
                    break
                line = self._process.stderr.readline()
                if not line:
                    continue
                line_str = line.decode(ENCODING, errors="replace").rstrip("\r\n")
                if not line_str:
                    continue
                level = self._determine_log_level(line_str)
                log.log(level, line_str)
        except Exception as e:
            log.error("Error while reading stderr from language server process: %s", e, exc_info=e)
            DescriptorExhaustion.report(e, f"the stderr reader of language server {self.ls_id.get_key()}")
        if not self._is_stopping:
            log.error("Language server stderr reader thread terminated unexpectedly")
        else:
            log.info("Language server stderr reader thread has terminated")

    def _deliver_notification(self, method: str, params: dict | None) -> None:
        if self._admit_notification(method, params):
            super()._deliver_notification(method, params)

    def _on_request_numbered(self, request_id: int) -> None:
        # the next id persisted before the request is sent, so an instance adopting the server numbers past it
        if self._state is not None:
            self._state.request_id = max(self._state.request_id, request_id + 1)
            self._save_state()

    def send_request(self, method: str, params: dict | None = None) -> PayloadLike:
        if method == "initialize" and self._adopted and self._state is not None:
            return self._state.initialize_result

        # a server told its client's pid watches it and ends with it, and a server must outlive serena
        # (pg://brain/daemon/restart/survival): null is the protocol's own value for a client it does not watch
        if method == "initialize" and params is not None:
            params = {**params, "processId": None}

        return super().send_request(method, params)

    def _response_handler(self, response: StringDict) -> None:
        """
        Delivers a response to its caller on the owner thread, after the save of the offset past it, so that a caller has
        its answer only once a next instance would read on from beyond it. A server's answer to initialize is saved in
        its state before it is delivered.

        :param response: the response.
        """

        def deliver() -> None:
            request = self._pending_requests.get(response["id"])
            if request is not None and request.method == "initialize" and "result" in response and "error" not in response:
                self._keep_initialize_result(response["result"])
            super(StdioLanguageServer, self)._response_handler(response)

        self._owner.post(deliver)

    def _keep_initialize_result(self, result: PayloadLike) -> None:
        if self._state is not None:
            self._state.initialize_result = result
            self._save_state()

    def _save_state(self) -> None:
        if self._state is not None and self._states is not None:
            self._states.save(self._state)

    def _mark_consumed(self, count: int) -> None:
        """
        Advances the saved offset of the server's stdout past what was read from it, without waiting.

        :param count: the number of bytes read.
        """

        def advance() -> None:
            if self._state is not None:
                self._state.stdout_offset += count
                self._save_state()

                # the blocks of what was consumed freed, below the offset saved for a next instance to read on from
                if self._process is not None and self._state.stdout_offset - self._reclaimed >= supervise.RECLAIM_BYTES:
                    self._process.reclaim_stdout(self._state.stdout_offset)
                    self._reclaimed = self._state.stdout_offset

        self._owner.post(advance)

    def _admit_notification(self, method: str, params: dict | None) -> bool:
        """
        Keeps the state of the documents the server holds, and holds back what an adopted server has had; runs on the
        owner thread.

        :param method: the notification's method.
        :param params: the notification's parameters.
        :return: whether to send the notification.
        """
        state = self._state
        if state is None or params is None:
            return not (self._adopted and method == "initialized")
        if method == "initialized":
            return not self._adopted
        if method not in ("textDocument/didOpen", "textDocument/didChange", "textDocument/didClose"):
            return True

        admit = self._track_document(state, method, params)
        self._save_state()
        return admit

    def _track_document(self, state: LanguageServerState, method: str, params: dict) -> bool:
        """
        Keeps the server's record of a document it holds in step with an open, change or close of the document; runs on the
        owner thread.

        :param state: the server's state.
        :param method: the notification's method: textDocument/didOpen, textDocument/didChange or textDocument/didClose.
        :param params: the notification's parameters.
        :return: whether to send the notification.
        """
        document = params["textDocument"]
        uri = document["uri"]
        known = state.open_documents.get(uri)
        if method == "textDocument/didClose":
            state.open_documents.pop(uri, None)
        elif method == "textDocument/didChange":
            self._record_change(state, document, params.get("contentChanges", []), known)
        elif known is None or not self._adopted:
            state.open_documents[uri] = OpenDocument(document.get("version", 0), text_digest(document["text"]))
        else:
            self._resend_reopened(state, document, known)
            return False
        return True

    @staticmethod
    def _record_change(state: LanguageServerState, document: dict, changes: list[dict], known: OpenDocument | None) -> None:
        """
        Records a change to a document the server holds.

        :param state: the server's state.
        :param document: the changed document's identifier, whose version is raised to the server's next in place.
        :param changes: the change's content changes.
        :param known: the server's record of the document, or None if it has none.
        """
        whole = len(changes) == 1 and "range" not in changes[0]

        # a server's versions only rise, and a client that reopened a document an adopted server holds counts from 0
        document["version"] = max(document.get("version", 0), known.version + 1 if known is not None else 0)
        state.open_documents[document["uri"]] = OpenDocument(document["version"], text_digest(changes[0]["text"]) if whole else None)

    def _resend_reopened(self, state: LanguageServerState, document: dict, known: OpenDocument) -> None:
        """
        Sends an adopted server that holds a document a client opened again the opened text, as a change, unless the server
        holds that text already.

        :param state: the server's state.
        :param document: the opened document.
        :param known: the server's record of the document.
        """
        digest = text_digest(document["text"])
        if known.digest != digest:
            version = known.version + 1
            change = {"textDocument": {"uri": document["uri"], "version": version}, "contentChanges": [{"text": document["text"]}]}
            self._send_payload(make_notification("textDocument/didChange", change))
            state.open_documents[document["uri"]] = OpenDocument(version, digest)

    def _send_payload(self, payload: StringDict) -> None:
        # Read the process and its stdin once: `_stop` closes stdin, waits for the process to
        # terminate and only then nulls `_process`, so a second read could see a different state
        # than the one that was checked.
        process = self._process
        stdin = process.stdin if process else None
        if not stdin:
            return
        self._trace("solidlsp", "ls", payload)
        msg = create_message(payload)

        # only the owner thread writes, so the messages written never interleave
        try:
            stdin.writelines(msg)
            stdin.flush()
        except (BrokenPipeError, ConnectionResetError, OSError, ValueError) as e:
            # The server is gone; a pipe that broke raises OSError, a stdin which `_stop`
            # already closed raises ValueError. Either way fail fast with
            # LanguageServerTerminatedException (the restart path's signal) instead of
            # stranding the just-registered request until its timeout (#2004).
            # Mirrors TCPLanguageServer.
            log.error(f"Failed to write to stdin: {e}")
            self._cancel_pending_requests(LanguageServerTerminatedException("Stdio send error", self.ls_id, cause=e))
            return


@dataclass
class TCPConnectionInfo:
    """Connection parameters for an LSP server reachable over a TCP socket."""

    host: str = "127.0.0.1"
    port: int = 6008
    connection_timeout: float = 30.0
    retry_interval: float = 1.0


class TCPLanguageServer(LanguageServerInterface):
    """LanguageServerInterface that connects to an already-running LSP server over TCP.

    Unlike :class:`StdioLanguageServer`, this class does not own the server process — it
    connects to an externally-managed server (e.g. the Godot editor) and simply closes
    the socket on stop. No LSP ``shutdown``/``exit`` sequence is sent, because the remote
    server is expected to keep running after Serena disconnects.
    """

    def __init__(
        self,
        connection_info: TCPConnectionInfo,
        ls_id: LanguageServerIdLike,
        determine_log_level: Callable[[str], int],
        logger: Callable[[str, str, StringDict | str], None] | None = None,
        request_timeout: float | None = None,
    ) -> None:
        super().__init__(ls_id, determine_log_level, logger, request_timeout)
        self._connection_info = connection_info
        self._sock: socket.socket | None = None
        self._file: Any = None  # socket.makefile("rb") - buffered reader

    def is_running(self) -> bool:
        return self._sock is not None

    def stop(self, timeout: float = 5.0) -> None:
        try:
            super().stop(timeout)
        finally:
            # the owner ends with the connection; what the reader posts after it is logged and not run
            self._end_owner()

    def _start(self) -> None:
        deadline = time.monotonic() + self._connection_info.connection_timeout
        last_exc: Exception | None = None
        while True:
            try:
                sock = socket.create_connection((self._connection_info.host, self._connection_info.port), timeout=5.0)
                sock.settimeout(None)
                self._sock = sock
                self._file = sock.makefile("rb")
                log.info("TCPLanguageServer connected to %s:%d", self._connection_info.host, self._connection_info.port)
                break
            except OSError as exc:
                last_exc = exc
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError(
                        f"Could not connect to {self._connection_info.host}:{self._connection_info.port} "
                        f"within {self._connection_info.connection_timeout}s"
                    ) from last_exc
                log.debug(
                    "TCPLanguageServer: connection failed (%s), retrying in %.1fs (%.0fs left)",
                    exc,
                    self._connection_info.retry_interval,
                    remaining,
                )
                time.sleep(min(self._connection_info.retry_interval, remaining))

        threading.Thread(
            target=self._read_loop,
            name=f"LSP-tcp-reader:{self.ls_id.get_key()}",
            daemon=True,
        ).start()

    def _stop(self, timeout: float) -> None:
        # Close the socket first — this unblocks any readline() in the reader thread.
        # BufferedReader.close() acquires an internal lock that readline() holds while
        # blocked waiting for data; closing the socket first causes readline() to return
        # with an error, releasing the lock before we call f.close().
        sock = self._sock
        self._sock = None
        f = self._file
        self._file = None
        if sock:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                sock.close()
            except Exception:
                pass
        if f:
            try:
                f.close()
            except Exception:
                pass

    def _send_payload(self, payload: StringDict) -> None:
        sock = self._sock
        if sock is None:
            return
        self._trace("solidlsp", "ls", payload)
        data = b"".join(create_message(payload))
        # only the owner thread writes, so the messages written never interleave
        try:
            sock.sendall(data)
        except OSError as e:
            log.error("Failed to write to TCP language server: %s", e)
            self._sock = None
            self._file = None
            self._cancel_pending_requests(LanguageServerTerminatedException("TCP send error", self.ls_id, cause=e))
            DescriptorExhaustion.report(e, f"the sender to TCP language server {self.ls_id.get_key()}")

    def _read_loop(self) -> None:
        """Read Content-Length-framed LSP messages from the TCP socket and dispatch them."""
        exception: Exception | None = None
        site = f"the reader of TCP language server {self.ls_id.get_key()}"
        try:
            while self._sock is not None:
                f = self._file
                if f is None:
                    break
                try:
                    line = f.readline()
                except OSError as exc:
                    DescriptorExhaustion.report(exc, site)
                    if not self._is_stopping:
                        exception = LanguageServerTerminatedException("TCP read error", self.ls_id, cause=exc)
                    break
                if not line:
                    break
                try:
                    num_bytes = content_length(line)
                except ValueError:
                    continue
                if num_bytes is None:
                    continue
                while line and line.strip():
                    try:
                        line = f.readline()
                    except OSError as exc:
                        DescriptorExhaustion.report(exc, site)
                        line = b""
                        break
                if not line:
                    continue
                try:
                    body = f.read(num_bytes)
                except OSError as exc:
                    DescriptorExhaustion.report(exc, site)
                    if not self._is_stopping:
                        exception = LanguageServerTerminatedException("TCP read error", self.ls_id, cause=exc)
                    break
                if len(body) < num_bytes:
                    break
                self._handle_body(body)
        except BaseException as exc:
            exception = LanguageServerTerminatedException("Unexpected error in TCP language server read loop", self.ls_id, cause=exc)
            DescriptorExhaustion.report(exc, site)
        log.info("TCP language server read loop has terminated")
        if not self._is_stopping:
            if exception is None:
                exception = LanguageServerTerminatedException("TCP language server read loop terminated unexpectedly", self.ls_id)
            log.error(str(exception))
            self._cancel_pending_requests(exception)
            # Clear the socket so is_running() returns False, allowing _ensure_functional_ls
            # to detect the broken connection and restart the language server.
            self._sock = None
            self._file = None

"""
Serena's journal of the calls it serves: one file per call under ``<root>/<owner>/call``, keyed by the call id the hop
before serena sends in X-Brain-Call-Id, so that the instance after a restart answers ``brain/resume`` for a call an ended
instance received. The journal is held by the one instance ``<root>/<owner>/instance.json`` names until it is closed or
its process ends, and refuses to open while another live instance holds it (:class:`_Tenancy`). The owner is ``serena``
for the daemon on :data:`DEFAULT_PORT` and for a serena listening on no port, and ``serena-<port>`` for a serena listening
on any other port (:func:`daemon_owner`).
"""

import functools
import json
import logging
import shutil
from collections.abc import Awaitable, Callable
from concurrent.futures import Future
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from typing import Any, TypeVar

import anyio
import psutil
from mcp.server import ServerRequestContext
from mcp.types import CallToolRequestParams, CallToolResult, TextContent

from solidlsp.util import supervise
from solidlsp.util.descriptor_exhaustion import DescriptorExhaustion
from solidlsp.util.file_takeover import FileTakeover
from solidlsp.util.serial_executor import SerialExecutor

log = logging.getLogger(__name__)
T = TypeVar("T")

CALL_ID_HEADER = "X-Brain-Call-Id"
"""The header in which the hop before a server names a call."""

RESUME_METHOD = "brain/resume"
"""The method that asks a server for a call's answer."""

RETIRE_METHOD = "brain/retire"
"""The method by which the hop before a server, once it holds a call's answer, has the server retire the call's entry."""

SERVER = "serena"
"""The name of the server, the owner of the records of the default daemon and of a serena listening on no port."""

DEFAULT_PORT = 9102
"""The port the default serena daemon listens on, the one the brain's config/brain-mcp-multiplexer.yml names for serena."""

NO_CALL_CODE = -32003
"""The JSON-RPC error code of the answer to a ``brain/resume`` naming a call the journal never received."""

CALL_ID_VAR: ContextVar[str | None] = supervise.CALL_ID
"""
The call id of the journaled ``tools/call`` whose work is running, set by :class:`JournaledCallHandler` while that work
runs. It is :data:`solidlsp.util.supervise.CALL_ID` itself.
"""

Receive = Callable[[], Awaitable[dict[str, Any]]]
"""An ASGI application's receive channel."""

Send = Callable[[dict[str, Any]], Awaitable[None]]
"""An ASGI application's send channel."""


def daemon_owner(port: int | None) -> str:
    """
    :param port: the port serena listens on, or None for a serena listening on none, as one serving stdio does.
    :return: the owner of the records of that serena: :data:`SERVER` on :data:`DEFAULT_PORT` or on no port, and
        :data:`SERVER` with the port appended on any other, so that a second serena listening, such as a manual run, is a
        server of its own whose processes and calls are kept apart from the daemon's
        (decision://brain/daemon_restart_survival/journal/instance).
    """
    if port is None or port == DEFAULT_PORT:
        return SERVER
    return f"{SERVER}-{port}"


class NoCallError(Exception):
    """The journal holds no call of the id asked for."""


class UnansweredError(Exception):
    """A call the journal holds with no answer yet, which is not retired."""


class JournalHeldError(Exception):
    """Another live instance holds the journal."""


@dataclass(frozen=True)
class CallResult:
    """What a call answered."""

    text: str
    """the text of the answer."""
    is_error: bool = False
    """whether the answer is a failure."""
    structured: dict[str, Any] | None = None
    """the structured content of the answer, which carries the call's root and cursors (task://issue_bin_closure_gate_cursor_path.2)."""


@dataclass(frozen=True)
class _Instance:
    """A process, named by its pid and its kernel start time, as a journal entry names the instance that received it."""

    pid: int
    """the process id."""
    start: str
    """the process's start time, as psutil reports it."""

    @classmethod
    def this(cls) -> "_Instance":
        """
        :return: the process this code runs in.
        """
        process = psutil.Process()
        return cls(process.pid, str(process.create_time()))

    @classmethod
    def of(cls, entry: dict[str, Any]) -> "_Instance":
        """
        :param entry: a journal entry.
        :return: the instance that received the entry's call.
        """
        named = entry.get("instance") or {}
        return cls(int(named.get("pid", 0)), str(named.get("start", "")))

    @classmethod
    def parse(cls, text: str) -> "_Instance":
        """
        :param text: the text naming an instance in ``instance.json``.
        :return: the instance it names, or one that is not alive when it names none.
        """
        try:
            return cls.of(json.loads(text))
        except (ValueError, AttributeError):
            return cls(0, "")

    @property
    def tag(self) -> str:
        """The instance's name in a file name."""
        return f"{self.pid}-{self.start}"

    def format(self) -> str:
        """
        :return: the text naming this instance in ``instance.json``.
        """
        return json.dumps({"instance": {"pid": self.pid, "start": self.start}})

    def is_alive(self) -> bool:
        """
        :return: whether the process is running: a process of its pid exists, started when it did, and is no zombie.
        """
        try:
            process = psutil.Process(self.pid)
            return str(process.create_time()) == self.start and process.status() != psutil.STATUS_ZOMBIE
        except (psutil.Error, ValueError):
            return False


class _Tenancy:
    """
    An instance's tenancy of a journal: ``<owner>/instance.json`` names the one instance that holds the journal, which
    takes it over from an instance that ended or released it (see :class:`FileTakeover`), so that of instances taking
    the journal at once exactly one takes it.
    """

    def __init__(self, owner: Path, instance: _Instance) -> None:
        """
        :param owner: the directory of the journal's owner.
        :param instance: the instance taking the journal.
        """
        self._holder = owner / "instance.json"
        self._takeover = FileTakeover(self._holder, instance, _Instance.parse)

    def take(self) -> None:
        """
        Makes this instance the journal's holder.

        :raises JournalHeldError: when another live instance holds the journal, or this instance holds it already.
        """
        if not self._takeover.take().took:
            raise JournalHeldError(f"another live instance of serena holds {self._holder}, so the calls under it are that instance's")

    def release(self) -> None:
        """
        Ends this instance's tenancy, after which another instance may take the journal.
        """
        self._takeover.release()


class _Owner:
    """
    The owner of the calls of a journal keyed to it: a thread that runs the changes to those calls one after another, in
    the order they are asked for, and the state of those calls, changed on that thread alone.
    """

    def __init__(self, name: str) -> None:
        """
        :param name: the name of the owner thread.
        """
        self.open: dict[str, Future[CallResult]] = {}
        """
        the calls of this owner the instance answers, each with what ends it in this instance: its answer, or the failure
        that ended it without one. A call leaves them with its answer, and one that a failure ended stays.
        """

        self._executor = SerialExecutor(name)

    def submit(self, run: Callable[[], Any]) -> Any:
        """
        :param run: a change to this owner's calls.
        :return: its outcome, once the owner thread has run it.
        """
        return self._executor.run(run)

    def end(self) -> None:
        """
        Ends each call of this owner that is still unanswered with a failure naming the instance's end, and then the owner
        thread; a change asked for after that fails with :class:`SerialExecutor.Ended`. Runs on the owner thread.
        """
        for call_id, ending in self.open.items():
            if not ending.done():
                text = f"Error: this instance of serena ended before call {call_id} was answered; the outcome of its work is not known"
                ending.set_result(CallResult(text, True))
        self._executor.retire()

    def retire(self) -> None:
        """Ends the owner thread once the changes asked for before have run; a change asked for after fails with Ended."""
        self._executor.retire()


class CallJournal:
    """
    The calls this instance and the ones before it received, opened under the tenancy that admits one live instance. Every
    change to a call runs on the owner its call id is keyed to, after the changes to that owner's calls asked for before
    it, so that a change waits on no call of another owner; a call's entry is read by its id on any thread, since each
    entry is replaced whole.
    """

    def __init__(self) -> None:
        """
        :raises JournalHeldError: when another live instance holds the journal.
        """
        owner = supervise.restart_root() / supervise.OWNER
        owner.mkdir(parents=True, exist_ok=True)
        self._directory = owner / "entry"
        self._self = _Instance.this()

        # the tenancy, which ends with this process however it ends, since an ended holder is taken over from
        self._tenancy = _Tenancy(owner, self._self)
        self._tenancy.take()

        self._remove_legacy_layout(owner)
        self._directory.mkdir(exist_ok=True)

        self._owners: dict[str, _Owner] = {}
        """the owner of each call this instance holds open, elected by a change to the call and dropped by every change that
        leaves the call with none open"""
        self._closed = False
        """whether this instance closed the journal; a later close does nothing"""
        self._resumable = Event()
        """set while a resume may be served: cleared by :meth:`hold_resumes` and set again by :meth:`release_resumes`"""
        self._resumable.set()

    @staticmethod
    def _remove_legacy_layout(owner: Path) -> None:
        """
        Removes the journal of the layout before entry/ whole by its known path, reading no entry in it; a removal an
        earlier instance began and did not end is finished the same way.

        :param owner: the directory the journal lives in.
        """
        legacy, removing = owner / "call", owner / "call.legacy"
        if legacy.exists():
            if removing.exists():
                shutil.rmtree(removing)
            legacy.rename(removing)
        if removing.exists():
            shutil.rmtree(removing)

    def close(self) -> None:
        """
        Ends every owner, with the calls still unanswered, and then this instance's tenancy, after which another instance
        may open the journal. Each such call is answered with a failure in this instance alone: its entry keeps no
        answer, so that the next instance may still answer it by what outlived this one. An owner that a change racing
        the close has retired holds no call open, and is passed over. A second close does nothing.
        """
        if self._closed:
            return
        self._closed = True

        for owner in list(self._owners.values()):
            with suppress(SerialExecutor.Ended):
                owner.submit(owner.end)

        self._tenancy.release()

    def _owner(self, call_id: str) -> _Owner:
        """
        :param call_id: a call.
        :return: the call's owner; of the callers electing it at the same time, one's candidate is stored by a single
            setdefault, and every other one's ends at once. An owner stored once the close had begun, which the close may
            not have listed, is ended here.
        :raises SerialExecutor.Ended: when the journal is closed and the call has no owner.
        """
        owner = self._owners.get(call_id)
        if owner is not None:
            return owner
        if self._closed:
            raise SerialExecutor.Ended(f"the call journal is closed; call {call_id} has no owner")
        candidate = _Owner(f"call-journal[{call_id}]")
        owner = self._owners.setdefault(call_id, candidate)
        if owner is not candidate:
            candidate.retire()
        elif self._closed:
            self._drop(call_id, candidate)
            raise SerialExecutor.Ended(f"the call journal closed as call {call_id} elected its owner")
        return owner

    def _drop(self, call_id: str, owner: _Owner) -> None:
        """
        Drops a call's owner: a later change elects a fresh one, which finds the call's answer in its entry.

        :param call_id: the call.
        :param owner: its owner.
        """
        if self._owners.get(call_id) is owner:
            del self._owners[call_id]
        owner.retire()

    def _on_owner(self, call_id: str, change: Callable[[_Owner], T]) -> T:
        """
        :param call_id: the call.
        :param change: a change to the call, given its owner.
        :return: the change's outcome, once the call's owner has run it; an owner dropped meanwhile is elected anew.
        :raises SerialExecutor.Ended: when the journal is closed.
        """
        while True:
            owner = self._owner(call_id)
            try:
                return owner.submit(functools.partial(self._settled, owner, call_id, change))
            except SerialExecutor.Ended:
                if self._closed:
                    raise

    def _settled(self, owner: _Owner, call_id: str, change: Callable[[_Owner], T]) -> T:
        """
        Runs a change to a call on its owner, and then drops the owner unless this instance holds the call open.

        :param owner: the owner of the call.
        :param call_id: the call.
        :param change: the change, given the owner.
        :return: the change's outcome.
        """
        try:
            return change(owner)
        finally:
            if call_id not in owner.open:
                self._drop(call_id, owner)

    def _path(self, call_id: str) -> Path:
        if call_id != Path(call_id).name or not call_id:
            raise NoCallError(call_id)
        return self._directory / f"{call_id}.json"

    def _write(self, entry: dict[str, Any]) -> None:
        path = self._path(entry["id"])
        temporary = path.with_name(f"{path.name}.tmp")
        temporary.write_text(json.dumps(entry))
        temporary.replace(path)

    def receive(self, call_id: str, tool: str, arguments: Any) -> bool:
        """
        Records a call before its work starts, unless the journal already holds the call id, whose entry is then left
        as it is.

        :param call_id: the id the hop before this server sent in X-Brain-Call-Id.
        :param tool: the tool called.
        :param arguments: the call's arguments.
        :return: whether the call was recorded, and so is to be run.
        :raises NoCallError: when the call id cannot name an entry of the journal.
        """
        with DescriptorExhaustion.watched("the call journal's record of a received call"):
            path = self._path(call_id)
            instance = {"pid": self._self.pid, "start": self._self.start}
            entry = {"id": call_id, "tool": tool, "arguments": arguments, "received": datetime.now(UTC).isoformat(), "instance": instance}
            return self._on_owner(call_id, lambda owner: self._record(owner, path, entry))

    def _record(self, owner: _Owner, path: Path, entry: dict[str, Any]) -> bool:
        """
        :param owner: the owner of the call.
        :param path: the call's entry.
        :param entry: the entry of the call received.
        :return: whether the call was recorded: the journal held no entry of its id.
        """
        call_id = entry["id"]
        if call_id in owner.open or path.exists():
            return False
        owner.open[call_id] = Future()
        try:
            self._write(entry)
        except BaseException:
            del owner.open[call_id]
            raise
        return True

    def claim(self, call_id: str) -> None:
        """
        Makes this instance the one that answers a call an ended instance received, leaving the call's entry as it is: a
        ``resume`` of the call waits for this instance's ``finish`` of it.

        :param call_id: the call.
        """
        self._on_owner(call_id, lambda owner: owner.open.setdefault(call_id, Future()))

    def unclaim(self, call_id: str) -> None:
        """
        Gives up this instance's claim of a call it will not answer, if it holds one: the call is answered as a call no live
        instance answers, with its journaled answer or else the restart failure, and a ``resume`` waiting on it is answered
        so. A call this instance does not claim is left as it is.

        :param call_id: a call this instance has not answered.
        """
        self._on_owner(
            call_id, lambda owner: owner.open.pop(call_id).set_result(self._lose(owner, call_id)) if call_id in owner.open else None
        )

    def hold_resumes(self) -> None:
        """
        Holds every ``brain/resume`` request until :meth:`release_resumes`, so that a call an ended instance received is
        claimed before its resumption is served.
        """
        self._resumable.clear()

    def release_resumes(self) -> None:
        """
        Serves the ``brain/resume`` requests :meth:`hold_resumes` held, and every later one.
        """
        self._resumable.set()

    def await_resumable(self) -> None:
        """
        Waits, before a ``brain/resume`` request is served, until :meth:`release_resumes` ends a hold in effect.
        """
        self._resumable.wait()

    def finish(self, call_id: str, result: CallResult) -> None:
        """
        Records a call's answer, unless the call already holds one, which stands because its caller may have read it, and
        releases every ``brain/resume`` waiting on the call. An answer that cannot be recorded ends the call with that
        failure. A call the journal's close ended stays ended with the close's failure, and its answer is not recorded.

        :param call_id: the call.
        :param result: its answer.
        """
        with DescriptorExhaustion.watched("the call journal's record of a call's answer"):
            try:
                self._on_owner(call_id, lambda owner: self._answer(owner, call_id, result))
            except SerialExecutor.Ended:
                log.warning("The answer of call %s is not recorded: the journal is closed", call_id)

    def _answer(self, owner: _Owner, call_id: str, result: CallResult) -> None:
        """
        :param owner: the owner of the call.
        :param call_id: the call.
        :param result: its answer, recorded unless the call holds one.
        """
        ending = owner.open.get(call_id)

        # the answer the entry holds, or the failure to record one
        try:
            entry = self._record_answer(call_id, result)
        except BaseException as e:
            if ending is not None and not ending.done():
                text = f"Error: the answer of call {call_id} could not be recorded: {type(e).__name__}: {e}"
                ending.set_result(CallResult(text, True))
            raise

        # the resumes waiting on the call, which is answered
        if ending is not None:
            del owner.open[call_id]
            if not ending.done():
                ending.set_result(
                    CallResult(entry["result"]["text"], entry["result"].get("is_error", False), entry["result"].get("structured"))
                )

    def _record_answer(self, call_id: str, result: CallResult) -> dict[str, Any]:
        """
        :param call_id: the call.
        :param result: its answer, recorded in its entry unless the entry holds one.
        :return: the entry, which holds an answer.
        """
        entry = json.loads(self._path(call_id).read_text())
        if "result" not in entry:
            entry["result"] = {"text": result.text, "is_error": result.is_error}
            if result.structured is not None:
                entry["result"]["structured"] = result.structured
            entry["finished"] = datetime.now(UTC).isoformat()
            self._write(entry)
        return entry

    def resume(self, call_id: str) -> CallResult:
        """
        :param call_id: the call.
        :return: the call's answer: the one journaled; for a call this instance answers, the answer it is given or the
            failure that ended it, once it has one; otherwise, for a call whose instance ended or closed the journal
            before answering it, a failure naming the restart, journaled as the call's answer.
        :raises NoCallError: when the journal holds no such call.
        """
        with DescriptorExhaustion.watched("the call journal's record of a resumed call"):
            while True:
                # the end of a call this instance answers, held by the call's owner if it has one
                owner = self._owners.get(call_id)
                ending = owner.open.get(call_id) if owner is not None else None
                if ending is not None:
                    return ending.result()

                # the answer, or else, for work that ran only in an instance that is gone, the restart
                entry = self._entry(call_id)
                if entry.get("result"):
                    return CallResult(entry["result"]["text"], entry["result"].get("is_error", False), entry["result"].get("structured"))
                lost = self._on_owner(call_id, lambda owner: self._lose(owner, call_id))
                if lost is not None:
                    return lost

    def _entry(self, call_id: str) -> dict[str, Any]:
        """
        :param call_id: the call.
        :return: the call's journaled entry.
        :raises NoCallError: when the journal holds no such call.
        """
        try:
            return json.loads(self._path(call_id).read_text())
        except FileNotFoundError as e:
            raise NoCallError(call_id) from e

    def _lose(self, owner: _Owner, call_id: str) -> CallResult | None:
        """
        :param owner: the owner of the call.
        :param call_id: a call no live instance answers.
        :return: the call's answer: the one journaled, or else a failure naming the restart, journaled as its answer; None
            when this instance claimed the call meanwhile, so that its ``finish`` answers it.
        :raises NoCallError: when the journal holds no such call.
        """
        if call_id in owner.open:
            return None
        entry = self._entry(call_id)
        if entry.get("result"):
            return CallResult(entry["result"]["text"], entry["result"].get("is_error", False), entry["result"].get("structured"))
        text = f"Error: serena restarted while call {call_id} ({entry.get('tool', '')}) ran; its work was lost"
        entry["result"] = {"text": text, "is_error": True}
        entry["finished"] = datetime.now(UTC).isoformat()
        self._write(entry)
        return CallResult(text, True)

    def retire(self, call_id: str) -> None:
        """
        Removes an answered call's entry: the hop that received its answer holds it or has delivered it, so no hop will
        ask for it again.

        :param call_id: the call.
        :raises NoCallError: when the journal holds no such call.
        :raises UnansweredError: when the call has no answer yet; its entry is left as it is.
        """
        self._on_owner(call_id, lambda owner: self._remove(call_id))

    def _remove(self, call_id: str) -> None:
        """
        :param call_id: an answered call, whose entry is removed.
        :raises NoCallError: when the journal holds no such call.
        :raises UnansweredError: when the call has no answer yet.
        """
        path = self._path(call_id)
        try:
            entry = json.loads(path.read_text())
        except FileNotFoundError as e:
            raise NoCallError(call_id) from e
        if "result" not in entry:
            raise UnansweredError(call_id)
        path.unlink(missing_ok=True)


class JournaledCallHandler:
    """
    FastMCP's handler of ``tools/call`` requests, wrapped so that a call whose HTTP request names a call id in
    X-Brain-Call-Id is journaled before its work starts and its answer is journaled where its work ends, in FastMCP's
    session task, which the end of the request's connection does not end. A call id the journal already holds is not run
    again: the call is answered as ``brain/resume`` answers it.
    """

    def __init__(
        self, handler: Callable[[ServerRequestContext, CallToolRequestParams], Awaitable[CallToolResult]], journal: CallJournal
    ) -> None:
        """
        :param handler: the handler FastMCP registered for ``tools/call``.
        :param journal: the journal.
        """
        self._handler = handler
        self._journal = journal

    async def __call__(self, ctx: ServerRequestContext, params: CallToolRequestParams) -> CallToolResult:
        # the call id the HTTP request carrying the call names
        call_id = _call_id(ctx)
        if not call_id:
            return await self._handler(ctx, params)

        # the call, recorded before its work starts, or answered from the journal when the journal already holds it
        try:
            fresh = self._journal.receive(call_id, params.name, params.arguments)
        except NoCallError:
            return _tool_result(CallResult(f"Error: {CALL_ID_HEADER} {call_id!r} cannot name a call of serena's journal", True))
        if not fresh:
            await anyio.to_thread.run_sync(self._journal.await_resumable, abandon_on_cancel=True)
            return _tool_result(await anyio.to_thread.run_sync(self._journal.resume, call_id, abandon_on_cancel=True))
        return await self._run_journaled(ctx, params, call_id)

    async def _run_journaled(self, ctx: ServerRequestContext, params: CallToolRequestParams, call_id: str) -> CallToolResult:
        """
        Runs a call the journal received fresh, its answer journaled where it ends, however it ends.

        :param ctx: the request context of the call
        :param params: the call's parameters
        :param call_id: the id of the call
        :return: the call's answer
        """
        token = CALL_ID_VAR.set(call_id)
        try:
            response = await self._handler(ctx, params)
        except BaseException as e:
            self._journal.finish(
                call_id, CallResult(f"Error: call {call_id} ({params.name}) ended before it answered: {type(e).__name__}", True)
            )
            raise
        finally:
            CALL_ID_VAR.reset(token)
        self._journal.finish(call_id, _journaled(response))
        return response


class CallJournalLayer:
    """
    The ASGI layer around serena's streamable-http listener that answers ``brain/resume`` and ``brain/retire``, which
    FastMCP, refusing a method it does not know, cannot. Every other request is passed on to the listener as it came.
    """

    def __init__(self, app: Any, journal: CallJournal, path: str) -> None:
        """
        :param app: the listener's ASGI application.
        :param journal: the journal.
        :param path: the listener's MCP endpoint.
        """
        self._app = app
        self._journal = journal
        self._path = path

    async def __call__(self, scope: dict[str, Any], receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST" or scope["path"] != self._path:
            await self._app(scope, receive, send)
            return

        # the body, read once here and replayed to the listener
        body = await _read_body(receive)
        delivered = False

        async def replay() -> dict[str, Any]:
            nonlocal delivered
            if delivered:
                return await receive()
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}

        # a resume answered here, and every other request passed on
        message = _decode(body)
        if message.get("method") == RESUME_METHOD:
            await self._answer_resume(message, send)
            return
        if message.get("method") == RETIRE_METHOD:
            await self._answer_retire(message, send)
            return
        await self._app(scope, replay, send)

    async def _answer_resume(self, message: dict[str, Any], send: Send) -> None:
        request_id = message.get("id")
        call_id = (message.get("params") or {}).get("call_id")
        if not call_id or not isinstance(call_id, str):
            error = {"code": -32602, "message": f"{RESUME_METHOD}: params must name a call_id"}
            await _respond(send, {"jsonrpc": "2.0", "id": request_id, "error": error})
            return
        try:
            await anyio.to_thread.run_sync(self._journal.await_resumable, abandon_on_cancel=True)
            result = await anyio.to_thread.run_sync(self._journal.resume, call_id, abandon_on_cancel=True)
        except NoCallError:
            error = {"code": NO_CALL_CODE, "message": f"the journal of serena holds no call {call_id}"}
            await _respond(send, {"jsonrpc": "2.0", "id": request_id, "error": error})
            return
        answer: dict[str, Any] = {"content": [{"type": "text", "text": result.text}], "isError": result.is_error}
        if result.structured is not None:
            answer["structuredContent"] = result.structured
        await _respond(send, {"jsonrpc": "2.0", "id": request_id, "result": answer})

    async def _answer_retire(self, message: dict[str, Any], send: Send) -> None:
        """
        Answers ``brain/retire``: the hop before serena holds the call's answer, so the call's entry leaves the journal. A
        call the journal does not hold is one already retired, answered as retired; a call with no answer yet is refused
        and its entry left as it is.
        """
        request_id = message.get("id")
        call_id = (message.get("params") or {}).get("call_id")
        if not call_id or not isinstance(call_id, str):
            error = {"code": -32602, "message": f"{RETIRE_METHOD}: params must name a call_id"}
            await _respond(send, {"jsonrpc": "2.0", "id": request_id, "error": error})
            return
        try:
            await anyio.to_thread.run_sync(self._journal.retire, call_id)
        except NoCallError:
            pass
        except UnansweredError:
            error = {"code": -32000, "message": f"{RETIRE_METHOD}: the call {call_id} has no answer yet"}
            await _respond(send, {"jsonrpc": "2.0", "id": request_id, "error": error})
            return
        await _respond(send, {"jsonrpc": "2.0", "id": request_id, "result": {}})


def _call_id(ctx: ServerRequestContext) -> str:
    """
    :param ctx: the context of the request being handled.
    :return: the call id in X-Brain-Call-Id of the HTTP request that carried the request being handled, or "" when there
        is no such request or it names none.
    """
    headers = getattr(ctx.request, "headers", None)
    return headers.get(CALL_ID_HEADER, "") if headers is not None else ""


def _journaled(response: CallToolResult) -> CallResult:
    """
    :param response: the answer FastMCP's handler gave a ``tools/call``.
    :return: the answer as the journal keeps it: the text of its content, whether it is a failure, and its structured content.
    """
    text = "".join(getattr(item, "text", "") for item in getattr(response, "content", []))
    return CallResult(text, bool(getattr(response, "is_error", False)), getattr(response, "structured_content", None))


def _tool_result(result: CallResult) -> CallToolResult:
    """
    :param result: an answer the journal keeps.
    :return: the answer as a ``tools/call`` result.
    """
    return CallToolResult(
        content=[TextContent(type="text", text=result.text)], structured_content=result.structured, is_error=result.is_error
    )


def _decode(body: bytes) -> dict[str, Any]:
    try:
        message = json.loads(body)
    except ValueError:
        return {}
    return message if isinstance(message, dict) else {}


async def _read_body(receive: Receive) -> bytes:
    body = bytearray()
    while True:
        event = await receive()
        if event["type"] != "http.request":
            return bytes(body)
        body.extend(event.get("body", b""))
        if not event.get("more_body"):
            return bytes(body)


async def _respond(send: Send, message: dict[str, Any]) -> None:
    body = json.dumps(message).encode()
    headers = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]
    await send({"type": "http.response.start", "status": 200, "headers": headers})
    await send({"type": "http.response.body", "body": body})

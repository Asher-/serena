"""
Serena's journal of the calls it serves: one file per call under ``<root>/<owner>/call``, keyed by the call id the hop
before serena sends in X-Brain-Call-Id, so that the instance after a restart answers ``brain/resume`` for a call an ended
instance received. The journal is held by the one instance ``<root>/<owner>/instance.json`` names until it is closed or
its process ends, and refuses to open while another live instance holds it (:class:`_Tenancy`). The owner is ``serena``
for the daemon on :data:`DEFAULT_PORT` and for a serena listening on no port, and ``serena-<port>`` for a serena listening
on any other port (:func:`daemon_owner`).
"""

import json
import os
import queue
import shutil
import tempfile
import threading
from collections.abc import Awaitable, Callable
from concurrent.futures import Future
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import anyio
import psutil
from mcp.server import ServerRequestContext
from mcp.types import CallToolRequestParams, CallToolResult, TextContent

from solidlsp.util import supervise
from solidlsp.util.descriptor_exhaustion import DescriptorExhaustion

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

    def alive(self) -> bool:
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
    An instance's tenancy of a journal. ``<owner>/instance.json`` names the one instance that holds the journal. An
    instance takes a journal no instance holds by creating that file; it takes over from a holder that ended by being the
    first to create ``<owner>/instance.<pid>-<start>.next`` for that holder, and then naming itself in ``instance.json``; a
    successor that ended before naming itself is taken over from the same way. Each file is created whole under its final
    name by a hard link, which fails when the name exists, so of instances taking the journal at once exactly one takes it.
    """

    def __init__(self, owner: Path, instance: _Instance) -> None:
        """
        :param owner: the directory of the journal's owner.
        :param instance: the instance taking the journal.
        """
        self._owner = owner
        self._instance = instance
        self._holder = owner / "instance.json"

    def take(self) -> None:
        """
        Makes this instance the journal's holder.

        :raises JournalHeldError: when another live instance holds the journal, or this instance holds it already.
        """
        descriptor, name = tempfile.mkstemp(dir=self._owner, suffix=".tmp")
        named = Path(name)
        try:
            with os.fdopen(descriptor, "w") as file:
                json.dump({"instance": {"pid": self._instance.pid, "start": self._instance.start}}, file)

            # each attempt that fails was overtaken by another instance's change to the tenancy, which the next one reads
            while not self._took(named):
                continue
        finally:
            named.unlink(missing_ok=True)

    def release(self) -> None:
        """
        Ends this instance's tenancy, after which another instance may take the journal.
        """
        if self._read(self._holder) == self._instance:
            self._holder.unlink(missing_ok=True)

    def _took(self, named: Path) -> bool:
        """
        :param named: a file naming this instance.
        :return: whether this instance took the journal; False when another instance changed the tenancy meanwhile.
        :raises JournalHeldError: when a live instance holds the journal.
        """
        # the journal, held by none, taken by naming this instance its holder
        try:
            os.link(named, self._holder)
            return True
        except FileExistsError:
            pass

        # the holder, and the successors that took over from it and ended before naming themselves its holder
        holder = self._read(self._holder)
        if holder is None:
            return False
        chain: list[Path] = []
        current = holder
        while True:
            if current.alive():
                raise JournalHeldError(f"another live instance of serena holds {self._holder}, so the calls under it are that instance's")
            successor = self._owner / f"instance.{current.pid}-{current.start}.next"
            chain.append(successor)
            try:
                os.link(named, successor)
                break
            except FileExistsError:
                following = self._read(successor)
            if following is None:
                return False
            current = following

        # the takeover, made only while the holder read is still the one named, so that no later holder is displaced
        if self._read(self._holder) != holder:
            chain[-1].unlink(missing_ok=True)
            return False
        os.replace(named, self._holder)
        for successor in chain:
            successor.unlink(missing_ok=True)
        return True

    @staticmethod
    def _read(path: Path) -> _Instance | None:
        """
        :param path: a file naming an instance.
        :return: the instance it names, or None when there is no such file.
        """
        try:
            return _Instance.of(json.loads(path.read_text()))
        except FileNotFoundError:
            return None
        except ValueError:
            return _Instance(0, "")


@dataclass(frozen=True)
class _Operation:
    """A change to the journal, run on the owner thread of the call it changes, and the future its outcome is delivered to."""

    run: Callable[[], Any]
    """the change, returning its outcome."""
    outcome: Future
    """the future the change's outcome, or its failure, is delivered to."""


class _Owner:
    """
    The owner of the calls of a journal keyed to it: a thread that runs the changes to those calls one after another, in
    the order they are asked for, and the state of those calls, changed on that thread alone.
    """

    def __init__(self, name: str) -> None:
        """
        :param name: the name of the owner thread.
        """
        self.open: dict[str, threading.Event] = {}
        """the calls of this owner the instance answers, each with the event set when it is answered."""
        self.released: dict[str, int] = {}
        """the calls of this owner the instance still answers after it closed the journal, each with its signal's write end."""

        self._operations: queue.SimpleQueue[_Operation] = queue.SimpleQueue()
        threading.Thread(target=self._own, name=name, daemon=True).start()

    def _own(self) -> None:
        """
        Runs the changes to this owner's calls, one after another, for as long as the process runs.
        """
        while True:
            operation = self._operations.get()
            if not operation.outcome.set_running_or_notify_cancel():
                continue
            try:
                operation.outcome.set_result(operation.run())
            except BaseException as e:
                operation.outcome.set_exception(e)

    def post(self, run: Callable[[], Any]) -> Future:
        """
        :param run: a change to this owner's calls.
        :return: the future its outcome is delivered to once the owner thread has run it.
        """
        outcome: Future = Future()
        self._operations.put(_Operation(run, outcome))
        return outcome

    def submit(self, run: Callable[[], Any]) -> Any:
        """
        :param run: a change to this owner's calls.
        :return: its outcome, once the owner thread has run it.
        """
        return self.post(run).result()


class CallJournal:
    """
    The calls this instance and the ones before it received, opened under the tenancy that admits one live instance. Every
    change to a call runs on the owner its call id is keyed to, after the changes to that owner's calls asked for before
    it, so that a change waits on no call of another owner; a call's entry is read by its id on any thread, since each
    entry is replaced whole.
    """

    _OWNERS = 8
    """the number of owners the calls are keyed to."""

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

        # the journal of the layout before entry/, removed whole by its known path, reading no entry in it; a removal an
        # earlier instance began and did not end is finished the same way
        legacy, removing = owner / "call", owner / "call.legacy"
        if legacy.exists():
            if removing.exists():
                shutil.rmtree(removing)
            legacy.rename(removing)
        if removing.exists():
            shutil.rmtree(removing)
        self._directory.mkdir(exist_ok=True)

        # the owners of the calls
        self._owners = tuple(_Owner(f"call-journal-{i}") for i in range(self._OWNERS))

    def close(self) -> None:
        """
        Ends this instance's tenancy, after which another instance may open the journal. A call this instance still
        answers is answered as before, and a ``resume`` of it in the next instance waits for that answer.
        """
        # the signals of the calls still answered, each owner giving them to its own calls
        releases = [owner.post(lambda owner=owner: self._release(owner)) for owner in self._owners]
        for release in releases:
            release.result()

        self._tenancy.release()

    def _owner(self, call_id: str) -> _Owner:
        """
        :param call_id: a call.
        :return: the owner the call is keyed to.
        """
        return self._owners[hash(call_id) % len(self._owners)]

    def _path(self, call_id: str) -> Path:
        if call_id != Path(call_id).name or not call_id:
            raise NoCallError(call_id)
        return self._directory / f"{call_id}.json"

    def _signal(self, call_id: str) -> Path:
        """
        :param call_id: a call.
        :return: the named pipe whose write end an instance that closed the journal while answering the call holds open
            until it answers the call or ends.
        """
        return self._directory / f"{call_id}.fifo"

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
            owner = self._owner(call_id)
            return owner.submit(lambda: self._record(owner, path, entry))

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
        owner.open[call_id] = threading.Event()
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
        owner = self._owner(call_id)
        owner.submit(lambda: owner.open.setdefault(call_id, threading.Event()))

    def finish(self, call_id: str, result: CallResult) -> None:
        """
        Records a call's answer, unless the call already holds one, which stands because its caller may have read it, and
        releases every ``brain/resume`` waiting on the call.

        :param call_id: the call.
        :param result: its answer.
        """
        with DescriptorExhaustion.watched("the call journal's record of a call's answer"):
            owner = self._owner(call_id)
            owner.submit(lambda: self._answer(owner, call_id, result))

    def _answer(self, owner: _Owner, call_id: str, result: CallResult) -> None:
        """
        :param owner: the owner of the call.
        :param call_id: the call.
        :param result: its answer, recorded unless the call holds one.
        """
        # the answer
        entry = json.loads(self._path(call_id).read_text())
        if "result" not in entry:
            entry["result"] = {"text": result.text, "is_error": result.is_error}
            entry["finished"] = datetime.now(UTC).isoformat()
            self._write(entry)

        # the resumes waiting in this instance, and those waiting in the instance after it
        event = owner.open.pop(call_id, None)
        if event is not None:
            event.set()
        writer = owner.released.pop(call_id, None)
        if writer is not None:
            os.close(writer)
            self._signal(call_id).unlink(missing_ok=True)

    def _release(self, owner: _Owner) -> None:
        """
        Gives each call of an owner this instance still answers a signal that a ``resume`` of it in the next instance
        waits on.

        :param owner: the owner of the calls.
        """
        for call_id in owner.open:
            signal = self._signal(call_id)
            signal.unlink(missing_ok=True)
            os.mkfifo(signal)
            reader = os.open(signal, os.O_RDONLY | os.O_NONBLOCK)
            try:
                owner.released[call_id] = os.open(signal, os.O_WRONLY | os.O_NONBLOCK)
            finally:
                os.close(reader)

    def resume(self, call_id: str) -> CallResult:
        """
        :param call_id: the call.
        :return: the call's answer: the one journaled; once it is answered, for a call this instance answers or another
            live instance received; otherwise, for a call whose instance ended before answering it, a failure naming the
            restart, journaled as the call's answer.
        :raises NoCallError: when the journal holds no such call.
        """
        with DescriptorExhaustion.watched("the call journal's record of a resumed call"):
            path = self._path(call_id)
            owner = self._owner(call_id)
            while True:
                # the call's work, waited for where it runs: in this instance, or in one that closed the journal
                event = owner.open.get(call_id)
                if event is not None:
                    event.wait()
                else:
                    self._await_signal(call_id)

                # the answer, or else, for work that ran only in an instance that is gone, the restart
                try:
                    entry = json.loads(path.read_text())
                except FileNotFoundError as e:
                    raise NoCallError(call_id) from e
                if entry.get("result"):
                    return CallResult(entry["result"]["text"], entry["result"].get("is_error", False))
                lost = owner.submit(lambda: self._lose(owner, call_id))
                if lost is not None:
                    return lost

    def _await_signal(self, call_id: str) -> None:
        """
        Returns once no instance holds the write end of the call's signal open: at once when there is no signal, and
        otherwise when the instance holding it answers the call or ends.

        :param call_id: the call.
        """
        try:
            reader = os.open(self._signal(call_id), os.O_RDONLY | os.O_NONBLOCK)
        except FileNotFoundError:
            return
        try:
            os.set_blocking(reader, True)
            os.read(reader, 1)
        finally:
            os.close(reader)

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
        try:
            entry = json.loads(self._path(call_id).read_text())
        except FileNotFoundError as e:
            raise NoCallError(call_id) from e
        if entry.get("result"):
            return CallResult(entry["result"]["text"], entry["result"].get("is_error", False))
        text = f"Error: serena restarted while call {call_id} ({entry.get('tool', '')}) ran; its work was lost"
        entry["result"] = {"text": text, "is_error": True}
        entry["finished"] = datetime.now(UTC).isoformat()
        self._write(entry)
        self._signal(call_id).unlink(missing_ok=True)
        return CallResult(text, True)

    def retire(self, call_id: str) -> None:
        """
        Removes an answered call's entry: the hop that received its answer holds it or has delivered it, so no hop will
        ask for it again.

        :param call_id: the call.
        :raises NoCallError: when the journal holds no such call.
        :raises UnansweredError: when the call has no answer yet; its entry is left as it is.
        """
        self._owner(call_id).submit(lambda: self._remove(call_id))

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
        tool = params.name
        try:
            fresh = self._journal.receive(call_id, tool, params.arguments)
        except NoCallError:
            return _tool_result(CallResult(f"Error: {CALL_ID_HEADER} {call_id!r} cannot name a call of serena's journal", True))
        if not fresh:
            return _tool_result(await anyio.to_thread.run_sync(self._journal.resume, call_id, abandon_on_cancel=True))

        # the call's work, whose answer is journaled where it ends, however it ends
        token = CALL_ID_VAR.set(call_id)
        try:
            response = await self._handler(ctx, params)
        except BaseException as e:
            self._journal.finish(call_id, CallResult(f"Error: call {call_id} ({tool}) ended before it answered: {type(e).__name__}", True))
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
            result = await anyio.to_thread.run_sync(self._journal.resume, call_id, abandon_on_cancel=True)
        except NoCallError:
            error = {"code": NO_CALL_CODE, "message": f"the journal of serena holds no call {call_id}"}
            await _respond(send, {"jsonrpc": "2.0", "id": request_id, "error": error})
            return
        content = [{"type": "text", "text": result.text}]
        await _respond(send, {"jsonrpc": "2.0", "id": request_id, "result": {"content": content, "isError": result.is_error}})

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
    :return: the answer as the journal keeps it: the text of its content and whether it is a failure.
    """
    text = "".join(getattr(item, "text", "") for item in getattr(response, "content", []))
    return CallResult(text, bool(getattr(response, "is_error", False)))


def _tool_result(result: CallResult) -> CallToolResult:
    """
    :param result: an answer the journal keeps.
    :return: the answer as a ``tools/call`` result.
    """
    return CallToolResult(content=[TextContent(type="text", text=result.text)], is_error=result.is_error)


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

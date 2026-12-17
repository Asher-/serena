"""
A structural backend's bridge: a long-lived supervised process answering length-prefixed JSON requests. A bridge
outlives serena, so the next instance adopts a live one instead of starting another beside it
(pg://brain/daemon/restart/readoption). Its stdin is a FIFO that gives it no end of file
(pg://brain/daemon/restart/stream), so a stop serena means reaches it by signal
(pg://brain/daemon/restart/cancellation).
"""

import json
import logging
import struct
import subprocess
import sys
import threading
from collections.abc import Callable, Hashable, Iterable, Sequence
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path
from secrets import token_hex
from typing import Any, ClassVar

from solidlsp.ls_survival import HOLDINGS, KeptState, KeptStates
from solidlsp.structural.errors import ParseError
from solidlsp.util import supervise
from solidlsp.util.descriptor_exhaustion import DescriptorExhaustion
from solidlsp.util.serial_executor import SerialExecutor

log = logging.getLogger(__name__)

_LENGTH = struct.Struct("<I")
"""The prefix of every frame, in both directions."""

_STOP_SECONDS = 2.0
"""How long a bridge has to end on its terminate signal before it is killed."""

BRIDGE_KIND = "solidlsp.structural_bridge"
"""The waiting kind of a bridge's record."""

_ADOPTION_SECONDS = 60.0
"""
How long an adopted bridge has to answer. It may first be finishing a request an ended instance sent; one that does
not answer is reading the rest of a request that instance left half written, and will never answer.
"""


def frame(body: bytes) -> bytes:
    """
    :param body: the encoded message.
    :return: the message as a bridge reads and writes it.
    """
    return _LENGTH.pack(len(body)) + body


@dataclass
class BridgeState(KeptState):
    """What the next instance needs to take a bridge over."""

    stdout_offset: int = 0
    """an offset of the bridge's stdout at a frame's first byte, below which every byte has been consumed."""
    session: str | None = None
    """the key of the session the bridge serves, or None for a bridge that names no session: one started outside any session
    or for a connection keyed by no text, or one whose state was written before states named a session. A next instance
    gives such a bridge to a first use of no session alone, and no session's end stops it."""


class BridgeStates(KeptStates[BridgeState]):
    """
    The state files of the bridges that run one command for one session, or of those that run it outside any session. One
    command runs in as many bridges as serena has sessions, and a first use of it takes a bridge of its own session alone.
    """

    KIND = "bridge"
    STATE_TYPE = BridgeState

    def __init__(self, command: Sequence[str], processes: supervise.Processes = supervise.PROCESSES, session: str | None = None) -> None:
        """
        :param command: the command the bridges run.
        :param processes: the reader of the start times of the instances the states name, this one included.
        :param session: the key of the session the bridges serve, or None for the bridges of no session.
        """
        super().__init__(list(command) if session is None else [list(command), session], processes)

    def session(self) -> str | None:
        """
        :return: the key of the session the bridges serve, as a state names it; None when none is left or they serve none.
        """
        return next((state.session for state in self._states()), None)

    def stop_every(self) -> None:
        """
        Stops each of the bridges that no live instance uses, as the instance that started it would have at the end of its
        session.
        """
        while (state := HOLDINGS.take_or_take_over(self)) is not None:
            log.info("Stopping bridge %s, whose session has ended", state.record)
            with supervise.Record.load(Path(state.record)) as record:
                record.stop()
            # the outcome is now there to consume
            self._gone(state)


class BridgesLeftToSessions:
    """
    The bridges ended instances left to the sessions they serve, by the ids whose end ends such a session. A bridge is
    stopped by its session's end alone, whether or not this instance has taken it over yet, and by nothing else.
    """

    def __init__(self, ended_ids: Callable[[str], Iterable[Hashable]]) -> None:
        """
        Starts reading the bridge states ended instances left on a thread of its own, so the caller, the agent's
        constructor on the process's main thread, reads no file.

        :param ended_ids: gives, of a session key, the ids whose end ends the session.
        """
        self._states_by_ended_id: Future[dict[Hashable, list[BridgeStates]]] = Future()
        """the index, filled on its own thread, and changed since by the pop of an ended id alone"""
        threading.Thread(target=self._index, args=(ended_ids,), name="BridgesLeftToSessions", daemon=True).start()

    def _index(self, ended_ids: Callable[[str], Iterable[Hashable]]) -> None:
        """
        Indexes the states of every bridge that names a session by the ids whose end ends it, and gives the index to
        :meth:`stop_of`, or the error reading them raised.

        :param ended_ids: gives, of a session key, the ids whose end ends the session.
        """
        try:
            index: dict[Hashable, list[BridgeStates]] = {}
            for states in BridgeStates.everywhere():
                assert isinstance(states, BridgeStates)
                session = states.session()
                for ended_id in ended_ids(session) if session is not None else ():
                    index.setdefault(ended_id, []).append(states)
            self._states_by_ended_id.set_result(index)
        except Exception as error:
            self._states_by_ended_id.set_exception(error)

    def stop_of(self, ended_id: Hashable) -> None:
        """
        Stops the bridges left to the sessions an end has ended, but for those the sessions have used since, once the
        bridge states are indexed.

        :param ended_id: the id that ended.
        :raises Exception: what reading the bridge states raised
        """
        for states in self._states_by_ended_id.result().pop(ended_id, ()):
            states.stop_every()


class StructuralBridge:
    """
    One structural backend instance's bridge. It starts, or adopts, at the first call. Calls are done one at a time on
    the bridge's own thread so concurrent callers do not interleave their frames.
    """

    _of_this_process: ClassVar[set["StructuralBridge"]] = set()
    """the bridges of this process, each until it is released or closed"""

    def __init__(self, command: Sequence[str], language_key: str, session: str | None = None) -> None:
        """
        :param command: the command that starts the bridge.
        :param language_key: the language named by a :class:`ParseError` when the bridge fails.
        :param session: the key of the session the bridge serves, whose bridges alone it adopts; None for a bridge of no
            session, which adopts one of no session.
        """
        self._session = session
        self._command = [str(argument) for argument in command]
        self._language_key = language_key
        self._states = BridgeStates(self._command, session=session)
        self._process: supervise.Popen | None = None
        self._state: BridgeState | None = None
        self._consumed = 0
        self._serial = SerialExecutor("structural-bridge")
        StructuralBridge._of_this_process.add(self)

    @classmethod
    def release_every(cls) -> None:
        """
        Releases every bridge of this process (see :meth:`release`). Serena does this as its process ends, so each bridge it
        holds outlives it and is the next instance's (pg://brain/daemon/restart/readoption).
        """
        for bridge in list(cls._of_this_process):
            bridge.release()

    def call(self, op: str, **payload: Any) -> dict[str, Any]:
        """
        :param op: the operation.
        :param payload: the operation's fields.
        :return: the decoded response.
        """
        return self._serial.run(lambda: self._exchange(op, payload))

    def release(self) -> None:
        """
        Lets go of the bridge without stopping it and ends its owner thread. The bridge's record and its state, which names
        this instance, stay, so the next instance takes the bridge over once this one has ended. A released bridge is not
        used again, and a later :meth:`close` stops nothing. Idempotent.
        """
        StructuralBridge._of_this_process.discard(self)
        try:
            self._serial.run(self._release)
        except SerialExecutor.Ended:
            # released or closed before
            return
        self._serial.retire()

    def close(self) -> None:
        """
        Stops the bridge, removes its state and ends its owner thread; a closed bridge is not used again. Idempotent. A bridge
        released before (see :meth:`release`) is not stopped.
        """
        StructuralBridge._of_this_process.discard(self)
        # the interpreter's finalization runs no daemon thread, and leaves the bridge to no other caller
        if sys.is_finalizing():
            self._close()
            return
        try:
            self._serial.run(self._close)
        except SerialExecutor.Ended:
            # closed before
            return
        self._serial.retire()

    def _exchange(self, op: str, payload: dict[str, Any]) -> dict[str, Any]:
        process = self._ensure_started()
        try:
            self._send(process, {"op": op, **payload})
            response = self._receive(process)
        except OSError as exc:
            stderr = process.stderr.read().decode("utf-8", errors="replace") if process.stderr else ""
            raise ParseError(
                language_key=self._language_key,
                source_preview="",
                detail=f"bridge communication failed: {exc}; stderr:\n{stderr}",
            ) from exc
        self._reclaim(process)
        return json.loads(response)

    def _close(self) -> None:
        process, self._process = self._process, None
        state, self._state = self._state, None
        if process is None or state is None:
            return
        self._stop(process, state)

    def _release(self) -> None:
        self._process = None
        self._state = None

    def _ensure_started(self) -> supervise.Popen:
        # lazy start; replace a bridge that has ended
        if self._process is not None and self._process.poll() is not None:
            assert self._state is not None
            self._stop(self._process, self._state)
            self._process = None
        if self._process is None:
            self._process = self._adopt() or self._start()
        return self._process

    def _start(self) -> supervise.Popen:
        # a bridge outlives the call that starts it, and so names none
        process = supervise.Popen(
            self._command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            call_id="",
            waiting=supervise.Waiting.of(BRIDGE_KIND),
            keep=True,
            held=True,
        )
        # its spec names this instance holder, so the state names it alone
        self._state = BridgeState(record=str(process.record), instance_pid=0, session=self._session)
        self._state.take()
        self._states.save(self._state)
        self._consumed = 0
        return process

    def _adopt(self) -> supervise.Popen | None:
        """
        :return: a live bridge of this bridge's session that this instance took over when it started or an ended instance
            left, now this instance's, or None when no such bridge answers.
        """
        while (state := HOLDINGS.take_or_take_over(self._states)) is not None:
            try:
                process = supervise.Popen.adopt(Path(state.record), state.stdout_offset)
            except FileNotFoundError:
                self._states.remove(state)
                continue
            self._consumed = state.stdout_offset
            if process.poll() is None and self._synchronize(process):
                log.info("Adopted %s bridge %s", self._language_key, state.record)
                self._state = state
                return process
            self._stop(process, state)
        return None

    def _synchronize(self, process: supervise.Popen) -> bool:
        """
        Sends a request of a name no bridge knows, whose answer repeats the name, and consumes stdout from the offset the
        state names through that answer. Whatever the ended instance sent has then been answered and passed over, so the next
        call reads its own answer, and nothing about a call had to be stored while the ended instance ran.

        :param process: an adopted bridge.
        :return: whether the bridge answered in time.
        """
        name = f"adoption-{token_hex(8)}".encode()
        answered = threading.Event()

        def read() -> None:
            try:
                while name not in self._receive(process):
                    pass
                answered.set()
            except OSError as exc:
                DescriptorExhaustion.report(exc, "reading an adopted bridge's answer")

        reader = threading.Thread(target=read, name="bridge-adoption", daemon=True)
        reader.start()
        self._send(process, {"op": name.decode()})
        reader.join(_ADOPTION_SECONDS)
        return answered.is_set()

    def _stop(self, process: supervise.Popen, state: BridgeState) -> None:
        process.terminate()
        try:
            process.wait(timeout=_STOP_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        process.close_streams()
        # the state goes before the row: a crash between leaves a row no state names, whose supervisor ends its process
        self._states.remove(state)
        process.release()

    @staticmethod
    def _send(process: supervise.Popen, request: dict[str, Any]) -> None:
        assert process.stdin is not None
        process.stdin.write(frame(json.dumps(request).encode("utf-8")))
        process.stdin.flush()

    def _receive(self, process: supervise.Popen) -> bytes:
        assert process.stdout is not None
        (length,) = _LENGTH.unpack(_read_exact(process.stdout, _LENGTH.size))
        body = _read_exact(process.stdout, length)
        self._consumed += _LENGTH.size + length
        return body

    def _reclaim(self, process: supervise.Popen) -> None:
        """
        Frees the blocks of stdout the bridge's answers have been read from, once they reach a megabyte past the offset
        the state names. The state names the offset first, so a next instance reads on from a frame's first byte above
        every freed block (bug://brain/multiplexer/stdio/stdout/file/growth).

        :param process: the bridge.
        """
        assert self._state is not None
        if self._consumed - self._state.stdout_offset >= supervise.RECLAIM_BYTES:
            self._state.stdout_offset = self._consumed
            self._states.save(self._state)
            process.reclaim_stdout(self._consumed)


def _read_exact(stream: Any, n: int) -> bytes:
    chunks: list[bytes] = []
    remaining = n
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            raise OSError("bridge closed stdout unexpectedly")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)

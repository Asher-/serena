"""
Serena's adoption, when it starts, of the records an ended instance left, and the continuations that compute the
result of the call that waited on a process.
"""

import contextlib
import logging
import os
import threading
from abc import ABC, abstractmethod
from collections.abc import Collection
from pathlib import Path
from typing import Any, Protocol

from solidlsp.util.descriptor_exhaustion import DescriptorExhaustion
from solidlsp.util.supervise.processes import own_start_time
from solidlsp.util.supervise.record import Record, name_holder_where_watched, records
from solidlsp.util.supervise.service import NotHeld

log = logging.getLogger(__name__)


class Continuation(ABC):
    """
    A tool's own code for the result of the call that waited on a process, computed from what the process's record
    holds for it and from its ended record. The instance that started the process computes the call's result through it
    too, so a restart cannot change the answer (decision://brain/daemon_restart_survival/journal/continuation).
    """

    @abstractmethod
    def result(self, state: Any, record: Record) -> Any:
        """
        :param state: the state the record holds for the continuation.
        :param record: the record of the process, which has ended.
        :return: the call's result, in the form serena answers calls with.
        """

    @abstractmethod
    def failure(self, error: Exception) -> Any:
        """
        :param error: what :meth:`result` raised.
        :return: the call's result when its result could not be computed, in the same form.
        """


class Continuations:
    """The registry of :class:`Continuation` objects by the waiting kind that names each."""

    def __init__(self) -> None:
        self._by_kind: dict[str, Continuation] = {}

    def register(self, kind: str, continuation: Continuation) -> None:
        """
        :param kind: the waiting kind of the processes whose calls the continuation answers.
        :param continuation: the continuation.
        """
        self._by_kind[kind] = continuation

    def get(self, kind: str) -> Continuation | None:
        """
        :param kind: a waiting kind.
        :return: the continuation registered for it, or None.
        """
        return self._by_kind.get(kind)


CONTINUATIONS = Continuations()
"""The continuations of serena's tools, each registered by the module that starts its processes."""


class Calls(Protocol):
    """The journal of the calls serena serves, as startup adoption answers them: serena's ``CallJournal``."""

    def claim(self, call_id: str) -> None:
        """
        :param call_id: a call an ended instance received, which this instance now answers: a resume of it waits for
            :meth:`finish`.
        """

    def finish(self, call_id: str, result: Any) -> None:
        """
        :param call_id: the call.
        :param result: its result.
        """

    def resume(self, call_id: str) -> Any:
        """
        :param call_id: the call.
        :return: its result; for a call no live instance answers and none answered, the failure naming the restart,
            journaled as its result.
        """

    def unclaim(self, call_id: str) -> None:
        """
        :param call_id: a call this instance has not answered; a claim of it is given up, and the call is answered as one
            no live instance answers. A call this instance does not claim is left as it is.
        """


class Adoption:
    """
    Serena's adoption, when it starts, of every record an ended instance left whose outcome no instance has consumed
    (pg://brain/daemon/restart/readoption), but those of kept processes, whose own states take them over. A record naming
    a registered continuation has the continuation's result written to its call's entry once its process has ended; a
    record naming none is waited on and discarded, and its call, if it has one, is answered with the restart failure
    (decision://brain/daemon_restart_survival/journal/continuation). Every live process taken up whose spec names a
    holder names this instance its holder before its call is answered for; one whose holder could not be recorded is
    left for a later instance, and its call, which this instance does not answer, is answered with the restart failure. A
    kept process no state names can never be taken over, so it is stopped. Every record is discarded once its outcome has
    been consumed.
    """

    def __init__(
        self, calls: Calls, kept_kinds: Collection[str], kept_records: Collection[Path], continuations: Continuations = CONTINUATIONS
    ) -> None:
        """
        :param calls: the journal of the calls serena serves.
        :param kept_kinds: the waiting kinds of kept processes.
        :param kept_records: the records some state of a kept process names.
        :param continuations: the registry of continuations.
        """
        self._calls = calls
        self._kept_kinds = set(kept_kinds)
        self._kept_records = {Path(record) for record in kept_records}
        self._continuations = continuations
        self._claimed: set[str] = set()
        """the calls :meth:`claim_calls` claimed whose record :meth:`adopt` has handed to no thread yet, given up as it ends"""

    def adopt(self, skip: Collection[Path] = ()) -> list[threading.Thread]:
        """
        Takes up every such record, each on a thread of its own, so that a ``resume`` of a call :meth:`claim_calls` claimed
        waits for its own record alone. A call :meth:`claim_calls` claimed whose record no thread takes up is given up,
        however this ends.

        :param skip: the records of processes this instance holds already.
        :return: the threads taking up the records, each ending once it has consumed its process's outcome or given its call
            up.
        """
        watchers = []
        held = {Path(record) for record in skip}
        pending: list[Record] = []
        try:
            pending = records()
            while pending:
                watcher = self._adopt_one(pending.pop(0), held)
                if watcher is not None:
                    watchers.append(watcher)
        finally:
            for record in pending:
                record.close()
            for call_id in self._claimed:
                self._calls.unclaim(call_id)
        return watchers

    def claim_calls(self, skip: Collection[Path] = ()) -> None:
        """
        Claims the call of every record :meth:`adopt` takes up whose continuation answers it, reading no process's outcome,
        so that a ``resume`` of such a call waits for its answer; :meth:`adopt` gives up each claim no take-up answers for.
        Every record listed is closed, however this ends.

        :param skip: the records of processes this instance holds already.
        """
        held = {Path(record) for record in skip}
        pending = records()
        try:
            for record in pending:
                if not self._left_to_another(record, held) and self._continuation(record) is not None:
                    self._calls.claim(record.call_id)
                    self._claimed.add(record.call_id)
        finally:
            for record in pending:
                record.close()

    def _left_to_another(self, record: Record, held: set[Path]) -> bool:
        """
        :param record: a record listed at startup.
        :param held: the records of processes this instance holds already.
        :return: whether adoption leaves the record alone: its process is held here already, a kept process's state names
            it, or a live instance started it.
        """
        return record.path in held or record.path in self._kept_records or record.waiting.started_by_a_live_instance()

    def _adopt_one(self, record: Record, held: set[Path]) -> threading.Thread | None:
        """
        :param record: a record listed at startup, closed here unless handed to the thread that takes it up.
        :param held: the records of processes this instance holds already.
        :return: the thread taking up the record, which answers for its call from then on; None when it is left to another.
        """
        with contextlib.ExitStack() as unconsumed:
            unconsumed.callback(record.close)
            if self._left_to_another(record, held):
                return None
            watcher = threading.Thread(target=self._take_up_and_consume, args=(record,), name=f"adopted-{record.path.stem}", daemon=True)
            watcher.start()
            unconsumed.pop_all()
            self._claimed.discard(record.call_id)
            return watcher

    def _take_up_and_consume(self, record: Record) -> None:
        """
        Takes up a record, then consumes its process's outcome; when the take-up fails, the record is closed and a claim of
        its call is given up, so that the call is answered with the restart failure.

        :param record: a record listed at startup and left to no other, closed here.
        """
        try:
            self._take_up(record)
        except Exception as e:
            DescriptorExhaustion.report(e, f"taking up the process of {record.path}")
            log.exception("Could not take up the process of %s: %s", record.path, e)
            record.close()
            if record.call_id:
                self._calls.unclaim(record.call_id)
            return
        self._consume(record)

    def _take_up(self, record: Record) -> None:
        """
        :param record: a record an ended instance left.
        :raises OSError: when this instance could not be recorded the holder of its live process; its call is then not
            answered for here, and a later instance takes the process up.
        """
        # a kept process no state names: nothing can take it over
        if record.waiting.kind in self._kept_kinds:
            record.stop()
            return

        # a live process held by this instance, so its supervisor does not end it while this instance waits on it
        if not record.outcome().ended:
            _hold(record)

        # the call: one a continuation answers, which claim_calls claimed, is answered by it once the process ends; any
        # other is answered with the restart failure unless it holds a result
        if self._continuation(record) is None and record.call_id:
            self._calls.resume(record.call_id)

    def _consume(self, record: Record) -> None:
        """
        :param record: a record taken up, whose process is waited on, whose call the continuation answers, and which is
            then discarded and closed.
        """
        with record:
            record.wait()
            continuation = self._continuation(record)
            if continuation is not None:
                try:
                    result = continuation.result(record.waiting.state, record)
                except Exception as error:
                    log.exception("The continuation of %s failed: %s", record.path, error)
                    DescriptorExhaustion.report(error, f"the continuation of the adopted process of {record.path}")
                    result = continuation.failure(error)
                try:
                    self._calls.finish(record.call_id, result)
                except Exception as error:
                    log.exception("Could not answer the call %s of %s: %s", record.call_id, record.path, error)
            record.discard()

    def _continuation(self, record: Record) -> Continuation | None:
        return self._continuations.get(record.waiting.kind) if record.call_id else None


def _hold(record: Record) -> None:
    """
    Names this instance the holder of a live process an ended instance started, so its supervisor does not end it while
    this instance waits on it. A process whose spec names no holder, as the dashboard tray manager's, which serves every
    instance, has no holder its supervisor watches: it is waited on unheld.

    :raises OSError: when the program did not record the holder.
    """
    with contextlib.suppress(NotHeld):
        name_holder_where_watched(record.path, os.getpid(), own_start_time())

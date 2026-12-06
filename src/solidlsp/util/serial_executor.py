"""
A single owner thread that runs submitted work one piece at a time, in submission order.
"""

import contextvars
import functools
import logging
import queue
import threading
from collections import deque
from collections.abc import Callable
from concurrent.futures import Future
from typing import TypeVar

from solidlsp.util.descriptor_exhaustion import DescriptorExhaustion
from solidlsp.util.elected_slot import ElectedSlot

log = logging.getLogger(__name__)

T = TypeVar("T")


class SerialExecutor:
    """
    A single owner thread that runs submitted work one piece at a time, in submission order. Work submitted from the
    owner thread itself runs at once, so a piece of work may submit further work without waiting on itself. A piece of
    work whose end lies on another thread holds back the work submitted after it until that thread resumes the executor
    (see :meth:`hold`), so the owner thread never waits on it. The owner thread ends only once the executor is retired
    (see :meth:`retire`), never by collection, so every owner retires it at its own end; work submitted after that fails
    at once with :class:`SerialExecutor.Ended`.
    """

    class Ended(RuntimeError):
        """The failure of work submitted to an executor after it was retired: that work is not run."""

    class _Work:
        """
        A piece of submitted work, with the failure that completes it instead of running it.
        """

        def __init__(self, run: Callable[[], None], fail: Callable[["SerialExecutor.Ended"], None]) -> None:
            """
            :param run: the work
            :param fail: completes the work with the given failure instead of running it
            """
            self.run = run
            self.fail = fail

    class _Exit:
        """
        Whether the owner thread has begun to end; set by the owner thread alone, read by any submitter.
        """

        def __init__(self) -> None:
            self.begun = False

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
            self.backlog: deque[SerialExecutor._Work] = deque()
            self.retired = False
            """whether the owner thread has taken the retirement from its queue, or was ended by the work it ran"""
            self.ended = False
            """whether the owner thread was ended by the work it ran, so that the work held back fails"""

    _unretired: "set[threading.Thread]" = set()
    """the owner threads started and not yet retired, but for the process-lived ones; see :meth:`unretired`. It holds the
    threads rather than the executors, so it keeps no executor from being collected"""

    _NEVER_STARTED = object()
    """the outcome of the owner thread's election when the executor was retired before any work came"""

    def __init__(self, name: str, process_lived: bool = False, starts_on_first_work: bool = False) -> None:
        """
        :param name: the name of the owner thread
        :param process_lived: whether the owner thread lives as long as the process by design, so that no end of anything
            else retires it; such an executor is never counted unretired
        :param starts_on_first_work: whether the owner thread starts only when the first work is submitted, rather than
            now; of submitters racing to start it, one is elected, and a retire that comes first starts nothing
        """
        self._queue: queue.SimpleQueue[SerialExecutor._Work | SerialExecutor._Resumption | None] = queue.SimpleQueue()
        self._holding = SerialExecutor._Holding()
        self._exit = SerialExecutor._Exit()
        self._thread = threading.Thread(target=self._serve, args=(self._queue, self._holding, self._exit), name=name, daemon=True)
        self._process_lived = process_lived
        # the outcome of the owner thread's election, decided once: the token of the submitter that started it, or
        # _NEVER_STARTED if the executor was retired first
        self._start: ElectedSlot[object] = ElectedSlot()
        if not starts_on_first_work:
            self._start_owner()

    def start(self) -> None:
        """
        Starts the owner thread unless it was started already or the executor was retired before it started.
        """
        self._start_owner()

    def _start_owner(self) -> bool:
        """
        Starts the owner thread unless it was started already or the executor was retired before it started.

        :return: False if the executor was retired before its owner thread started, True otherwise
        """
        token = object()
        elected = self._start.claim(token)
        if elected is token:
            if not self._process_lived:
                SerialExecutor._unretired.add(self._thread)
            try:
                self._thread.start()
            except RuntimeError as e:
                # an owner whose thread cannot start ends at once, so the work submitted to it fails instead of waiting
                log.error(f"The owner thread {self._thread.name} could not start: {e}")
                SerialExecutor._unretired.discard(self._thread)
                self._exit.begun = True
        return elected is not SerialExecutor._NEVER_STARTED

    @classmethod
    def unretired(cls) -> "frozenset[threading.Thread]":
        """
        :return: the owner threads started and not yet retired, but for the process-lived ones, as they stand at the call;
            a thread leaves them at its executor's retire, before it has ended, or as it ends by any other way
        """
        return frozenset(cls._unretired)

    @property
    def name(self) -> str:
        """
        :return: the name of the owner thread
        """
        return self._thread.name

    def is_owner_thread(self) -> bool:
        """
        :return: whether the calling thread is the owner thread
        """
        return threading.current_thread() is self._thread

    def retire(self) -> None:
        """
        Ends the owner thread once it has run every piece of work submitted before this call, including the work held
        back by a hold in effect and the work ending that hold; work submitted after this call, or racing it, fails at
        once with :class:`SerialExecutor.Ended`.
        """
        SerialExecutor._unretired.discard(self._thread)
        if self._start.claim(SerialExecutor._NEVER_STARTED) is SerialExecutor._NEVER_STARTED:
            # no work ever came, so no owner thread exists to end; the work submitted from now on fails at once
            self._exit.begun = True
            SerialExecutor._fail_queued(self._queue)
            return
        self._queue.put(None)

    def end(self) -> None:
        """
        Ends the owner thread with the piece of work now running: every piece submitted that has not run, whether queued or
        held back, fails with :class:`SerialExecutor.Ended`, and so does work submitted after this. Must be called by work
        running on the owner thread.
        """
        if threading.current_thread() is not self._thread:
            raise RuntimeError(f"Only work running on {self._thread.name} may end it")
        SerialExecutor._unretired.discard(self._thread)
        self._holding.ended = True
        self._holding.retired = True

    @staticmethod
    def _serve(
        work_queue: "queue.SimpleQueue[SerialExecutor._Work | SerialExecutor._Resumption | None]",
        holding: "SerialExecutor._Holding",
        exit: "SerialExecutor._Exit",
    ) -> None:
        """
        Runs the pieces of work taken from the queue; while a hold is in effect, the pieces taken are set aside, and run in
        order once the hold ends. Once the queue has yielded None, the pieces taken after it fail, and the thread ends as
        soon as no hold is in effect, failing whatever is still queued.

        :param work_queue: the queue the work is submitted to
        :param holding: the state of the holds
        :param exit: whether the thread has begun to end
        """
        while True:
            SerialExecutor._take(work_queue.get(), holding)

            if holding.retired and not holding.held:
                # a submitter that queues after this finds the exit begun and fails what it queued itself
                exit.begun = True
                SerialExecutor._fail_queued(work_queue)
                return

    @staticmethod
    def _take(item: "SerialExecutor._Work | SerialExecutor._Resumption | None", holding: "SerialExecutor._Holding") -> None:
        """
        Handles one item taken from the queue, which holds nothing alive once this returns: the retirement marks the holds
        retired; a resumption ends the hold; a piece of work runs, is set aside while a hold is in effect, or fails once
        the executor is retired.

        :param item: the item
        :param holding: the state of the holds
        """
        if item is None:
            holding.retired = True
        elif isinstance(item, SerialExecutor._Resumption):
            SerialExecutor._resume(item, holding)
        elif holding.retired:
            item.fail(SerialExecutor.Ended("submitted after the executor was retired"))
        elif holding.held:
            holding.backlog.append(item)
        else:
            item.run()

    @staticmethod
    def _resume(resumption: "SerialExecutor._Resumption", holding: "SerialExecutor._Holding") -> None:
        """
        Ends the hold in effect with the work that ends it, then runs the work held back, in order, until a piece holds
        again; held-back work fails once the executor has ended.

        :param resumption: the resumption of the hold
        :param holding: the state of the holds
        """
        holding.held = False
        resumption.continuation()
        while not holding.held and holding.backlog:
            held_back = holding.backlog.popleft()
            if holding.ended:
                held_back.fail(SerialExecutor.Ended("held back behind the end of the executor"))
            else:
                held_back.run()
            del held_back

    @staticmethod
    def _fail_queued(work_queue: "queue.SimpleQueue[SerialExecutor._Work | SerialExecutor._Resumption | None]") -> None:
        """
        Fails each piece of work queued to an owner thread that has begun to end; each is taken from the queue once, by
        whichever thread takes it.

        :param work_queue: the queue the work is submitted to
        """
        while True:
            try:
                item = work_queue.get_nowait()
            except queue.Empty:
                return
            if isinstance(item, SerialExecutor._Work):
                item.fail(SerialExecutor.Ended("submitted after the executor was retired"))

    def _submit(self, work: "SerialExecutor._Work") -> None:
        """
        :param work: the work to queue to the owner thread; it fails at once if the owner thread has begun to end
        """
        self._queue.put(work)
        if not self._start_owner() or self._exit.begun:
            SerialExecutor._fail_queued(self._queue)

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

        SerialExecutor._start_phase(name, run_phase, lambda error: resume(lambda: then(None, error)))

    @staticmethod
    def _start_phase(name: str, run_phase: Callable[[], None], fail: Callable[[BaseException], None]) -> None:
        """
        Starts the thread of a phase; a phase whose thread cannot start is failed with that, which ends its hold, so the
        work held back still runs.
        """
        try:
            threading.Thread(target=run_phase, name=name, daemon=True).start()
        except RuntimeError as e:
            fail(e)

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
        return functools.partial(SerialExecutor._resumption, self._queue, self._thread.name)

    @staticmethod
    def _resumption(
        work_queue: "queue.SimpleQueue[SerialExecutor._Work | SerialExecutor._Resumption | None]",
        name: str,
        continuation: Callable[[], None],
    ) -> None:
        """
        Queues the end of a hold: the continuation, run on the owner thread in the context variables of the caller, its
        exception logged.

        :param work_queue: the queue of the held owner thread
        :param name: the name of the owner thread
        :param continuation: the work that ends the hold
        """
        context = contextvars.copy_context()

        def logged() -> None:
            try:
                context.run(continuation)
            except Exception as e:
                log.error(f"Error in work resuming {name}: {e}", exc_info=e)

        work_queue.put(SerialExecutor._Resumption(logged))

    def run(self, work: Callable[[], T]) -> T:
        """
        Runs the work on the owner thread, after every piece submitted before it, in the context variables of the caller.

        :param work: the work to run
        :return: the value the work returned
        :raises SerialExecutor.Ended: if the executor was retired before the work was submitted, or as it was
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

        self._submit(SerialExecutor._Work(item, future.set_exception))
        return future.result()

    def post(self, work: Callable[[], None], on_ended: Callable[["SerialExecutor.Ended"], None] | None = None) -> None:
        """
        Queues the work to run on the owner thread, after every piece submitted before it, in the context variables of the
        caller, and returns without waiting for it. An exception the work raises is logged on the owner thread, and reported
        when it is descriptor exhaustion. Work posted once the executor is retired is not run, which is logged.

        :param work: the work to run
        :param on_ended: called with the failure instead of the work, when the work is not run because the executor was
            retired
        """
        name = self._thread.name

        def ended(failure: SerialExecutor.Ended) -> None:
            log.warning(f"Work posted to {name} is not run: {failure}")
            if on_ended is not None:
                on_ended(failure)

        item = functools.partial(SerialExecutor._run_posted, contextvars.copy_context(), work, name)
        self._submit(SerialExecutor._Work(item, ended))

    @staticmethod
    def _run_posted(context: contextvars.Context, work: Callable[[], None], name: str) -> None:
        """
        Runs posted work in the given context variables, logging what it raises and reporting descriptor exhaustion.

        :param context: the context variables of the poster
        :param work: the work
        :param name: the name of the owner thread
        """
        try:
            context.run(work)
        except Exception as e:
            log.error(f"Error in work posted to {name}: {e}", exc_info=e)
            DescriptorExhaustion.report(e, f"work posted to {name}")


class IdleEndingExecutor:
    """
    An owner thread that runs submitted work one piece at a time, in submission order, and ends once no submitted work
    remains; the next work starts another. Work submitted from the owner thread itself runs at once. The executor is retired
    at its user's end (see :meth:`retire`); work submitted after that fails at once with :class:`SerialExecutor.Ended`.

    The work is a list of nodes, each of which is followed by one other, elected once in an :class:`ElectedSlot`. After a piece of
    work comes the next piece, or the end of the owner that ran it. The submitter whose work follows an owner's end starts
    the next owner, so one owner runs at a time, and work that meets an ending owner is run by it or follows its end.
    """

    class _Node:
        """
        A node of the list.
        """

        def __init__(self) -> None:
            self._followed: ElectedSlot[IdleEndingExecutor._Node] = ElectedSlot()

        def follow(self, successor: "IdleEndingExecutor._Node") -> "IdleEndingExecutor._Node":
            """
            :param successor: the node to follow this one unless another already does
            :return: the node that follows this one
            """
            return self._followed.claim(successor)

    class _Work(_Node):
        """
        A piece of submitted work.
        """

        def __init__(self, run: Callable[[], Callable[[], None]]) -> None:
            """
            :param run: runs the work and returns what hands its outcome to its submitter
            """
            super().__init__()
            self._run: Callable[[], Callable[[], None]] | None = run

        def run(self) -> Callable[[], None]:
            """
            Runs the work once and lets go of it, so that nothing the work refers to stays reachable through this node, which
            the executor keeps as the end of its list.

            :return: what hands the work's outcome to its submitter
            """
            run, self._run = self._run, None
            assert run is not None
            return run()

    class _End(_Node):
        """
        The end of an owner, or the beginning of the list.
        """

    class _Retirement(_Node):
        """
        The end of the list, which nothing follows.
        """

    def __init__(self, name: str) -> None:
        """
        :param name: the name of the owner threads
        """
        self._name = name
        self._last: IdleEndingExecutor._Node = IdleEndingExecutor._End()
        """a node at or before the end of the list, from which submitters go on to it"""
        self._owner: threading.Thread | None = None
        """the owner that runs work now, or ran it last"""

    def run(self, work: Callable[[], T]) -> T:
        """
        Runs the work on an owner thread, after every piece submitted before it, in the context variables of the caller.

        :param work: the work to run
        :return: the value the work returned
        :raises SerialExecutor.Ended: if the executor was retired before the work was submitted
        :raises BaseException: whatever the work raised
        """
        return self.submit(work).result()

    def submit(self, work: Callable[[], T]) -> "Future[T]":
        """
        Submits the work to run on an owner thread, after every piece submitted before it, in the context variables of the
        caller, and returns without waiting for it. Work submitted from the owner thread itself runs at once.

        :return: the outcome of the work: the value it returned, or what it raised
        :raises SerialExecutor.Ended: if the executor was retired before the work was submitted
        """
        future: Future[T] = Future()
        if threading.current_thread() is self._owner:
            try:
                future.set_result(work())
            except BaseException as e:
                future.set_exception(e)
            return future

        # the piece of work, handing its outcome to the caller
        submitted = IdleEndingExecutor._Work(functools.partial(IdleEndingExecutor._outcome_of, contextvars.copy_context(), work, future))
        before = self._append(submitted)
        if isinstance(before, IdleEndingExecutor._Retirement):
            raise SerialExecutor.Ended(f"{self._name} has ended, so the work submitted to it is not run")
        if isinstance(before, IdleEndingExecutor._End):
            self._start_owner(submitted)
        return future

    def _start_owner(self, first: "IdleEndingExecutor._Work") -> None:
        """
        Starts an owner for work that found none; with no thread to be had, the caller serves the work itself, so none is
        stranded behind it.

        :param first: the work
        """
        owner = threading.Thread(target=self._serve, args=(first,), name=self._name, daemon=True)
        SerialExecutor._unretired.add(owner)
        try:
            owner.start()
        except RuntimeError:
            SerialExecutor._unretired.discard(owner)
            self._serve(first)

    @staticmethod
    def _outcome_of(context: contextvars.Context, work: Callable[[], T], future: "Future[T]") -> Callable[[], None]:
        """
        Runs a piece of work in the given context variables.

        :return: what hands the work's outcome, its value or what it raised, to the future
        """
        try:
            result = context.run(work)
        except BaseException as e:
            return functools.partial(future.set_exception, e)
        return functools.partial(future.set_result, result)

    def post(self, work: Callable[[], None]) -> None:
        """
        Queues the work to run on an owner thread, after every piece submitted before it, in the context variables of the
        caller, and returns without waiting for it. An exception the work raises is logged on the owner thread. Work posted
        once the executor is retired is not run, which is logged.

        :param work: the work to run
        """
        submitted = IdleEndingExecutor._Work(functools.partial(IdleEndingExecutor._posted, contextvars.copy_context(), work, self._name))
        before = self._append(submitted)
        if isinstance(before, IdleEndingExecutor._Retirement):
            log.warning(f"Work posted to {self._name} is not run: it has ended")
        elif isinstance(before, IdleEndingExecutor._End):
            self._start_owner(submitted)

    @staticmethod
    def _posted(context: contextvars.Context, work: Callable[[], None], name: str) -> Callable[[], None]:
        """
        Runs a piece of posted work in the given context variables, logging what it raises.

        :return: what hands its outcome on, which for posted work is nothing
        """
        SerialExecutor._run_posted(context, work, name)
        return lambda: None

    def retire(self) -> None:
        """
        Ends the executor once it has run every piece of work submitted before this call; work submitted after it fails.
        """
        self._append(IdleEndingExecutor._Retirement())

    def _append(self, node: "IdleEndingExecutor._Node") -> "IdleEndingExecutor._Node":
        """
        Puts a node at the end of the list. Each step past a node follows one that another submitter or an owner put there.

        :param node: the node
        :return: the node it follows; the list's retirement, which it does not follow, where there is one
        """
        before = self._last
        while not isinstance(before, IdleEndingExecutor._Retirement):
            after = before.follow(node)
            if after is node:
                self._last = node
                return before
            before = after
        return before

    def _serve(self, first: "IdleEndingExecutor._Work") -> None:
        """
        Runs a piece of work and the pieces that follow it, until none does. Each piece's outcome is handed on only once the
        owner knows whether it ends with it, so that a caller whose work was the last finds no owner left.

        :param first: the work
        """
        owner = threading.current_thread()
        piece = first
        while True:
            self._owner = owner
            hand_on = piece.run()
            end = IdleEndingExecutor._End()
            after = piece.follow(end)
            if not isinstance(after, IdleEndingExecutor._Work):
                SerialExecutor._unretired.discard(owner)
                hand_on()
                return
            hand_on()
            piece = after

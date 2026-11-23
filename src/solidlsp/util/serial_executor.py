"""
A single owner thread that runs submitted work one piece at a time, in submission order.
"""

import contextvars
import logging
import queue
import threading
from collections import deque
from collections.abc import Callable
from concurrent.futures import Future
from typing import TypeVar

from solidlsp.util.descriptor_exhaustion import DescriptorExhaustion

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
            """whether the owner thread has taken the retirement from its queue"""

    _unretired: "set[SerialExecutor]" = set()
    """the executors constructed and not yet retired, but for the process-lived ones; see :meth:`unretired`"""

    def __init__(self, name: str, process_lived: bool = False) -> None:
        """
        :param name: the name of the owner thread
        :param process_lived: whether the owner thread lives as long as the process by design, so that no end of anything
            else retires it; such an executor is never counted unretired
        """
        self._queue: queue.SimpleQueue[SerialExecutor._Work | SerialExecutor._Resumption | None] = queue.SimpleQueue()
        self._holding = SerialExecutor._Holding()
        self._exit = SerialExecutor._Exit()
        self._thread = threading.Thread(target=self._serve, args=(self._queue, self._holding, self._exit), name=name, daemon=True)
        self._thread.start()
        if not process_lived:
            SerialExecutor._unretired.add(self)

    @classmethod
    def unretired(cls) -> "frozenset[SerialExecutor]":
        """
        :return: the executors constructed and not yet retired, but for the process-lived ones, as they stand at the call;
            an executor leaves them at its retire, before its owner thread has ended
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
        SerialExecutor._unretired.discard(self)
        self._queue.put(None)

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
            item = work_queue.get()
            if item is None:
                holding.retired = True
            elif isinstance(item, SerialExecutor._Resumption):
                holding.held = False
                item.continuation()
                while not holding.held and holding.backlog:
                    holding.backlog.popleft().run()
            elif holding.retired:
                item.fail(SerialExecutor.Ended("submitted after the executor was retired"))
            elif holding.held:
                holding.backlog.append(item)
            else:
                item.run()

            # drop the finished piece, so that it holds nothing alive while the next is awaited
            del item

            if holding.retired and not holding.held:
                # a submitter that queues after this finds the exit begun and fails what it queued itself
                exit.begun = True
                SerialExecutor._fail_queued(work_queue)
                return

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
        if self._exit.begun:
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

        context = contextvars.copy_context()

        def item() -> None:
            try:
                context.run(work)
            except Exception as e:
                log.error(f"Error in work posted to {self._thread.name}: {e}", exc_info=e)
                DescriptorExhaustion.report(e, f"work posted to {self._thread.name}")

        self._submit(SerialExecutor._Work(item, ended))

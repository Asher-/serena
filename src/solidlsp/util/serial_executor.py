"""
A single owner thread that runs submitted work one piece at a time, in submission order.
"""

import contextvars
import logging
import queue
import threading
import weakref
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

    def is_owner_thread(self) -> bool:
        """
        :return: whether the calling thread is the owner thread
        """
        return threading.current_thread() is self._thread

    def retire(self) -> None:
        """
        Ends the owner thread once it has run every piece of work submitted before this call; work submitted after it is
        not run.
        """
        self._queue.put(None)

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
        caller, and returns without waiting for it. An exception the work raises is logged on the owner thread, and reported
        when it is descriptor exhaustion.

        :param work: the work to run
        """
        context = contextvars.copy_context()

        def item() -> None:
            try:
                context.run(work)
            except Exception as e:
                log.error(f"Error in work posted to {self._thread.name}: {e}", exc_info=e)
                DescriptorExhaustion.report(e, f"work posted to {self._thread.name}")

        self._queue.put(item)

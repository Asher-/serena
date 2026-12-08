"""
The facts one tool call reports beside its text: the absolute root of the project the call resolved against, and each
cursor the call opened or moved with the path of the file it is on (task://issue_bin_closure_gate_cursor_path.2).
A transport opens one record per call; the call's task runs in a copy of the transport's context, so what the task
records reaches the transport, which answers with the record's fields in the result's structured content.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any


class CallRecord:
    """
    The root and cursors one call reports, in two parts, each with its own single writer. The call's task writes the root
    and cursors, and the transport reads them only once the task has finished. When the transport answers without the
    task's outcome (at the deadline or on the task's cancellation) the task may still be writing its part, so the transport
    writes the abandonment and its root into the other part, on its own thread, and from then on reads only that part.
    The transport thus never reads a part its writer can still write.
    """

    _current: ContextVar["CallRecord | None"] = ContextVar("serena_call_record", default=None)

    def __init__(self) -> None:
        self._root: str | None = None
        self._cursors: dict[str, str] = {}
        self._abandoned = False
        self._abandoned_root: str | None = None

    @classmethod
    @contextmanager
    def opened(cls) -> Iterator["CallRecord"]:
        """:return: a fresh record, current in this context and every copy of it until the block ends"""
        record = cls()
        token = cls._current.set(record)
        try:
            yield record
        finally:
            cls._current.reset(token)

    @classmethod
    def record_root(cls, root: str) -> None:
        """Records the call's project root in the current record; a call with no open record records nothing."""
        record = cls._current.get()
        if record is not None:
            record._root = root

    @classmethod
    def record_cursor(cls, cursor_id: str, path: str | None) -> None:
        """Records a cursor the call opened or moved, and the file it is on; nothing without an open record or a file."""
        record = cls._current.get()
        if record is not None and path:
            record._cursors[cursor_id] = path

    @classmethod
    def record_abandonment(cls, root: str | None) -> None:
        """
        Records, on the transport's thread, that the transport answers the call without its task's outcome (at its deadline
        or on its task's cancellation): the record then reports this root alone and never reads what the task records.

        :param root: the root of the call's project, or None if it has none
        """
        record = cls._current.get()
        if record is not None:
            record._abandoned = True
            record._abandoned_root = root

    def fields(self) -> dict[str, Any]:
        """:return: a copy of the recorded fields: 'root' and 'cursors', each only when recorded"""
        root = self._abandoned_root if self._abandoned else self._root
        snapshot: dict[str, Any] = {} if root is None else {"root": root}
        if not self._abandoned and self._cursors:
            snapshot["cursors"] = dict(self._cursors)
        return snapshot

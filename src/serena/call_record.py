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
    The root and cursors one call reports. The call's task records into it, or, for a call abandoned before its task ran,
    the transport; the transport reads it once the task has finished or was abandoned unstarted, so no read runs alongside a
    record and the record needs no synchronization.
    """

    _current: ContextVar["CallRecord | None"] = ContextVar("serena_call_record", default=None)

    def __init__(self) -> None:
        self._root: str | None = None
        self._cursors: dict[str, str] = {}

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

    def fields(self) -> dict[str, Any]:
        """:return: a copy of the recorded fields: 'root' and 'cursors', each only when recorded"""
        snapshot: dict[str, Any] = {} if self._root is None else {"root": self._root}
        if self._cursors:
            snapshot["cursors"] = dict(self._cursors)
        return snapshot

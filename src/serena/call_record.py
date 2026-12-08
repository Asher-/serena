"""
The facts one tool call reports beside its text: the absolute root of the project the call resolved against, and each
cursor the call opened or moved with the path of the file it is on (task://issue_bin_closure_gate_cursor_path.2).
A transport opens one record per call; the call's task runs in a copy of the transport's context, so what the task
records reaches the transport, which answers with the record's fields in the result's structured content.
"""

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from types import MappingProxyType
from typing import Any


class CallRecord:
    """
    The root and cursors one call reports. One thread at a time records into it: the call's task, or the transport that
    abandons the call before its task runs. Each record rebinds a field to a new immutable value, so a reader takes a
    consistent snapshot of each field without serializing against the writer.
    """

    _current: ContextVar["CallRecord | None"] = ContextVar("serena_call_record", default=None)

    def __init__(self) -> None:
        self._root: str | None = None
        self._cursors: Mapping[str, str] = MappingProxyType({})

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
            record._cursors = MappingProxyType({**record._cursors, cursor_id: path})

    def fields(self) -> dict[str, Any]:
        """:return: a snapshot of the recorded fields: 'root' and 'cursors', each only when recorded"""
        root, cursors = self._root, self._cursors
        snapshot: dict[str, Any] = {} if root is None else {"root": root}
        if cursors:
            snapshot["cursors"] = dict(cursors)
        return snapshot

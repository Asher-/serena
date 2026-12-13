# SPDX-License-Identifier: MIT

import contextlib
import contextvars
import dataclasses
import functools
import hashlib
import itertools
import json
import logging
import os
import pathlib
import shutil
import sqlite3
import threading
from abc import ABC, abstractmethod
from collections import OrderedDict, defaultdict
from collections.abc import Callable, Hashable, Iterator, Sequence
from contextlib import contextmanager
from copy import copy
from dataclasses import dataclass
from pathlib import Path, PurePath
from time import monotonic, perf_counter, sleep
from typing import Any, Generic, Self, TypeVar, Union, cast

from sensai.util.helper import mark_used
from sensai.util.string import ToStringMixin

from serena.util.file_system import match_path, walk_following_links
from serena.util.text_utils import MatchedConsecutiveLines
from solidlsp import ls_types
from solidlsp.dependency_provider import (
    LanguageServerDependencyProvider,
    LanguageServerDependencyProviderBaseCommand,
    LanguageServerDependencyProviderSinglePath,
    LanguageServerDependencyProviderUvx,
)
from solidlsp.initialize_params import DefaultInitializeParamsBuilder, InitializeParamsBuilder
from solidlsp.ls_config import FilenameMatcher, LanguageServerConfig
from solidlsp.ls_exceptions import InvalidTextLocationError, SolidLSPException
from solidlsp.ls_process import DEFAULT_LS_REQUEST_TIMEOUT, LanguageServerInterface, StdioLanguageServer
from solidlsp.ls_types import UnifiedSymbolInformation
from solidlsp.ls_utils import FileUtils, PathUtils, TextUtils
from solidlsp.lsp_protocol_handler import lsp_types
from solidlsp.lsp_protocol_handler import lsp_types as LSPTypes
from solidlsp.lsp_protocol_handler.lsp_constants import LSPConstants
from solidlsp.lsp_protocol_handler.lsp_types import (
    Definition,
    DefinitionParams,
    DocumentSymbol,
    ImplementationParams,
    InitializeParams,
    LocationLink,
    RenameParams,
    SymbolInformation,
    SymbolKind,
)
from solidlsp.lsp_protocol_handler.server import (
    LSPError,
    ProcessLaunchInfo,
    StringDict,
)
from solidlsp.settings import SolidLSPSettings
from solidlsp.util.pickle_util import SafePickleLoader
from solidlsp.util.serial_executor import IdleEndingExecutor, SerialExecutor
from solidlsp.util.symbol_store import SymbolStore

RawDocumentSymbol = Union[DocumentSymbol, SymbolInformation]
"""
Type alias for the raw symbol information returned by a language server in response to a
`textDocument/documentSymbol` request.
The `DocumentSymbol` is the preferred type, but the legacy type `SymbolInformation` is also still used.
"""

log = logging.getLogger(__name__)

# backward compatibility (support old imports of these classes from this module)
mark_used(
    LanguageServerDependencyProvider,
    LanguageServerDependencyProviderBaseCommand,
    LanguageServerDependencyProviderUvx,
    LanguageServerDependencyProviderSinglePath,
)

_debug_enabled = log.isEnabledFor(logging.DEBUG)
"""Serves as a flag that triggers additional computation when debug logging is enabled."""


@dataclasses.dataclass(kw_only=True)
class ReferenceInSymbol:
    """A symbol retrieved when requesting reference to a symbol, together with the location of the reference"""

    symbol: ls_types.UnifiedSymbolInformation
    line: int
    character: int


@dataclass(frozen=True)
class _PublishedDiagnostics:
    """
    The diagnostics a language server published for a document.
    """

    generation: int
    """
    the publication's place among all the publications of the language server, in increasing order
    """
    diagnostics: tuple[ls_types.Diagnostic, ...]


class LSPFileBuffer:
    """
    This class is used to store the contents of an open LSP file in memory.
    """

    ref_count: int
    """
    the number of holders referencing the buffer; changed only by the language server's registry of open files
    """
    _document: IdleEndingExecutor
    """
    the owner of this document's didOpen, of the didChange sent by ensure_open_in_ls and reload_from_disk, of its
    didClose, and of the open-in-LS flag they change, so that they reach the language server in the order in which
    they were requested, independently of every other document's; a document with nothing to send has no thread
    """

    def __init__(
        self,
        abs_path: Path,
        uri: str,
        encoding: str,
        version: int,
        language_id: str,
        ref_count: int,
        language_server: "SolidLanguageServer",
        open_in_ls: bool = True,
    ) -> None:
        self.abs_path = abs_path
        self.language_server = language_server
        self.uri = uri
        self._read_file_modified_date: float | None = None
        self._read_file_modified_date_passed_to_ls: float | None = None
        self._contents: str | None = None
        self.version = version
        self.language_id = language_id
        self.ref_count = ref_count
        self.encoding = encoding
        self._content_hash: str | None = None
        self._document = IdleEndingExecutor(f"LSP-document:{uri}")
        self._is_open_in_ls = False
        if open_in_ls:
            self._open_in_ls()

    def _open_in_ls(self) -> None:
        """
        Open the file in the language server if it is not already open.
        If it is already open, make sure the language server has the latest contents of the file.
        """

        def open_in_ls() -> None:
            if not self._is_open_in_ls:
                self._send_did_open()
            else:
                # file already open: check if contents have changed and notify if so
                current_contents = self.contents
                if self._read_file_modified_date != self._read_file_modified_date_passed_to_ls:
                    self._read_file_modified_date_passed_to_ls = self._read_file_modified_date
                    self._send_full_document_change(current_contents)

        self._document.run(open_in_ls)

    def _send_did_open(self) -> None:
        """
        Opens the file in the language server with its current contents; runs on the document's owner.
        """
        self._is_open_in_ls = True
        current_contents = self.contents
        self._read_file_modified_date_passed_to_ls = self._read_file_modified_date
        self.language_server._notify_did_open(
            {  # ty: ignore[invalid-argument-type]  # dict built from LSPConstants keys; shape matches the TypedDict
                LSPConstants.TEXT_DOCUMENT: {
                    LSPConstants.URI: self.uri,
                    LSPConstants.LANGUAGE_ID: self.language_id,
                    LSPConstants.VERSION: self.version,
                    LSPConstants.TEXT: current_contents,
                }
            }
        )

    def _send_full_document_change(self, text: str) -> None:
        """
        Sends the whole text of the open document as its change, at the next version; runs on the document's owner. A
        VersionedTextDocumentIdentifier's version must increase after each change, like the range-based didChange
        notifications sent for edits do: reusing the previous number makes diagnostics/resolve data for the old and the
        new text indistinguishable to servers that key on it (rust-analyzer, pyright).

        :param text: the document's text
        """
        self.version += 1
        self.language_server.server.notify.did_change_text_document(
            {  # ty: ignore[invalid-argument-type]  # dict built from LSPConstants keys; shape matches the TypedDict
                LSPConstants.TEXT_DOCUMENT: {LSPConstants.URI: self.uri, LSPConstants.VERSION: self.version},
                LSPConstants.CONTENT_CHANGES: [{LSPConstants.TEXT: text}],
            }
        )

    def close(self) -> None:
        """
        Closes the file in the language server if it is open there; a later :meth:`ensure_open_in_ls` opens it again.
        """
        self._document.run(self._close_in_ls)

    def close_if_unreferenced(self) -> bool:
        """
        Closes the file in the language server, and ends the buffer, if no holder references it. Must be called by the
        language server's registry of open files, which alone changes :attr:`ref_count`; the didClose is submitted
        before the call returns, so that it precedes the didOpen of any buffer the registry creates for the file later.

        :return: whether the buffer was unreferenced and is now closed
        """
        if self.ref_count > 0:
            return False
        self._document.run(self._close_in_ls)
        self._document.retire()
        return True

    def end(self) -> None:
        """
        Ends the buffer of a server that has stopped, sending nothing to it; work submitted to the buffer after this fails
        with :class:`SerialExecutor.Ended`. Must be called by the language server's registry of open files.
        """
        self._document.retire()

    def _close_in_ls(self) -> None:
        if self._is_open_in_ls:
            self._is_open_in_ls = False
            self.language_server.server.notify.did_close_text_document(
                {  # ty: ignore[invalid-argument-type]  # dict built from LSPConstants keys; shape matches the TypedDict
                    LSPConstants.TEXT_DOCUMENT: {
                        LSPConstants.URI: self.uri,
                    }
                }
            )

    def ensure_open_in_ls(self) -> None:
        """
        Ensure that the file is opened in the language server (or, if it is already open,
        that the language server is made aware of the file's updated contents in case it
        has changed on disk).
        """
        self._open_in_ls()

    def reload_from_disk(self, force: bool = False) -> bool:
        """
        Reloads the buffer from disk and notifies the language server of the full
        new contents (via didChange) when the file on disk has been modified since
        the last read. This is needed because external mutations (e.g. git
        operations during a project re-activation) invalidate both the in-memory
        cache and the language server's document copy — the contents getter's
        cache-invalidation alone is not enough, because it refreshes the buffer
        but leaves the language server serving stale document symbols until the
        next explicit LSP edit.

        :param force: whether to reload even though the file on disk has not been
            modified since the last read -- the case of an edit applied to the buffer
            whose save failed, leaving the file on disk as it was
        :return: True if a reload was performed, False if the buffer was already
            in sync with disk
        """
        return self._document.run(lambda: self._reload(force))

    def _reload(self, force: bool) -> bool:
        """
        The reload of :meth:`reload_from_disk`; runs on the document's owner.
        """
        # no prior read → nothing to reload; the first read through the contents property populates the cache naturally
        if self._read_file_modified_date is None:
            return False
        file_modified_date = self.abs_path.stat().st_mtime
        if not force and file_modified_date <= self._read_file_modified_date:
            return False

        # refresh the in-memory buffer from disk
        self._read_file_modified_date = file_modified_date
        self._contents = FileUtils.read_file(str(self.abs_path), self.encoding)
        self._content_hash = None

        # resync the language server's copy with the whole document, the whole file having been rewritten externally
        if self._is_open_in_ls:
            self._send_full_document_change(self._contents)
        return True

    def _invalidate_cached_data(self, mtime: float | None = None) -> float | None:
        """
        Invalidates cached data (file contents, hash) if the file was modified since it was read

        :param: the current modification time if it was already read
        """
        if self._read_file_modified_date is not None:
            if mtime is None:
                mtime = self.abs_path.stat().st_mtime
            if mtime > self._read_file_modified_date:
                self._contents = None
                self._content_hash = None

    @property
    def contents(self) -> str:
        file_modified_date = self.abs_path.stat().st_mtime
        self._invalidate_cached_data(file_modified_date)
        if self._contents is None:
            self._read_file_modified_date = file_modified_date
            self._contents = FileUtils.read_file(str(self.abs_path), self.encoding)
            self._content_hash = None
        return self._contents

    @contents.setter
    def contents(self, new_contents: str) -> None:
        """
        Sets new contents for the file buffer (in-memory change only).
        Persistence of the change to disk must be handled separately.

        :param new_contents: the new contents to set
        """
        self._contents = new_contents
        self._content_hash = None

    @property
    def content_hash(self) -> str:
        self._invalidate_cached_data()
        if self._content_hash is None:
            self._content_hash = hashlib.md5(self.contents.encode(self.encoding)).hexdigest()
        return self._content_hash

    def split_lines(self) -> list[str]:
        """Splits the contents of the file into lines."""
        return self.contents.split("\n")


class SymbolBody(ToStringMixin):
    """
    Representation of the body of a symbol, which allows the extraction of the symbol's text
    from the lines of the file it is defined in.

    Instances that share the same lines buffer are memory-efficient,
    using only 4 integers and a reference to the lines buffer from which the text can be extracted,
    i.e. a core representation of only about 40 bytes per body.
    """

    def __init__(self, lines: list[str] | None, start_line: int, start_col: int, end_line: int, end_col: int) -> None:
        """
        :param lines: the lines of the file the body is in, or None for a body that holds only its range, whose text
            cannot be extracted until it is bound to the lines with :meth:`bound_to`
        :param start_line: the body's first line
        :param start_col: the column at which the body starts in its first line
        :param end_line: the body's last line
        :param end_col: the column at which the body ends in its last line
        """
        self._lines = lines
        self._start_line = start_line
        self._start_col = start_col
        self._end_line = end_line
        self._end_col = end_col

    def _tostring_excludes(self) -> list[str]:
        return ["_lines"]

    def unbound(self) -> "SymbolBody":
        """
        :return: a body of the same range that holds none of the file's lines
        """
        return SymbolBody(None, self._start_line, self._start_col, self._end_line, self._end_col)

    def bound_to(self, lines: list[str]) -> "SymbolBody":
        """
        :param lines: the lines of the file the body's range is in
        :return: a body of the same range whose text is extracted from the given lines
        """
        return SymbolBody(lines, self._start_line, self._start_col, self._end_line, self._end_col)

    def get_text(self) -> str:
        assert self._lines is not None, "the text of a body holding only its range cannot be extracted"
        end_line, end_col = self._resolved_end(self._lines)

        # extract relevant lines
        symbol_body = "\n".join(self._lines[self._start_line : end_line + 1])

        # remove leading content from the first line
        symbol_body = symbol_body[self._start_col :]

        # remove trailing content from the last line
        last_line = self._lines[end_line]
        trailing_length = len(last_line) - end_col
        if trailing_length > 0:
            symbol_body = symbol_body[: -(len(last_line) - end_col)]

        return symbol_body

    def _resolved_end(self, lines: list[str]) -> tuple[int, int]:
        """
        :param lines: the lines of the file the body is in
        :return: the line and column the body ends at. A range ending at column 0 of the line one past the last, which
            LSP servers send for a range through EOF, ends at the end of the last line.
        """
        if self._end_line < len(lines):
            return self._end_line, self._end_col
        if self._end_line == len(lines) and self._end_col == 0:
            return len(lines) - 1, len(lines[-1])

        # any other end past EOF is no convention; applying the correction above to it would assume that a column meant
        # for a nonexistent line still applies to the last one, which can produce a garbage body
        raise InvalidTextLocationError(
            f"Symbol range end (line {self._end_line}, col {self._end_col}) is out of bounds for a file with {len(lines)} lines"
        )


class SymbolBodyFactory:
    """
    A factory for the creation of SymbolBody instances from symbols dictionaries.
    Instances created from the same factory instance are memory-efficient, as they share
    the same lines buffer.
    """

    def __init__(self, file_buffer: LSPFileBuffer):
        self._lines = file_buffer.split_lines()

    def create_symbol_body(self, symbol: UnifiedSymbolInformation) -> SymbolBody:
        existing_body = symbol.get("body", None)
        if existing_body and isinstance(existing_body, SymbolBody):
            return existing_body

        assert "location" in symbol
        start_line = symbol["location"]["range"]["start"]["line"]
        end_line = symbol["location"]["range"]["end"]["line"]
        start_col = symbol["location"]["range"]["start"]["character"]
        end_col = symbol["location"]["range"]["end"]["character"]
        return SymbolBody(self._lines, start_line, start_col, end_line, end_col)


class SymbolTreeCopy:
    """
    A copy of a symbol and the symbols below it that shares no dictionary and no list with the original: each copy is
    linked to copies of its children, whose parent is the copy of their parent. The parent of the root copy is None.
    """

    def __init__(
        self, root: ls_types.UnifiedSymbolInformation, adapt: Callable[[ls_types.UnifiedSymbolInformation], None] | None = None
    ) -> None:
        """
        :param root: the symbol to copy
        :param adapt: a function changing a copied symbol in place, applied to every copy
        """
        self._adapt = adapt
        self._copies: dict[int, ls_types.UnifiedSymbolInformation] = {}
        """maps the identity of an original to its copy"""
        self.root = self._copy(root, None)

    def copy_of(self, symbol: ls_types.UnifiedSymbolInformation) -> ls_types.UnifiedSymbolInformation:
        """
        :param symbol: a symbol reached from the copied root through children
        :return: the copy of the symbol
        """
        return self._copies[id(symbol)]

    def _copy(
        self, symbol: ls_types.UnifiedSymbolInformation, parent: ls_types.UnifiedSymbolInformation | None
    ) -> ls_types.UnifiedSymbolInformation:
        values = {key: self._copy_value(value) for key, value in symbol.items() if key not in ("parent", "children")}
        copied = cast(ls_types.UnifiedSymbolInformation, values)
        copied["parent"] = parent
        if self._adapt is not None:
            self._adapt(copied)
        if "children" in symbol:
            copied["children"] = [self._copy(child, copied) for child in symbol["children"]]
        self._copies[id(symbol)] = copied
        return copied

    @classmethod
    def _copy_value(cls, value: Any) -> Any:
        if isinstance(value, dict):
            return {key: cls._copy_value(element) for key, element in value.items()}
        if isinstance(value, list):
            return [cls._copy_value(element) for element in value]
        return value


class DocumentSymbols:
    def __init__(self, root_symbols: list[ls_types.UnifiedSymbolInformation], omitted_reason: str | None = None):
        """
        :param root_symbols: the root symbols of the file
        :param omitted_reason: why the file's symbols were not requested and none are given, or None if they were
        """
        self.root_symbols = root_symbols
        self.omitted_reason = omitted_reason
        self._all_symbols: list[ls_types.UnifiedSymbolInformation] | None = None

    def slim(self) -> "DocumentSymbols":
        """
        :return: a copy of the symbol tree that holds none of the file's text and none of its paths but the relative
            one: each body holds only its range, and each location lacks ``absolutePath`` and ``uri``. The dictionaries
            and lists of the copy are new; the other values they hold are shared with this tree.
        """

        def slim_symbol(symbol: ls_types.UnifiedSymbolInformation) -> None:
            body = symbol.get("body")
            if isinstance(body, SymbolBody):
                symbol["body"] = body.unbound()
            location = symbol.get("location")
            if location is not None:
                slim_location = dict(location)
                slim_location.pop("absolutePath", None)
                slim_location.pop("uri", None)
                symbol["location"] = cast(ls_types.Location, slim_location)

        return DocumentSymbols(self._copy_tree(slim_symbol), self.omitted_reason)

    def bound(self, lines: list[str], absolute_path: str, uri: str) -> "DocumentSymbols":
        """
        :param lines: the lines of the file the symbols are in
        :param absolute_path: the absolute path of the file
        :param uri: the URI of the file
        :return: a copy of the symbol tree whose bodies extract their text from the given lines and whose locations
            carry the given absolute path and URI. The dictionaries and lists of the copy are new; the other values
            they hold are shared with this tree.
        """

        def bind_symbol(symbol: ls_types.UnifiedSymbolInformation) -> None:
            body = symbol.get("body")
            if isinstance(body, SymbolBody):
                symbol["body"] = body.bound_to(lines)
            location = symbol.get("location")
            if location is not None:
                symbol["location"] = ls_types.Location(**{**location, "absolutePath": absolute_path, "uri": uri})  # type: ignore[typeddict-item]

        return DocumentSymbols(self._copy_tree(bind_symbol), self.omitted_reason)

    def _copy_tree(self, adapt: Callable[[ls_types.UnifiedSymbolInformation], None]) -> list[ls_types.UnifiedSymbolInformation]:
        """
        :param adapt: a function changing a copied symbol in place, applied to every copy
        :return: copies of the root symbols, each linked to copies of its children
        """
        return [SymbolTreeCopy(root_symbol, adapt).root for root_symbol in self.root_symbols]

    def iter_symbols(self) -> Iterator[ls_types.UnifiedSymbolInformation]:
        """
        Iterate over all symbols in the document symbol tree.
        Yields symbols in a depth-first manner.
        """
        if self._all_symbols is not None:
            yield from self._all_symbols
            return

        def traverse(s: ls_types.UnifiedSymbolInformation) -> Iterator[ls_types.UnifiedSymbolInformation]:
            yield s
            for child in s.get("children", []):
                yield from traverse(child)

        for root_symbol in self.root_symbols:
            yield from traverse(root_symbol)

    def get_all_symbols_and_roots(self) -> tuple[list[ls_types.UnifiedSymbolInformation], list[ls_types.UnifiedSymbolInformation]]:
        """
        This function returns all symbols in the document as a flat list and the root symbols.
        It exists to facilitate migration from previous versions, where this was the return interface of
        the LS method that obtained document symbols.

        :return: A tuple containing a list of all symbols in the document and a list of root symbols.
        """
        if self._all_symbols is None:
            self._all_symbols = list(self.iter_symbols())
        return self._all_symbols, self.root_symbols


class SymbolRangeIndex:
    """
    ... fast lookup of the innermost container symbol for a position in a file.

    Precomputes a flat list of candidate container-kind symbols (classes,
    methods, functions) and variable-kind symbols, each unpacked to its range
    tuple, and sorts the list so that a single forward scan of the candidates
    can short-circuit once the sought-after line is passed. Serves
    :py:meth:`SolidLanguageServer.request_containing_symbol` and the inner
    loop of :py:meth:`SolidLanguageServer.request_referencing_symbols`, which
    previously walked the entire document-symbol set for every lookup.

    Instances are cached per ``(relative_file_path, content_hash)`` on the
    owning :py:class:`SolidLanguageServer`, so content changes signalled via
    ``didChange`` naturally invalidate the cache entry through the hash-based
    staleness check.
    """

    _CONTAINER_KIND_PRIORITY = 0
    _VARIABLE_KIND_PRIORITY = 1

    @dataclass(frozen=True)
    class Container:
        """
        A container symbol found for a position, with the root symbol it was reached from through children.
        """

        symbol: ls_types.UnifiedSymbolInformation
        root: ls_types.UnifiedSymbolInformation
        """the root symbol of the document whose tree, descended through children, holds the symbol"""

    def __init__(
        self,
        document_symbols: "DocumentSymbols",
        container_symbol_kinds: set[ls_types.SymbolKind],
    ) -> None:
        candidates: list[tuple[int, int, int, int, int, ls_types.UnifiedSymbolInformation, ls_types.UnifiedSymbolInformation]] = []

        # collect the candidates, each with the root it was reached from
        for root in document_symbols.root_symbols:
            for symbol in DocumentSymbols([root]).iter_symbols():
                candidate = self._candidate(symbol, root, container_symbol_kinds)
                if candidate is not None:
                    candidates.append(candidate)

        # sort by start_line ascending, then priority so containers precede variables at ties;
        # preserves the original two-pass iteration order that seeded ``max`` tie-breaking.
        candidates.sort(key=lambda c: (c[0], c[4], c[1]))
        self._candidates = candidates

    @classmethod
    def _candidate(
        cls,
        symbol: ls_types.UnifiedSymbolInformation,
        root: ls_types.UnifiedSymbolInformation,
        container_symbol_kinds: set[ls_types.SymbolKind],
    ) -> tuple[int, int, int, int, int, ls_types.UnifiedSymbolInformation, ls_types.UnifiedSymbolInformation] | None:
        """
        :return: the symbol's range, priority, the symbol and its root, if it is a container-kind symbol spanning more
            than one line or a variable or constant; else None. One-line container-kind symbols are excluded so that
            imports are not matched.
        """
        s_range = symbol["location"]["range"]  # type: ignore[typeddict-item]
        start = s_range["start"]
        end = s_range["end"]
        if symbol["kind"] in container_symbol_kinds and start["line"] != end["line"]:
            priority = cls._CONTAINER_KIND_PRIORITY
        elif symbol["kind"] in {ls_types.SymbolKind.Variable, ls_types.SymbolKind.Constant}:
            priority = cls._VARIABLE_KIND_PRIORITY
        else:
            return None
        return start["line"], start["character"], end["line"], end["character"], priority, symbol, root

    def find_innermost_container(self, line: int, column: int | None, strict: bool) -> "SymbolRangeIndex.Container | None":
        """
        Return the innermost candidate whose range contains ``(line, column)``.

        :param line: 0-indexed target line.
        :param column: 0-indexed target column; ``None`` uses line-only
            containment.
        :param strict: if ``True``, require the position to lie strictly inside
            the candidate range (start line excluded).
        :return: the matching symbol with the root it was reached from, or ``None`` if no candidate matches.
        """
        best: SymbolRangeIndex.Container | None = None
        best_start_line = -1

        # candidates are sorted by start_line ascending so we can terminate once past the target;
        # innermost = greatest start_line, and equality preserves first-encountered (sort order).
        for start_line, start_char, end_line, _end_char, _priority, symbol, root in self._candidates:
            if start_line > line:
                break
            if self._contains(start_line, start_char, end_line, line, column, strict) and start_line > best_start_line:
                best = self.Container(symbol, root)
                best_start_line = start_line

        return best

    @staticmethod
    def _contains(start_line: int, start_char: int, end_line: int, line: int, column: int | None, strict: bool) -> bool:
        """
        :return: whether the range contains the position: inclusive on both ends, or with the start line excluded when
            strict; a column given is compared with the start character on the start line only
        """
        if strict:
            if not (end_line >= line > start_line):
                return False
            return column is None or line != start_line or column > start_char
        if not (end_line >= line >= start_line):
            return False
        return column is None or line != start_line or column >= start_char


_Held = TypeVar("_Held")


@dataclass(frozen=True, slots=True)
class _HeldEntry(Generic[_Held]):
    """
    A value a per-file cache holds for a file.
    """

    content_hash: str
    """the hash of the file content the value derives from"""
    value: _Held
    """the value"""
    weight: int
    """the value's weight under the cache's weight bound, or 0 for a cache without one"""


class _Weigher(Generic[_Held], ABC):
    """
    Weighs a value a per-file cache holds, in the unit of the cache's maximum weight.
    """

    @abstractmethod
    def weigh(self, value: _Held) -> int:
        """
        :param value: the value
        :return: its weight, at least 0
        """


class _SymbolCountWeigher(_Weigher["DocumentSymbols"]):
    """
    Weighs document symbols by the number of symbols in their tree, every root symbol and every descendant.
    """

    def weigh(self, value: "DocumentSymbols") -> int:
        return sum(1 for _ in value.iter_symbols())


class _WeightBound(Generic[_Held]):
    """
    The total weight of the values a per-file cache holds at most, and how a value is weighed.
    """

    def __init__(self, weigher: _Weigher[_Held], max_weight: int) -> None:
        """
        :param weigher: weighs each value put
        :param max_weight: the total weight of the values held at most; at least 1
        """
        if max_weight < 1:
            raise ValueError(f"A per-file cache must hold a weight of at least 1, not {max_weight}")
        self.weigher = weigher
        self.max_weight = max_weight


class _PerFileCache(Generic[_Held]):
    """
    An in-memory map from the relative path of a file to a value derived from the file's content, holding the values of
    at most a fixed number of files and, when it has a weight bound, values of at most a fixed total weight: putting a
    value lets go of the values used least recently until both hold, and a value heavier than the whole bound is not
    held. A value is served only for the content hash it was put for. Each operation is a step of the underlying ordered
    map, or a snapshot of its values, that tolerates another thread's step in between, so the map takes no lock. A put
    weighs the values held from a snapshot taken after it holds the value put and lets go of values until, by that
    weight less the weight of each value it lets go of, the map is within its bounds; a put racing another may let go
    of more values than needed, never of fewer, so once every put has returned the map is within its bounds.
    """

    def __init__(self, max_entries: int, weight_bound: _WeightBound[_Held] | None = None) -> None:
        """
        :param max_entries: the number of files whose values are held at most; at least 1
        :param weight_bound: the total weight of the values held at most, or None to bound only the number of files
        """
        if max_entries < 1:
            raise ValueError(f"A per-file cache must hold at least one file's value, not {max_entries}")
        self._max_entries = max_entries
        self._weight_bound = weight_bound
        self._entries: OrderedDict[str, _HeldEntry[_Held]] = OrderedDict()

    def get(self, relative_path: str, content_hash: str) -> _Held | None:
        """
        :param relative_path: the file's relative path
        :param content_hash: the hash of the file's current content
        :return: the value held for the file, if it was put for that content, marked as used most recently; else None
        """
        entry = self._entries.get(relative_path)
        if entry is None or entry.content_hash != content_hash:
            return None
        with contextlib.suppress(KeyError):
            self._entries.move_to_end(relative_path)
        return entry.value

    def put(self, relative_path: str, content_hash: str, value: _Held) -> None:
        """
        :param relative_path: the file's relative path
        :param content_hash: the hash of the file content the value derives from
        :param value: the value; one heavier than the whole weight bound is not held, and nothing is held for the file
        """
        weight = 0 if self._weight_bound is None else self._weight_bound.weigher.weigh(value)
        self._entries.pop(relative_path, None)
        if self._weight_bound is not None and weight > self._weight_bound.max_weight:
            return
        self._entries[relative_path] = _HeldEntry(content_hash, value, weight)
        with contextlib.suppress(KeyError):
            self._entries.move_to_end(relative_path)

        # values used least recently, let go of while the map holds more than its bounds
        held_weight = sum(entry.weight for entry in list(self._entries.values()))
        while self._is_over_bounds(held_weight):
            try:
                held_weight -= self._entries.popitem(last=False)[1].weight
            except KeyError:
                break

    def discard(self, relative_path: str) -> None:
        """
        :param relative_path: the file's relative path; the value held for the file, if any, is let go of
        """
        self._entries.pop(relative_path, None)

    def _is_over_bounds(self, held_weight: int) -> bool:
        """
        :param held_weight: the total weight of the values held
        :return: whether the map holds more files than its maximum, or values heavier than its weight bound
        """
        if len(self._entries) > self._max_entries:
            return True
        return self._weight_bound is not None and held_weight > self._weight_bound.max_weight


class SearchDeadline:
    """
    The moment at which a search stops and returns what it has found, and whether it was cut short by it.
    """

    def __init__(self, at: float) -> None:
        """
        :param at: the :func:`time.monotonic` value at which the search stops
        """
        self.at = at
        self.cut_short = False
        """whether the search found the deadline passed before its end"""

    def has_passed(self) -> bool:
        """
        :return: whether the deadline has passed, recording that the search was cut short when it has
        """
        if monotonic() >= self.at:
            self.cut_short = True
        return self.cut_short


SEARCH_DEADLINE: contextvars.ContextVar[SearchDeadline | None] = contextvars.ContextVar("search_deadline", default=None)
"""the deadline of the searches the running code makes, at which :meth:`SolidLanguageServer.request_full_symbol_tree` stops;
None for none"""

FILE_SEARCHED: contextvars.ContextVar[Callable[[], None]] = contextvars.ContextVar("file_searched", default=lambda: None)
"""the function the symbol-tree walk of the running code calls once for each file whose symbols it takes; by default one that
does nothing"""


class _FilesNaming:
    """
    The files a walk for the symbols of a name takes the symbols of: those whose indexed content defines a symbol of the
    name, those whose current content is not indexed, and those named by the name, whose file symbol has it.
    """

    def __init__(self, name: str, indexed: dict[str, str], naming: frozenset[str] | None) -> None:
        """
        :param name: the name
        :param indexed: maps the relative path of each indexed file to the hash of the content indexed
        :param naming: the relative paths of the indexed files whose content defines a symbol of the name; None when they
            are not known, so that every file is admitted
        """
        self._name = name
        self._indexed = indexed
        self._naming = naming
        self._met: set[str] = set()
        """the relative paths of the files the walk met"""

    @classmethod
    def of(cls, store: SymbolStore, name: str) -> "_FilesNaming":
        """
        :param store: the store indexing the names of the files' symbols
        :param name: the name
        :return: the files the store's index admits for the name, all files when it cannot be read
        """
        indexed = store.indexed_files()
        try:
            naming: frozenset[str] | None = frozenset(store.files_naming(name))
        except sqlite3.Error as error:
            log.debug("Reading the files naming %s missed, so that every file is read: %s", name, error)
            naming = None
        return cls(name, indexed, naming)

    def admits(self, relative_file_path: str, content_hash: str) -> bool:
        """
        :param relative_file_path: the relative path of a file
        :param content_hash: the hash of the file's current content
        :return: whether the walk takes the file's symbols
        """
        self._met.add(relative_file_path)
        return (
            self._naming is None
            or relative_file_path in self._naming
            or self._indexed.get(relative_file_path) != content_hash
            or os.path.splitext(os.path.basename(relative_file_path))[0] == self._name
        )

    def gone(self, within_relative_path: str) -> list[str]:
        """
        :param within_relative_path: the relative path of the directory a walk ran to its end within; empty for the project
        :return: the relative paths of the indexed files within it that the walk did not meet, which are gone
        """
        prefix = os.path.join(os.path.normpath(within_relative_path), "") if within_relative_path else ""
        return [key for key in self._indexed if key.startswith(prefix) and key not in self._met]


class SolidLanguageServer(ABC):
    """
    High-level abstraction for language server interaction, which wraps the underlying low-level LSP interface
    """

    CACHE_FOLDER_NAME = "cache"
    RAW_DOCUMENT_SYMBOLS_CACHE_VERSION = 2
    """
    global version identifier for raw symbol caches; an LS-specific version is defined separately and combined with this.
    This should be incremented whenever there is a change in the way raw document symbols are stored.
    If the result of a language server changes in a way that affects the raw document symbols,
    the LS-specific version should be incremented instead.
    """
    RAW_DOCUMENT_SYMBOL_STORE_FILENAME = "raw_document_symbols.sqlite"
    """the name, in the cache directory, of the store of the raw document symbols of the project's files"""
    _LEGACY_CACHE_FILENAMES = ("raw_document_symbols.pkl", "document_symbols.pkl")
    """the names of the whole-file caches of former versions, which are removed without being read"""

    # Directories that should always be ignored regardless of language:
    # VCS internals, virtual environments, caches, and serena's own data.
    _ALWAYS_IGNORED_DIRS = frozenset(
        {
            ".git",
            ".svn",
            ".hg",
            ".bzr",  # VCS
            ".venv",
            ".env",  # virtual environments
            ".cache",
            ".mypy_cache",
            ".pytest_cache",
            ".ruff_cache",  # caches
            ".tox",
            ".nox",  # test runners
            ".idea",  # IDE internals
            ".serena",  # serena's own data
            ".vscode",  # Doesn't contain symbols
        }
    )

    _cache_loader = SafePickleLoader()
    """the loader of the entries of the raw document symbols store, which hold only built-in types"""

    # To be overridden and extended by subclasses
    def is_ignored_dirname(self, dirname: str) -> bool:
        """
        A language-specific condition for directories that should always be ignored. For example, venv
        in Python and node_modules in JS/TS should be ignored always.
        """
        return dirname in self._ALWAYS_IGNORED_DIRS

    @staticmethod
    def _determine_log_level(line: str) -> int:
        """
        Classify a stderr line from the language server to determine appropriate logging level.

        Language servers may emit informational messages to stderr that contain words like "error"
        but are not actual errors. Subclasses can override this method to filter out known
        false-positive patterns specific to their language server.

        :param line: The stderr line to classify
        :return: A logging level (logging.DEBUG, logging.INFO, logging.WARNING, or logging.ERROR)
        """
        line_lower = line.lower()

        # Default classification: treat lines with "error" or "exception" as ERROR level
        if "error" in line_lower or "exception" in line_lower or line.startswith("E["):
            return logging.ERROR
        else:
            return logging.INFO

    @classmethod
    def supports_implementation_request(cls) -> bool:
        """
        Return whether this language server supports ``textDocument/implementation``.
        """
        return False

    @classmethod
    def ls_resources_dir(cls, solidlsp_settings: SolidLSPSettings, mkdir: bool = True) -> str:
        """
        Returns the directory where the language server resources are downloaded.
        This is used to store language server binaries, configuration files, etc.
        """
        result = os.path.join(solidlsp_settings.ls_resources_dir, cls.__name__)

        # Migration of previously downloaded LS resources that were downloaded to a subdir of solidlsp instead of to the user's home
        pre_migration_ls_resources_dir = os.path.join(os.path.dirname(__file__), "language_servers", "static", cls.__name__)
        if os.path.exists(pre_migration_ls_resources_dir):
            if os.path.exists(result):
                # if the directory already exists, we just remove the old resources
                shutil.rmtree(result, ignore_errors=True)
            else:
                # move old resources to the new location
                shutil.move(pre_migration_ls_resources_dir, result)
        if mkdir:
            os.makedirs(result, exist_ok=True)
        return result

    @classmethod
    def create(
        cls,
        config: LanguageServerConfig,
        repository_root_path: str,
        timeout: float | None = DEFAULT_LS_REQUEST_TIMEOUT,
        solidlsp_settings: SolidLSPSettings | None = None,
    ) -> "SolidLanguageServer":
        """
        Creates a language specific LanguageServer instance based on the given configuration, and appropriate settings for the programming language.

        If language is Java, then ensure that jdk-17.0.6 or higher is installed, `java` is in PATH, and JAVA_HOME is set to the installation directory.
        If language is JS/TS, then ensure that node (v18.16.0 or higher) is installed and in PATH.

        :param repository_root_path: The root path of the repository.
        :param config: language server configuration.
        :param logger: The logger to use.
        :param timeout: the timeout, in seconds, for requests to the language server; if None, use no timeout
        :param solidlsp_settings: additional settings
        :return LanguageServer: A language specific LanguageServer instance.
        """
        ls: SolidLanguageServer
        if solidlsp_settings is None:
            solidlsp_settings = SolidLSPSettings()

        # Ensure repository_root_path is absolute to avoid issues with file URIs
        repository_root_path = os.path.abspath(repository_root_path)

        ls_class = config.ls_id.get_ls_class()
        # All language server implementations are required to use the same signature of the constructor
        # (which differs from the signature of the base class constructor).
        ls = ls_class(config, repository_root_path, solidlsp_settings)
        ls.set_request_timeout(timeout)
        return ls

    def __init__(
        self,
        config: LanguageServerConfig,
        repository_root_path: str,
        process_launch_info: ProcessLaunchInfo | None,
        language_id: str,
        solidlsp_settings: SolidLSPSettings,
        cache_version_raw_document_symbols: Hashable = 1,
        symbol_store_factory: Callable[[Path, Hashable, SafePickleLoader], SymbolStore] = SymbolStore,
    ):
        """
        Initializes a LanguageServer instance.

        Do not instantiate this class directly. Use `LanguageServer.create` method instead.

        :param config: the language server's configuration.
        :param repository_root_path: the root path of the repository.
        :param process_launch_info: (DEPRECATED: pass None and implement _create_dependency_provider instead)
            the command used to start the actual language server.
            The command must pass appropriate flags to the binary, so that it runs in the stdio mode,
            as opposed to HTTP, TCP modes supported by some language servers.
        :param language_id: The language identifier which will be passed to the language server in the `textDocument/didOpen`
            notification by default.
            If the language server uses multiple language identifiers, it must override the method `get_language_id_for_file`
            to provide the appropriate identifier for each type of file.
        :param solidlsp_settings: the global SolidLSP settings
        :param cache_version_raw_document_symbols: the version, for caching, of the raw document symbols coming
            from this specific language server. This should be incremented by subclasses calling this constructor
            whenever the format of the raw document symbols changes (typically because the language server
            improves/fixes its output).
        :param symbol_store_factory: the factory of the store the raw document symbols are persisted in
        """
        self.config = config
        self._solidlsp_settings = solidlsp_settings
        ls_id = config.ls_id
        self._custom_settings = solidlsp_settings.get_ls_specific_settings(ls_id)
        """
        the (user-provided) language server-specific settings
        """
        self._ls_resources_dir = self.ls_resources_dir(solidlsp_settings)
        log.debug(f"Custom config (LS-specific settings) for {ls_id}: {self._custom_settings}")
        self._encoding = config.encoding
        self.repository_root_path: str = repository_root_path

        log.debug(
            f"Creating language server instance for {repository_root_path=} with {language_id=} and process launch info: {process_launch_info}"
        )

        self.language_id = language_id
        """
        default language identifier to be passed to the language server in `textDocument/didOpen` notifications.
        """
        self.ls_id = ls_id
        """
        identifies the language server (not to be confused with the language_id passed to the language server)
        """
        self._init_document_state()
        # The source filename matcher is a @cache'd per-language singleton. A previous project may
        # have extended it (e.g. Perl's file_filter adding .cgi); reset it here so every activation
        # starts from the language's default extensions, then language-server subclasses re-apply
        # their own settings during the rest of __init__.
        self.ls_id.get_source_fn_matcher().reset()

        # initialise symbol caches
        self.cache_dir = Path(self._solidlsp_settings.project_data_path) / self.CACHE_FOLDER_NAME / self.ls_id.get_key()
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._remove_legacy_caches()
        # * raw document symbols, persisted one file at a time
        self._ls_specific_raw_document_symbols_cache_version = cache_version_raw_document_symbols
        self._raw_document_symbols_store = self._open_raw_document_symbols_store(symbol_store_factory)
        # * high-level document symbols and the range indices built on them, held in memory for a bounded number of files
        max_cached_files = self._solidlsp_settings.document_symbols_cache_max_entries
        self._document_symbols_cache: _PerFileCache[DocumentSymbols] = self._new_document_symbols_cache()
        """maps relative file paths to the slim document symbols of their content"""
        self._symbol_range_index_cache: _PerFileCache[SymbolRangeIndex] = _PerFileCache(max_cached_files)
        """maps relative file paths to the range index of their content's document symbols"""

        self.server_started = False
        if config.trace_lsp_communication:

            def logging_fn(source: str, target: str, msg: StringDict | str) -> None:
                log.debug(f"LSP: {source} -> {target}: {msg!s}")

        else:
            logging_fn = None

        # create the low-level server interface, potentially installing dependencies and launching a subprocess
        self._process_launch_info: ProcessLaunchInfo | None = process_launch_info
        self._dependency_provider: LanguageServerDependencyProvider | None = None
        self.server = self._create_language_server_interface(logging_fn)
        """
        the low-level language server interface
        """
        self.server.on_any_notification(self._observe_server_notification)

        self._has_waited_for_cross_file_references = False

        self._abs_workspace_folders_indexed = self.config.get_absolute_workspace_folders(self.repository_root_path)
        self._abs_workspace_folders_additional = self.config.get_absolute_additional_workspace_folders(self.repository_root_path)
        """
        additional workspace folders, which are passed to the language server in the initialization request
        but which are not indexed by SolidLSP, i.e. not traversed for full symbol tree
        """
        self._abs_workspace_folders_all = self._abs_workspace_folders_indexed + self._abs_workspace_folders_additional

    def _init_document_state(self) -> None:
        """
        Creates the state of the server's documents: the registry of open files with its buffers, and the diagnostics
        published for them with their awaiters.
        """
        self.open_file_buffers: dict[str, LSPFileBuffer] = {}
        """
        maps URIs to the shared buffers of the open files; it and the reference counts of its buffers change only on
        :attr:`_open_files`
        """
        self._open_files = self._new_open_files()
        """
        the registry of open files: the owner of :attr:`open_file_buffers` and of the reference counts of its buffers.
        It starts on its first work or with the server, whichever comes first, so an instance whose construction fails
        leaves nothing to end; a stop ends it, and a start after that stop gives the server a new one
        """
        self._open_files_ended = False
        """whether a stop has ended :attr:`_open_files`, which the next start then replaces"""
        self._published_diagnostics: dict[str, _PublishedDiagnostics] = {}
        """maps canonical URIs to the diagnostics last published for them"""
        self._published_diagnostics_generations = itertools.count(1)
        self._published_diagnostics_arrivals: dict[str, threading.Event] = {}
        """maps canonical URIs to the event that the next publication for the URI sets, shared by all who await it"""

    def _open_raw_document_symbols_store(self, factory: Callable[[Path, Hashable, SafePickleLoader], SymbolStore]) -> SymbolStore:
        """
        :param factory: the factory of the store, called with its database file, the version of its entries and the loader
            they are unpickled with
        :return: the store mapping relative file paths to (file_content_hash, raw_root_symbols)
        """
        return factory(
            self.cache_dir / self.RAW_DOCUMENT_SYMBOL_STORE_FILENAME, self._raw_document_symbols_cache_version(), self._cache_loader
        )

    @property
    def custom_settings(self) -> SolidLSPSettings.CustomLSSettings:
        """
        The (user-provided) language server-specific settings.
        """
        return self._custom_settings

    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        """
        Creates the dependency provider for this language server.

        Subclasses should override this method to provide their specific dependency provider.
        This method is only called if process_launch_info is not passed to __init__.
        """
        raise NotImplementedError(
            f"{self.__class__.__name__} must implement _create_dependency_provider() or pass process_launch_info to __init__()"
        )

    def _get_dependency_provider(self) -> LanguageServerDependencyProvider:
        if self._dependency_provider is None:
            self._dependency_provider = self._create_dependency_provider()
        return self._dependency_provider

    def install_dependencies(self) -> None:
        """
        Installs the runtime dependencies whose installation is deferred until the language server is launched.

        The remaining dependencies are installed upon instantiation of the language server.
        Language servers created with a fixed launch command have no dependency provider and thus nothing to install here.
        """
        if self._dependency_provider is not None:
            self._dependency_provider.install_dependencies()

    def _create_process_launch_info(self) -> ProcessLaunchInfo:
        dependency_provider = self._get_dependency_provider()
        cmd = dependency_provider.create_launch_command()
        env = dependency_provider.create_launch_command_env()
        return ProcessLaunchInfo(cmd=cmd, cwd=self.repository_root_path, env=env)

    def _get_process_launch_info(self) -> ProcessLaunchInfo:
        if self._process_launch_info is None:
            self._process_launch_info = self._create_process_launch_info()
        return self._process_launch_info

    def _create_language_server_interface(self, logging_fn: Callable[[str, str, StringDict | str], None] | None) -> LanguageServerInterface:
        """
        Creates the low-level language server interface for LSP communication.

        The interface is created but not started.

        The default implementation creates a StdioLanguageServer, but subclasses can override this method to create a different type
        of interface if needed.

        :param logging_fn: the trace logging function
        :return: the interface
        """
        language_id = self.language_id
        process_launch_info = self._get_process_launch_info()
        log.debug(f"Creating language server instance with {language_id=} and {process_launch_info}")
        return StdioLanguageServer(
            process_launch_info,
            ls_id=self.ls_id,
            determine_log_level=self._determine_log_level,
            logger=logging_fn,
            start_independent_lsp_process=self.config.start_independent_lsp_process,
        )

    # --- diagnostics-related functions ---

    def _observe_server_notification(self, method: str, params: Any) -> None:
        """
        Observe notifications sent by the language server.

        This is used for generic cross-language bookkeeping that must work independently of
        language-specific notification handlers.
        """
        if method == "textDocument/publishDiagnostics":
            self._store_published_diagnostics(params)

    def _store_published_diagnostics(self, params: Any) -> None:
        """
        Store diagnostics received through ``textDocument/publishDiagnostics``.
        """
        if not isinstance(params, dict):
            return

        uri = params.get("uri")
        diagnostics = params.get("diagnostics")
        if not isinstance(uri, str) or not isinstance(diagnostics, list):
            return

        normalized_diagnostics: list[ls_types.Diagnostic] = []
        for diagnostic in diagnostics:
            if not isinstance(diagnostic, dict):
                continue
            if "message" not in diagnostic or "range" not in diagnostic:
                continue

            normalized_diagnostic: ls_types.Diagnostic = {
                "uri": uri,
                "message": diagnostic["message"],
                "range": diagnostic["range"],
            }
            severity = diagnostic.get("severity")
            if isinstance(severity, int):
                normalized_diagnostic["severity"] = ls_types.DiagnosticSeverity(severity)

            code = diagnostic.get("code")
            if isinstance(code, int | str):
                normalized_diagnostic["code"] = code

            if "source" in diagnostic:
                normalized_diagnostic["source"] = diagnostic["source"]
            normalized_diagnostics.append(ls_types.Diagnostic(**normalized_diagnostic))

        # canonicalize the key so lookups using URIs produced by pathlib.Path.as_uri() match what servers publish
        key = self._canonicalize_published_diagnostics_uri(uri)

        # the publication stored before its awaiters are woken, so an awaiter that registers after the wake-up finds it
        self._published_diagnostics[key] = _PublishedDiagnostics(next(self._published_diagnostics_generations), tuple(normalized_diagnostics))
        arrival = self._published_diagnostics_arrivals.pop(key, None)
        if arrival is not None:
            arrival.set()

    @staticmethod
    def _canonicalize_published_diagnostics_uri(uri: str) -> str:
        """
        Canonicalizes a ``file://`` URI so that diagnostics published by language servers
        and lookups based on ``pathlib.Path.as_uri()`` agree on the same key.

        On Windows, servers may publish under ``file:///c%3A/...`` or ``file:///c:/...`` while
        ``pathlib.Path.as_uri()`` produces ``file:///C:/...``. The canonical form uses an
        upper-case drive letter and a plain colon.
        """
        if os.name != "nt" or not uri.startswith("file:///"):
            return uri

        # extract the segment after "file:///" up to the next slash and look for a drive letter
        prefix = "file:///"
        rest = uri[len(prefix) :]
        slash = rest.find("/")
        head = rest if slash < 0 else rest[:slash]
        tail = "" if slash < 0 else rest[slash:]

        if (len(head) >= 2 and head[0].isalpha() and head[1] == ":") or (
            len(head) >= 4 and head[0].isalpha() and head[1:4].lower() == "%3a"
        ):
            head = head[0].upper() + ":"
        else:
            return uri

        return prefix + head + tail

    def _get_published_diagnostics_generation(self, uri: str) -> int:
        key = self._canonicalize_published_diagnostics_uri(uri)
        published = self._published_diagnostics.get(key)
        return -1 if published is None else published.generation

    def _wait_for_published_diagnostics(
        self,
        uri: str,
        after_generation: int,
        timeout: float,
    ) -> list[ls_types.Diagnostic] | None:
        key = self._canonicalize_published_diagnostics_uri(uri)
        deadline = perf_counter() + timeout
        while True:
            published = self._published_diagnostics.get(key)
            if published is not None and published.generation > after_generation:
                return list(published.diagnostics)

            # the arrival registered before the store is read again, so a publication either is found or sets it
            arrival = self._published_diagnostics_arrivals.setdefault(key, threading.Event())
            published = self._published_diagnostics.get(key)
            if published is not None and published.generation > after_generation:
                return list(published.diagnostics)

            remaining_timeout = deadline - perf_counter()
            if remaining_timeout <= 0 or not arrival.wait(timeout=remaining_timeout):
                return None

    def _get_cached_published_diagnostics(self, uri: str) -> list[ls_types.Diagnostic] | None:
        key = self._canonicalize_published_diagnostics_uri(uri)
        published = self._published_diagnostics.get(key)
        if published is None:
            return None
        return list(published.diagnostics)

    @staticmethod
    def _diagnostic_matches_range(diagnostic: ls_types.Diagnostic, start_line: int, end_line: int) -> bool:
        diagnostic_start_line = diagnostic["range"]["start"]["line"]
        diagnostic_end_line = diagnostic["range"]["end"]["line"]

        # normalize inverted ranges: some servers (e.g. Julia's JuliaSyntax.jl for unterminated
        # expressions) emit diagnostics whose end position lies before the start position.
        # treat such ranges as a single span covering both lines.
        lo = min(diagnostic_start_line, diagnostic_end_line)
        hi = max(diagnostic_start_line, diagnostic_end_line)

        # when end_line < 0 the caller imposes no upper bound; only enforce the lower bound.
        if end_line < 0:
            return hi >= start_line
        return lo <= end_line and hi >= start_line

    @staticmethod
    def _diagnostic_matches_min_severity(diagnostic: ls_types.Diagnostic, min_severity: int) -> bool:
        severity = diagnostic.get("severity")
        if severity is None:
            return True
        return int(severity) <= min_severity

    @classmethod
    def _filter_diagnostics(
        cls,
        diagnostics: list[ls_types.Diagnostic],
        start_line: int,
        end_line: int,
        min_severity: int,
    ) -> list[ls_types.Diagnostic]:
        diagnostics = [d for d in diagnostics if cls._diagnostic_matches_range(d, start_line, end_line)]
        diagnostics = [d for d in diagnostics if cls._diagnostic_matches_min_severity(d, min_severity)]
        return diagnostics

    def _validate_text_document_diagnostics_request(
        self,
        relative_file_path: str,
        start_line: int,
        end_line: int,
        min_severity: int,
    ) -> str:
        if not self.server_started:
            log.error("request_text_document_diagnostics called before Language Server started")
            raise SolidLSPException("Language Server not started")
        if start_line < 0:
            raise ValueError(f"start_line must be non-negative, got {start_line}")
        if end_line != -1 and end_line < start_line:
            raise ValueError(f"end_line must be -1 or >= start_line, got {end_line} < {start_line}")
        if min_severity not in {1, 2, 3, 4}:
            raise ValueError(f"min_severity must be one of 1, 2, 3, 4, got {min_severity}")
        return pathlib.Path(str(PurePath(self.repository_root_path, relative_file_path))).as_uri()

    def get_published_diagnostics_generation(self, relative_file_path: str) -> int:
        """
        Get the generation number for the latest published diagnostics of a file.

        :param relative_file_path: The relative path of the file.
        :return: the generation number, or ``-1`` if none were published yet.
        """
        uri = pathlib.Path(str(PurePath(self.repository_root_path, relative_file_path))).as_uri()
        return self._get_published_diagnostics_generation(uri)

    def get_cached_published_text_document_diagnostics(
        self,
        relative_file_path: str,
        start_line: int = 0,
        end_line: int = -1,
        min_severity: int = 4,
    ) -> list[ls_types.Diagnostic] | None:
        """
        Get cached diagnostics received through ``textDocument/publishDiagnostics``.

        :param relative_file_path: The relative path of the file to retrieve diagnostics for.
        :param start_line: the first 0-based line to include in the result.
        :param end_line: the last 0-based line to include in the result. ``-1`` means no upper bound.
        :param min_severity: minimum LSP severity to include, where 1=Error, 2=Warning, 3=Information, 4=Hint.
            Diagnostics with lower-or-equal numeric severity are returned.
        :return: the cached diagnostics, or ``None`` if no diagnostics were published yet.
        """
        uri = self._validate_text_document_diagnostics_request(relative_file_path, start_line, end_line, min_severity)
        diagnostics = self._get_cached_published_diagnostics(uri)
        if diagnostics is None:
            return None
        return self._filter_diagnostics(diagnostics, start_line, end_line, min_severity)

    def request_published_text_document_diagnostics(
        self,
        relative_file_path: str,
        after_generation: int = -1,
        timeout: float = 2.5,
        start_line: int = 0,
        end_line: int = -1,
        min_severity: int = 4,
        allow_cached: bool = True,
    ) -> list[ls_types.Diagnostic] | None:
        """
        Wait for diagnostics received through ``textDocument/publishDiagnostics`` and return them.

        :param relative_file_path: The relative path of the file to retrieve diagnostics for.
        :param after_generation: only return diagnostics published after this generation. ``-1`` accepts the next publication.
        :param timeout: the maximum time to wait for a newer publication.
        :param start_line: the first 0-based line to include in the result.
        :param end_line: the last 0-based line to include in the result. ``-1`` means no upper bound.
        :param min_severity: minimum LSP severity to include, where 1=Error, 2=Warning, 3=Information, 4=Hint.
            Diagnostics with lower-or-equal numeric severity are returned.
        :param allow_cached: whether to fall back to the current cached diagnostics if no newer publication arrives in time.
        :return: the published diagnostics, or ``None`` if no diagnostics are available.
        """
        uri = self._validate_text_document_diagnostics_request(relative_file_path, start_line, end_line, min_severity)
        published_uri = self._get_published_diagnostics_uri(uri)
        diagnostics: list[ls_types.Diagnostic] | None = None

        # keeping the document open
        with self.open_file(relative_file_path):
            diagnostics = self._wait_for_relevant_published_diagnostics(
                uri=published_uri,
                after_generation=after_generation,
                timeout=timeout,
                allow_cached=allow_cached,
            )

        if diagnostics is None:
            return None

        return self._filter_diagnostics(diagnostics, start_line, end_line, min_severity)

    def _get_published_diagnostics_uri(self, request_uri: str) -> str:
        """
        Gets the URI under which published diagnostics should be looked up.
        """
        return request_uri

    def _supports_pull_diagnostics(self) -> bool:
        """
        Whether the language server handles ``textDocument/diagnostic`` (LSP 3.17 pull
        diagnostics) gracefully. Subclasses should override and return ``False`` when the
        underlying server does not implement pull diagnostics, especially when sending
        the request would terminate the server (e.g. LanguageServer.jl raises an error
        for unknown methods that crashes the process).
        """
        return True

    def _get_published_diagnostics_wait_timeout(self, pull_diagnostics_failed: bool) -> float:
        """
        Gets the timeout for waiting on published diagnostics after a diagnostics request.
        """
        return 2.5

    def _accept_published_diagnostics(self, diagnostics: list[ls_types.Diagnostic]) -> bool:
        """
        Determines whether a published diagnostics payload should satisfy the current wait.
        """
        return bool(diagnostics)

    def _wait_for_relevant_published_diagnostics(
        self,
        uri: str,
        after_generation: int,
        timeout: float,
        allow_cached: bool = True,
    ) -> list[ls_types.Diagnostic] | None:
        """
        Waits for a published diagnostics payload that is relevant for the current request.
        """
        deadline = monotonic() + timeout
        current_after_generation = after_generation

        while True:
            remaining_timeout = deadline - monotonic()
            if remaining_timeout <= 0:
                break

            diagnostics = self._wait_for_published_diagnostics(
                uri=uri,
                after_generation=current_after_generation,
                timeout=remaining_timeout,
            )
            if diagnostics is None:
                break
            if self._accept_published_diagnostics(diagnostics):
                return diagnostics
            current_after_generation = self._get_published_diagnostics_generation(uri)

        if allow_cached:
            diagnostics = self._get_cached_published_diagnostics(uri)
            if diagnostics is not None and self._accept_published_diagnostics(diagnostics):
                return diagnostics

        return None

    def request_text_document_diagnostics(
        self,
        relative_file_path: str,
        start_line: int = 0,
        end_line: int = -1,
        min_severity: int = 4,
    ) -> list[ls_types.Diagnostic]:
        """
        Raise a [textDocument/diagnostic](https://microsoft.github.io/language-server-protocol/specifications/lsp/3.17/specification/#textDocument_diagnostic) request to the Language Server
        to find diagnostics for the given file. Wait for the response and return the result.

        :param relative_file_path: The relative path of the file to retrieve diagnostics for
        :param start_line: the first 0-based line to include in the result.
        :param end_line: the last 0-based line to include in the result. `-1` means no upper bound.
        :param min_severity: minimum LSP severity to include, where 1=Error, 2=Warning, 3=Information, 4=Hint.
            Diagnostics with lower-or-equal numeric severity are returned.

        :return: A list of diagnostics for the file
        """
        uri = self._validate_text_document_diagnostics_request(relative_file_path, start_line, end_line, min_severity)
        published_uri = self._get_published_diagnostics_uri(uri)
        diagnostics_before_request = self._get_published_diagnostics_generation(published_uri)
        ret: list[ls_types.Diagnostic] | None = None
        pull_diagnostics_failed = False

        with self.open_file(relative_file_path):
            response: Any = None
            # only send pull diagnostics when the server actually supports it; some servers
            # (e.g. Julia's LanguageServer.jl) hard-error and crash the process on unknown methods
            if self._supports_pull_diagnostics():
                try:
                    response = self.server.send.text_document_diagnostic(
                        {  # ty: ignore[invalid-argument-type]  # dict built from LSPConstants keys; shape matches the TypedDict
                            LSPConstants.TEXT_DOCUMENT: {
                                LSPConstants.URI: uri,
                            }
                        }
                    )
                except SolidLSPException as ex:
                    # Termination must propagate so tools_base can restart the LS and retry.
                    # Other pull-diagnostics failures (e.g. unsupported method without crash)
                    # still fall back to published diagnostics.
                    if ex.is_language_server_terminated():
                        raise
                    log.debug("Falling back to published diagnostics for %s due to pull-diagnostics error: %s", relative_file_path, ex)
                    response = None
                    pull_diagnostics_failed = True

            if response is not None:
                assert isinstance(response, dict), (
                    f"Unexpected response from Language Server (expected list, got {type(response)}): {response}"
                )
                ret = []
                for item in response["items"]:  # type: ignore
                    new_item: ls_types.Diagnostic = {
                        "uri": uri,
                        "severity": item["severity"],
                        "message": item["message"],
                        "range": item["range"],
                        "code": item.get("code"),  # type: ignore
                    }
                    if "source" in item:
                        new_item["source"] = item["source"]
                    ret.append(ls_types.Diagnostic(**new_item))

            if not ret:
                published_diagnostics = self._wait_for_relevant_published_diagnostics(
                    uri=published_uri,
                    after_generation=diagnostics_before_request,
                    timeout=self._get_published_diagnostics_wait_timeout(pull_diagnostics_failed),
                )
                if published_diagnostics is not None:
                    ret = published_diagnostics

        if ret is None:
            return []

        return self._filter_diagnostics(ret, start_line, end_line, min_severity)

    def _get_wait_time_for_cross_file_referencing(self) -> float:
        """Meant to be overridden by subclasses for LS that don't have a reliable "finished initializing" signal.

        LS may return incomplete results on calls to `request_references` (only references found in the same file),
        if the LS is not fully initialized yet.
        """
        return 2

    def _notify_did_open(self, params: lsp_types.DidOpenTextDocumentParams) -> None:
        """
        Sends the language server a didOpen notification for a file buffer. Subclasses whose server begins work on a didOpen
        override it to track that work.

        :param params: the notification's parameters
        """
        self.server.notify.did_open_text_document(params)

    def notify_files_created(self, relative_file_paths: Sequence[str]) -> None:
        """
        Called when one or more files were newly created on disk (detected outside of Serena's own file
        tools, e.g. by :class:`serena.ls_manager.LanguageServerFileChangeNotifier`), before those files are
        opened via :meth:`open_file`. The default implementation does nothing: a `didChangeWatchedFiles`
        notification followed by an open/close cycle is enough for most backends to fold a new file into
        their index. Override this for a language server whose project system needs an explicit reload to
        become aware of a file that did not exist when the project was first loaded.
        """

    # --- Cross-workspace / additional workspace folder support ---

    @staticmethod
    def _path_contains_dots(relative_file_path: str) -> bool:
        """Check if a relative path traverses outside the workspace root via '..' components."""
        return ".." in PurePath(relative_file_path).parts

    @dataclass
    class PathWorkspaceStatus:
        """
        Represents the status of a path with respect to the language server's workspace folders.
        """

        ls: "SolidLanguageServer"
        resolve_abs_path: Path
        is_in_workspace_folder: bool
        workspace_root: str | None = None
        """
        the workspace root the path is within/relative to, if any
        """

        @classmethod
        def from_abs_resolved_path(cls, path: Path, ls: "SolidLanguageServer") -> "SolidLanguageServer.PathWorkspaceStatus":
            """
            :param path: an absolute, resolved Path instance
            :param ls: the language server instance
            """
            for workspace in ls._abs_workspace_folders_all:
                if path.is_relative_to(workspace):
                    return SolidLanguageServer.PathWorkspaceStatus(
                        ls=ls, is_in_workspace_folder=True, workspace_root=workspace, resolve_abs_path=path
                    )
            return SolidLanguageServer.PathWorkspaceStatus(ls=ls, is_in_workspace_folder=False, resolve_abs_path=path)

        @classmethod
        def from_relative_path(cls, relative_path: str, ls: "SolidLanguageServer") -> "SolidLanguageServer.PathWorkspaceStatus":
            """
            :param relative_path: a relative path from the repository root
            :param ls: the language server instance
            """
            return cls.from_abs_resolved_path(pathlib.Path(ls.repository_root_path, relative_path).resolve(), ls)

        def check_within_workspace_or_raise(self):
            if not self.is_in_workspace_folder:
                raise ValueError(
                    f"Path {self.resolve_abs_path} is outside of configured workspaces. "
                    f"Configured workspaces: {self.ls._abs_workspace_folders_all}."
                )

    def _resolve_file_uri(self, relative_file_path: str) -> str:
        """Construct a canonical file URI from a relative path.

        For cross-workspace paths containing '..', the path is resolved to
        produce a clean URI without '..' segments.
        """
        p = pathlib.Path(os.path.join(self.repository_root_path, relative_file_path))
        if self._path_contains_dots(relative_file_path):
            p = p.resolve()
            self.PathWorkspaceStatus.from_abs_resolved_path(p, self).check_within_workspace_or_raise()
        return p.as_uri()

    def _activate_additional_workspaces(self) -> None:
        """Open a representative file from each additional workspace folder to
        trigger project loading in the language server.

        Many language servers only load projects on-demand when files are opened.
        This method finds a source file in each additional workspace folder via
        :meth:`_find_representative_source_file` and opens it, keeping it open
        for the lifetime of this language server instance.

        Subclasses must override :meth:`_find_representative_source_file` to
        enable this feature; the default implementation raises ``NotImplementedError``.
        """
        opened_count = 0
        for additional_workspace in self._abs_workspace_folders_additional:
            source_file = self._find_representative_source_file(additional_workspace)
            if source_file is None:
                log.warning("No source file found in additional workspace folder: %s", additional_workspace)
                continue

            rel_path = os.path.relpath(source_file, self.repository_root_path)
            log.info("Opening %s to trigger project loading for %s", rel_path, os.path.basename(additional_workspace))

            abs_path = pathlib.Path(source_file).resolve()
            uri = abs_path.as_uri()
            language_id = self._get_language_id_for_file(rel_path)

            self._signal_expect_indexing()
            fb = LSPFileBuffer(
                abs_path=abs_path,
                uri=uri,
                encoding=self._encoding,
                version=0,
                language_id=language_id,
                ref_count=1,
                language_server=self,
                open_in_ls=True,
            )
            self._register_open_file(fb)
            opened_count += 1

        if opened_count > 0:
            log.info("Waiting for %d additional workspace(s) to index...", opened_count)
            self._wait_for_additional_workspace_indexing()

    def _register_open_file(self, fb: LSPFileBuffer) -> None:
        """
        Registers a buffer, referenced by the caller, as the shared buffer of its file.

        :param fb: the buffer
        """

        def register() -> None:
            self.open_file_buffers[fb.uri] = fb

        self._open_files.run(register)

    def _find_representative_source_file(self, directory: str) -> str | None:
        """Find a source file suitable for triggering project loading in the given directory.

        Must be overridden by subclasses that support ``additional_workspace_folders``.
        Return ``None`` if no suitable file is found.

        :param directory: Absolute path to the workspace folder.
        :return: Absolute path to a source file, or None.
        """
        raise NotImplementedError(
            f"{type(self).__name__} does not yet support additional_workspace_folders. "
            f"Override _find_representative_source_file() to enable this feature."
        )

    def _signal_expect_indexing(self) -> None:
        """Signal that new files are about to be opened and async indexing should be awaited.

        Override in subclasses that track indexing progress (e.g. via $/progress).
        Default implementation is a no-op.
        """

    def _wait_for_additional_workspace_indexing(self) -> None:
        """Wait for additional workspace indexing to complete.

        Override in subclasses that track indexing progress.
        Default implementation is a no-op.
        """

    def set_request_timeout(self, timeout: float | None) -> None:
        """
        :param timeout: the timeout, in seconds, for requests to the language server.
        """
        self.server.set_request_timeout(timeout)

    def get_source_fn_matcher(self) -> FilenameMatcher:
        """
        :return: the source filename matcher for this language server, which must positively match all files that
          are understood by this language server or are discovered as containing sources indirectly, e.g. via references
        """
        # By default, use the matcher of the language
        return self.ls_id.get_source_fn_matcher()

    class ProjectEntry(ABC):
        @abstractmethod
        def get_abs_path(self) -> str:
            pass

        @abstractmethod
        def is_file(self) -> bool:
            pass

        @abstractmethod
        def is_dir(self) -> bool:
            pass

        @abstractmethod
        def get_rel_path(self) -> str:
            pass

        @abstractmethod
        def get_rel_path_obj(self) -> Path:
            pass

    class ProjectEntryFromRelPath(ProjectEntry):
        def __init__(self, rel_path: str, repository_root: str):
            self.rel_path = rel_path
            self.repository_root = repository_root
            self._abs_path: str | None = None
            self._is_file: bool | None = None
            self._rel_path_obj: Path | None = None

        def get_abs_path(self) -> str:
            if self._abs_path is None:
                self._abs_path = os.path.join(self.repository_root, self.rel_path)
            return self._abs_path

        def get_rel_path_obj(self) -> Path:
            if self._rel_path_obj is None:
                self._rel_path_obj = Path(self.rel_path)
            return self._rel_path_obj

        def is_file(self) -> bool:
            if self._is_file is None:
                abs_path = self.get_abs_path()
                exists = os.path.exists(abs_path)
                if exists:
                    self._is_file = os.path.isfile(abs_path)
                else:
                    # assume it is a file if it has a suffix/extension
                    rel_path_obj = self.get_rel_path_obj()
                    self._is_file = bool(rel_path_obj.suffix)
            return self._is_file

        def is_dir(self) -> bool:
            return os.path.isdir(self.get_abs_path())

        def get_rel_path(self) -> str:
            return self.rel_path

    class ProjectEntryFromDirEntry(ProjectEntry):
        def __init__(self, dir_entry: os.DirEntry, rel_path: str):
            self._dir_entry = dir_entry
            self._rel_path = rel_path
            self._rel_path_obj: Path | None = None

        def get_abs_path(self) -> str:
            return self._dir_entry.path

        def is_file(self) -> bool:
            return self._dir_entry.is_file()

        def is_dir(self) -> bool:
            return self._dir_entry.is_dir()

        def get_rel_path(self) -> str:
            return self._rel_path

        def get_rel_path_obj(self) -> Path:
            if self._rel_path_obj is None:
                self._rel_path_obj = Path(self._rel_path)
            return self._rel_path_obj

    def is_ignored_path(
        self,
        relative_path: str,
        ignore_unsupported_files: bool = True,
        dir_entry: os.DirEntry | None = None,
        check_path_for_ignored_dirnames: bool = True,
    ) -> bool:
        """
        Determines, by the rules of :meth:`is_ignored_classified_path`, whether a path should be ignored. A missing path is
        classified without raising, since language servers may report locations of generated files that are not present on
        disk (e.g. compiled classes under build output): it is treated as a file if its name has a suffix and as a directory
        otherwise, so directory-only ignore patterns (e.g. ``build/``) match only existing directories.

        :param dir_entry: optional os.DirEntry for the path, if available; the other parameters are those of
            :meth:`is_ignored_classified_path`
        """
        if dir_entry is None:
            project_entry = self.ProjectEntryFromRelPath(relative_path, self.repository_root_path)
        else:
            project_entry = self.ProjectEntryFromDirEntry(dir_entry, relative_path)
        return self.is_ignored_classified_path(
            relative_path, project_entry.is_file(), project_entry.is_dir(), ignore_unsupported_files, check_path_for_ignored_dirnames
        )

    def is_ignored_classified_path(
        self,
        relative_path: str,
        is_file: bool,
        is_dir: bool,
        ignore_unsupported_files: bool = True,
        check_path_for_ignored_dirnames: bool = True,
    ) -> bool:
        """
        Determines whether a path of a kind the caller knows should be ignored, by the path alone, without file system access.

        :param ignore_unsupported_files: whether files that are not supported source files should be ignored
        :param check_path_for_ignored_dirnames: whether to check the path's directories against the always-ignored names (costly)
        """
        # always-ignored directory names
        if check_path_for_ignored_dirnames and self._has_ignored_dirname(relative_path, is_file):
            return True

        # the unsupported-extension rule, which applies to files
        if is_file and ignore_unsupported_files:
            if not self.get_source_fn_matcher().is_relevant_filename(os.path.join(self.repository_root_path, relative_path)):
                return True

        return match_path(relative_path, self.config.ignore_spec_of(relative_path), root_path=self.repository_root_path, is_dir=is_dir)

    def _has_ignored_dirname(self, relative_path: str, is_file: bool) -> bool:
        """
        :return: whether a directory of the path (the path itself, unless it is a file) has an always-ignored name; an
            empty part (e.g., from a leading '/') is skipped
        """
        dir_parts = Path(relative_path).parts
        if is_file:
            dir_parts = dir_parts[:-1]
        return any(part and self.is_ignored_dirname(part) for part in dir_parts)

    @contextmanager
    def start_server_context(self) -> Iterator["SolidLanguageServer"]:
        self.start()
        try:
            yield self
        finally:
            self.stop()

    def _wait_for_initial_analysis(self, analysis_complete: threading.Event, timeout: float) -> bool:
        """
        Waits for the server's initial workspace analysis.

        :param analysis_complete: the event the server's notifications set once its initial analysis has finished.
        :param timeout: the most to wait, in seconds.
        :return: whether the analysis has finished. A server adopted from an ended instance finished it under that
            instance and does not announce it again, so for such a server this returns True at once.
        """
        if self.server.adopted:
            return True
        return analysis_complete.wait(timeout=timeout)

    @abstractmethod
    def _start_server(self) -> None:
        """
        Starts the low-level language server interface (i.e. self.server).

        This method must ultimately call `self.server.start()` and may perform additional setup before or after starting the server,
        such as waiting for initialization to complete or activating additional workspaces.
        """

    def _get_language_id_for_file(self, relative_file_path: str) -> str:
        """
        Determines the language identifier to pass to the language server for the given file,
        particularly `textDocument/didOpen` requests.

        Override this method in subclasses to return file-specific language identifiers.
        The default implementation returns the main identifier passed at construction (self.language_id).
        """
        return self.language_id

    @contextmanager
    def open_file(self, relative_file_path: str, open_in_ls: bool = True) -> Iterator[LSPFileBuffer]:
        """
        Opens a file.

        Note: Opening a file in the language server is typically a precondition for further requests
        pertaining to the respective file.
        Concurrent callers opening the same file share one buffer, which is opened in the language server
        once and closed there when the last of them leaves.

        :param relative_file_path: The relative path of the file to open.
        :param open_in_ls: whether to open the file in the language server, sending the didOpen notification.
            If the file is already open but file contents has changed since the original notification,
            an update notification is sent instead.
            Set this to False to read the local file buffer without notifying the LS; the file can
            be opened in the LS later by calling the `ensure_open_in_ls` method on the returned LSPFileBuffer.
        """
        if not self.server_started:
            log.error("open_file called before Language Server started")
            raise SolidLSPException("Language Server not started")

        absolute_file_path = Path(self.repository_root_path, relative_file_path)
        if self._path_contains_dots(relative_file_path):
            absolute_file_path = absolute_file_path.resolve()
        fb, is_new_buffer = self._take_file_buffer(relative_file_path, absolute_file_path)

        try:
            # notify the language server on the document's own owner, so that no notification runs on the registry's owner
            if open_in_ls:
                fb.ensure_open_in_ls()
            if not is_new_buffer:
                # resync the language server with disk before yielding: an external mutation (e.g. git checkout during a
                # project re-activation) could have made both the cached buffer and the LSP copy stale
                fb.reload_from_disk()
            yield fb
        finally:
            self._release_file_buffer(fb)

    def _take_file_buffer(self, relative_file_path: str, absolute_file_path: Path) -> tuple[LSPFileBuffer, bool]:
        """
        Takes one reference to the shared buffer of a file, on the registry of open files, creating the buffer if absent.

        :param relative_file_path: the path of the file, relative to the repository root
        :param absolute_file_path: the absolute path of the file
        :return: the buffer, and whether this call created it
        """
        uri = absolute_file_path.as_uri()

        def take_reference() -> tuple[LSPFileBuffer, bool]:
            fb = self.open_file_buffers.get(uri)
            if fb is not None:
                fb.ref_count += 1
                return fb, False
            language_id = self._get_language_id_for_file(relative_file_path)
            fb = LSPFileBuffer(absolute_file_path, uri, self._encoding, 0, language_id, 1, self, open_in_ls=False)
            self.open_file_buffers[uri] = fb
            return fb, True

        return self._open_files.run(take_reference)

    def _release_file_buffer(self, fb: LSPFileBuffer) -> None:
        """
        Releases one reference to a registered buffer, on the registry of open files. The holder releasing the last
        reference closes the buffer in the language server and unregisters it.

        :param fb: the buffer, registered in :attr:`open_file_buffers` and referenced by the caller
        """

        def release() -> None:
            fb.ref_count -= 1
            if self.open_file_buffers.get(fb.uri) is not fb:
                # ended at the server's stop (see stop)
                return
            if fb.close_if_unreferenced():
                del self.open_file_buffers[fb.uri]

        try:
            self._open_files.run(release)
        except SerialExecutor.Ended:
            # the registry ended at the server's stop, having ended and unregistered the buffer (see stop)
            pass

    def retain_open_file(self, relative_file_path: str) -> str:
        """
        Opens a file in the language server and keeps it open until :meth:`release_retained_file` is called with
        the returned URI. Each call takes a reference of its own, shared with the holders of :meth:`open_file`.

        :param relative_file_path: the relative path of the file to open
        :return: the URI of the retained file
        """
        with self.open_file(relative_file_path) as fb:

            def take_reference() -> None:
                fb.ref_count += 1

            self._open_files.run(take_reference)
            return fb.uri

    def release_retained_file(self, uri: str) -> None:
        """
        Releases one reference taken by :meth:`retain_open_file`. The file is closed in the language server once
        no holder references it.

        :param uri: the URI returned by :meth:`retain_open_file`
        """
        fb = self.open_file_buffers.get(uri)
        if fb is not None:
            self._release_file_buffer(fb)

    @contextmanager
    def _open_file_context(
        self, relative_file_path: str, file_buffer: LSPFileBuffer | None = None, open_in_ls: bool = True
    ) -> Iterator[LSPFileBuffer]:
        """
        Internal context manager to open a file, optionally reusing an existing file buffer.

        :param relative_file_path: the relative path of the file to open.
        :param file_buffer: an optional existing file buffer to reuse.
        :param open_in_ls: whether to open the file in the language server, sending the didOpen notification.
            Set this to False to read the local file buffer without notifying the LS; the file can
            be opened in the LS later by calling the `ensure_open_in_ls` method on the returned LSPFileBuffer.
        """
        if file_buffer is not None:
            expected_uri = self._resolve_file_uri(relative_file_path)
            assert file_buffer.uri == expected_uri, f"Inconsistency between provided {file_buffer.uri=} and {expected_uri=}"
            if open_in_ls:
                file_buffer.ensure_open_in_ls()
            yield file_buffer
        else:
            with self.open_file(relative_file_path, open_in_ls=open_in_ls) as fb:
                yield fb

    def insert_text_at_position(self, relative_file_path: str, line: int, column: int, text_to_be_inserted: str) -> ls_types.Position:
        """
        Insert text at the given line and column in the given file and return
        the updated cursor position after inserting the text.

        :param relative_file_path: The relative path of the file to open.
        :param line: The line number at which text should be inserted.
        :param column: The column number at which text should be inserted.
        :param text_to_be_inserted: The text to insert.
        """
        if not self.server_started:
            log.error("insert_text_at_position called before Language Server started")
            raise SolidLSPException("Language Server not started")

        uri = self._resolve_file_uri(relative_file_path)

        # Ensure the file is open
        assert uri in self.open_file_buffers

        file_buffer = self.open_file_buffers[uri]
        file_buffer.version += 1

        new_contents, new_l, new_c = TextUtils.insert_text_at_position(file_buffer.contents, line, column, text_to_be_inserted)
        file_buffer.contents = new_contents
        self.server.notify.did_change_text_document(
            {  # ty: ignore[invalid-argument-type]  # dict built from LSPConstants keys; shape matches the TypedDict
                LSPConstants.TEXT_DOCUMENT: {
                    LSPConstants.VERSION: file_buffer.version,
                    LSPConstants.URI: file_buffer.uri,
                },
                LSPConstants.CONTENT_CHANGES: [
                    {
                        LSPConstants.RANGE: {
                            "start": {"line": line, "character": column},
                            "end": {"line": line, "character": column},
                        },
                        "text": text_to_be_inserted,
                    }
                ],
            }
        )
        return ls_types.Position(line=new_l, character=new_c)

    def delete_text_between_positions(
        self,
        relative_file_path: str,
        start: ls_types.Position,
        end: ls_types.Position,
    ) -> str:
        """
        Delete text between the given start and end positions in the given file and return the deleted text.
        """
        if not self.server_started:
            log.error("delete_text_between_positions called before Language Server started")
            raise SolidLSPException("Language Server not started")

        uri = self._resolve_file_uri(relative_file_path)

        # Ensure the file is open
        assert uri in self.open_file_buffers

        file_buffer = self.open_file_buffers[uri]
        file_buffer.version += 1
        new_contents, deleted_text = TextUtils.delete_text_between_positions(
            file_buffer.contents, start_line=start["line"], start_col=start["character"], end_line=end["line"], end_col=end["character"]
        )
        file_buffer.contents = new_contents
        self.server.notify.did_change_text_document(
            {  # ty: ignore[invalid-argument-type]  # dict built from LSPConstants keys; shape matches the TypedDict
                LSPConstants.TEXT_DOCUMENT: {
                    LSPConstants.VERSION: file_buffer.version,
                    LSPConstants.URI: file_buffer.uri,
                },
                LSPConstants.CONTENT_CHANGES: [{LSPConstants.RANGE: {"start": start, "end": end}, "text": ""}],
            }
        )
        return deleted_text

    def _send_definition_request(self, definition_params: DefinitionParams) -> Definition | list[LocationLink] | None:
        return self.server.send.definition(definition_params)

    class SymbolLocationRequest(ABC):
        def __init__(
            self,
            language_server: "SolidLanguageServer",
            relative_file_path: str,
            line: int,
            column: int,
            *,
            request_name: str,
        ) -> None:
            self.language_server = language_server
            self.relative_file_path = relative_file_path
            self.line = line
            self.column = column
            self.request_name = request_name
            self.skip_ignored_paths = True

        def execute(self) -> list[ls_types.Location]:
            self._ensure_server_started()

            t0 = perf_counter() if _debug_enabled else None
            # arm indexing tracking before didOpen so that the subsequent wait can
            # observe the indexing progress triggered by opening the file
            self.language_server._pre_open_for_cross_file_references()
            with self.language_server.open_file(self.relative_file_path):
                self.language_server._wait_for_cross_file_references_if_needed()
                try:
                    response = self.send_request()
                except Exception as e:
                    mapped_exception = self.map_exception(e)
                    if mapped_exception is not None:
                        raise mapped_exception from e
                    raise

            result = self.normalize_response(response)
            if t0 is not None:
                self.log_perf_result(t0, result)
            return result

        def _ensure_server_started(self) -> None:
            if not self.language_server.server_started:
                log.error("%s called before language server started", self.request_name)
                raise SolidLSPException("Language Server not started")

        @abstractmethod
        def send_request(self) -> object | None:
            pass

        def map_exception(self, error: Exception) -> Exception | None:
            if isinstance(error, LSPError) and getattr(error, "code", None) == -32603:
                return RuntimeError(
                    f"LSP internal error (-32603) when requesting {self.request_name} for "
                    f"{self.relative_file_path}:{self.line}:{self.column}. "
                    "This often occurs when requesting a symbol in a way the language server cannot resolve."
                )
            return None

        @abstractmethod
        def normalize_response(self, response: object | None) -> list[ls_types.Location]:
            pass

        def convert_location_item(self, item: dict[str, object], *, allow_location_links: bool = False) -> ls_types.Location | None:
            if LSPConstants.URI in item and LSPConstants.RANGE in item:
                uri = cast(str, item[LSPConstants.URI])
                range_d = cast(ls_types.Range, item[LSPConstants.RANGE])
            elif (
                allow_location_links
                and LSPConstants.TARGET_URI in item
                and LSPConstants.TARGET_RANGE in item
                and LSPConstants.TARGET_SELECTION_RANGE in item
            ):
                uri = cast(str, item[LSPConstants.TARGET_URI])
                range_d = cast(ls_types.Range, item[LSPConstants.TARGET_SELECTION_RANGE])
            else:
                raise AssertionError(f"Unexpected response from Language Server: {item}")

            abs_path = PathUtils.uri_to_path(uri)
            rel_path_str = PathUtils.get_relative_path(abs_path, self.language_server.repository_root_path)

            if rel_path_str is None:
                log.warning(
                    "Found a %s in a path outside the repository, probably the LS is parsing things in installed packages or in the standardlib! "
                    "Path: %s. This is a bug but we currently simply skip these locations.",
                    self.request_name,
                    abs_path,
                )
                return None

            # skip locations of generated files that are not present on disk
            # (language servers may report e.g. compiled classes under build output)
            if not os.path.exists(abs_path):
                log.info("%s found symbol at non-existent path: %s", self.request_name, abs_path)
                return None

            if self.skip_ignored_paths and self.language_server.is_ignored_path(rel_path_str):
                log.info("%s found symbol in ignored path: %s", self.request_name, rel_path_str)
                return None

            return ls_types.Location(uri=uri, range=range_d, absolutePath=str(abs_path), relativePath=rel_path_str)

        def log_perf_result(self, t0: float, result: list[ls_types.Location]) -> None:
            return

    class DefinitionLocationRequest(SymbolLocationRequest):
        def __init__(
            self,
            language_server: "SolidLanguageServer",
            relative_file_path: str,
            line: int,
            column: int,
            *,
            request_name: str = "request_definition",
        ) -> None:
            super().__init__(
                language_server,
                relative_file_path,
                line,
                column,
                request_name=request_name,
            )

        def send_request(self) -> object | None:
            return self.language_server._send_definition_request(
                self.language_server._create_text_document_position_params(self.relative_file_path, self.line, self.column)
            )

        def normalize_response(self, response: object | None) -> list[ls_types.Location]:
            if response is None:
                log.warning(
                    "Language server returned None for %s request at %s:%s:%s",
                    self.request_name,
                    self.relative_file_path,
                    self.line,
                    self.column,
                )
                return []

            ret: list[ls_types.Location] = []
            if isinstance(response, list):
                for item in response:
                    assert isinstance(item, dict), f"Unexpected response from Language Server (expected dict, got {type(item)}): {item}"
                    if location := self.convert_location_item(cast(dict[str, object], item), allow_location_links=True):
                        ret.append(location)
                return ret

            if isinstance(response, dict):
                if location := self.convert_location_item(cast(dict[str, object], response), allow_location_links=True):
                    ret.append(location)
                return ret

            assert False, f"Unexpected response from Language Server: {response}"

    def request_definition(self, relative_file_path: str, line: int, column: int) -> list[ls_types.Location]:
        """
        Raise a [textDocument/definition](https://microsoft.github.io/language-server-protocol/specifications/lsp/3.17/specification/#textDocument_definition) request to the Language Server
        for the symbol at the given line and column in the given file. Wait for the response and return the result.

        :param relative_file_path: The relative path of the file that has the symbol for which definition should be looked up
        :param line: The line number of the symbol
        :param column: The column number of the symbol

        :return: the list of locations where the symbol is defined
        """
        request = self.DefinitionLocationRequest(self, relative_file_path, line, column)
        return request.execute()

    def _send_implementation_request(self, implementation_params: ImplementationParams) -> Definition | list[LocationLink] | None:
        return self.server.send.implementation(implementation_params)

    def _create_text_document_position_params(self, relative_file_path: str, line: int, column: int) -> DefinitionParams:
        return cast(
            DefinitionParams,
            {
                LSPConstants.TEXT_DOCUMENT: {LSPConstants.URI: self._resolve_file_uri(relative_file_path)},
                LSPConstants.POSITION: {
                    LSPConstants.LINE: line,
                    LSPConstants.CHARACTER: column,
                },
            },
        )

    def _pre_open_for_cross_file_references(self) -> None:
        """Called just before open_file() for requests that may need cross-file indexing.

        Override to pre-arm async indexing tracking before sending didOpen (e.g. clear
        a threading.Event so a subsequent wait for indexing blocks correctly).
        The base implementation is a no-op.
        """

    def _wait_for_cross_file_references_if_needed(self) -> None:
        if not self._has_waited_for_cross_file_references:
            # Some LS require waiting for a while before they can return accurate cross-file results.
            # The waiting has to happen after at least one file was opened in the LS.
            sleep(self._get_wait_time_for_cross_file_referencing())
            self._has_waited_for_cross_file_references = True

    class ImplementationLocationRequest(DefinitionLocationRequest):
        def __init__(self, language_server: "SolidLanguageServer", relative_file_path: str, line: int, column: int) -> None:
            super().__init__(
                language_server,
                relative_file_path,
                line,
                column,
                request_name="request_implementation",
            )

        def send_request(self) -> object | None:
            return self.language_server._send_implementation_request(
                self.language_server._create_text_document_position_params(self.relative_file_path, self.line, self.column),
            )

    def request_implementation(self, relative_file_path: str, line: int, column: int) -> list[ls_types.Location]:
        """
        Raise a [textDocument/implementation](https://microsoft.github.io/language-server-protocol/specifications/lsp/3.17/specification/#textDocument_implementation)
        request to the Language Server for the symbol at the given line and column in the given file.

        :param relative_file_path: The relative path of the file that has the symbol for which implementations should be looked up
        :param line: The line number of the symbol
        :param column: The column number of the symbol
        :return: the list of locations where the symbol is implemented
        """
        request = self.ImplementationLocationRequest(self, relative_file_path, line, column)
        return request.execute()

    # Some LS cause problems with this, so the call is isolated from the rest to allow overriding in subclasses
    def _send_references_request(self, relative_file_path: str, line: int, column: int) -> list[lsp_types.Location] | None:
        return self.server.send.references(
            {
                "textDocument": {"uri": self._resolve_file_uri(relative_file_path)},
                "position": {"line": line, "character": column},
                "context": {"includeDeclaration": False},
            }
        )

    class ReferencesLocationRequest(SymbolLocationRequest):
        def __init__(self, language_server: "SolidLanguageServer", relative_file_path: str, line: int, column: int) -> None:
            super().__init__(
                language_server,
                relative_file_path,
                line,
                column,
                request_name="request_references",
            )

        def send_request(self) -> object | None:
            return self.language_server._send_references_request(self.relative_file_path, line=self.line, column=self.column)

        def normalize_response(self, response: object | None) -> list[ls_types.Location]:
            if response is None:
                return []

            assert isinstance(response, list), f"Unexpected response from Language Server (expected list, got {type(response)}): {response}"
            ret: list[ls_types.Location] = []
            for item in response:
                assert isinstance(item, dict), f"Unexpected response from Language Server (expected dict, got {type(item)}): {item}"
                if location := self.convert_location_item(cast(dict[str, object], item)):
                    ret.append(location)
            return ret

        def log_perf_result(self, t0: float, result: list[ls_types.Location]) -> None:
            elapsed_ms = (perf_counter() - t0) * 1000
            if not result:
                log.debug("perf: request_references path=%s elapsed_ms=%.2f count=0", self.relative_file_path, elapsed_ms)
                return

            unique_files = len({r["relativePath"] for r in result})
            log.debug(
                "perf: request_references path=%s elapsed_ms=%.2f count=%d unique_files=%d",
                self.relative_file_path,
                elapsed_ms,
                len(result),
                unique_files,
            )

    def request_references(self, relative_file_path: str, line: int, column: int) -> list[ls_types.Location]:
        """
        Raise a [textDocument/references](https://microsoft.github.io/language-server-protocol/specifications/lsp/3.17/specification/#textDocument_references) request to the Language Server
        to find references to the symbol at the given line and column in the given file. Wait for the response and return the result.
        Filters out references located in ignored directories.

        :param relative_file_path: The relative path of the file that has the symbol for which references should be looked up
        :param line: The line number of the symbol
        :param column: The column number of the symbol

        :return: A list of locations where the symbol is referenced (excluding ignored directories)
        """
        request = self.ReferencesLocationRequest(self, relative_file_path, line, column)
        return request.execute()

    def retrieve_full_file_content(self, file_path: str) -> str:
        """
        Retrieve the full content of the given file.
        """
        if os.path.isabs(file_path):
            file_path = os.path.relpath(file_path, self.repository_root_path)
        with self.open_file(file_path) as file_data:
            return file_data.contents

    def retrieve_content_around_line(
        self, relative_file_path: str, line: int, context_lines_before: int = 0, context_lines_after: int = 0
    ) -> MatchedConsecutiveLines:
        """
        Retrieve the content of the given file around the given line.

        :param relative_file_path: The relative path of the file to retrieve the content from
        :param line: The line number to retrieve the content around
        :param context_lines_before: The number of lines to retrieve before the given line
        :param context_lines_after: The number of lines to retrieve after the given line

        :return MatchedConsecutiveLines: A container with the desired lines.
        """
        with self.open_file(relative_file_path) as file_data:
            file_contents = file_data.contents
        return MatchedConsecutiveLines.from_file_contents(
            file_contents,
            line=line,
            context_lines_before=context_lines_before,
            context_lines_after=context_lines_after,
            source_file_path=relative_file_path,
        )

    def request_completions(
        self, relative_file_path: str, line: int, column: int, allow_incomplete: bool = False
    ) -> list[ls_types.CompletionItem]:
        """
        Raise a [textDocument/completion](https://microsoft.github.io/language-server-protocol/specifications/lsp/3.17/specification/#textDocument_completion) request to the Language Server
        to find completions at the given line and column in the given file. Wait for the response and return the result.

        :param relative_file_path: The relative path of the file that has the symbol for which completions should be looked up
        :param line: The line number of the symbol
        :param column: The column number of the symbol

        :return: A list of completions
        """
        with self.open_file(relative_file_path):
            open_file_buffer = self.open_file_buffers[self._resolve_file_uri(relative_file_path)]
            completion_params: LSPTypes.CompletionParams = {
                "position": {"line": line, "character": column},
                "textDocument": {"uri": open_file_buffer.uri},
                "context": {"triggerKind": LSPTypes.CompletionTriggerKind.Invoked},
            }
            response: list[LSPTypes.CompletionItem] | LSPTypes.CompletionList | None = None

            for _ in range(30):
                response = self.server.send.completion(completion_params)
                if isinstance(response, list):
                    response = {"items": response, "isIncomplete": False}
                if response is None or not response["isIncomplete"]:
                    break

            # TODO: Understand how to appropriately handle `isIncomplete`
            if response is None or (response["isIncomplete"] and not allow_incomplete):
                return []

            if "items" in response:
                response = response["items"]

            response = cast(list[LSPTypes.CompletionItem], response)

            # TODO: Handle the case when the completion is a keyword
            items = [item for item in response if item["kind"] != LSPTypes.CompletionItemKind.Keyword]

            completions_list: list[ls_types.CompletionItem] = []

            for item in items:
                assert "insertText" in item or "textEdit" in item
                assert "kind" in item
                completion_item = {}
                if "detail" in item:
                    completion_item["detail"] = item["detail"]

                if "label" in item:
                    completion_item["completionText"] = item["label"]
                    completion_item["kind"] = item["kind"]
                elif "insertText" in item:
                    completion_item["completionText"] = item["insertText"]
                    completion_item["kind"] = item["kind"]
                elif "textEdit" in item and "newText" in item["textEdit"]:
                    completion_item["completionText"] = item["textEdit"]["newText"]
                    completion_item["kind"] = item["kind"]
                elif "textEdit" in item and "range" in item["textEdit"]:
                    new_dot_lineno, new_dot_colno = (
                        completion_params["position"]["line"],
                        completion_params["position"]["character"],
                    )
                    assert all(
                        (
                            item["textEdit"]["range"]["start"]["line"] == new_dot_lineno,
                            item["textEdit"]["range"]["start"]["character"] == new_dot_colno,
                            item["textEdit"]["range"]["start"]["line"] == item["textEdit"]["range"]["end"]["line"],
                            item["textEdit"]["range"]["start"]["character"] == item["textEdit"]["range"]["end"]["character"],
                        )
                    )

                    completion_item["completionText"] = item["textEdit"]["newText"]
                    completion_item["kind"] = item["kind"]
                elif "textEdit" in item and "insert" in item["textEdit"]:
                    assert False
                else:
                    assert False

                completion_item = ls_types.CompletionItem(**completion_item)  # type: ignore
                completions_list.append(completion_item)

            return [json.loads(json_repr) for json_repr in set(json.dumps(item, sort_keys=True) for item in completions_list)]

    def _get_raw_document_symbols(
        self, relative_file_path: str, file_data: LSPFileBuffer | None
    ) -> list[SymbolInformation] | list[DocumentSymbol] | None:
        """
        Gets the raw document symbols for the given file, either from the cache or by querying the language server.

        :param relative_file_path: the relative path of the file for which to retrieve the raw document symbols.
        :param file_data: the file data buffer, if already opened. If None, the file will be opened in this method.
        :return: the list of root symbols in the file
        """
        with self._open_file_context(relative_file_path, file_buffer=file_data, open_in_ls=False) as fd:
            response = self._get_cached_raw_document_symbols(relative_file_path, fd)
            if response is not None:
                return response

            # no cached result, query language server
            response = self._request_raw_document_symbols(relative_file_path, file_data=fd)

            # Only cache non-empty results. An empty or None response can occur when the language server
            # has not yet finished indexing or building the project (e.g. Lean 4 before `lake build`),
            # and caching it would permanently serve stale data even after the project is ready.
            if response:
                self._raw_document_symbols_store.put(relative_file_path, fd.content_hash, response)
            return response

    def _get_cached_raw_document_symbols(
        self, relative_file_path: str, fd: LSPFileBuffer
    ) -> list[SymbolInformation] | list[DocumentSymbol] | None:
        """
        :return: the raw document symbols the cache holds for the content of the file's buffer, or None
        """
        file_hash_and_result = self._raw_document_symbols_store.get(relative_file_path)
        if file_hash_and_result is None:
            log.debug("No cache hit for raw document symbols in %s", relative_file_path)
            log.debug("perf: raw_document_symbols_cache MISS path=%s", relative_file_path)
            return None

        file_hash, result = file_hash_and_result
        if file_hash == fd.content_hash:
            log.debug("Returning cached raw document symbols for %s", relative_file_path)
            log.debug("perf: raw_document_symbols_cache HIT path=%s", relative_file_path)
            return result

        log.debug("Document content for %s has changed (raw symbol cache is not up-to-date)", relative_file_path)
        log.debug("perf: raw_document_symbols_cache STALE path=%s", relative_file_path)
        return None

    def _request_raw_document_symbols(
        self, relative_file_path: str, file_data: LSPFileBuffer | None
    ) -> list[SymbolInformation] | list[DocumentSymbol] | None:
        """
        Sends a [documentSymbol](https://microsoft.github.io/language-server-protocol/specifications/lsp/3.17/specification/#textDocument_documentSymbol)
        request to the language server to find symbols in the given file.
        The returned symbols are considered "raw document symbols" (in contrast to processed symbols returned by `request_document_symbols`).

        NOTE: This method can be overridden in subclasses to post-process the raw results.
              When doing so after the initial implementation, be sure to update the init parameter `cache_version_raw_document_symbols`
              to a different version (add 1) to ensure that all caches are invalidated appropriately.
              IMPORTANT: Since rebuilding the raw document symbol cache from the language server results
              is potentially expensive, prefer overriding the `_build_document_symbols_from_raw_symbols` method
              if the post-processing can also be done on the processed/high-level symbols.
              For symbol name normalization, override `_normalize_symbol_name` instead.

        :param relative_file_path: the relative path of the file that has the symbols.
        :param file_data: the file data buffer, if already opened. If None, the file will be opened in this method.
        :return: the list of root symbols in the file.
        """
        with self._open_file_context(relative_file_path, file_buffer=file_data):
            log.debug(f"Requesting document symbols for {relative_file_path} from the Language Server")
            response = self.server.send.document_symbol({"textDocument": {"uri": self._resolve_file_uri(relative_file_path)}})
            return response

    def _normalize_symbol_name(self, symbol: RawDocumentSymbol, relative_file_path: str) -> str:
        """
        Normalizes the name of the given symbol, e.g. by removing parameter lists from method symbols.

        Override this method in subclasses to implement language-specific normalization logic.
        NOTE: The returned name must not contain '/', which separates the components of a name path
              (see :class:`serena.symbol.NamePathMatcher`). A symbol whose name contains it cannot be
              addressed by any tool taking an exact name path, not even via the name path that is
              reported for the symbol itself. Language servers that identify symbols in such a way
              (e.g. Erlang language servers, which may report functions as `name/arity`) must substitute another
              character here.

        :param symbol: the symbol
        :param relative_file_path: the relative path of the file the symbol is located in
        :return: the normalized name of the symbol
        """
        # the default implementation does not change the name
        return symbol["name"]

    def request_document_symbols(self, relative_file_path: str, file_buffer: LSPFileBuffer | None = None) -> DocumentSymbols:
        """
        Retrieves the collection of symbols in the given file.

        :param relative_file_path: The relative path of the file that has the symbols
        :param file_buffer: an optional file buffer if the file is already opened.
        :return: the collection of symbols in the file, each with a location, children and a parent, which is None for root
            symbols. In :meth:`request_full_symbol_tree`, which also contains file symbols, it is the file symbol instead.
            For a file whose symbols are not requested, no symbols and the reason; nothing is then held for the file.
        """
        omitted_reason = self._document_symbols_omission(relative_file_path)
        if omitted_reason is not None:
            log.info("Serving no document symbols for %s: %s", relative_file_path, omitted_reason)
            self._document_symbols_cache.discard(relative_file_path)
            return DocumentSymbols([], omitted_reason)
        return self._held_or_built_document_symbols(relative_file_path, file_buffer)

    def _held_or_built_document_symbols(self, relative_file_path: str, file_buffer: LSPFileBuffer | None) -> DocumentSymbols:
        """
        :param relative_file_path: the relative path of the file
        :param file_buffer: the file's buffer, if it is already opened
        :return: the symbols held for the file's current content, else the symbols built for it, which are then put
            into the cache if not empty
        """
        with self._open_file_context(relative_file_path, file_buffer, open_in_ls=False) as file_data:
            content_hash = file_data.content_hash
            held = self._document_symbols_cache.get(relative_file_path, content_hash)
            if held is None:
                # the slim copy, whose parent links lead to its roots whatever links the build left
                held = self._build_document_symbols_from_raw_symbols(relative_file_path, file_buffer=file_data).slim()
                # only cache non-empty results to avoid permanently caching unindexed responses
                if held.root_symbols:
                    log.debug("Updating cached document symbols for %s (hash=%s)", relative_file_path, content_hash)
                    self._document_symbols_cache.put(relative_file_path, content_hash, held)
                # indexed even when empty, so that a walk for a name skips the file until its content changes
                self._raw_document_symbols_store.index(relative_file_path, content_hash, (s["name"] for s in held.iter_symbols()))
            absolute_path = os.path.join(self.repository_root_path, relative_file_path)
            return held.bound(file_data.split_lines(), absolute_path, pathlib.Path(absolute_path).as_uri())

    def _document_symbols_omission(self, relative_file_path: str) -> str | None:
        """
        :param relative_file_path: the relative path of a file
        :return: why the file's document symbols are not requested from the language server, or None if they are
        """
        return None

    def _build_document_symbols_from_raw_symbols(self, relative_file_path: str, file_buffer: LSPFileBuffer) -> DocumentSymbols:
        """
        Requests the raw symbols from the language server and builds the collection of (high-level) symbols from them.

        NOTE: This method can be overridden in subclasses to post-process the results.
              DO NOT override this method to modify symbol names; override `_normalize_symbol_name` instead.

        :param relative_file_path: the relative path of the file
        :param file_buffer: file buffer of the file
        :return: the collection of symbols in the file.
        """
        root_symbols = self._get_raw_document_symbols(relative_file_path, file_data=file_buffer)

        if root_symbols is None:
            log.warning(
                f"Received None response from the Language Server for document symbols in {relative_file_path}. "
                f"This means the language server can't understand this file (possibly due to syntax errors). It may also be due to a bug or misconfiguration of the LS. "
                f"Returning empty list",
            )
            return DocumentSymbols([])

        assert isinstance(root_symbols, list), f"Unexpected response from Language Server: {root_symbols}"
        log.debug("Received %d root symbols for %s from the language server", len(root_symbols), relative_file_path)

        body_factory = SymbolBodyFactory(file_buffer)

        def convert_to_unified_symbol(original_symbol_dict: RawDocumentSymbol) -> ls_types.UnifiedSymbolInformation:
            """
            Converts the given symbol dictionary to the unified representation, ensuring
            that all required fields are present (except 'children' which is handled separately).

            :param original_symbol_dict: the item to augment
            :return: the augmented item (new object)
            """
            # noinspection PyInvalidCast
            item = cast(ls_types.UnifiedSymbolInformation, dict(original_symbol_dict))
            absolute_path = os.path.join(self.repository_root_path, relative_file_path)

            # handle missing location and path entries
            if "location" not in item:
                uri = pathlib.Path(absolute_path).as_uri()
                assert "range" in item
                tree_location = ls_types.Location(
                    uri=uri,
                    range=item["range"],
                    absolutePath=absolute_path,
                    relativePath=relative_file_path,
                )
                item["location"] = tree_location
            location = item["location"]
            if "absolutePath" not in location:
                location["absolutePath"] = absolute_path
            if "relativePath" not in location:
                location["relativePath"] = relative_file_path

            item["body"] = self.create_symbol_body(item, factory=body_factory)

            # handle missing selectionRange
            if "selectionRange" not in item:
                if "range" in item:
                    item["selectionRange"] = item["range"]
                else:
                    item["selectionRange"] = item["location"]["range"]

            return item

        def convert_symbols_with_common_parent(
            symbols: list[DocumentSymbol] | list[SymbolInformation],
            parent: ls_types.UnifiedSymbolInformation | None,
        ) -> list[ls_types.UnifiedSymbolInformation]:
            """
            Converts the given symbols into UnifiedSymbolInformation with proper parent-child relationships,
            adding overload indices for symbols with the same name under the same parent.
            """
            # apply name normalization and count occurrences of each symbol name
            total_name_counts: dict[str, int] = defaultdict(lambda: 0)
            for symbol in symbols:
                name = self._normalize_symbol_name(symbol, relative_file_path=relative_file_path)
                symbol["name"] = name
                total_name_counts[name] += 1

            # convert symbols to the unified representation and
            #  * add overload indices where necessary
            #  * ensure that the "parent" field is set correctly
            name_counts: dict[str, int] = defaultdict(lambda: 0)
            unified_symbols = []
            for symbol in symbols:
                usymbol = convert_to_unified_symbol(symbol)
                if total_name_counts[usymbol["name"]] > 1:
                    usymbol["overload_idx"] = name_counts[usymbol["name"]]
                name_counts[usymbol["name"]] += 1
                usymbol["parent"] = parent
                if "children" in usymbol:
                    usymbol["children"] = convert_symbols_with_common_parent(usymbol["children"], usymbol)  # type: ignore
                else:
                    usymbol["children"] = []
                unified_symbols.append(usymbol)
            return unified_symbols

        unified_root_symbols = convert_symbols_with_common_parent(root_symbols, None)
        document_symbols = DocumentSymbols(unified_root_symbols)

        return document_symbols

    def request_full_symbol_tree(
        self, within_relative_path: str | None = None, named: str | None = None
    ) -> list[ls_types.UnifiedSymbolInformation]:
        """
        Builds the tree of symbols of the project's files, or of those within a relative path: a Package (4) symbol per
        directory and a File (2) symbol per file, each symbol holding its children and each but the root packages its
        parent. Ignored paths are left out, the ignore rules applying to unresolved paths; symbolic links are followed only
        in trusted projects, each real directory being entered at most once (see :func:`walk_following_links`). May be
        slow, the more so the first time and without ``within_relative_path``.

        The walk stops at the deadline :data:`SEARCH_DEADLINE` holds, returning the symbols found by then.

        :param within_relative_path: a file, whose symbols alone are considered, or a directory, whose files alone are
        :param named: the name of the symbols sought, for which a walk takes the symbols of the files whose indexed content
            defines a symbol of the name and of the files whose current content is not indexed, and leaves out every other
            file; None to take the symbols of every file. A walk for a name that runs to its end forgets the indexed files
            within its path it did not meet, which are gone.
        :return: the root symbols: the top-level packages, or the file's top-level symbols
        """
        deadline = SEARCH_DEADLINE.get()
        reads = None if named is None else _FilesNaming.of(self._raw_document_symbols_store, named)
        if within_relative_path:
            roots = self._symbol_roots_within(within_relative_path, deadline, reads)
        else:
            workspace_roots = self.config.get_absolute_workspace_folders(self.repository_root_path)
            roots = list(
                walk_following_links(
                    workspace_roots,
                    lambda admit: [symbol for root in workspace_roots for symbol in self._directory_symbols(root, admit, deadline, reads)],
                    functools.partial(self._followed_link_symbols, deadline=deadline, reads=reads),
                )
            )
        if reads is not None and not (deadline is not None and deadline.cut_short):
            self._raw_document_symbols_store.forget(reads.gone(within_relative_path or ""))
        return roots

    def _symbol_roots_within(
        self, within_relative_path: str, deadline: SearchDeadline | None, reads: "_FilesNaming | None"
    ) -> list[ls_types.UnifiedSymbolInformation]:
        """
        :param within_relative_path: the relative path of a file or directory of the project
        :param deadline: the deadline at which the walk stops; None for no deadline
        :param reads: the files of a directory whose symbols the walk takes; None for all
        :return: the file's top-level symbols, or the directory's package symbol
        """
        within_abs_path = os.path.join(self.repository_root_path, within_relative_path)
        if not os.path.exists(within_abs_path):
            raise FileNotFoundError(f"File or directory not found: {within_abs_path}")
        if self.is_ignored_path(within_relative_path):
            raise ValueError(f"Explicitly requested symbols in '{within_relative_path}' while the path is ignored")
        if os.path.isfile(within_abs_path):
            return self.request_document_symbols(within_relative_path).root_symbols
        self.PathWorkspaceStatus.from_abs_resolved_path(Path(within_abs_path).resolve(), self).check_within_workspace_or_raise()
        return list(
            walk_following_links(
                [within_abs_path],
                lambda admit: self._directory_symbols(within_abs_path, admit, deadline, reads),
                functools.partial(self._followed_link_symbols, deadline=deadline, reads=reads),
            )
        )

    def _directory_symbols(
        self,
        abs_dir_path: str,
        admit: Callable[[list[os.DirEntry], Any], list[os.DirEntry]],
        deadline: SearchDeadline | None,
        reads: "_FilesNaming | None",
    ) -> list[ls_types.UnifiedSymbolInformation]:
        """
        :return: the package symbol of a directory, holding the symbols of the entries ``admit`` lets the walk enter (see
            :func:`walk_following_links`) up to ``deadline``, of the files ``reads`` admits (all for None); none when the
            directory is ignored or cannot be read
        """
        try:
            rel_dir_path: str | None = str(Path(abs_dir_path).relative_to(self.repository_root_path))
        except ValueError:  # not relative to repository root
            rel_dir_path = None
        if rel_dir_path and self.is_ignored_path(rel_dir_path):
            log.debug("Skipping directory: %s (because it should be ignored)", rel_dir_path)
            return []
        try:
            # in name order, so that which link names a directory does not depend on the file system's listing order
            with os.scandir(abs_dir_path) as scanner:
                contained_dir_or_file_entries = sorted(scanner, key=lambda entry: entry.name)
        except OSError:
            return []
        package_symbol = self._package_symbol(abs_dir_path)
        for contained_dir_or_file_entry in contained_dir_or_file_entries:
            self._add_entry_symbols(contained_dir_or_file_entry, package_symbol, admit, deadline, reads)
        return [package_symbol]

    def _package_symbol(self, abs_dir_path: str) -> ls_types.UnifiedSymbolInformation:
        """
        :return: the package symbol of a directory, with no children yet
        """
        return ls_types.UnifiedSymbolInformation(
            name=os.path.basename(abs_dir_path),
            kind=ls_types.SymbolKind.Package,
            location=ls_types.Location(
                uri=str(pathlib.Path(abs_dir_path).as_uri()),
                range={"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 0}},
                absolutePath=str(abs_dir_path),
                relativePath=os.path.relpath(abs_dir_path, self.repository_root_path),
            ),
            children=[],
        )

    def _add_entry_symbols(
        self,
        entry: os.DirEntry,
        package_symbol: ls_types.UnifiedSymbolInformation,
        admit: Callable[[list[os.DirEntry], Any], list[os.DirEntry]],
        deadline: SearchDeadline | None,
        reads: "_FilesNaming | None",
    ) -> None:
        """
        Adds the symbols of an entry of a directory to the directory's package symbol, unless ``deadline`` has passed: of a
        directory, those of the files within it ``reads`` admits (all for None), and of a file, its own if ``reads`` admits it.
        """
        if (deadline is not None and deadline.has_passed()) or (not self.config.is_project_trusted and entry.is_symlink()):
            return  # symbolic links are skipped during discovery in untrusted projects
        try:
            contained_dir_or_file_rel_path = os.path.relpath(entry.path, self.repository_root_path)
        except ValueError as e:  # typically a path outside the repository root, e.g. a symbolic link pointing outside
            log.warning("Skipping path %s; likely outside of the repository root %s [cause: %s]", entry.path, self.repository_root_path, e)
            return
        if self.is_ignored_path(contained_dir_or_file_rel_path, dir_entry=entry, check_path_for_ignored_dirnames=entry.is_dir()):
            log.debug("Skipping item: %s (because it should be ignored)", contained_dir_or_file_rel_path)
        elif entry.is_dir():
            for admitted_dir in admit([entry], package_symbol):
                package_symbol["children"].extend(child_symbols := self._directory_symbols(admitted_dir.path, admit, deadline, reads))
                for child in child_symbols:
                    child["parent"] = package_symbol
        elif entry.is_file() and (file_symbol := self._file_symbol(contained_dir_or_file_rel_path, entry, package_symbol, reads)):
            package_symbol["children"].append(file_symbol)

    def _file_symbol(
        self, rel_path: str, entry: os.DirEntry, package_symbol: ls_types.UnifiedSymbolInformation, reads: "_FilesNaming | None"
    ) -> ls_types.UnifiedSymbolInformation | None:
        """
        :return: the file symbol of a file, holding shallow copies of its document's root symbols, held by its package; None
            when ``reads`` does not admit the file's content. The copies are shallow so that linking them to the file symbol
            leaves the cached ones (#2126).
        """
        with self._open_file_context(rel_path, open_in_ls=False) as file_data:
            if reads is not None and not reads.admits(rel_path, file_data.content_hash):
                FILE_SEARCHED.get()()
                return None
            file_root_nodes = [r.copy() for r in self.request_document_symbols(rel_path, file_data).root_symbols]
            file_range = self._get_range_from_file_content(file_data.contents)
        file_symbol = ls_types.UnifiedSymbolInformation(
            name=os.path.splitext(entry.name)[0],
            kind=ls_types.SymbolKind.File,
            range=file_range,
            selectionRange=file_range,
            location=ls_types.Location(
                uri=str(pathlib.Path(entry.path).as_uri()), range=file_range, absolutePath=str(entry.path), relativePath=rel_path
            ),
            children=file_root_nodes,
            parent=package_symbol,
        )
        for child in file_root_nodes:
            child["parent"] = file_symbol
        FILE_SEARCHED.get()()
        return file_symbol

    def _followed_link_symbols(
        self,
        link: os.DirEntry,
        holding_package: ls_types.UnifiedSymbolInformation,
        admit: Callable[[list[os.DirEntry], Any], list[os.DirEntry]],
        deadline: SearchDeadline | None,
        reads: "_FilesNaming | None",
    ) -> list[ls_types.UnifiedSymbolInformation]:
        """
        Links the symbols of a followed link's directory into the package holding the link.

        :return: no root symbol
        """
        child_symbols = self._directory_symbols(link.path, admit, deadline, reads)
        holding_package["children"].extend(child_symbols)
        for child in child_symbols:
            child["parent"] = holding_package
        return []

    @staticmethod
    def _get_range_from_file_content(file_content: str) -> ls_types.Range:
        """
        Get the range for the given file.
        """
        lines = file_content.split("\n")
        end_line = len(lines)
        end_column = len(lines[-1])
        return ls_types.Range(start=ls_types.Position(line=0, character=0), end=ls_types.Position(line=end_line, character=end_column))

    def request_dir_overview(self, relative_dir_path: str) -> dict[str, list[UnifiedSymbolInformation]]:
        """
        :return: A mapping of all relative paths analyzed to lists of top-level symbols in the corresponding file.
        """
        symbol_tree = self.request_full_symbol_tree(relative_dir_path)
        # Initialize result dictionary
        result: dict[str, list[UnifiedSymbolInformation]] = defaultdict(list)

        # Helper function to process a symbol and its children
        def process_symbol(symbol: ls_types.UnifiedSymbolInformation) -> None:
            if symbol["kind"] == ls_types.SymbolKind.File:
                # For file symbols, process their children (top-level symbols)
                for child in symbol["children"]:
                    # Handle cross-platform path resolution (fixes Docker/macOS path issues)
                    absolute_path = Path(child["location"]["absolutePath"]).resolve()
                    repository_root = Path(self.repository_root_path).resolve()

                    # Try pathlib first, fallback to alternative approach if paths are incompatible
                    try:
                        path = absolute_path.relative_to(repository_root)
                    except ValueError:
                        # If paths are from different roots (e.g., /workspaces vs /Users),
                        # use the relativePath from location if available, or extract from absolutePath
                        if "relativePath" in child["location"] and child["location"]["relativePath"]:
                            path = Path(child["location"]["relativePath"])
                        else:
                            # Extract relative path by finding common structure
                            # Example: /workspaces/.../test_repo/file.py -> test_repo/file.py
                            path_parts = absolute_path.parts

                            # Find the last common part or use a fallback
                            if "test_repo" in path_parts:
                                test_repo_idx = path_parts.index("test_repo")
                                path = Path(*path_parts[test_repo_idx:])
                            else:
                                # Last resort: use filename only
                                path = Path(absolute_path.name)
                    result[str(path)].append(child)
            # For package/directory symbols, process their children
            for child in symbol["children"]:
                process_symbol(child)

        # Process each root symbol
        for root in symbol_tree:
            process_symbol(root)
        return result

    def request_document_overview(self, relative_file_path: str) -> list[UnifiedSymbolInformation]:
        """
        :return: the top-level symbols in the given file.
        """
        return self.request_document_symbols(relative_file_path).root_symbols

    def request_overview(self, within_relative_path: str) -> dict[str, list[UnifiedSymbolInformation]]:
        """
        An overview of all symbols in the given file or directory.
        Raises a ValueError if a path to an ignored file is passed.

        :param within_relative_path: the relative path to the file or directory to get the overview of.
        :return: A mapping of all relative paths analyzed to lists of top-level symbols in the corresponding file.
        """
        abs_path = (Path(self.repository_root_path) / within_relative_path).resolve()
        if not abs_path.exists():
            raise FileNotFoundError(f"File or directory not found: {abs_path}")

        if abs_path.is_file():
            if self.is_ignored_path(within_relative_path):
                raise ValueError(f"The explicitly passed file {within_relative_path} is ignored, not returning overview.")
            symbols_overview = self.request_document_overview(within_relative_path)
            return {within_relative_path: symbols_overview}
        else:
            return self.request_dir_overview(within_relative_path)

    def request_hover(
        self, relative_file_path: str, line: int, column: int, file_buffer: LSPFileBuffer | None = None
    ) -> ls_types.Hover | None:
        """
        Raise a [textDocument/hover](https://microsoft.github.io/language-server-protocol/specifications/lsp/3.17/specification/#textDocument_hover) request to the Language Server
        to find the hover information at the given line and column in the given file. Wait for the response and return the result.

        :param relative_file_path: The relative path of the file that has the hover information
        :param line: The line number of the symbol
        :param column: The column number of the symbol
        :param file_buffer: The file buffer to use for the request. If not provided, the file will be read from disk.
            Can be used for optimizing number of file reads in downstream code
        """
        with self._open_file_context(relative_file_path, file_buffer=file_buffer) as fb:
            return self._request_hover(fb, line, column)

    def _request_hover(self, file_buffer: LSPFileBuffer, line: int, column: int) -> ls_types.Hover | None:
        """
        Performs the actual hover request.
        """
        response = self.server.send.hover(
            {
                "textDocument": {"uri": file_buffer.uri},
                "position": {
                    "line": line,
                    "character": column,
                },
            }
        )

        if response is None:
            return None

        assert isinstance(response, dict)
        contents = response.get("contents")
        if not contents:
            return None
        if isinstance(contents, dict) and not contents.get("value"):
            return None
        return ls_types.Hover(**response)  # type: ignore

    def request_signature_help(self, relative_file_path: str, line: int, column: int) -> ls_types.SignatureHelp | None:
        """
        Raise a [textDocument/signatureHelp](https://microsoft.github.io/language-server-protocol/specifications/lsp/3.17/specification/#textDocument_signatureHelp)
        request to the Language Server to find the signature help at the given line and column in the given file.
        Note: contrary to `hover`, this only returns something on the position of a *call* and not on a symbol definition.
        This means for Serena's purposes, this method is not particularly useful. The result is also fairly verbose (but well structured).

        :param relative_file_path: The relative path of the file that has the signature help
        :param line: The line number of the symbol
        :param column: The column number of the symbol

        :return None
        """
        with self.open_file(relative_file_path):
            response = self.server.send.signature_help(
                {
                    "textDocument": {"uri": self._resolve_file_uri(relative_file_path)},
                    "position": {
                        "line": line,
                        "character": column,
                    },
                }
            )

        if response is None:
            return None

        assert isinstance(response, dict)

        return ls_types.SignatureHelp(**response)  # type: ignore

    def create_symbol_body(
        self,
        symbol: ls_types.UnifiedSymbolInformation,
        factory: SymbolBodyFactory | None = None,
    ) -> SymbolBody:
        if factory is None:
            assert "relativePath" in symbol["location"]
            with self._open_file_context(symbol["location"]["relativePath"]) as f:  # type: ignore
                factory = SymbolBodyFactory(f)

        return factory.create_symbol_body(symbol)

    def request_referencing_symbols(
        self,
        relative_file_path: str,
        line: int,
        column: int,
        include_imports: bool = True,
        include_self: bool = False,
        include_body: bool = False,
        include_file_symbols: bool = False,
    ) -> list[ReferenceInSymbol]:
        """
        Finds all symbols that reference the symbol at the given location.
        This is similar to request_references but filters to only include symbols
        (functions, methods, classes, etc.) that reference the target symbol.

        :param relative_file_path: The relative path to the file.
        :param line: The 0-indexed line number.
        :param column: The 0-indexed column number.
        :param include_imports: whether to also include imports as references.
            Unfortunately, the LSP does not have an import type, so the references corresponding to imports
            will not be easily distinguishable from definitions.
        :param include_self: whether to include the references that is the "input symbol" itself.
            Only has an effect if the relative_file_path, line and column point to a symbol, for example a definition.
        :param include_body: whether to include the body of the symbols in the result.
        :param include_file_symbols: whether to include references that are file symbols. This
            is often a fallback mechanism for when the reference cannot be resolved to a symbol.
        :return: List of objects containing the symbol and the location of the reference.
        """
        if not self.server_started:
            log.error("request_referencing_symbols called before Language Server started")
            raise SolidLSPException("Language Server not started")

        # First, get all references to the symbol
        references = self.request_references(relative_file_path, line, column)
        if not references:
            return []

        debug_enabled = log.isEnabledFor(logging.DEBUG)
        t0_loop = perf_counter() if debug_enabled else 0.0
        # For each reference, find the containing symbol
        result = []
        incoming_symbol = None
        for ref in references:
            ref_path = ref["relativePath"]
            assert ref_path is not None
            ref_line = ref["range"]["start"]["line"]
            ref_col = ref["range"]["start"]["character"]

            with self.open_file(ref_path) as file_data:
                body_factory = SymbolBodyFactory(file_data)

                # Get the containing symbol for this reference
                containing_symbol = self.request_containing_symbol(
                    ref_path, ref_line, ref_col, include_body=include_body, body_factory=body_factory
                )
                if containing_symbol is None:
                    # TODO: HORRIBLE HACK! I don't know how to do it better for now...
                    # THIS IS BOUND TO BREAK IN MANY CASES! IT IS ALSO SPECIFIC TO PYTHON!
                    # Background:
                    # When a variable is used to change something, like
                    #
                    # instance = MyClass()
                    # instance.status = "new status"
                    #
                    # we can't find the containing symbol for the reference to `status`
                    # since there is no container on the line of the reference
                    # The hack is to try to find a variable symbol in the containing module
                    # by using the text of the reference to find the variable name (In a very heuristic way)
                    # and then look for a symbol with that name and kind Variable
                    ref_text = file_data.contents.split("\n")[ref_line]
                    if "." in ref_text:
                        containing_symbol_name = ref_text.split(".")[0]
                        document_symbols = self.request_document_symbols(ref_path)
                        for symbol in document_symbols.iter_symbols():
                            if symbol["name"] == containing_symbol_name and symbol["kind"] == ls_types.SymbolKind.Variable:
                                containing_symbol = copy(symbol)
                                containing_symbol["location"] = ref
                                containing_symbol["range"] = ref["range"]
                                break

                # We failed retrieving the symbol, falling back to creating a file symbol
                if containing_symbol is None and include_file_symbols:
                    log.warning(f"Could not find containing symbol for {ref_path}:{ref_line}:{ref_col}. Returning file symbol instead")
                    fileRange = self._get_range_from_file_content(file_data.contents)
                    ref_abs_path = os.path.join(self.repository_root_path, ref_path)
                    if self._path_contains_dots(ref_path):
                        ref_abs_path = str(pathlib.Path(ref_abs_path).resolve())
                    location = ls_types.Location(
                        uri=self._resolve_file_uri(ref_path),
                        range=fileRange,
                        absolutePath=ref_abs_path,
                        relativePath=ref_path,
                    )
                    name = os.path.splitext(os.path.basename(ref_path))[0]

                    containing_symbol = ls_types.UnifiedSymbolInformation(
                        kind=ls_types.SymbolKind.File,
                        range=fileRange,
                        selectionRange=fileRange,
                        location=location,
                        name=name,
                        children=[],
                    )

                    if include_body:
                        containing_symbol["body"] = self.create_symbol_body(containing_symbol, factory=body_factory)

                if containing_symbol is None or (not include_file_symbols and containing_symbol["kind"] == ls_types.SymbolKind.File):
                    continue

                assert "location" in containing_symbol
                assert "selectionRange" in containing_symbol

                # Checking for self-reference
                if (
                    containing_symbol["location"]["relativePath"] == relative_file_path
                    and containing_symbol["selectionRange"]["start"]["line"] == ref_line
                    and containing_symbol["selectionRange"]["start"]["character"] == ref_col
                ):
                    incoming_symbol = containing_symbol
                    if include_self:
                        result.append(ReferenceInSymbol(symbol=containing_symbol, line=ref_line, character=ref_col))
                        continue
                    log.debug(f"Found self-reference for {incoming_symbol['name']}, skipping it since {include_self=}")
                    continue

                # checking whether reference is an import
                # This is neither really safe nor elegant, but if we don't do it,
                # there is no way to distinguish between definitions and imports as import is not a symbol-type
                # and we get the type referenced symbol resulting from imports...
                # An import symbol is located at the reference itself, whereas a same-named symbol whose body
                # merely contains the reference (e.g. a caller) is not an import.
                selection_start = containing_symbol["selectionRange"]["start"]
                selection_end = containing_symbol["selectionRange"]["end"]
                if (
                    not include_imports
                    and incoming_symbol is not None
                    and containing_symbol["name"] == incoming_symbol["name"]
                    and containing_symbol["kind"] == incoming_symbol["kind"]
                    and (selection_start["line"], selection_start["character"])
                    <= (ref_line, ref_col)
                    <= (selection_end["line"], selection_end["character"])
                ):
                    log.debug(
                        f"Found import of referenced symbol {incoming_symbol['name']}"
                        f"in {containing_symbol['location']['relativePath']}, skipping"
                    )
                    continue

                result.append(ReferenceInSymbol(symbol=containing_symbol, line=ref_line, character=ref_col))

        if debug_enabled:
            loop_elapsed_ms = (perf_counter() - t0_loop) * 1000
            unique_files = len({r.symbol["location"]["relativePath"] for r in result})
            log.debug(
                "perf: request_referencing_symbols path=%s loop_elapsed_ms=%.2f ref_count=%d result_count=%d unique_files=%d",
                relative_file_path,
                loop_elapsed_ms,
                len(references),
                len(result),
                unique_files,
            )

        return result

    def request_call_hierarchy_incoming(self, relative_file_path: str, line: int, column: int) -> list[lsp_types.CallHierarchyIncomingCall]:
        """
        Finds all callers of the symbol at the given position.

        Uses the LSP callHierarchy/incomingCalls request (prepareCallHierarchy + incomingCalls).

        :param relative_file_path: The relative path of the file containing the symbol
        :param line: The 0-indexed line number of the symbol
        :param column: The 0-indexed column number of the symbol
        :return: List of incoming calls (callers) for the symbol
        """
        if not self.server_started:
            raise SolidLSPException("Language Server not started")

        uri = PathUtils.path_to_uri(os.path.join(self.repository_root_path, relative_file_path))
        with self.open_file(relative_file_path):
            items = self.server.send.prepare_call_hierarchy({"textDocument": {"uri": uri}, "position": {"line": line, "character": column}})
            if not items:
                return []
            result: list[lsp_types.CallHierarchyIncomingCall] = []
            for item in items:
                incoming = self.server.send.incoming_calls({"item": item})
                if incoming:
                    result.extend(incoming)
            return result

    def request_call_hierarchy_outgoing(self, relative_file_path: str, line: int, column: int) -> list[lsp_types.CallHierarchyOutgoingCall]:
        """
        Finds all symbols called by the symbol at the given position.

        Uses the LSP callHierarchy/outgoingCalls request (prepareCallHierarchy + outgoingCalls).

        :param relative_file_path: The relative path of the file containing the symbol
        :param line: The 0-indexed line number of the symbol
        :param column: The 0-indexed column number of the symbol
        :return: List of outgoing calls (callees) from the symbol
        """
        if not self.server_started:
            raise SolidLSPException("Language Server not started")

        uri = PathUtils.path_to_uri(os.path.join(self.repository_root_path, relative_file_path))
        with self.open_file(relative_file_path):
            items = self.server.send.prepare_call_hierarchy({"textDocument": {"uri": uri}, "position": {"line": line, "character": column}})
            if not items:
                return []
            result: list[lsp_types.CallHierarchyOutgoingCall] = []
            for item in items:
                outgoing = self.server.send.outgoing_calls({"item": item})
                if outgoing:
                    result.extend(outgoing)
            return result

    def request_type_hierarchy_supertypes(self, relative_file_path: str, line: int, column: int) -> list[lsp_types.TypeHierarchyItem]:
        """
        Finds all supertypes (parents) of the type at the given position.

        Uses the LSP typeHierarchy/supertypes request (prepareTypeHierarchy + supertypes).

        :param relative_file_path: The relative path of the file containing the type
        :param line: The 0-indexed line number of the type
        :param column: The 0-indexed column number of the type
        :return: List of supertype items
        """
        if not self.server_started:
            raise SolidLSPException("Language Server not started")

        uri = PathUtils.path_to_uri(os.path.join(self.repository_root_path, relative_file_path))
        with self.open_file(relative_file_path):
            items = self.server.send.prepare_type_hierarchy({"textDocument": {"uri": uri}, "position": {"line": line, "character": column}})
            if not items:
                return []
            result: list[lsp_types.TypeHierarchyItem] = []
            for item in items:
                supertypes = self.server.send.type_hierarchy_supertypes({"item": item})
                if supertypes:
                    result.extend(supertypes)
            return result

    def request_type_hierarchy_subtypes(self, relative_file_path: str, line: int, column: int) -> list[lsp_types.TypeHierarchyItem]:
        """
        Finds all subtypes (children) of the type at the given position.

        Uses the LSP typeHierarchy/subtypes request (prepareTypeHierarchy + subtypes).

        :param relative_file_path: The relative path of the file containing the type
        :param line: The 0-indexed line number of the type
        :param column: The 0-indexed column number of the type
        :return: List of subtype items
        """
        if not self.server_started:
            raise SolidLSPException("Language Server not started")

        uri = PathUtils.path_to_uri(os.path.join(self.repository_root_path, relative_file_path))
        with self.open_file(relative_file_path):
            items = self.server.send.prepare_type_hierarchy({"textDocument": {"uri": uri}, "position": {"line": line, "character": column}})
            if not items:
                return []
            result: list[lsp_types.TypeHierarchyItem] = []
            for item in items:
                subtypes = self.server.send.type_hierarchy_subtypes({"item": item})
                if subtypes:
                    result.extend(subtypes)
            return result

    def _get_symbol_range_index(self, relative_file_path: str, file_data: LSPFileBuffer) -> SymbolRangeIndex:
        """
        :param relative_file_path: the path of the file whose symbols to index
        :param file_data: the opened buffer of the file, whose content hash decides whether the cached index is current
        :return: the cached or newly built index of the file
        """
        cached_index = self._symbol_range_index_cache.get(relative_file_path, file_data.content_hash)
        if cached_index is not None:
            return cached_index

        # cache miss: rebuild after normalising each symbol's location to the current workspace path
        document_symbols = self.request_document_symbols(relative_file_path, file_buffer=file_data)
        for symbol in document_symbols.iter_symbols():
            self._normalise_location(symbol, relative_file_path)

        container_symbol_kinds = {kind for kind in ls_types.SymbolKind if SymbolKind.is_container(kind)}
        index = SymbolRangeIndex(document_symbols, container_symbol_kinds)
        self._symbol_range_index_cache.put(relative_file_path, file_data.content_hash, index)
        return index

    def _normalise_location(self, symbol: ls_types.UnifiedSymbolInformation, relative_file_path: str) -> None:
        """
        Sets the symbol's location to the current workspace path.
        """
        absolute_file_path = str(PurePath(self.repository_root_path, relative_file_path))
        if "location" not in symbol:
            symbol["location"] = ls_types.Location(
                uri=f"file:/{absolute_file_path}",
                range=symbol["range"],
                absolutePath=absolute_file_path,
                relativePath=relative_file_path,
            )
        else:
            location = symbol["location"]
            assert "range" in location
            location["absolutePath"] = absolute_file_path
            location["relativePath"] = relative_file_path
            location["uri"] = Path(absolute_file_path).as_uri()

    def request_containing_symbol(
        self,
        relative_file_path: str,
        line: int,
        column: int | None = None,
        strict: bool = False,
        include_body: bool = False,
        body_factory: SymbolBodyFactory | None = None,
    ) -> ls_types.UnifiedSymbolInformation | None:
        """
        :param relative_file_path: the relative path to the file
        :param line: the 0-indexed line number
        :param column: the 0-indexed column; if not passed, the lookup is based only on the line
        :param strict: whether the position must be strictly within the symbol's range, as for finding a symbol's parent
        :param include_body: whether to include the body of the symbol in the result
        :return: the innermost function, method, class, struct, interface, variable or constant containing the position,
            as a copy with the symbols around it; None if none does
        """
        with self.open_file(relative_file_path) as file_data:
            symbol = self._find_container(relative_file_path, file_data, line, column, strict)
            if symbol is not None and include_body:
                symbol["body"] = self.create_symbol_body(symbol, factory=body_factory)
            return symbol

    def _find_container(
        self, relative_file_path: str, file_data: LSPFileBuffer, line: int, column: int | None, strict: bool
    ) -> ls_types.UnifiedSymbolInformation | None:
        """
        :return: a copy of the container symbol of the position with the symbols around it, None if there is none
        """
        absolute_file_path = os.path.join(self.repository_root_path, relative_file_path)
        if self._path_contains_dots(relative_file_path):
            absolute_file_path = str(pathlib.Path(absolute_file_path).resolve())
        content = FileUtils.read_file(absolute_file_path, self._encoding)
        if content.split("\n")[line].strip() == "":
            log.error(f"Passing empty lines to request_container_symbol is currently not supported, {relative_file_path=}, {line=}")
            return None

        container = self._get_symbol_range_index(relative_file_path, file_data).find_innermost_container(line, column, strict)
        # a copy, so that no change of the caller's reaches the symbols the cached index holds
        return None if container is None else SymbolTreeCopy(container.root).copy_of(container.symbol)

    def request_container_of_symbol(
        self, symbol: ls_types.UnifiedSymbolInformation, include_body: bool = False
    ) -> ls_types.UnifiedSymbolInformation | None:
        """
        Finds the container of the given symbol if there is one. If the parent attribute is present, the parent is returned
        without further searching.

        :param symbol: The symbol to find the container of.
        :param include_body: whether to include the body of the symbol in the result.
        :return: The container of the given symbol or None if no container is found.
        """
        if "parent" in symbol:
            return symbol["parent"]
        assert "location" in symbol, f"Symbol {symbol} has no location and no parent attribute"
        return self.request_containing_symbol(
            symbol["location"]["relativePath"],  # type: ignore
            symbol["location"]["range"]["start"]["line"],
            symbol["location"]["range"]["start"]["character"],
            strict=True,
            include_body=include_body,
        )

    def _get_preferred_definition(self, definitions: list[ls_types.Location]) -> ls_types.Location:
        """
        Select the preferred definition from a list of definitions.

        When multiple definitions are returned (e.g., both source and type definitions),
        this method determines which one to use. The base implementation simply returns
        the first definition.

        Subclasses can override this method to implement language-specific preferences.
        For example, TypeScript/Vue servers may prefer source files over .d.ts type
        definition files.

        :param definitions: A non-empty list of definition locations.
        :return: The preferred definition location.
        """
        return definitions[0]

    def _get_document_symbols_with_locations(self, relative_file_path: str) -> list[ls_types.UnifiedSymbolInformation]:
        abs_path = os.path.join(self.repository_root_path, relative_file_path)
        if self._path_contains_dots(relative_file_path):
            abs_path = str(pathlib.Path(abs_path).resolve())
        document_symbols = self.request_document_symbols(relative_file_path)
        symbols = list(document_symbols.iter_symbols())

        # Make SymbolInformation and DocumentSymbol shapes consistent by ensuring every
        # symbol exposes a normalized location/range in the current workspace.
        for symbol in symbols:
            location = symbol["location"]
            location["absolutePath"] = abs_path
            location["relativePath"] = relative_file_path
            location["uri"] = self._resolve_file_uri(relative_file_path)
        return symbols

    @staticmethod
    def _position_matches_range(range_d: ls_types.Range, line: int, column: int | None = None) -> bool:
        start = range_d["start"]
        end = range_d["end"]
        if not (start["line"] <= line <= end["line"]):
            return False
        if column is None:
            return True
        if line == start["line"] and column < start["character"]:
            return False
        if line == end["line"] and column > end["character"]:
            return False
        return True

    @staticmethod
    def _symbol_match_sort_key(symbol: ls_types.UnifiedSymbolInformation, match_priority: int) -> tuple[int, int, int, int, int]:
        location = symbol["location"]
        symbol_range = location["range"]
        start = symbol_range["start"]
        end = symbol_range["end"]
        line_span = end["line"] - start["line"]
        character_span = end["character"] - start["character"] if line_span == 0 else end["character"]
        return match_priority, line_span, character_span, start["line"], start["character"]

    def _request_symbol_at_location(
        self,
        relative_file_path: str,
        line: int,
        column: int,
        include_body: bool = False,
        body_factory: SymbolBodyFactory | None = None,
    ) -> ls_types.UnifiedSymbolInformation | None:
        candidates: list[tuple[tuple[int, int, int, int, int], ls_types.UnifiedSymbolInformation]] = []
        for symbol in self._get_document_symbols_with_locations(relative_file_path):
            location = symbol["location"]
            symbol_range = location["range"]
            selection_range = symbol.get("selectionRange") or symbol_range

            match_priority: int | None = None
            if self._position_matches_range(selection_range, line, column):
                match_priority = 0
            elif self._position_matches_range(symbol_range, line, column):
                match_priority = 1
            else:
                selection_start = selection_range["start"]
                symbol_start = symbol_range["start"]
                if (selection_start["line"], selection_start["character"]) == (line, column):
                    match_priority = 2
                elif (symbol_start["line"], symbol_start["character"]) == (line, column):
                    match_priority = 3
                elif selection_start["line"] == line and column <= selection_start["character"]:
                    match_priority = 4
                elif symbol_start["line"] == line and column <= symbol_start["character"]:
                    match_priority = 5

            if match_priority is None:
                continue
            candidates.append((self._symbol_match_sort_key(symbol, match_priority), symbol))

        if not candidates:
            return None

        candidates.sort(key=lambda item: item[0])
        best_symbol = candidates[0][1]
        if include_body:
            best_symbol["body"] = self.create_symbol_body(best_symbol, factory=body_factory)
        return best_symbol

    @staticmethod
    def _iter_symbol_descendants(symbol: ls_types.UnifiedSymbolInformation) -> Iterator[ls_types.UnifiedSymbolInformation]:
        """Yield descendant symbols in depth-first order."""
        for child in symbol.get("children", []):
            yield child
            yield from SolidLanguageServer._iter_symbol_descendants(child)

    def _refine_implementing_symbol(
        self,
        target_symbol: ls_types.UnifiedSymbolInformation | None,
        implementing_symbol: ls_types.UnifiedSymbolInformation,
        include_body: bool = False,
    ) -> ls_types.UnifiedSymbolInformation:
        """Resolve member-level implementation symbols when the LS returns a containing type."""
        if target_symbol is None:
            return implementing_symbol

        target_kind = target_symbol["kind"]
        if target_kind not in (ls_types.SymbolKind.Method, ls_types.SymbolKind.Function):
            return implementing_symbol

        if implementing_symbol["kind"] == target_kind and implementing_symbol.get("name") == target_symbol.get("name"):
            return implementing_symbol

        candidate_descendants: list[ls_types.UnifiedSymbolInformation] = []
        for descendant in self._iter_symbol_descendants(implementing_symbol):
            if descendant.get("name") != target_symbol.get("name"):
                continue
            if descendant["kind"] != target_kind:
                continue
            candidate_descendants.append(descendant)

        if not candidate_descendants:
            return implementing_symbol

        refined_symbol = min(
            candidate_descendants,
            key=lambda symbol: self._symbol_match_sort_key(symbol, match_priority=0),
        )
        if include_body:
            refined_symbol["body"] = self.create_symbol_body(refined_symbol)
        return refined_symbol

    def request_symbol_at_location(
        self,
        relative_file_path: str,
        line: int,
        column: int,
        include_body: bool = False,
    ) -> ls_types.UnifiedSymbolInformation | None:
        """
        Finds the symbol at the given position, preferring exact identifier matches and otherwise
        falling back to the innermost symbol whose body contains the position.

        :param relative_file_path: The relative path to the file.
        :param line: The 0-indexed line number.
        :param column: The 0-indexed column number.
        :param include_body: whether to include the body of the symbol in the result.
        :return: The symbol at the given location, or None if no symbol could be resolved.
        """
        if not self.server_started:
            log.error("request_symbol_at_location called before language server started")
            raise SolidLSPException("Language Server not started")
        return self._request_symbol_at_location(relative_file_path, line, column, include_body=include_body)

    def request_defining_symbol(
        self,
        relative_file_path: str,
        line: int,
        column: int,
        include_body: bool = False,
    ) -> ls_types.UnifiedSymbolInformation | None:
        """
        Finds the symbol that defines the symbol at the given location.

        This method first finds the definition of the symbol at the given position,
        then retrieves the full symbol information for that definition.

        :param relative_file_path: The relative path to the file.
        :param line: The 0-indexed line number.
        :param column: The 0-indexed column number.
        :param include_body: whether to include the body of the symbol in the result.
        :return: The symbol information for the definition, or None if not found.
        """
        if not self.server_started:
            log.error("request_defining_symbol called before language server started")
            raise SolidLSPException("Language Server not started")

        # Get the definition location(s)
        definitions = self.request_definition(relative_file_path, line, column)
        if not definitions:
            return None

        # Select the preferred definition (subclasses can override _get_preferred_definition)
        definition = self._get_preferred_definition(definitions)
        def_path = definition["relativePath"]
        if def_path is None:
            return None
        def_line = definition["range"]["start"]["line"]
        def_col = definition["range"]["start"]["character"]

        return self._request_symbol_at_location(
            def_path,
            def_line,
            def_col,
            include_body=include_body,
        )

    def request_implementing_symbols(
        self,
        relative_file_path: str,
        line: int,
        column: int,
        include_body: bool = False,
    ) -> list[ls_types.UnifiedSymbolInformation]:
        """
        Finds the symbols that implement the symbol at the given location.

        This method first finds implementation locations for the symbol at the given position,
        then retrieves the full symbol information for each implementation and de-duplicates
        results that map to the same containing symbol.

        :param relative_file_path: The relative path to the file.
        :param line: The 0-indexed line number.
        :param column: The 0-indexed column number.
        :param include_body: whether to include the body of the symbols in the result.
        :return: The symbol information for each implementation.
        """
        if not self.server_started:
            log.error("request_implementing_symbols called before language server started")
            raise SolidLSPException("Language Server not started")

        target_symbol = self._request_symbol_at_location(relative_file_path, line, column, include_body=False)
        implementation_locations = self.request_implementation(relative_file_path, line, column)
        if not implementation_locations:
            return []

        result: list[ls_types.UnifiedSymbolInformation] = []
        seen_keys: set[tuple[str, int, int, int]] = set()
        for implementation in implementation_locations:
            implementation_path = implementation["relativePath"]
            assert implementation_path is not None
            implementation_line = implementation["range"]["start"]["line"]
            implementation_col = implementation["range"]["start"]["character"]
            implementing_symbol = self._request_symbol_at_location(
                implementation_path,
                implementation_line,
                implementation_col,
                include_body=include_body,
                body_factory=None,
            )
            if implementing_symbol is None:
                continue
            implementing_symbol = self._refine_implementing_symbol(target_symbol, implementing_symbol, include_body=include_body)
            if "location" not in implementing_symbol:
                continue
            symbol_location = implementing_symbol["location"]
            symbol_key = (
                cast(str, symbol_location["relativePath"]),
                symbol_location["range"]["start"]["line"],
                symbol_location["range"]["start"]["character"],
                implementing_symbol["kind"],
            )
            if symbol_key in seen_keys:
                continue
            seen_keys.add(symbol_key)
            result.append(implementing_symbol)

        return result

    def _raw_document_symbols_cache_fingerprint(self) -> Hashable | None:
        """
        Returns a fingerprint of any language server-specific aspects that result in changes
        to the raw document symbol information produced by the language server.

        Language servers must implement this method/change the return value whenever they
        are reconfigured or otherwise affected in a way that affects the contents returned
        by the language server for document symbol requests (raw request result).
        For example, this could be context-specific configuration such as build flags or environment variables;
        configuration options can, in such cases, be hashed together to produce a single fingerprint value.

        Whenever the value changes, the raw document symbols cache (as well as the high-level cache that
        builds on the raw results) will be invalidated and re-populated.

        The value must be hashable and safe for inclusion in cache version tuples.
        E.g. use an integer, a string or a tuple of integers/strings.

        For example, if there is a single aspect being considered, use an integer to reflect the version
        of this aspect (incrementing it whenever the implementation changes).
        If multiple versioned aspects exist, use a tuple of versions, etc.
        """
        return None

    def _raw_document_symbols_cache_version(self) -> Hashable:
        base_version = (self.RAW_DOCUMENT_SYMBOLS_CACHE_VERSION, self._ls_specific_raw_document_symbols_cache_version)
        fingerprint = self._raw_document_symbols_cache_fingerprint()
        if fingerprint is not None:
            return (*base_version, fingerprint)
        return base_version

    def _remove_legacy_caches(self) -> None:
        """
        Removes the whole-file caches of former versions from the cache directory without reading them, logging each
        removal with the file's size; a file that cannot be removed is logged and left.
        """
        for file_name in self._LEGACY_CACHE_FILENAMES:
            legacy_file = self.cache_dir / file_name
            try:
                size = legacy_file.stat().st_size
                legacy_file.unlink()
            except FileNotFoundError:
                continue
            except OSError as e:
                log.warning("Failed to remove the former cache file %s: %s", legacy_file, e)
                continue
            log.info("Removed the former cache file %s (%d bytes) without reading it", legacy_file, size)

    def save_cache(self) -> None:
        """
        Saves the raw document symbols served since the last save. While the server runs, they are handed to the
        cache's writer and this returns without waiting for them to be written. Once it is stopped, the rows that were
        dirty or accepted for writing when this began are written before this returns, except rows that a database held
        by another connection keeps from being written, which stay dirty for the next save.
        """
        if self.server_started and self.is_running():
            self._raw_document_symbols_store.submit()
        else:
            self._raw_document_symbols_store.close()

    def request_workspace_symbol(self, query: str) -> list[ls_types.UnifiedSymbolInformation] | None:
        """
        Raise a [workspace/symbol](https://microsoft.github.io/language-server-protocol/specifications/lsp/3.17/specification/#workspace_symbol) request to the Language Server
        to find symbols across the whole workspace. Wait for the response and return the result.

        :param query: The query string to filter symbols by

        :return: A list of matching symbols
        """
        response = self.server.send.workspace_symbol({"query": query})
        if response is None:
            return None

        assert isinstance(response, list)

        ret: list[ls_types.UnifiedSymbolInformation] = []
        for item in response:
            assert isinstance(item, dict)

            assert LSPConstants.NAME in item
            assert LSPConstants.KIND in item
            assert LSPConstants.LOCATION in item

            ret.append(ls_types.UnifiedSymbolInformation(**item))  # type: ignore

        return ret

    def request_rename_symbol_edit(
        self,
        relative_file_path: str,
        line: int,
        column: int,
        new_name: str,
    ) -> ls_types.WorkspaceEdit | None:
        """
        Retrieve a WorkspaceEdit for renaming the symbol at the given location to the new name.
        Does not apply the edit, just retrieves it. In order to actually rename the symbol, call apply_workspace_edit.

        :param relative_file_path: The relative path to the file containing the symbol
        :param line: The 0-indexed line number of the symbol
        :param column: The 0-indexed column number of the symbol
        :param new_name: The new name for the symbol
        :return: A WorkspaceEdit containing the changes needed to rename the symbol, or None if rename is not supported
        """
        params = RenameParams(
            textDocument=ls_types.TextDocumentIdentifier(uri=self._resolve_file_uri(relative_file_path)),
            position=ls_types.Position(line=line, character=column),
            newName=new_name,
        )

        with self.open_file(relative_file_path):
            return self.server.send.rename(params)

    def apply_text_edits_to_file(self, relative_path: str, edits: list[ls_types.TextEdit]) -> None:
        """
        Apply a list of text edits to a file in a single in-memory pass.

        The previous implementation ran ``delete_text_between_positions`` and
        ``insert_text_at_position`` per edit. Each call re-scanned the buffer via
        ``get_index_from_line_col`` (O(N)), so E edits cost O(E*N). For large
        files with many edits (common during refactors) this dominated runtime.

        Now: precompute line-start offsets once (O(N)), sort edits ascending by
        start position, verify they don't overlap, and rebuild the new buffer in
        a single forward pass (O(N + total_new_text)). LSP is notified once with
        all content changes in reverse order, which keeps each change's range
        coordinates valid against the incrementally-updated document.

        :param relative_path: The relative path of the file to edit
        :param edits: List of TextEdit dictionaries to apply; must not overlap
        """
        if not edits:
            return

        with self.open_file(relative_path):
            if not self.server_started:
                log.error("apply_text_edits_to_file called before Language Server started")
                raise SolidLSPException("Language Server not started")

            absolute_file_path = str(PurePath(self.repository_root_path, relative_path))
            uri = pathlib.Path(absolute_file_path).as_uri()
            assert uri in self.open_file_buffers, f"File buffer missing for {relative_path}"
            file_buffer = self.open_file_buffers[uri]
            original_contents = file_buffer.contents

            # sort ascending so we can walk the buffer forward in one pass
            sorted_edits = sorted(
                edits,
                key=lambda e: (e["range"]["start"]["line"], e["range"]["start"]["character"]),
            )

            # precompute line-start offsets on the original buffer once (O(N))
            line_starts = TextUtils.compute_line_starts(original_contents)

            def _to_index(pos: ls_types.Position) -> int:
                line = pos["line"]
                if line < 0 or line >= len(line_starts):
                    raise SolidLSPException(
                        f"Text edit references line {line} which is outside {relative_path} (has {len(line_starts)} lines)"
                    )
                return line_starts[line] + pos["character"]

            # rebuild the new contents in a single forward pass (O(N + total_new_text))
            parts: list[str] = []
            cursor_idx = 0
            for edit in sorted_edits:
                start_idx = _to_index(edit["range"]["start"])
                end_idx = _to_index(edit["range"]["end"])
                if start_idx < cursor_idx:
                    raise SolidLSPException(f"Overlapping text edits in {relative_path} at line {edit['range']['start']['line']}")
                if end_idx < start_idx:
                    raise SolidLSPException(f"Text edit end precedes its start in {relative_path}")
                parts.append(original_contents[cursor_idx:start_idx])
                parts.append(edit["newText"])
                cursor_idx = end_idx
            parts.append(original_contents[cursor_idx:])
            new_contents = "".join(parts)

            # commit buffer state and send a single LSP notification; changes must be
            # listed in reverse order so each range stays valid against the doc as
            # prior changes are applied by the server
            file_buffer.version += 1
            file_buffer.contents = new_contents
            self.server.notify.did_change_text_document(
                {
                    LSPConstants.TEXT_DOCUMENT: {  # type: ignore
                        LSPConstants.VERSION: file_buffer.version,
                        LSPConstants.URI: file_buffer.uri,
                    },
                    LSPConstants.CONTENT_CHANGES: [
                        {LSPConstants.RANGE: edit["range"], "text": edit["newText"]} for edit in reversed(sorted_edits)
                    ],
                }
            )

    def start(self) -> "SolidLanguageServer":
        """
        Starts the language server process and connects to it. Call shutdown when ready.

        :return: self for method chaining
        """
        log.info(f"Starting language server {self.language_server.ls_id} for {self.language_server.repository_root_path}")
        self.server_started = True
        self._raw_document_symbols_store.reopen()
        self._renew_open_files()
        try:
            self._start_server()
        except Exception:
            # `_start_server()` may raise after already spawning the underlying process (a
            # capability assertion or an initialize() timeout firing post-spawn). Stop it here
            # so a failed start never leaves an orphaned process behind, regardless of caller.
            if self.is_running():
                self.stop()
            else:
                self.server_started = False
            raise
        self._open_files.start()
        return self

    def stop(self, shutdown_timeout: float = 2.0) -> None:
        """
        Stops the language server process and writes the raw document symbols that were dirty or accepted for writing
        when the stop began, waiting for the writes to end, which ends the cache's writer; rows that a database held by
        another connection keeps from being written stay dirty for the next save. Then releases the symbols held in
        memory.
        This function never raises an exception (any exceptions during shutdown are logged).

        :param shutdown_timeout: time, in seconds, to wait for the server to shutdown gracefully before killing it
        """
        try:
            self.server.stop(timeout=shutdown_timeout)
        except Exception as e:
            log.warning(f"Exception while shutting down language server: {e}")
        finally:
            self.server_started = False
            self._release_symbol_caches()
            self._end_open_files()

    def _end_open_files(self) -> None:
        """
        Ends the registry of open files with the buffers it still holds, as their server has stopped.
        """
        # a buffer still held at the stop ends here, as its server has; its holder's release finds it unregistered.
        # The registry ends with its buffers; a stop after one that ended it finds nothing left to end
        try:
            self._open_files.run(self._end_open_file_buffers)
        except SerialExecutor.Ended:
            pass
        else:
            self._open_files.retire()
            self._open_files_ended = True

    def _new_open_files(self) -> SerialExecutor:
        """
        :return: a new registry of open files, which starts on its first work or with the server
        """
        return SerialExecutor(f"LSP-open-files:{self.ls_id.get_key()}", starts_on_first_work=True)

    def _renew_open_files(self) -> None:
        """
        Gives the server a new registry of open files if a stop ended the one it had; a holder's release of a buffer the
        ended registry held finds the buffer unregistered in the new one.
        """
        if self._open_files_ended:
            self._open_files = self._new_open_files()
            self._open_files_ended = False

    def _end_open_file_buffers(self) -> None:
        """
        Ends every buffer still registered, whose server has stopped, and unregisters it; runs on the registry of open
        files.
        """
        for fb in list(self.open_file_buffers.values()):
            fb.end()
        self.open_file_buffers.clear()

    def _release_symbol_caches(self) -> None:
        """
        Writes the raw document symbols that were dirty or accepted for writing when this began, waiting for the writes
        to end; rows that a database held by another connection keeps from being written stay dirty for the next save.
        Then releases the high-level document symbols and range indices held in memory.
        """
        try:
            self._raw_document_symbols_store.close()
        except Exception as e:
            log.error(f"Failed to save the raw document symbols cache to {self.cache_dir}: {e}", exc_info=e)
        self._document_symbols_cache = self._new_document_symbols_cache()
        self._symbol_range_index_cache = _PerFileCache(self._solidlsp_settings.document_symbols_cache_max_entries)

    def _new_document_symbols_cache(self) -> _PerFileCache[DocumentSymbols]:
        """
        :return: an empty cache of high-level document symbols, bounded by the configured number of files and number of
            symbols
        """
        return _PerFileCache(
            self._solidlsp_settings.document_symbols_cache_max_entries,
            _WeightBound(_SymbolCountWeigher(), self._solidlsp_settings.document_symbols_cache_max_symbols),
        )

    @property
    def language_server(self) -> Self:
        return self

    @property
    def handler(self) -> LanguageServerInterface:
        """Access the underlying language server handler.

        Useful for advanced operations like sending custom commands
        or registering notification handlers.
        """
        return self.server

    def is_running(self) -> bool:
        return self.server.is_running()

    def process_id(self) -> int | None:
        """
        :return: the id of the language server process this server started, or None if it started none
        """
        return self.server.process_id()

    def _create_initialize_params_builder(self) -> InitializeParamsBuilder:
        return DefaultInitializeParamsBuilder(self)

    @abstractmethod
    def _create_base_initialize_params(self) -> dict | InitializeParams:
        """
        Subclasses should override this method to provide server-specific InitializeParams settings,
        which provide the basis for the InitializeParams object sent to the language server during initialization.

        The returned dictionary is passed to the builder constructed by _create_initialize_params_builder()
        in order to create the final InitializeParams object.

        The default builder implementation already sets the following keys, so implementations of this method
        should not set them:

        - processId
        - rootPath
        - rootUri
        - clientInfo
        - workspaceFolders

        :return: the base InitializeParams settings
        """

    def _create_initialize_params(self) -> InitializeParams:
        """
        Create the InitializeParams object to send to the language server during initialization.
        """
        params = self._create_initialize_params_builder().with_base_options(self._create_base_initialize_params()).build()
        self._register_content_modified_retry_methods(params)
        return params

    def _register_content_modified_retry_methods(self, params: InitializeParams) -> None:
        """
        Reads back `general.staleRequestSupport.retryOnContentModified` from the InitializeParams
        we are about to send and registers it with the underlying `LanguageServerInterface`, so
        that `send_request` only retries `ContentModified` (-32801) responses for methods we have
        actually told the server we will retry (see `LanguageServerInterface.send_request`).
        """
        general_capabilities = cast(dict, params.get("capabilities", {})).get("general", {})
        retry_methods = general_capabilities.get("staleRequestSupport", {}).get("retryOnContentModified", [])
        self.server.set_content_modified_retry_methods(retry_methods)

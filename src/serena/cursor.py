"""
Cursor-based code navigation for Serena.

Provides a stateful cursor that can be positioned on a symbol and moved along LSP graph edges
(contains, references, calls, type hierarchy) for incremental exploration.
"""

import logging
import os
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, cast
from weakref import WeakValueDictionary

from serena.call_record import CallRecord
from serena.ls_manager import LanguageUnavailableError
from serena.project import Project
from serena.symbol import LanguageServerSymbol, LanguageServerSymbolLocation, LanguageServerSymbolRetriever
from serena.util.file_lifecycle import AtomicFileWriter, WritePrecondition
from serena.util.line_numbers import format_line_range, to_display_line, to_internal_line
from serena.util.staleness import check_stale, read_file_version
from serena.util.text_utils import MatchedConsecutiveLines, TextLine, expand_braces
from serena.util.windowing import InvalidContinuation, WindowRequest, decode_continuation, window_body
from solidlsp.ls import DocumentSymbols, SymbolRangeIndex
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.ls_types import UnifiedSymbolInformation
from solidlsp.ls_utils import PathUtils
from solidlsp.lsp_protocol_handler.lsp_types import (
    CallHierarchyItem,
    SymbolKind,
    TypeHierarchyItem,
)
from solidlsp.structural.backends.plaintext import PlaintextView
from solidlsp.structural.base import StructuralLanguage
from solidlsp.structural.kinds import KindName
from solidlsp.structural.registry import StructuralBackendRegistry, default_plaintext_floor, default_structural_backend_registry
from solidlsp.util.descriptor_exhaustion import DescriptorExhaustion

log = logging.getLogger(__name__)


class EdgeType(Enum):
    """Types of edges available for cursor navigation."""

    CONTAINS = "contains"
    REFERENCES = "references"
    REFERENCED_BY = "referenced-by"
    CALLS = "calls"
    CALLED_BY = "called-by"
    INHERITS = "inherits"
    INHERITED_BY = "inherited-by"


ALL_EDGE_TYPES = frozenset(EdgeType)

# A new cursor starts with no edges resolved. Resolving REFERENCES /
# REFERENCED_BY / CALLS / etc. is a per-symbol LSP cost that can be
# minutes on large indexed projects (SourceKit-LSP on iina, e.g.), so the
# agent must opt in to the edges it wants -- either at start time via the
# ``edge_types`` parameter on ``cursor_start`` / ``cursor_find``, or after
# the fact via ``cursor_configure``.
DEFAULT_EDGE_TYPES: frozenset[EdgeType] = frozenset()


class ReadRung(Enum):
    """Rungs of the single read-resolution ladder (spec-v2 §5.1).

    Ordered strongest->floor. Every readable file resolves to exactly one rung
    and no rung raises a terminal error: ``LSP`` is the language-server surface
    (symbols, references, call/type hierarchy); ``STRUCTURAL`` is a registered
    structural backend (json/yaml/toml/... and, later, tree-sitter);
    ``PLAINTEXT`` is the universal floor for any file no richer rung claims.
    :meth:`CursorManager.resolve_read_rung` is the one place ``cursor_overview``
    and ``cursor_grep`` agree with ``cursor_start`` about how a file is read.
    """

    LSP = "lsp"
    STRUCTURAL = "structural"
    PLAINTEXT = "plaintext"


# operations that require the cursor to be positioned on a container node
_CONTAINER_POSITIONED_OPERATIONS: frozenset[str] = frozenset({"insert_start", "insert_end"})
# operations that require the cursor to be positioned on a container's member
_MEMBER_ANCHORED_OPERATIONS: frozenset[str] = frozenset({"insert_before", "insert_after", "replace", "remove"})
# kinds that guarantee the cursor addresses a non-container leaf. Only the
# kinds on this list can be pre-flagged without inspecting the parsed tree:
#
# * ``container_member`` -- Python's kind for a dict/list member whose value is
#   *not* itself a dict or list (the walk re-yields container-valued members
#   with kind ``container``, overwriting the cache entry; so a cached
#   ``container_member`` is definitionally a scalar-valued member).
# * ``string`` / ``number`` / ``boolean`` / ``null`` -- JSON array-item scalar
#   kinds emitted by ``_value_kind``.
# * ``scalar`` -- the TOML / YAML catch-all for array-item scalars.
#
# JSON ``member``, TOML ``pair``, YAML ``pair`` are deliberately absent: the
# walk tags every mapping member with those kinds regardless of whether the
# value is scalar or compound, so they are not a reliable pre-flag signal.
_STRUCTURAL_SCALAR_KINDS: frozenset[str] = frozenset({"container_member", "string", "number", "boolean", "null", "scalar"})

# Maximum siblings/contains entries shown inline before truncation.
_MAX_INLINE_LIST = 12
# Last-N hops shown in the trail block (excludes the current position marker).
_TRAIL_TAIL_LENGTH = 5
# Character cap for the gist line so the projection stays compact.
_GIST_MAX_CHARS = 140


@dataclass
class NeighborSymbol:
    """A symbol reachable from the current cursor position via a specific edge type."""

    name: str
    kind: str
    relative_path: str | None
    line: int | None
    column: int | None
    edge_type: EdgeType
    detail: str | None = None

    @property
    def location_str(self) -> str:
        if self.relative_path and self.line is not None:
            return f"{self.relative_path}:{to_display_line(self.line)}"
        elif self.relative_path:
            return self.relative_path
        return "?"

    def format_compact(self) -> str:
        """Render as ``name :Kind@file:line:`` -- a single, parseable handle.

        ``Kind`` is omitted when empty (e.g. the REFERENCES edge yields
        unnamed-kind targets) so the result still reads cleanly. ``detail``
        (an optional one-liner attached to call-hierarchy items) is
        appended after the location with an em-dash separator so a reader
        can quote it without paraphrasing.
        """
        if self.kind:
            head = f"{self.name} :{self.kind}@{self.location_str}:"
        else:
            head = f"{self.name} @{self.location_str}:"
        if self.detail:
            return f"{head}  -- {self.detail}"
        return head


@dataclass(frozen=True)
class CursorTrailEntry:
    """A prior position recorded by ``CursorState.record_move``.

    Captures the symbol's name and kind at trail-write time alongside its
    location so the rendered trail survives subsequent edits without an
    LSP round-trip. Read by ``CursorManager._render_trail`` to project
    the trail as a chain of ``name :Kind@file:line:`` handles.

    :ivar relative_path: project-relative path of the symbol identifier.
    :ivar line: 0-indexed line of the symbol's selection range start.
    :ivar column: 0-indexed column of the symbol's selection range start.
    :ivar name: the symbol's plain name as captured at trail-write time.
    :ivar kind: the symbol's LSP kind name (e.g. ``"Method"``) at
        trail-write time. Empty string when unavailable.
    """

    relative_path: str | None
    line: int | None
    column: int | None
    name: str
    kind: str


@dataclass
class CursorState:
    """The state of a single navigation cursor.

    Carries the cursor's current position, its trail of prior positions,
    the active LSP-edge set used when neighbors are resolved, a small
    bundle of *projection toggles* controlling which optional sections of
    :meth:`CursorManager.format_cursor_view` render, and the last
    *reasoning* string (the agent's stated semantic goal for being at
    this position). The toggles default to ``False`` so a fresh cursor
    projects just its anchor (plus any edge blocks the active edge set
    produces): the agent opts into additional layers via
    ``cursor_configure`` when context warrants. ``last_reasoning`` is
    updated by every navigational tool call (``cursor_start`` /
    ``cursor_find`` / ``cursor_move`` / ``cursor_narrate``) so the
    projection always carries the most-recently-articulated intent
    above the anchor.

    :ivar cursor_id: stable handle the manager uses to look up the cursor.
    :ivar current_symbol: the LSP symbol the cursor currently addresses.
    :ivar current_location: a snapshot of ``current_symbol``'s location
        captured at cursor-creation / move time.
    :ivar trail: prior positions recorded by :meth:`record_move`.
    :ivar file_symbols: the symbols of the file ``current_symbol`` is in, kept
        so that later cursors on the same content share them.
    :ivar active_edge_types: edges resolved when the projection renders
        neighbors. Empty (the default) means no edges are queried.
    :ivar include_body: when ``True``, the projection appends a
        ``--- body ---`` block with the symbol's source.
    :ivar include_chain: when ``True``, the projection includes the
        ascending containment chain ending at the file path.
    :ivar include_trail: when ``True``, the projection includes the
        last-N prior hops with a ``<- here`` marker on the current.
    :ivar include_siblings: when ``True``, the projection includes the
        inline list of peer names under the same parent.
    :ivar include_gist: when ``True``, the projection includes a
        one-line extract of the symbol body.
    :ivar last_reasoning: the agent's most-recent stated semantic goal.
        Rendered as ``why: <text>`` above the anchor whenever set.
        ``None`` (the default) suppresses the line entirely.
    """

    cursor_id: str
    current_symbol: LanguageServerSymbol
    current_location: LanguageServerSymbolLocation
    trail: list[CursorTrailEntry] = field(default_factory=list)
    file_symbols: "_FileSymbols | None" = None
    active_edge_types: frozenset[EdgeType] = DEFAULT_EDGE_TYPES
    include_body: bool = False
    include_chain: bool = False
    include_trail: bool = False
    include_siblings: bool = False
    include_gist: bool = False
    last_reasoning: str | None = None

    def record_move(self, new_symbol: LanguageServerSymbol, new_location: LanguageServerSymbolLocation) -> None:
        """Record moving the cursor to a new symbol.

        Stores the symbol-side metadata (name + kind) of the position
        being left so the trail rendering can show a ``name :Kind`` handle
        for each prior hop without re-querying the language server, and
        records the move, with the file the cursor is now on, for the call's
        structured content (task://issue_bin_closure_gate_cursor_path.2).
        """
        # snapshot the position we are leaving as a self-describing trail entry
        self.trail.append(
            CursorTrailEntry(
                relative_path=self.current_location.relative_path,
                line=self.current_location.line,
                column=self.current_location.column,
                name=self.current_symbol.name,
                kind=self.current_symbol.symbol_kind_name,
            )
        )
        self.current_symbol = new_symbol
        self.current_location = new_location
        CallRecord.record_cursor(self.cursor_id, new_location.relative_path)


@dataclass
class StructuralCursorState:
    """The state of a cursor positioned on a structural (non-LSP) node.

    Used when a name path resolves to a container-literal member (dict entry,
    list item, object member, array item, mapping pair, sequence item) that
    the language server does not surface as a symbol. The cursor carries a
    canonical name path (as emitted by the backend's ``walk_nodes``) plus the
    file's relative path; edit tools re-resolve against a fresh parse on each
    call so handles stay consistent with on-disk content.

    :ivar cursor_id: the cursor's handle.
    :ivar relative_path: POSIX-style project-relative path of the file whose
        structural backend owns this cursor. Required because structural
        lookups route through the backend registry by file extension.
    :ivar name_path: canonical name path identifying the addressed node. For
        Python, dict keys appear as ``["key"]`` and list indices as ``[N]``;
        for JSON/TOML/YAML keys appear bare and indices as ``[N]``.
    :ivar kind: the :type:`~solidlsp.structural.kinds.KindName` of the resolved
        node captured at ``cursor_start`` time for display.
    :ivar trail: prior canonical name paths visited by this cursor.
    :ivar include_body: when ``True``, ``format_cursor_view`` appends the
        addressed node's serialized source (a ``--- body ---`` block) to the
        rendered view. Default ``False``. Mirrors :class:`CursorState` so
        :class:`~serena.tools.cursor_tools.CursorConfigureTool` can toggle
        the same display option across LSP and structural cursors.
    :ivar include_chain: when ``True``, the projection includes the
        ascending name-path chain ending at the file path. Default ``False``.
    :ivar include_trail: when ``True``, the projection includes the
        last-N prior name paths with a ``<- here`` marker on the current.
        Default ``False``.
    :ivar include_siblings: when ``True``, the projection includes the
        inline list of peer member name paths under the same parent.
        Default ``False``.
    :ivar include_gist: when ``True``, the projection includes a
        one-line extract of the serialized node text. Default ``False``.
    :ivar last_reasoning: the agent's most-recent stated semantic goal.
        Rendered as ``why: <text>`` above the anchor whenever set.
        ``None`` (the default) suppresses the line entirely.
    """

    cursor_id: str
    relative_path: str
    name_path: str
    kind: KindName
    trail: list[str] = field(default_factory=list)
    include_body: bool = False
    include_chain: bool = False
    include_trail: bool = False
    include_siblings: bool = False
    include_gist: bool = False
    last_reasoning: str | None = None


@dataclass
class PlaintextCursorState:
    """The state of a cursor positioned on a whole file at the plaintext floor rung.

    Used when neither the language server nor a structural backend claims the file
    (spec-v2 §5.1 rung3): the cursor addresses the file as a whole and its view is a
    :class:`~solidlsp.structural.backends.plaintext.PlaintextView` -- a line/size/
    encoding descriptor plus, when ``include_body`` is set, the byte-exact numbered
    body. The floor never raises, so ``cursor_start`` / ``cursor_look`` always land
    here rather than dead-ending. Editing a plaintext file is line-addressed
    (``cursor_replace_range``), so this cursor carries no structural edit surface.

    :ivar cursor_id: the cursor's handle.
    :ivar relative_path: POSIX-style project-relative path of the file.
    :ivar trail: unused at the plaintext rung; always empty -- a whole-file cursor
        does not navigate, so nothing is ever appended. Present for state uniformity.
    :ivar include_body: when ``True`` (the default -- the floor exists to show
        content), the projection appends the file's byte-exact numbered body.
        Mirrors the ``include_*`` toggles on the other cursor states so
        ``cursor_configure`` stays uniform across cursor kinds.
    :ivar include_chain: unused at the plaintext rung; present for toggle uniformity.
    :ivar include_trail: unused at the plaintext rung; present for toggle uniformity.
    :ivar include_siblings: unused at the plaintext rung; present for uniformity.
    :ivar include_gist: unused at the plaintext rung; present for uniformity.
    :ivar last_reasoning: the agent's most-recent stated semantic goal, rendered as
        ``why: <text>`` above the anchor whenever set.
    """

    cursor_id: str
    relative_path: str
    trail: list[str] = field(default_factory=list)
    include_body: bool = True
    include_chain: bool = False
    include_trail: bool = False
    include_siblings: bool = False
    include_gist: bool = False
    last_reasoning: str | None = None


AnyCursorState = CursorState | StructuralCursorState | PlaintextCursorState


def cursor_file(state: AnyCursorState) -> str | None:
    """
    :param state: a cursor of any of the three kinds
    :return: the path of the file the cursor is on, as its anchor names it
    """
    if isinstance(state, StructuralCursorState | PlaintextCursorState):
        return state.relative_path
    return state.current_location.relative_path


@dataclass(frozen=True)
class StructuralResolution:
    """Result of a structural name-path resolution against a file.

    Returned by :meth:`CursorManager.resolve_structural_name_path` when a name
    path (including synthetic ``parent/<kind>#<index>`` paths) matches an
    addressable node in the file's structural backend.

    :ivar name_path: canonical name path as emitted by the backend's
        :meth:`~solidlsp.structural.base.StructuralLanguage.walk_nodes`.
    :ivar kind: the :type:`~solidlsp.structural.kinds.KindName` of the
        resolved node.
    :ivar node: opaque backend-owned AST handle for the node. Treat this as a
        value: do not inspect backend-internal attributes.
    """

    name_path: str
    kind: KindName
    node: Any


@dataclass
class _StructuralNodeCacheEntry:
    """Per-file cache of a structural walk result.

    :ivar mtime_ns: modification time of the source file when the cache was
        populated; used as the invalidation key.
    :ivar nodes_by_path: map from ``name_path`` to ``(kind, node)`` covering
        every node yielded by the backend's ``walk_nodes`` for the file.
    """

    mtime_ns: int
    nodes_by_path: dict[str, tuple[KindName, Any]]


def _split_name_path_segments(name_path: str) -> list[str]:
    """Split a structural name path into segments on bracket-depth-0 slashes.

    Canonical name paths may embed ``/`` inside ``[...]`` brackets (e.g. a
    Python dict key ``"a/b"`` appears as ``["a/b"]``); splitting on the raw
    ``/`` character would corrupt such keys. This helper walks the path and
    breaks only at ``/`` characters whose surrounding bracket depth is zero,
    yielding the canonical atoms used by ``walk_nodes``.

    :param name_path: a structural name path emitted by a backend's
        ``walk_nodes``. May be empty.
    :return: list of segment strings in the order they appear. An empty
        input yields ``[""]`` (the caller usually wants to treat this as
        the root container; callers filter as needed).
    """
    segments: list[str] = []
    depth = 0
    start = 0
    for i, ch in enumerate(name_path):
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
        elif ch == "/" and depth == 0:
            segments.append(name_path[start:i])
            start = i + 1
    segments.append(name_path[start:])
    return segments


def _parent_name_path(name_path: str) -> str | None:
    """Return the enclosing container's name path, or ``None`` for top-level paths.

    Uses :func:`_split_name_path_segments` so keys embedding ``/`` inside
    ``[...]`` brackets are not accidentally split on their inner slash.

    :param name_path: a canonical structural name path.
    :return: the prefix formed by dropping the final segment, joined with
        ``/``; ``None`` when the input has zero or one segments (i.e. no
        parent container exists for ``insert_before`` / ``insert_after`` /
        ``replace`` / ``remove`` to anchor against).
    """
    segments = _split_name_path_segments(name_path)
    if len(segments) <= 1:
        return None
    return "/".join(segments[:-1])


def _format_loc_str(relative_path: str | None, line: int | None) -> str:
    """Format a ``file:line`` cite for the symbolic projection.

    Returns ``"?"`` when no location information is available, the bare
    relative path when the line is unknown, and ``"path:line"`` (1-based,
    ``cat -n`` equivalent) when both are present. ``line`` is the internal
    0-based index; it is converted to 1-based here at the display boundary.
    """
    if relative_path and line is not None:
        return f"{relative_path}:{to_display_line(line)}"
    if relative_path:
        return relative_path
    return "?"


def _gist_from_body(body: str | None) -> str | None:
    """Extract a one-sentence gist from a symbol body.

    Walks the body line by line, skipping decorators, signature lines
    (``def`` / ``class`` / ``async def``), and bracket-only delimiters,
    returning the first substantive content stripped of leading and
    trailing docstring-quote characters and capped at
    :data:`_GIST_MAX_CHARS`. Returns ``None`` when no substantive line
    is found so callers can omit the gist row entirely.
    """
    if not body:
        return None
    skip_prefixes = ("def ", "async def ", "class ", "@", "function ", "interface ", "struct ", "enum ")
    bracket_only = {"{", "}", "(", ")", "[", "]"}
    for raw_line in body.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        if stripped in bracket_only:
            continue
        if stripped.startswith(skip_prefixes):
            continue
        # peel docstring openers: triple-quote first (single-line ``"""x"""``),
        # then any leftover loose quotes / comment markers
        cleaned = stripped
        if cleaned.startswith(('"""', "'''")):
            cleaned = cleaned[3:]
        if cleaned.endswith(('"""', "'''")):
            cleaned = cleaned[:-3]
        cleaned = cleaned.lstrip("\"'").rstrip("\"'").lstrip("#").strip()
        # if peeling left only a quote remnant (e.g. ``"""`` alone), continue
        if not cleaned or cleaned in {'"""', "'''"}:
            continue
        return cleaned[:_GIST_MAX_CHARS]
    return None


class _FileSymbolTree:
    """The document-symbol tree of one file, resolving the symbol that encloses any line of that file.

    A line's enclosing symbol is the innermost container or variable whose range holds the line's first
    non-whitespace column. A line no such symbol holds -- a blank line, or the declaration line of a single-line
    top-level symbol, which the container index leaves out -- is enclosed by the root symbol of narrowest line span
    that covers it, and by no symbol when no root symbol covers it.
    """

    def __init__(self, document_symbols: DocumentSymbols) -> None:
        """
        :param document_symbols: the file's document symbols.
        """
        container_kinds = {symbol["kind"] for symbol in document_symbols.iter_symbols() if SymbolKind.is_container(symbol["kind"])}
        self._index = SymbolRangeIndex(document_symbols, container_kinds)
        self._root_symbols = [LanguageServerSymbol(symbol) for symbol in document_symbols.root_symbols]

    def enclosing_symbol(self, line: TextLine) -> LanguageServerSymbol | None:
        """
        :param line: a line of the file.
        :return: the symbol enclosing the line, or ``None`` for a line outside every symbol.
        """
        container = self._innermost_container(line)
        return container if container is not None else self._narrowest_root_symbol(line.line_number)

    def _innermost_container(self, line: TextLine) -> LanguageServerSymbol | None:
        """
        :param line: a line of the file.
        :return: the innermost container or variable holding the line's first non-whitespace column, or ``None`` for
            a blank line and for a line no indexed symbol holds.
        """
        content = line.line_content or ""
        code = content.lstrip()
        if not code.strip():
            return None
        container = self._index.find_innermost_container(line.line_number, len(content) - len(code), strict=False)
        return LanguageServerSymbol(container.symbol) if container is not None else None

    def _narrowest_root_symbol(self, line_number: int) -> LanguageServerSymbol | None:
        """
        :param line_number: a 0-based line of the file.
        :return: the root symbol of narrowest line span covering the line (the first of equally narrow ones), or
            ``None`` when no root symbol covers it.
        """
        best: LanguageServerSymbol | None = None
        best_span: int | None = None
        for symbol in self._root_symbols:
            start = symbol.get_body_start_position()
            end = symbol.get_body_end_position()
            if start is None or end is None or not start.line <= line_number <= end.line:
                continue
            if best_span is None or end.line - start.line < best_span:
                best = symbol
                best_span = end.line - start.line
        return best


@dataclass(frozen=True)
class _PatternSearch:
    """A regex search over a scope of the project, with each parameter as :meth:`CursorGrepTool.apply` describes it.

    The pattern has the semantics of ``search_for_pattern``. An absent or empty relative path searches every non-ignored
    file of the project. Matches whose context windows share a line form one hit block. The globs are kept as the caller
    sent them.
    """

    pattern: str
    relative_path: str | None
    include_glob: str
    exclude_glob: str
    context_lines_before: int
    context_lines_after: int

    @property
    def scope(self) -> str:
        """
        :return: the search scope relative to the project root, the empty path for the whole project.
        """
        return self.relative_path or ""


@dataclass(eq=False)
class _FileSymbols:
    """
    The symbols of one content of a file, as the cursors on them share them.
    """

    top: UnifiedSymbolInformation
    """the file's own symbol, or the topmost one where the answer holds no symbol of the file"""


@dataclass(frozen=True)
class _FileSymbolsKey:
    """
    What names the symbols of one content of a file: an answer holds them in one tree under the file's own symbol, or in one
    tree for each of the file's top-level symbols.
    """

    relative_path: str
    digest: str
    """the digest of the file's lines"""
    top_line: int | None
    top_column: int | None
    """the line and column of the topmost symbol, None for the file's own symbol"""


class _HeldSymbol:
    """
    A symbol as a cursor holds it: within the symbols of its own file, and without the symbols of any other file, which a
    search of the project links to the file's through the directories.
    """

    def __init__(self, symbol: LanguageServerSymbol) -> None:
        """
        Links the symbols of the symbol's file to a copy of the file's own symbol that has no parent. The file's own
        symbol, if it is the symbol, is held as a copy whose parent is an outline (see :meth:`_outline`), and a directory is
        held as an outline itself.

        :param symbol: the symbol, as the language server's answer links it, whose links the caller alone uses
        """
        self.symbol = symbol
        self._child_indices: list[int] | None = []
        """the index of the symbol and of each of its ancestors below the topmost among its parent's children, bottommost
        first; None if a parent does not have the symbol below it among its children"""
        self.file = _FileSymbols(symbol.symbol_root)
        if symbol.symbol_kind == SymbolKind.Package:
            self.symbol = symbol.__class__(self._outline_with_parent(symbol.symbol_root))
            self.file = _FileSymbols(self.symbol.symbol_root)
        else:
            self._climb_to_file()
            self._cut_off_above_file()

    def _climb_to_file(self) -> None:
        """
        Raises the topmost symbol to the file's own, or to the last one that has no parent, noting the way back down.
        """
        top = self.file.top
        while top["kind"] != SymbolKind.File and (parent := top.get("parent")) is not None:
            index = next((i for i, child in enumerate(parent["children"]) if child is top), None)
            self._child_indices = None if index is None or self._child_indices is None else [*self._child_indices, index]
            top = parent
        self.file = _FileSymbols(top)

    def _cut_off_above_file(self) -> None:
        """
        Puts a copy without a parent in the place of the topmost symbol, which keeps its own parent in the answer, where a
        cursor on it may yet be started.
        """
        top = self.file.top
        above = top.get("parent")
        if above is None:
            return
        self.file = _FileSymbols(cast(UnifiedSymbolInformation, {**top, "parent": None}))
        for child in top["children"]:
            child["parent"] = self.file.top
        if top is self.symbol.symbol_root:
            self.symbol = self.symbol.__class__(cast(UnifiedSymbolInformation, {**top, "parent": self._outline(above)}))

    @staticmethod
    def _outline(symbol: UnifiedSymbolInformation) -> UnifiedSymbolInformation:
        """
        :param symbol: a directory, or the parent of a file
        :return: a copy of the symbol with a copy of each of its children, none of which has a parent, children or a body,
            which would keep its file's text
        """

        def alone(original: UnifiedSymbolInformation) -> UnifiedSymbolInformation:
            values = {key: value for key, value in original.items() if key not in ("parent", "children", "body")}
            return cast(UnifiedSymbolInformation, {**values, "parent": None, "children": []})

        outline = alone(symbol)
        outline["children"] = [alone(child) for child in symbol["children"]]
        return outline

    @classmethod
    def _outline_with_parent(cls, symbol: UnifiedSymbolInformation) -> UnifiedSymbolInformation:
        """
        :param symbol: a symbol
        :return: its outline, whose parent, if the symbol has one, is the outline of that parent
        """
        outline = cls._outline(symbol)
        parent = symbol.get("parent")
        if parent is not None:
            outline["parent"] = cls._outline(parent)
        return outline

    def content_key(self) -> _FileSymbolsKey | None:
        """
        :return: what names the symbols the symbol is held within; None where the way down to the symbol or the file's
            content is not known
        """
        path, body = self.symbol.relative_path, self.symbol.symbol_root.get("body")
        digest = body.digest_of_lines() if body is not None else None
        if self._child_indices is None or path is None or digest is None:
            return None
        top = self.symbol.__class__(self.file.top)
        return _FileSymbolsKey(path, digest, top.line, top.column)

    def move_into(self, file: _FileSymbols) -> bool:
        """
        Holds the same symbol among the given symbols in place of its own, if it is there.

        :param file: the symbols of a file of the same path and content
        :return: whether it is there
        """
        assert self._child_indices is not None, "the way down to the symbol is not known"
        found = file.top
        if found["kind"] != self.file.top["kind"]:
            return False
        if not self._child_indices:
            # the file's own symbol keeps the outline above it, which the shared one lacks
            found = cast(UnifiedSymbolInformation, {**found, "parent": self.symbol.symbol_root.get("parent")})
        for index in reversed(self._child_indices):
            if index >= len(found["children"]):
                return False
            found = found["children"][index]
        symbol = self.symbol.__class__(found)
        own = (self.symbol.name, self.symbol.symbol_kind, self.symbol.location)
        if (symbol.name, symbol.symbol_kind, symbol.location) != own:
            return False
        self.symbol, self.file = symbol, file
        return True


class _HeldFiles:
    """
    The symbols of the files that cursors hold, so that cursors on the same content of a file share them. A file's symbols
    are kept by the cursors on them alone, and leave with the last one.
    """

    def __init__(self) -> None:
        self._files: WeakValueDictionary[_FileSymbolsKey, _FileSymbols] = WeakValueDictionary()

    def hold(self, symbol: LanguageServerSymbol) -> _HeldSymbol:
        """
        :param symbol: a symbol a cursor is to hold, as the language server's answer links it
        :return: the symbol among the symbols of its file that cursors hold already, if they do for the same content;
            otherwise the symbol within its own file's symbols, which later cursors then share
        """
        held = _HeldSymbol(symbol)
        key = held.content_key()
        if key is None:
            return held
        shared = self._files.get(key)
        if shared is None or not held.move_into(shared):
            self._files[key] = held.file
        return held


class _EnclosingSymbolGroups:
    """Grep hits grouped in discovery order: under their enclosing symbol, or per file when no symbol encloses them.

    A hit no symbol encloses -- in a file no language server reads, or in a comment, import or blank line of one --
    keeps its matched line, line number and context in its file's block (spec-v2 §5.1/§5.3) rather than being reduced to a count.
    The first symbol found for a ``(relative_path, name_path)`` anchors that group.
    """

    def __init__(self) -> None:
        self._anchors: dict[tuple[str, str], LanguageServerSymbol] = {}
        self._symboled: dict[tuple[str, str], list[MatchedConsecutiveLines]] = {}
        self._unsymboled: dict[str, list[MatchedConsecutiveLines]] = {}

    def add(self, relative_path: str, symbol: LanguageServerSymbol | None, hit: MatchedConsecutiveLines) -> None:
        """
        :param relative_path: the file the hit is in.
        :param symbol: the symbol enclosing the hit, or ``None`` when no symbol encloses it.
        :param hit: the hit.
        """
        if symbol is None:
            self._unsymboled.setdefault(relative_path, []).append(hit)
            return
        key = (relative_path, symbol.get_name_path())
        self._anchors.setdefault(key, symbol)
        self._symboled.setdefault(key, []).append(hit)

    def result(
        self,
    ) -> tuple[list[tuple[LanguageServerSymbol, list[MatchedConsecutiveLines]]], list[tuple[str, list[MatchedConsecutiveLines]]]]:
        """
        :return: the symbol-anchored groups and the per-file blocks, each in discovery order, with hits whose context
            windows share a line merged into one block.
        """
        return (
            [(self._anchors[key], MatchedConsecutiveLines.merge_overlapping(hits)) for key, hits in self._symboled.items()],
            [(path, MatchedConsecutiveLines.merge_overlapping(hits)) for path, hits in self._unsymboled.items()],
        )


class CursorManager:
    """
    Manages cursor state and resolves LSP graph edges for navigation.

    Each cursor is identified by a string ID and tracks its current symbol,
    trail of visited symbols, and configured edge types. The manager holds at
    most :attr:`MAX_CURSORS` cursors; starting one more evicts the cursor used
    least recently, and using an evicted cursor's ID reports its eviction.
    """

    MAX_CURSORS = 512
    """the most cursors a manager holds"""

    MAX_STRUCTURAL_FILES = 256
    """the most files whose structural walk a manager keeps; the one used least recently is dropped beyond it"""

    _GENERATED_ID = re.compile(r"c([1-9][0-9]*)")
    """the form of the cursor IDs a manager generates, capturing the number"""

    def __init__(
        self,
        project: Project,
        structural_registry: StructuralBackendRegistry | None = None,
    ) -> None:
        """Construct the manager with an optional structural backend registry.

        :param project: the project whose files the manager navigates.
        :param structural_registry: registry used by
            :meth:`resolve_structural_name_path` to look up per-file structural
            backends. Defaults to :func:`default_structural_backend_registry`
            so production callers do not need to configure routing. Tests may
            pass a custom registry to isolate from backend imports.
        """
        self._project = project
        # the held cursors, least recently used first
        self._cursors: dict[str, AnyCursorState] = {}
        self._held_files = _HeldFiles()
        self._next_cursor_id = 1
        # lazy default so test overrides and production both go through one path
        self._structural_registry = structural_registry if structural_registry is not None else default_structural_backend_registry()
        # per-file cache of structural walk_nodes output; keyed by relative path
        self._structural_nodes_cache: dict[str, _StructuralNodeCacheEntry] = {}
        # the universal plaintext floor (spec-v2 §5.1 rung3): renders any file the
        # LSP and structural rungs do not claim; the manager owns the byte read
        self._plaintext_floor = default_plaintext_floor()

    @property
    def project(self) -> Project:
        """:return: the project this manager is bound to (read-only)."""
        return self._project

    def close(self) -> None:
        """
        Ends the manager: closes its structural backends, stopping their bridge processes. Called once the agent no
        longer keeps the manager and no tool call holds it.
        """
        self._structural_registry.close()

    @property
    def _retriever(self) -> LanguageServerSymbolRetriever:
        return LanguageServerSymbolRetriever(self._project)

    def _generate_cursor_id(self) -> str:
        cursor_id = f"c{self._next_cursor_id}"
        self._next_cursor_id += 1
        return cursor_id

    def get_cursor(self, cursor_id: str) -> AnyCursorState:
        """
        :param cursor_id: the cursor's ID
        :return: the held cursor, now the most recently used one
        :raises ValueError: if the cursor is not held; for an ID this manager generated, the message says the cursor was
            closed or evicted for the cap, and for any other ID that it is an unknown or evicted cursor
        """
        # a held cursor, reinserted as the most recently used one
        state = self._cursors.pop(cursor_id, None)
        if state is not None:
            self._cursors[cursor_id] = state
            return state
        if self._is_generated_id(cursor_id):
            raise ValueError(
                f"Cursor '{cursor_id}' was closed or evicted: a session holds at most {CursorManager.MAX_CURSORS} cursors, and "
                "starting another one evicts the least recently used one. Start a new cursor at the position you need."
            )
        raise ValueError(f"No cursor with id '{cursor_id}': unknown or evicted cursor. Active cursors: {list(self._cursors.keys())}")

    def _hold_cursor(self, cursor_id: str, state: AnyCursorState) -> None:
        """
        Holds a new cursor as the most recently used one, evicting the least recently used cursor on the insert that
        crosses :attr:`MAX_CURSORS`, and records it, with the file it is on, for the call's structured content
        (task://issue_bin_closure_gate_cursor_path.2).

        :param cursor_id: the cursor's ID, which no held cursor has
        :param state: the cursor
        """
        self._cursors[cursor_id] = state
        if len(self._cursors) > CursorManager.MAX_CURSORS:
            del self._cursors[next(iter(self._cursors))]
        CallRecord.record_cursor(cursor_id, cursor_file(state))

    def _is_generated_id(self, cursor_id: str) -> bool:
        """
        :param cursor_id: a cursor ID
        :return: whether the ID is one this manager has generated: ``c`` followed by a number without a leading zero
            that is below the next number the manager generates
        """
        match = self._GENERATED_ID.fullmatch(cursor_id)
        if match is None:
            return False
        # the numbers compared as digit strings, so that an overlong number is never converted
        number, next_number = match.group(1), str(self._next_cursor_id)
        return len(number) < len(next_number) or (len(number) == len(next_number) and number < next_number)

    def get_lsp_cursor(self, cursor_id: str) -> CursorState:
        """Return the cursor strictly as an LSP :class:`CursorState`.

        Raises :class:`TypeError` when the cursor is a non-LSP cursor -- a
        :class:`StructuralCursorState` (container member) or a
        :class:`PlaintextCursorState` (whole file at the floor rung). Callers
        that can only operate on the language server's symbol graph use this
        accessor to fail fast with a typed error that names the cursor kind and
        points at the right tool, never a raw ``AttributeError`` (spec-v2 §5.1:
        no rung raises a terminal error to the agent).
        """
        state = self.get_cursor(cursor_id)
        if isinstance(state, CursorState):
            return state
        if isinstance(state, PlaintextCursorState):
            raise TypeError(
                f"Cursor '{cursor_id}' is a plaintext (whole-file) cursor at "
                f"{state.relative_path}; a whole-file cursor has no symbol graph to "
                f"navigate or rename. Edit it by line via cursor_replace_range, or "
                f"cursor_start on a symbol to obtain an LSP cursor.",
            )
        raise TypeError(
            f"Cursor '{cursor_id}' is a structural cursor at "
            f"'{state.relative_path}':'{state.name_path}'; this operation requires an LSP cursor",
        )

    def list_cursors(self) -> list[str]:
        return list(self._cursors.keys())

    def start_cursor(
        self,
        name_path: str,
        relative_path: str | None = None,
        cursor_id: str | None = None,
        edge_types: frozenset[EdgeType] | None = None,
    ) -> tuple[str, AnyCursorState]:
        """
        Start a new cursor at a symbol identified by name_path.

        The method first consults the language server: if ``find_unique``
        resolves ``name_path`` to an LSP symbol, an LSP-backed
        :class:`CursorState` is returned. When the LSP lookup fails and
        ``relative_path`` points at a file with a registered structural
        backend, resolution falls through to
        :meth:`resolve_structural_name_path`; a successful structural match
        returns a :class:`StructuralCursorState`. This lets cursors address
        container members (dict entries, list/array items, YAML/TOML pairs)
        that the language server does not surface as symbols.

        :param name_path: the name path of the symbol or structural node.
            For Python dict descent the agent writes ``FOO/["members"]``;
            for JSON/TOML/YAML the form is ``foo/bar/[3]``.
        :param relative_path: optional file path to narrow the search.
            Required to enable the structural fallback.
        :param cursor_id: optional explicit cursor ID; auto-generated if None
        :param edge_types: edges the cursor should resolve when its
            neighborhood is rendered. ``None`` (default) leaves the cursor
            with the empty :data:`DEFAULT_EDGE_TYPES` set -- the cursor
            renders only its current position and no neighbors are queried.
            Pass an explicit frozenset to opt the cursor into specific
            edges; the same set can be expanded or contracted later via
            :meth:`CursorState.active_edge_types` (or, at the tool layer,
            via ``cursor_configure``). Ignored for structural cursors,
            which carry no LSP edges.
        :return: tuple of (cursor_id, cursor_state); the state is either an
            LSP :class:`CursorState` or a :class:`StructuralCursorState`.
        """
        # validate the cursor id up-front so both resolution paths share the check
        self._refuse_id_of_held_cursor(cursor_id)
        try:
            symbol = self._retriever.find_unique(name_path, within_relative_path=relative_path)
        except ValueError:
            # LSP missed; fall through to the structural backend when a file is known.
            # Without a relative_path we have no way to pick a backend, so the LSP
            # error is the agent's honest feedback and we re-raise it.
            state = self._cursor_below_symbols(name_path, relative_path, cursor_id) if relative_path is not None else None
            if state is None:
                raise
            self._hold_cursor(state.cursor_id, state)
            return state.cursor_id, state
        return self.register_cursor_at_symbol(symbol, cursor_id, edge_types)

    def _cursor_below_symbols(
        self, name_path: str, relative_path: str, cursor_id: str | None
    ) -> StructuralCursorState | PlaintextCursorState | None:
        """
        :param name_path: a name path no symbol of the file has
        :param relative_path: the file
        :param cursor_id: the cursor's ID, or None to generate one
        :return: a new cursor, not yet held, on the structural node of the name path; a plaintext cursor on the whole file
            when neither the language server nor a structural backend claims it; None when there is no such file
        """
        structural = self.resolve_structural_name_path(relative_path, name_path)
        # plaintext floor (spec-v2 §5.1 rung3): land a whole-file cursor rather than dead-ending
        if structural is None and not self._plaintext_view(relative_path).exists:
            return None
        assigned_id = cursor_id if cursor_id is not None else self._generate_cursor_id()
        if structural is None:
            return PlaintextCursorState(cursor_id=assigned_id, relative_path=relative_path)
        return StructuralCursorState(
            cursor_id=assigned_id, relative_path=relative_path, name_path=structural.name_path, kind=structural.kind
        )

    def _refuse_id_of_held_cursor(self, cursor_id: str | None) -> None:
        """
        :param cursor_id: the ID asked for a new cursor, or None
        :raises ValueError: if a held cursor has the ID
        """
        if cursor_id is not None and cursor_id in self._cursors:
            raise ValueError(
                f"Cursor '{cursor_id}' already exists. Close it first or use a different ID. Active cursors: {list(self._cursors.keys())}"
            )

    def move_cursor(
        self,
        cursor_id: str,
        target_name: str,
        target_relative_path: str | None = None,
    ) -> CursorState:
        """
        Move a cursor to a neighboring symbol by name.

        The target must be reachable from the current position via one of the active edge types.
        If target_relative_path is provided, it narrows the match.

        :param cursor_id: the cursor to move
        :param target_name: name (or name_path) of the target symbol
        :param target_relative_path: optional file path to disambiguate
        :return: updated cursor state
        """
        # cursor_move operates on LSP graph edges; structural cursors have no such
        # edges, so we raise a targeted error pointing the agent at cursor_start.
        state = self.get_lsp_cursor(cursor_id)
        symbol = self._target_of_move(cursor_id, target_name, target_relative_path)
        held = self._held_files.hold(symbol)
        state.record_move(held.symbol, symbol.location)
        state.file_symbols = held.file
        return state

    def _target_of_move(self, cursor_id: str, target_name: str, target_relative_path: str | None) -> LanguageServerSymbol:
        """
        :param cursor_id: a cursor on a symbol
        :param target_name: the name of the symbol to move it to
        :param target_relative_path: part of the path of the symbol's file, or None
        :return: the cursor's neighbor of that name; where it has none, the symbol a search of the name finds
        :raises ValueError: if several symbols have the name, or none does
        """
        candidates = [n for n in self.resolve_neighbors(cursor_id) if target_name in n.name or n.name in target_name]
        if target_relative_path:
            candidates = [n for n in candidates if n.relative_path and target_relative_path in n.relative_path]
        if not candidates:
            return self._retriever.find_unique(target_name, within_relative_path=target_relative_path)
        neighbor = self._only_neighbor_named(target_name, candidates)
        found = self._symbol_at_neighbor(neighbor) if len(candidates) == 1 else None
        return found or self._retriever.find_unique(neighbor.name, within_relative_path=neighbor.relative_path)

    def _symbol_at_neighbor(self, neighbor: NeighborSymbol) -> LanguageServerSymbol | None:
        """
        :param neighbor: a neighbor of a cursor's symbol
        :return: the symbol at the neighbor's location; None when the neighbor has no whole location or no symbol is there
        """
        if not neighbor.relative_path or neighbor.line is None or neighbor.column is None:
            return None
        location = LanguageServerSymbolLocation(relative_path=neighbor.relative_path, line=neighbor.line, column=neighbor.column)
        return self._retriever.find_by_location(location)

    @staticmethod
    def _only_neighbor_named(target_name: str, candidates: list[NeighborSymbol]) -> NeighborSymbol:
        """
        :param target_name: the name of the symbol to move to
        :param candidates: the neighbors whose names match it, at least one
        :return: the only candidate, or the only one of exactly that name
        :raises ValueError: if neither exists
        """
        exact = candidates if len(candidates) == 1 else [n for n in candidates if n.name == target_name]
        if len(exact) != 1:
            names = [f"  {n.format_compact()}" for n in candidates]
            raise ValueError(f"Ambiguous target '{target_name}'. Candidates:\n" + "\n".join(names))
        return exact[0]

    def close_cursor(self, cursor_id: str) -> None:
        """Close and remove a cursor."""
        self._cursors.pop(cursor_id, None)

    def resolve_neighbors(self, cursor_id: str, depth: int = 1) -> list[NeighborSymbol]:
        """
        Resolve all neighbors of the cursor's current symbol via active edge types.

        :param cursor_id: the cursor whose neighborhood to resolve
        :param depth: traversal depth (currently only 1 is supported)
        :return: list of neighbor symbols with their edge types
        """
        state = self.get_cursor(cursor_id)
        # plaintext cursors address a whole file at the floor rung; they expose no
        # navigable neighbors (moving line-to-line is line-addressed, not a graph)
        if isinstance(state, PlaintextCursorState):
            return []
        # structural cursors use the structural-cache walk to surface container
        # membership as the CONTAINS edge; other edge types remain no-ops.
        if isinstance(state, StructuralCursorState):
            return self._resolve_structural_neighbors(state)
        symbol = state.current_symbol
        location = state.current_location
        neighbors: list[NeighborSymbol] = []

        if location.relative_path is None or location.line is None or location.column is None:
            log.warning(f"Cursor {cursor_id} symbol has incomplete location, cannot resolve neighbors")
            return neighbors

        rel_path = location.relative_path
        line = location.line
        col = location.column

        # per-edge timing: lets developers diagnose which LSP edges dominate
        # wall-clock cost on a given project (SourceKit-LSP REFERENCES /
        # INHERITS can be multi-minutes per symbol on large indexed
        # projects). Each edge logs its elapsed wall-clock + neighbor count
        # at INFO level under the ``cursor.lsp_timing`` logger so callers
        # can grep one channel without filter noise.
        timing_log = logging.getLogger("cursor.lsp_timing")
        per_edge_timing: dict[EdgeType, float] = {}
        per_edge_counts: dict[EdgeType, int] = {}

        def _record_edge(edge: EdgeType, started_at: float, count: int) -> None:
            elapsed = time.perf_counter() - started_at
            per_edge_timing[edge] = elapsed
            per_edge_counts[edge] = count
            timing_log.info(
                "cursor=%s edge=%s elapsed_ms=%.1f neighbors=%d",
                cursor_id,
                edge.value,
                elapsed * 1000.0,
                count,
            )

        total_started = time.perf_counter()

        # Contains: children of the current symbol (in-process iteration; no LSP roundtrip)
        if EdgeType.CONTAINS in state.active_edge_types:
            t0 = time.perf_counter()
            n_before = len(neighbors)
            for child in symbol.iter_children():
                neighbors.append(
                    NeighborSymbol(
                        name=child.name,
                        kind=child.symbol_kind_name,
                        relative_path=child.relative_path or rel_path,
                        line=child.line,
                        column=child.column,
                        edge_type=EdgeType.CONTAINS,
                    )
                )
            _record_edge(EdgeType.CONTAINS, t0, len(neighbors) - n_before)

        retriever = self._retriever
        ls = retriever.get_language_server(rel_path)
        failed_edge_types: list[EdgeType] = []

        # References: symbols that THIS symbol references (definitions it points to)
        if EdgeType.REFERENCES in state.active_edge_types:
            t0 = time.perf_counter()
            n_before = len(neighbors)
            try:
                definitions = ls.request_definition(rel_path, line, col)
                for defn in definitions:
                    defn_rel_path = defn.get("relativePath")
                    defn_range = defn.get("range", {})
                    defn_start = defn_range.get("start", {})
                    if defn_rel_path:
                        # Try to get the symbol name at this location
                        defn_line = defn_start.get("line", 0)
                        defn_col = defn_start.get("character", 0)
                        name = self._symbol_name_at(defn_rel_path, defn_line, defn_col)
                        neighbors.append(
                            NeighborSymbol(
                                name=name,
                                kind="",
                                relative_path=defn_rel_path,
                                line=defn_line,
                                column=defn_col,
                                edge_type=EdgeType.REFERENCES,
                            )
                        )
            except SolidLSPException as e:
                log.debug(f"Failed to resolve definitions for cursor: {e}")
                failed_edge_types.append(EdgeType.REFERENCES)
            _record_edge(EdgeType.REFERENCES, t0, len(neighbors) - n_before)

        # Referenced-by: symbols that reference THIS symbol
        if EdgeType.REFERENCED_BY in state.active_edge_types:
            t0 = time.perf_counter()
            n_before = len(neighbors)
            try:
                ref_symbols = ls.request_referencing_symbols(rel_path, line, col, include_imports=False, include_self=False)
                for ref in ref_symbols:
                    ref_sym = ref.symbol
                    ref_rel_path = ref_sym["location"].get("relativePath", "")
                    sel_range = ref_sym.get("selectionRange", {})
                    sel_start = sel_range.get("start", {})
                    neighbors.append(
                        NeighborSymbol(
                            name=ref_sym["name"],
                            kind=SymbolKind(ref_sym["kind"]).name,
                            relative_path=ref_rel_path,
                            line=sel_start.get("line"),
                            column=sel_start.get("character"),
                            edge_type=EdgeType.REFERENCED_BY,
                        )
                    )
            except SolidLSPException as e:
                log.debug(f"Failed to resolve referencing symbols for cursor: {e}")
                failed_edge_types.append(EdgeType.REFERENCED_BY)
            _record_edge(EdgeType.REFERENCED_BY, t0, len(neighbors) - n_before)

        # Calls: symbols that this symbol calls (outgoing calls)
        if EdgeType.CALLS in state.active_edge_types:
            t0 = time.perf_counter()
            n_before = len(neighbors)
            try:
                outgoing = ls.request_call_hierarchy_outgoing(rel_path, line, col)
                for outgoing_call in outgoing:
                    target = outgoing_call["to"]
                    neighbors.append(self._neighbor_from_hierarchy_item(target, EdgeType.CALLS))
            except SolidLSPException as e:
                log.debug(f"Failed to resolve outgoing calls for cursor: {e}")
                failed_edge_types.append(EdgeType.CALLS)
            _record_edge(EdgeType.CALLS, t0, len(neighbors) - n_before)

        # Called-by: symbols that call this symbol (incoming calls)
        if EdgeType.CALLED_BY in state.active_edge_types:
            t0 = time.perf_counter()
            n_before = len(neighbors)
            try:
                incoming = ls.request_call_hierarchy_incoming(rel_path, line, col)
                for incoming_call in incoming:
                    caller = incoming_call["from"]
                    neighbors.append(self._neighbor_from_hierarchy_item(caller, EdgeType.CALLED_BY))
            except SolidLSPException as e:
                log.debug(f"Failed to resolve incoming calls for cursor: {e}")
                failed_edge_types.append(EdgeType.CALLED_BY)
            _record_edge(EdgeType.CALLED_BY, t0, len(neighbors) - n_before)

        # Inherits: supertypes of the current symbol
        if EdgeType.INHERITS in state.active_edge_types:
            t0 = time.perf_counter()
            n_before = len(neighbors)
            try:
                supertypes = ls.request_type_hierarchy_supertypes(rel_path, line, col)
                for item in supertypes:
                    neighbors.append(self._neighbor_from_type_hierarchy_item(item, EdgeType.INHERITS))
            except SolidLSPException as e:
                log.debug(f"Failed to resolve supertypes for cursor: {e}")
                failed_edge_types.append(EdgeType.INHERITS)
            _record_edge(EdgeType.INHERITS, t0, len(neighbors) - n_before)

        # Inherited-by: subtypes of the current symbol
        if EdgeType.INHERITED_BY in state.active_edge_types:
            t0 = time.perf_counter()
            n_before = len(neighbors)
            try:
                subtypes = ls.request_type_hierarchy_subtypes(rel_path, line, col)
                for item in subtypes:
                    neighbors.append(self._neighbor_from_type_hierarchy_item(item, EdgeType.INHERITED_BY))
            except SolidLSPException as e:
                log.debug(f"Failed to resolve subtypes for cursor: {e}")
                failed_edge_types.append(EdgeType.INHERITED_BY)
            _record_edge(EdgeType.INHERITED_BY, t0, len(neighbors) - n_before)

        if failed_edge_types:
            names = ", ".join(e.value for e in failed_edge_types)
            log.warning(f"Cursor {cursor_id}: {len(failed_edge_types)} edge type(s) failed to resolve: {names}")

        # summary line: total wall-clock + per-edge breakdown so a single
        # ``cursor.lsp_timing`` log entry captures the whole resolution
        total_elapsed = time.perf_counter() - total_started
        if per_edge_timing:
            breakdown = ", ".join(
                f"{e.value}={per_edge_timing[e] * 1000.0:.1f}ms/{per_edge_counts[e]}" for e in EdgeType if e in per_edge_timing
            )
            timing_log.info(
                "cursor=%s resolve_neighbors total_ms=%.1f [%s]",
                cursor_id,
                total_elapsed * 1000.0,
                breakdown,
            )

        return neighbors

    def _resolve_structural_neighbors(self, state: StructuralCursorState) -> list[NeighborSymbol]:
        """Surface container membership as CONTAINS-edged neighbors.

        Structural cursors do not participate in the LSP graph, so call
        hierarchy, references, and type hierarchy are all empty. The one
        useful neighborhood is *what this node contains*: for a container
        kind, its direct members; for a leaf member, the empty set. The
        method reads the structural cache so the neighbors reflect whatever
        is on disk at the time of the call.

        :param state: the structural cursor state to resolve around.
        :return: a list of neighbor symbols, each tagged with
            :data:`EdgeType.CONTAINS`. Empty when the cursor is a leaf or
            the file is no longer backed by a registered backend.
        """
        backend = self._structural_registry.structural_backend_for(state.relative_path)
        if backend is None:
            return []

        # fresh cache entry so neighbors follow on-disk edits since the last call
        cache_entry = self._structural_cache_entry(backend, state.relative_path)
        if cache_entry is None:
            return []

        # filter the indexed paths to direct children of the cursor's node.
        # a path is a direct child when its segment count is exactly one
        # greater than the cursor's and it shares the cursor path as prefix.
        prefix = state.name_path
        cursor_segment_count = len(_split_name_path_segments(prefix))
        children: list[NeighborSymbol] = []
        for candidate_path, (kind, _node) in cache_entry.nodes_by_path.items():
            if not candidate_path.startswith(prefix + "/"):
                continue
            if len(_split_name_path_segments(candidate_path)) != cursor_segment_count + 1:
                continue
            children.append(
                NeighborSymbol(
                    name=candidate_path,
                    kind=kind,
                    relative_path=state.relative_path,
                    line=None,
                    column=None,
                    edge_type=EdgeType.CONTAINS,
                )
            )
        return children

    def _symbol_name_at(self, relative_path: str, line: int, col: int) -> str:
        """Try to find the symbol name at a location, falling back to file:line."""
        try:
            retriever = self._retriever
            location = LanguageServerSymbolLocation(relative_path=relative_path, line=line, column=col)
            found = retriever.find_by_location(location)
            if found:
                return found.name
        except Exception as e:
            DescriptorExhaustion.report(e, f"resolving the symbol name at {relative_path}:{to_display_line(line)}")
            log.debug(f"Could not resolve symbol name at {relative_path}:{to_display_line(line)}: {e}")
        return f"{os.path.basename(relative_path)}:{to_display_line(line)}"

    def _neighbor_from_hierarchy_item(
        self,
        item: CallHierarchyItem,
        edge_type: EdgeType,
    ) -> NeighborSymbol:
        """Create a NeighborSymbol from a CallHierarchyItem."""
        uri = item["uri"]
        rel_path = PathUtils.get_relative_path(PathUtils.uri_to_path(uri), self._project.project_root)
        sel_start = item["selectionRange"]["start"]
        try:
            kind_name = SymbolKind(item["kind"]).name
        except ValueError:
            kind_name = str(item["kind"])
        return NeighborSymbol(
            name=item["name"],
            kind=kind_name,
            relative_path=rel_path if rel_path else None,
            line=sel_start.get("line"),
            column=sel_start.get("character"),
            edge_type=edge_type,
            detail=item.get("detail"),
        )

    def _neighbor_from_type_hierarchy_item(
        self,
        item: TypeHierarchyItem,
        edge_type: EdgeType,
    ) -> NeighborSymbol:
        """Create a NeighborSymbol from a TypeHierarchyItem."""
        # TypeHierarchyItem and CallHierarchyItem share the same relevant fields
        return self._neighbor_from_hierarchy_item(item, edge_type)  # type: ignore[arg-type]

    def format_cursor_view(
        self, cursor_id: str, *, offset_line: int = 0, max_lines: int = 0, max_bytes: int = 0, continuation: str = ""
    ) -> str:
        """Render the cursor as a compact symbolic projection.

        The projection is built from layered facts; only the **anchor**
        and **edge blocks** render unconditionally. Every other layer is
        gated by an ``include_*`` toggle on the cursor state so a fresh
        cursor projects just its position by default. When the cursor's
        ``last_reasoning`` is set, a ``why: <text>`` line is rendered
        ABOVE the anchor so the agent's stated semantic goal frames every
        view of the cursor:

        * **Why** -- ``why: <reasoning>`` -- the agent's most-recent
          stated semantic goal. Rendered above the anchor. Always shown
          when ``state.last_reasoning`` is set.
        * **Anchor** -- ``@ name :Kind@file:start-end:`` placing the
          cursor on a stable handle that includes its body extent.
          Always rendered.
        * **Edge blocks** -- one block per active edge type that produced
          neighbors. Outgoing edges (calls, references, inherits) carry a
          ``->`` arrow, incoming (called-by, referenced-by,
          inherited-by) a ``<-`` arrow. ``contains`` collapses to a
          single inline list. Rendered when ``state.active_edge_types``
          is non-empty.
        * **Trail** -- last-N prior hops with ``<- here`` marking the
          current position. Gated by ``state.include_trail``.
        * **Chain** -- ascending hierarchy from the immediate enclosing
          symbol up to the file. Gated by ``state.include_chain``.
        * **Siblings** -- peer names alongside the current symbol. Gated
          by ``state.include_siblings``.
        * **Gist** -- one-sentence body extract. Gated by
          ``state.include_gist``.

        The optional ``--- body ---`` block is appended when
        ``state.include_body`` is set, preserving the existing opt-in for
        full source.

        :param cursor_id: the cursor to format.
        :return: the multi-line projection.
        """
        state = self.get_cursor(cursor_id)

        # cursor-fate (spec-v2 §5.5): the plaintext/structural views re-read the file's bytes on
        # every projection, so if the file was deleted or renamed away render a typed gone state
        # rather than showing stale bytes. LSP cursors render from in-memory symbol data (no
        # re-read) and their write path is compare-and-swap-protected, so they keep prior behavior.
        if isinstance(state, StructuralCursorState | PlaintextCursorState) and self.file_version(state.relative_path) is None:
            return (
                f"cursor stale: {state.relative_path} no longer exists (deleted or renamed away); re-open a cursor on its current location."
            )

        if isinstance(state, PlaintextCursorState):
            return self._format_plaintext_cursor_view(state, offset_line, max_lines, max_bytes, continuation)
        if isinstance(state, StructuralCursorState):
            return self._format_structural_cursor_view(state, offset_line, max_lines, max_bytes, continuation)

        symbol = state.current_symbol
        location = state.current_location

        lines: list[str] = []

        # why: agent's stated semantic goal, rendered above the anchor so the
        # judge / reader always sees intent before observation
        if state.last_reasoning:
            lines.append(f"why: {state.last_reasoning}")
            lines.append("")

        # anchor: the cursor's own handle with body extent (always rendered)
        lines.append(self._render_anchor(symbol, location))

        # version: the file's content token (spec-v2 §5.5), so a subsequent write can CAS on it
        version = self.file_version(location.relative_path) if location.relative_path else None
        if version is not None:
            lines.append(f"version: {version}")

        # trail: prior hops + current marked '<- here'; opt-in via include_trail
        if state.include_trail:
            trail_block = self._render_trail(state)
            if trail_block:
                lines.append("")
                lines.extend(trail_block)

        # chain: ascending hierarchy ending at the file; opt-in via include_chain
        if state.include_chain:
            chain_block = self._render_chain(symbol, location)
            if chain_block:
                lines.append("")
                lines.extend(chain_block)

        # edge blocks: only when the cursor opted into edges
        if state.active_edge_types:
            neighbors = self.resolve_neighbors(cursor_id)
            neighbors_by_edge: dict[EdgeType, list[NeighborSymbol]] = {}
            for n in neighbors:
                neighbors_by_edge.setdefault(n.edge_type, []).append(n)
            for edge_type in EdgeType:
                edge_neighbors = neighbors_by_edge.get(edge_type)
                if not edge_neighbors:
                    continue
                lines.append("")
                lines.extend(self._render_edge_block(edge_type, edge_neighbors))

        # siblings: peer symbols at the same level; opt-in via include_siblings
        if state.include_siblings:
            sibling_line = self._render_siblings(symbol, location)
            if sibling_line:
                lines.append("")
                lines.append(sibling_line)

        # gist: first substantive body line; opt-in via include_gist
        if state.include_gist:
            gist_line = self._render_gist(symbol)
            if gist_line:
                lines.append("")
                lines.append(gist_line)

        # body block (opt-in): full statement-widened body for symbols whose
        # LSP extent is name-only; falls back to the LSP-reported body. Each
        # line is prefixed with its 1-based file line number so a non-symbol
        # region (e.g. a switch case) can be anchored for cursor_replace_range
        # without hand-counting -- bug://serena/cursor-edit-non-symbol-regions-need-line-numbers
        if state.include_body:
            body_text = self._format_widened_body(symbol)
            if body_text is None:
                body_text = symbol.body
            if body_text:
                body_start = symbol.get_body_start_position()
                start_line = body_start.line if body_start is not None else None
                if location.relative_path is not None:
                    request, body_version, stale = self._resolve_window(
                        location.relative_path, offset_line, max_lines, max_bytes, continuation
                    )
                else:
                    request, body_version, stale = WindowRequest(), version, None
                lines.append("")
                lines.extend(
                    self._render_body_block(
                        relative_path=location.relative_path or "",
                        body_text=body_text,
                        body_start_line=start_line,
                        numbered=True,
                        version=body_version,
                        request=request,
                        stale=stale,
                        total_bytes=None,
                        encoding="utf-8",
                    )
                )

        return "\n".join(lines)

    def file_version(self, relative_path: str) -> str | None:
        """The file's content version (spec-v2 §5.5), or ``None`` when it cannot be read.

        Reuses the same raw-bytes fingerprint ``stat`` reports and the write compare-and-swap
        recomputes, so the version a read projection shows is the token a subsequent write compares
        against (the staleness-base invariant).
        """
        return read_file_version(self._project.project_root, relative_path)

    def _render_anchor(self, symbol: LanguageServerSymbol, location: LanguageServerSymbolLocation) -> str:
        """Render the cursor anchor as ``@ name :Kind@file:start-end:``.

        The end line is the body end position (when available); when only
        the start line is known the form collapses to ``@ name :Kind@file:line:``.
        """
        name_path = symbol.get_name_path()
        kind = symbol.symbol_kind_name
        rel = location.relative_path
        if rel is None or location.line is None:
            cite = _format_loc_str(rel, location.line)
            return f"@ {name_path} :{kind}@{cite}:"
        start_line = location.line
        end_pos = symbol.body_end_position
        end_line = end_pos["line"] if end_pos else None
        if end_line is None or end_line == start_line:
            return f"@ {name_path} :{kind}@{rel}:{to_display_line(start_line)}:"
        return f"@ {name_path} :{kind}@{rel}:{format_line_range(start_line, end_line)}:"

    def _render_trail(self, state: CursorState) -> list[str]:
        """Render the cursor's trail block, last-N prior hops + ``<- here`` marker.

        Returns an empty list when the trail is empty so the caller skips
        the section header entirely. Each hop is rendered as
        ``name :Kind@file:line:``; the current position is the final entry
        with the ``<- here`` marker appended.
        """
        if not state.trail:
            return []
        lines = ["trail"]
        for entry in state.trail[-_TRAIL_TAIL_LENGTH:]:
            cite = _format_loc_str(entry.relative_path, entry.line)
            if entry.kind:
                lines.append(f"   {entry.name} :{entry.kind}@{cite}:")
            else:
                lines.append(f"   {entry.name} @{cite}:")
        # current position with the '<- here' marker so readers can locate themselves
        cur_cite = _format_loc_str(state.current_location.relative_path, state.current_location.line)
        cur_kind = state.current_symbol.symbol_kind_name
        cur_name = state.current_symbol.name
        if cur_kind:
            lines.append(f"   {cur_name} :{cur_kind}@{cur_cite}:    <- here")
        else:
            lines.append(f"   {cur_name} @{cur_cite}:    <- here")
        return lines

    def _render_chain(self, symbol: LanguageServerSymbol, location: LanguageServerSymbolLocation) -> list[str]:
        """Render the ascending containment chain up to (and including) the file.

        Walks ``symbol.iter_ancestors(up_to_symbol_kind=SymbolKind.File)``
        for symbol-level ancestors, then appends the file path itself as
        the outermost frame. Returns an empty list when nothing is known
        about the symbol's location.
        """
        lines: list[str] = []
        for ancestor in symbol.iter_ancestors(up_to_symbol_kind=SymbolKind.File):
            anc_kind = ancestor.symbol_kind_name
            anc_loc = ancestor.location
            cite = _format_loc_str(anc_loc.relative_path, anc_loc.line)
            if anc_kind:
                lines.append(f"   <- {ancestor.name} :{anc_kind}@{cite}:")
            else:
                lines.append(f"   <- {ancestor.name} @{cite}:")
        # file frame: the bottommost <- entry, no line number
        if location.relative_path:
            lines.append(f"   <- {location.relative_path}")
        elif not lines:
            return []
        return ["chain", *lines]

    def _render_edge_block(self, edge_type: EdgeType, neighbors: list[NeighborSymbol]) -> list[str]:
        """Render one edge type's neighbors as a block.

        ``contains`` collapses to a single inline ``contains v  a, b, c``
        line because membership is high-cardinality and rarely benefits
        from per-entry locations. Outgoing edges (calls, references,
        inherits) carry a ``->`` arrow header; incoming (called-by,
        referenced-by, inherited-by) a ``<-``. Each entry under those
        renders on a single line via :meth:`NeighborSymbol.format_compact`.
        """
        if edge_type == EdgeType.CONTAINS:
            names = [n.name for n in neighbors[:_MAX_INLINE_LIST]]
            tail = "" if len(neighbors) <= _MAX_INLINE_LIST else f", ... (+{len(neighbors) - _MAX_INLINE_LIST})"
            return [f"contains v  {', '.join(names)}{tail}"]

        outgoing = {EdgeType.CALLS, EdgeType.REFERENCES, EdgeType.INHERITS}
        arrow = "->" if edge_type in outgoing else "<-"
        header = f"{edge_type.value} {arrow}"
        block = [header]
        for n in neighbors:
            block.append(f"   {n.format_compact()}")
        return block

    def _render_siblings(self, symbol: LanguageServerSymbol, location: LanguageServerSymbolLocation) -> str | None:
        """Render an inline list of peer names, or ``None`` when no parent is known.

        Filters the parent's children by (name, line) so the cursor's own
        symbol is excluded even when overload indices share the same
        plain name. Caps the list at :data:`_MAX_INLINE_LIST` and appends
        ``(+N)`` when more peers exist.
        """
        parent = symbol.get_parent()
        if parent is None:
            return None
        names: list[str] = []
        skipped = 0
        cur_name = symbol.name
        cur_line = location.line
        for child in parent.iter_children():
            # exclude self by (name, line) tuple so overload-distinct siblings still surface
            if child.name == cur_name and child.line == cur_line:
                continue
            if len(names) >= _MAX_INLINE_LIST:
                skipped += 1
                continue
            names.append(child.name)
        if not names:
            return None
        tail = "" if skipped == 0 else f", ... (+{skipped})"
        return f"siblings    {', '.join(names)}{tail}"

    def _render_gist(self, symbol: LanguageServerSymbol) -> str | None:
        """Render the symbol's gist, or ``None`` when no body is available."""
        gist = _gist_from_body(symbol.body)
        if gist is None:
            return None
        return f"gist        {gist}"

    def _format_widened_body(self, symbol: LanguageServerSymbol) -> str | None:
        """
        Extract the statement-widened body text for the given symbol.

        Delegates to :func:`serena.symbol_extent.compute_widened_body_text`, which
        consults the per-language :class:`SymbolExtentStrategy` to widen the
        LSP-reported range to the enclosing statement.

        :param symbol: the symbol whose body to widen.
        :return: widened body text sliced from the file; ``None`` when widening does
            not apply (caller should fall back to ``symbol.body``).
        """
        # imported lazily to avoid coupling the module graph at import time,
        # mirroring the LanguageServerCodeEditor pattern in code_editor.py
        from serena.symbol_extent import compute_widened_body_text

        return compute_widened_body_text(symbol, self._project)

    def _number_body_lines(self, body_text: str, start_line: int | None) -> list[str]:
        """Prefix each line of a body projection with its 1-based file line number.

        The numbers let an agent anchor ``cursor_replace_range`` on a non-symbol
        region inside the body (e.g. a switch ``case``) without hand-counting from
        the anchor range. ``start_line`` is the internal 0-based file line at which
        ``body_text`` begins (the symbol's body-start line); it is converted to the
        1-based ``cat -n`` number at this display boundary. When it is ``None`` the
        line numbers cannot be known, so the text is returned unchanged rather than
        fabricating numbers.

        :param body_text: the body source text (possibly multi-line).
        :param start_line: the 0-based file line of ``body_text``'s first line, or
            ``None`` when unavailable.
        :return: the body as a list of lines, each numbered (1-based) when
            ``start_line`` is known.
        """
        if start_line is None:
            return [body_text]
        return self._number_lines(body_text.splitlines(), start_line)

    def _number_lines(self, lines: list[str], start_line: int | None) -> list[str]:
        """Prefix each line with its 1-based file line number, or return them unchanged.

        Shared by :meth:`_number_body_lines` and the windowed body block. ``start_line``
        is the 0-based file line of ``lines[0]``, converted to the 1-based ``cat -n``
        number at this display boundary (spec-v2 §5.7); ``None`` means the base is
        unknown, so the lines are returned unnumbered rather than fabricating numbers.
        """
        if start_line is None:
            return lines
        return [f"{to_display_line(start_line + i)}: {line}" for i, line in enumerate(lines)]

    def _resolve_window(
        self, relative_path: str, offset_line: int, max_lines: int, max_bytes: int, continuation: str
    ) -> tuple[WindowRequest, str | None, str | None]:
        """Resolve a body-window request against ``relative_path`` (spec-v2 §5.6).

        :return: ``(request, version, stale)`` -- the normalized
            :class:`~serena.util.windowing.WindowRequest`, the file's current content
            version (embedded in any continuation token so the next page is
            CAS-checkable), and a typed stale message when a continuation token was
            supplied for a file that has since changed (rendered in place of the body,
            never stale bytes). A continuation supersedes ``offset_line``; an
            undecodable token is itself a stale signal. ``offset_line`` is the 1-based
            agent line (``0`` = from the start).
        """
        version = read_file_version(self._project.project_root, relative_path)
        if continuation:
            try:
                token = decode_continuation(continuation)
            except InvalidContinuation:
                return WindowRequest(), version, f"stale window: continuation token is invalid; re-read {relative_path}."
            stale = check_stale(self._project.project_root, relative_path, token.version)
            if stale is not None:
                return (
                    WindowRequest(),
                    version,
                    f"stale window: {relative_path} changed since the continuation token was issued "
                    f"(expected {token.version}, now {stale.actual or 'gone'}); re-read {relative_path}.",
                )
            offset = token.next_offset_line
        else:
            offset = to_internal_line(offset_line) if offset_line >= 1 else 0
        request = WindowRequest(
            offset_line=max(0, offset),
            max_lines=max_lines if max_lines > 0 else None,
            max_bytes=max_bytes if max_bytes > 0 else None,
        )
        return request, version, None

    def _render_body_block(
        self,
        *,
        relative_path: str,
        body_text: str,
        body_start_line: int | None,
        numbered: bool,
        version: str | None,
        request: WindowRequest,
        stale: str | None,
        total_bytes: int | None,
        encoding: str,
    ) -> list[str]:
        """Build the ``--- body ---`` block with the always-present §5.6 window descriptor.

        The shared body renderer for the LSP, structural, and plaintext views: it windows
        ``body_text`` (line-granular, CRLF/codepoint-safe), prefixes a ``window:``
        descriptor line (plus a ``continuation:`` handle when more remains), and -- for a
        ``numbered`` body -- 1-based whole-file line numbers. A non-``None`` ``stale``
        replaces the body with the typed stale state rather than serving stale bytes.
        """
        block = ["--- body ---"]
        if stale is not None:
            block.append(stale)
            block.append("--- end body ---")
            return block
        wb = window_body(
            body_text,
            request=request,
            path=relative_path,
            version=version,
            total_bytes=total_bytes,
            encoding=encoding,
            line_base=body_start_line if body_start_line is not None else 0,
        )
        block.append(f"window: {wb.descriptor.render()}")
        if numbered and body_start_line is not None:
            block.extend(self._number_lines(wb.display_lines, wb.numbering_start_line))
        else:
            block.extend(wb.display_lines)
        block.append("--- end body ---")
        return block

    def _format_structural_cursor_view(
        self, state: StructuralCursorState, offset_line: int = 0, max_lines: int = 0, max_bytes: int = 0, continuation: str = ""
    ) -> str:
        """Render a structural cursor's position as a compact symbolic projection.

        Mirrors :meth:`format_cursor_view` for non-LSP cursors: the LSP
        graph is empty, so calls/references/inheritance are absent, but
        the cursor still gets an anchor (always), a contains list (when
        the addressed node has members), and -- gated by the same
        ``include_*`` toggles as the LSP path -- a trail, chain,
        siblings, and gist. The agent's ``last_reasoning`` is rendered
        above the anchor whenever set, mirroring the LSP path.
        """
        lines: list[str] = []

        # why: agent's stated semantic goal, rendered above the anchor
        if state.last_reasoning:
            lines.append(f"why: {state.last_reasoning}")
            lines.append("")

        # anchor: a structural node carries a line range only when its backend
        # exposes one (the tree-sitter rung does; the thirteen AST-editor backends
        # return None and the anchor stays line-less). When present it renders
        # 1-based (cat -n) via the T3 converter, so the ts rung never leaks a
        # 0-based line (spec-v2 §5.7/§5.8).
        kind_str = state.kind or ""
        line_range = self._structural_node_line_range(state)
        range_suffix = f"{format_line_range(*line_range)}:" if line_range is not None else ""
        if kind_str:
            lines.append(f"@ {state.name_path} :{kind_str}@{state.relative_path}:{range_suffix}")
        else:
            lines.append(f"@ {state.name_path} @{state.relative_path}:{range_suffix}")

        # version: the file's content token (spec-v2 §5.5), so a subsequent write can CAS on it
        version = self.file_version(state.relative_path)
        if version is not None:
            lines.append(f"version: {version}")

        # trail: prior name_paths + current marked '<- here'; opt-in
        if state.include_trail and state.trail:
            lines.append("")
            lines.append("trail")
            for prior_path in state.trail[-_TRAIL_TAIL_LENGTH:]:
                lines.append(f"   {prior_path} @{state.relative_path}:")
            lines.append(f"   {state.name_path} @{state.relative_path}:    <- here")

        # chain: ascending name-path segments ending at the file; opt-in
        if state.include_chain:
            chain_block = self._render_structural_chain(state)
            if chain_block:
                lines.append("")
                lines.extend(chain_block)

        # contains: structural members of the addressed node, inline (always rendered when present)
        children = self._resolve_structural_neighbors(state)
        if children:
            lines.append("")
            names = [c.name for c in children[:_MAX_INLINE_LIST]]
            tail = "" if len(children) <= _MAX_INLINE_LIST else f", ... (+{len(children) - _MAX_INLINE_LIST})"
            lines.append(f"contains v  {', '.join(names)}{tail}")

        # siblings: peer members under the same parent name path; opt-in
        if state.include_siblings:
            sibling_line = self._render_structural_siblings(state)
            if sibling_line:
                lines.append("")
                lines.append(sibling_line)

        # gist: first substantive line of the serialized node text; opt-in
        body_text = self._format_structural_node_source(state)
        if state.include_gist:
            gist = _gist_from_body(body_text)
            if gist:
                lines.append("")
                lines.append(f"gist        {gist}")

        # body block (opt-in): the addressed node's serialized source, windowed with an
        # always-present descriptor in whole-file line coords (spec-v2 §5.6)
        if state.include_body and body_text is not None:
            line_range = self._structural_node_line_range(state)
            request, body_version, stale = self._resolve_window(state.relative_path, offset_line, max_lines, max_bytes, continuation)
            lines.append("")
            lines.extend(
                self._render_body_block(
                    relative_path=state.relative_path,
                    body_text=body_text,
                    body_start_line=line_range[0] if line_range is not None else 0,
                    numbered=False,
                    version=body_version,
                    request=request,
                    stale=stale,
                    total_bytes=None,
                    encoding="utf-8",
                )
            )

        return "\n".join(lines)

    def _plaintext_view(self, relative_path: str) -> PlaintextView:
        """Read a file's raw bytes and render the plaintext-floor view; never raise.

        The manager owns the byte-access boundary, so the read happens here and the
        pure :class:`~solidlsp.structural.backends.plaintext.PlaintextFloor` renders
        the result. A missing or unreadable file becomes a typed view (spec-v2 §5.9),
        never an exception -- so no floor lookup dead-ends.

        :param relative_path: project-relative path of the file to read.
        :return: the file's :class:`PlaintextView`.
        """
        abs_path = os.path.join(self._project.project_root, relative_path)
        try:
            with open(abs_path, "rb") as f:
                data = f.read()
        except FileNotFoundError:
            return self._plaintext_floor.not_found_view(relative_path)
        except OSError as e:
            DescriptorExhaustion.report(e, f"reading {relative_path} for its plaintext view")
            return self._plaintext_floor.error_view(relative_path, str(e))
        return self._plaintext_floor.render(data, relative_path)

    def plaintext_overview(self, relative_path: str) -> str:
        """Return the plaintext floor's one-line summary for ``relative_path``.

        Used by ``cursor_overview``'s rung-3 branch so a file no LSP or structural
        rung claims still yields a line/size/encoding descriptor instead of the old
        "Cannot extract symbols" dead-end (spec-v2 §5.1 rung3). Never raises.

        :param relative_path: project-relative path of the file to summarize.
        :return: the descriptor line (e.g. ``"42 lines, 1310 bytes, utf-8, LF, trailing newline"``).
        """
        return self._plaintext_floor.describe(self._plaintext_view(relative_path))

    def _format_plaintext_cursor_view(
        self, state: PlaintextCursorState, offset_line: int = 0, max_lines: int = 0, max_bytes: int = 0, continuation: str = ""
    ) -> str:
        """Render a plaintext cursor's position: why + anchor + descriptor + body.

        Mirrors :meth:`_format_structural_cursor_view` for the floor rung. The anchor
        carries the file's descriptor (line/size/encoding); the byte-exact numbered
        body follows when ``include_body`` is set, its line numbers routed through the
        1-based display converter (spec-v2 §5.7) so they agree with cat -n. The file
        is re-read on each projection so concurrent on-disk edits are reflected.
        """
        view = self._plaintext_view(state.relative_path)
        lines: list[str] = []

        # why: agent's stated semantic goal, rendered above the anchor
        if state.last_reasoning:
            lines.append(f"why: {state.last_reasoning}")
            lines.append("")

        # anchor: the file handle carrying its plaintext descriptor
        kind = "binary" if view.is_binary else "file"
        lines.append(f"@ {state.relative_path} :{kind}@{state.relative_path}:  {self._plaintext_floor.describe(view)}")

        # version: the file's content token (spec-v2 §5.5), so a subsequent write can CAS on it
        version = self.file_version(state.relative_path)
        if version is not None:
            lines.append(f"version: {version}")

        # body block (opt-in, default on): the file's byte-exact numbered body, windowed
        # with an always-present descriptor (spec-v2 §5.6); numbered from file line 0
        # through the 1-based display converter
        if state.include_body and view.text is not None:
            request, body_version, stale = self._resolve_window(state.relative_path, offset_line, max_lines, max_bytes, continuation)
            lines.append("")
            lines.extend(
                self._render_body_block(
                    relative_path=state.relative_path,
                    body_text=view.text,
                    body_start_line=0,
                    numbered=True,
                    version=body_version,
                    request=request,
                    stale=stale,
                    total_bytes=view.byte_size,
                    encoding=view.encoding,
                )
            )

        return "\n".join(lines)

    def _render_structural_chain(self, state: StructuralCursorState) -> list[str]:
        """Render a structural cursor's chain by walking up its name-path segments.

        Each ancestor name path resolves through the structural cache so
        its kind decorates the chain entry. The final frame is the file
        path itself, mirroring :meth:`_render_chain`.
        """
        backend = self._structural_registry.structural_backend_for(state.relative_path)
        cache_entry = self._structural_cache_entry(backend, state.relative_path) if backend is not None else None
        ancestor_paths: list[str] = []
        path = _parent_name_path(state.name_path)
        while path is not None:
            ancestor_paths.append(path)
            path = _parent_name_path(path)
        # render immediate parent first, root last (mirroring iter_ancestors order)
        chain_lines: list[str] = []
        for anc_path in ancestor_paths:
            kind: str = ""
            if cache_entry is not None:
                match = cache_entry.nodes_by_path.get(anc_path)
                if match is not None:
                    kind = match[0]
            if kind:
                chain_lines.append(f"   <- {anc_path} :{kind}@{state.relative_path}:")
            else:
                chain_lines.append(f"   <- {anc_path} @{state.relative_path}:")
        # file frame
        chain_lines.append(f"   <- {state.relative_path}")
        return ["chain", *chain_lines]

    def _render_structural_siblings(self, state: StructuralCursorState) -> str | None:
        """Render peer members under the structural cursor's parent path."""
        parent_path = _parent_name_path(state.name_path)
        if parent_path is None:
            return None
        backend = self._structural_registry.structural_backend_for(state.relative_path)
        if backend is None:
            return None
        cache_entry = self._structural_cache_entry(backend, state.relative_path)
        if cache_entry is None:
            return None
        parent_segment_count = len(_split_name_path_segments(parent_path))
        peers: list[str] = []
        skipped = 0
        for candidate_path in cache_entry.nodes_by_path:
            if not candidate_path.startswith(parent_path + "/"):
                continue
            if len(_split_name_path_segments(candidate_path)) != parent_segment_count + 1:
                continue
            if candidate_path == state.name_path:
                continue
            if len(peers) >= _MAX_INLINE_LIST:
                skipped += 1
                continue
            peers.append(candidate_path)
        if not peers:
            return None
        tail = "" if skipped == 0 else f", ... (+{skipped})"
        return f"siblings    {', '.join(peers)}{tail}"

    def _format_structural_node_source(self, state: StructuralCursorState) -> str | None:
        """Return the serialized source text for the node at ``state.name_path``.

        Returns ``None`` when the backend cannot render the addressed node as
        a standalone source string -- which today covers the ``container``
        wrapper yielded by Python's ``walk_container_members`` (a bare
        ``cst.Dict``/``cst.List`` has no standalone module serializer
        attached). Callers should treat ``None`` as "no body available".
        """
        backend = self._structural_registry.structural_backend_for(state.relative_path)
        if backend is None:
            return None
        # _structural_cache_entry re-parses on mtime change, so the view reflects on-disk state
        cache_entry = self._structural_cache_entry(backend, state.relative_path)
        if cache_entry is None:
            return None
        match = cache_entry.nodes_by_path.get(state.name_path)
        if match is None:
            return None
        _kind, node = match
        try:
            return self._serialize_node_for_display(backend, node)
        except Exception as e:
            # rendering is best-effort: when a backend cannot turn a sub-node
            # into standalone text, omit the body rather than fail the view
            log.debug(f"Could not serialize structural node for display: {e}")
            return None

    def _structural_node_line_range(self, state: StructuralCursorState) -> tuple[int, int] | None:
        """Return the addressed node's 0-based inclusive ``(start, end)`` line span, or ``None``.

        Only a backend that exposes
        :meth:`~solidlsp.structural.base.StructuralLanguage.node_line_range` (the
        tree-sitter fallback rung) carries a line span; the thirteen AST-editor
        backends return ``None`` and the structural anchor stays line-less. The
        span is 0-based internally and converted to a 1-based ``cat -n`` range at
        the display boundary (spec-v2 §5.7/§5.8). Mirrors
        :meth:`_format_structural_node_source`'s node lookup and is best-effort:
        any backend hiccup omits the range rather than failing the view.
        """
        backend = self._structural_registry.structural_backend_for(state.relative_path)
        if backend is None:
            return None
        cache_entry = self._structural_cache_entry(backend, state.relative_path)
        if cache_entry is None:
            return None
        match = cache_entry.nodes_by_path.get(state.name_path)
        if match is None:
            return None
        _kind, node = match
        try:
            return backend.node_line_range(node)
        except Exception as e:
            log.debug(f"Could not compute structural node line range: {e}")
            return None

    @staticmethod
    def _serialize_node_for_display(backend: StructuralLanguage, node: Any) -> str:
        """Render ``node`` to standalone source via the backend's renderer.

        Rendering is the backend's responsibility
        (:meth:`~solidlsp.structural.base.StructuralLanguage.render_node_source`):
        a backend emits a walked node's VALUE, and one that cannot raises
        :class:`~solidlsp.structural.errors.NodeRenderError`, which
        :meth:`_format_structural_node_source` catches and reports as "no body
        available". An internal node repr never crosses this boundary.
        """
        return backend.render_node_source(node)

    def find_symbols(
        self,
        name_path_pattern: str,
        relative_path: str | None = None,
        include_kinds: Sequence[SymbolKind] | None = None,
        exclude_kinds: Sequence[SymbolKind] | None = None,
        substring_matching: bool = False,
        progress: Callable[[str, int, int], None] | None = None,
    ) -> list[LanguageServerSymbol]:
        """
        Pattern/substring search for symbols. Delegates to the language server symbol retriever
        (same backend as the old ``find_symbol`` tool), which reports its ``progress`` as
        :meth:`LanguageServerSymbolRetriever.find` describes.
        """
        return self._retriever.find(
            name_path_pattern,
            include_kinds=include_kinds,
            exclude_kinds=exclude_kinds,
            substring_matching=substring_matching,
            within_relative_path=relative_path,
            progress=progress,
        )

    def resolve_read_rung(
        self,
        relative_path: str,
        retriever: LanguageServerSymbolRetriever | None = None,
    ) -> ReadRung:
        """Resolve which rung of the read ladder serves ``relative_path`` (spec-v2 §5.1).

        The single ladder ``cursor_overview`` and ``cursor_grep`` consult so they
        never disagree with ``cursor_start`` about how a file is read:

        * :attr:`ReadRung.LSP` when the language server can analyze the file;
        * else :attr:`ReadRung.STRUCTURAL` when a structural backend is
          registered for the extension;
        * else :attr:`ReadRung.PLAINTEXT` -- the universal floor.

        Never raises: every path resolves to a rung.

        :param relative_path: project-relative path to classify.
        :param retriever: optional retriever to reuse (the grep loop passes its
            own so per-match classification does not re-instantiate one);
            defaults to a fresh :attr:`_retriever`.
        :return: the rung that serves the file.
        """
        retriever = retriever if retriever is not None else self._retriever
        if retriever.can_analyze_file(relative_path):
            return ReadRung.LSP
        if self._structural_registry.structural_backend_for(relative_path) is not None:
            return ReadRung.STRUCTURAL
        return ReadRung.PLAINTEXT

    def get_unavailability_of_file(
        self, relative_path: str, retriever: LanguageServerSymbolRetriever | None = None
    ) -> LanguageUnavailableError | None:
        """
        :param relative_path: project-relative path of a file.
        :param retriever: optional retriever to reuse; defaults to a fresh :attr:`_retriever`.
        :return: the error naming the unavailable language whose source file this is, with its startup failure as
            cause, if no running language server serves the file; None otherwise.
        """
        retriever = retriever if retriever is not None else self._retriever
        return retriever.get_unavailability_of_file(relative_path)

    def structural_overview(self, relative_path: str) -> list[tuple[str, KindName]]:
        """Return the file's TOP-LEVEL structural nodes as ``(name_path, kind)``.

        Used by ``cursor_overview``'s structural rung so a non-LSP file
        (yaml/json/toml/...) still yields a symbol listing instead of the old
        "Cannot extract symbols" dead-end. Returns the depth-1 nodes from the
        structural walk in document order. Empty list when no structural backend
        is registered for the file or the file cannot be read/parsed -- never
        raises (the caller falls through to the plaintext floor).

        :param relative_path: project-relative path of the file to summarize.
        :return: top-level ``(name_path, kind)`` pairs; empty when the file has
            no structural rung or cannot be parsed.
        """
        backend = self._structural_registry.structural_backend_for(relative_path)
        if backend is None:
            return []
        try:
            cache_entry = self._structural_cache_entry(backend, relative_path)
        except Exception as e:
            # parsing is best-effort: a malformed file falls through to the
            # floor rather than raising (spec-v2 §5.1: no rung raises)
            log.debug(f"structural_overview: could not parse {relative_path}: {e}")
            DescriptorExhaustion.report(e, f"the structural overview of {relative_path}")
            return []
        if cache_entry is None:
            return []
        top_level: list[tuple[str, KindName]] = []
        for name_path, (kind, _node) in cache_entry.nodes_by_path.items():
            if name_path and len(_split_name_path_segments(name_path)) == 1:
                top_level.append((name_path, kind))
        return top_level

    def find_pattern_with_enclosing_symbols(
        self,
        substring_pattern: str,
        relative_path: str | None = None,
        paths_include_glob: str = "",
        paths_exclude_glob: str = "",
        restrict_to_code_files: bool = True,
        context_lines_before: int = 0,
        context_lines_after: int = 0,
        skipped_links: list[str] | None = None,
    ) -> tuple[list[tuple[LanguageServerSymbol, list[MatchedConsecutiveLines]]], list[tuple[str, list[MatchedConsecutiveLines]]]]:
        """Find regex matches grouped by enclosing symbol, each search parameter as :class:`_PatternSearch` describes
        it, ``restrict_to_code_files`` and ``skipped_links`` as :meth:`_find_pattern` does.

        Returns ``(groups, unsymboled)`` as :meth:`_group_by_enclosing_symbol` does. Raises FileNotFoundError for a
        missing scope, and ValueError for a non-code-file scope, a malformed glob, or matches outside code files only.
        """
        search = _PatternSearch(
            substring_pattern, relative_path, paths_include_glob, paths_exclude_glob, context_lines_before, context_lines_after
        )
        return self._find_pattern(search, restrict_to_code_files, skipped_links)

    def _find_pattern(
        self, search: _PatternSearch, restrict_to_code_files: bool, skipped_links: list[str] | None
    ) -> tuple[list[tuple[LanguageServerSymbol, list[MatchedConsecutiveLines]]], list[tuple[str, list[MatchedConsecutiveLines]]]]:
        """
        :param search: the search.
        :param restrict_to_code_files: whether only code files are searched.
        :param skipped_links: a list receiving the project-relative path of every symbolic link to a directory the search
            did not enter.
        :return: the matches grouped as :meth:`_group_by_enclosing_symbol` groups them.
        """
        abs_path = self._validated_search_scope(search, restrict_to_code_files)
        if restrict_to_code_files:
            matches = self._search_code_files(search, abs_path, skipped_links)
        else:
            matches = self._search_all_files(search, abs_path, skipped_links)
        if restrict_to_code_files and not matches and os.path.isdir(abs_path):
            self._refuse_matches_outside_code_files(search)
        return self._group_by_enclosing_symbol(matches)

    def _validated_search_scope(self, search: _PatternSearch, restrict_to_code_files: bool) -> str:
        """
        :param search: the search.
        :param restrict_to_code_files: whether only code files are searched.
        :return: the absolute path of the search scope.
        :raises FileNotFoundError: when the scope does not exist.
        :raises ValueError: when code files only are searched and the scope is a file that is not one, or when a glob
            is malformed (naming it as the caller sent it).
        """
        abs_path = os.path.join(self._project.project_root, search.scope)
        if not os.path.exists(abs_path):
            raise FileNotFoundError(f"Relative path '{search.scope}' does not exist.")
        if (
            restrict_to_code_files
            and os.path.isfile(abs_path)
            and not self._project.gather_project_files(relative_path=search.scope, code_files_only=True, skip_ignored_files=True)
        ):
            raise ValueError(f"'{search.scope}' is not a code file of this project; set restrict_to_code_files=False to search it.")
        for sent_glob in (search.include_glob.strip(), search.exclude_glob.strip()):
            if sent_glob:
                expand_braces(sent_glob)
        return abs_path

    def _scoped_globs(self, search: _PatternSearch, abs_path: str) -> tuple[str | None, str | None]:
        """
        :param search: the search.
        :param abs_path: the absolute path of the search scope.
        :return: the include and exclude globs rewritten to match project-relative paths, ``None`` for an empty one.
        """
        return self._scope_glob(search.scope, abs_path, search.include_glob.strip()), self._scope_glob(
            search.scope, abs_path, search.exclude_glob.strip()
        )

    def _search_code_files(self, search: _PatternSearch, abs_path: str, skipped_links: list[str] | None) -> list[MatchedConsecutiveLines]:
        """
        :param search: the search.
        :param abs_path: the absolute path of the search scope.
        :param skipped_links: a list receiving the path of every symbolic link to a directory the search does not enter.
        :return: the matches in the scope's code files, as the project search machinery (and so SearchForPatternTool)
            finds them.
        """
        include_glob, exclude_glob = self._scoped_globs(search, abs_path)
        return self._project.search_project_files_for_pattern(
            pattern=search.pattern,
            relative_path=search.scope,
            context_lines_before=search.context_lines_before,
            context_lines_after=search.context_lines_after,
            paths_include_glob=include_glob,
            paths_exclude_glob=exclude_glob,
            skipped_links=skipped_links,
        )

    def _search_all_files(self, search: _PatternSearch, abs_path: str, skipped_links: list[str] | None) -> list[MatchedConsecutiveLines]:
        """
        :param search: the search.
        :param abs_path: the absolute path of the search scope.
        :param skipped_links: a list receiving the path of every symbolic link to a directory the search does not enter.
        :return: the matches in every non-ignored file of the scope.
        """
        from serena.util.text_utils import search_files

        include_glob, exclude_glob = self._scoped_globs(search, abs_path)
        return search_files(
            relative_file_paths=self._files_in_scope(search, abs_path, skipped_links),
            pattern=search.pattern,
            context_lines_before=search.context_lines_before,
            context_lines_after=search.context_lines_after,
            file_reader=self._project.read_file,
            root_path=self._project.project_root,
            paths_include_glob=include_glob,
            paths_exclude_glob=exclude_glob,
        )

    def _files_in_scope(self, search: _PatternSearch, abs_path: str, skipped_links: list[str] | None) -> list[str]:
        """
        :param search: the search.
        :param abs_path: the absolute path of the search scope.
        :param skipped_links: a list receiving the path of every symbolic link to a directory the walk does not enter.
        :return: the project-relative paths of the scope's non-ignored files: the scope itself when it is a file.
        """
        from serena.util.file_system import scan_directory

        if os.path.isfile(abs_path):
            return [search.scope]
        _dirs, files = scan_directory(
            path=abs_path,
            recursive=True,
            is_ignored_dir=self._project.is_ignored_path,
            is_ignored_file=self._project.is_ignored_path,
            relative_to=self._project.project_root,
            skipped_links=skipped_links,
        )
        return files

    def _refuse_matches_outside_code_files(self, search: _PatternSearch) -> None:
        """
        :param search: a search whose pattern matches no code file of its scope.
        :raises ValueError: when the pattern matches files of the scope that are not code files, naming the restriction.
        """
        other_groups, other_unsymboled = self.find_pattern_with_enclosing_symbols(
            substring_pattern=search.pattern,
            relative_path=search.relative_path,
            paths_include_glob=search.include_glob,
            paths_exclude_glob=search.exclude_glob,
            restrict_to_code_files=False,
        )
        if other_groups or other_unsymboled:
            raise ValueError(
                f"'{search.pattern}' matches only files under '{search.scope}' that are not code files of this project; "
                "set restrict_to_code_files=False to search them."
            )

    def _group_by_enclosing_symbol(
        self, matches: list[MatchedConsecutiveLines]
    ) -> tuple[list[tuple[LanguageServerSymbol, list[MatchedConsecutiveLines]]], list[tuple[str, list[MatchedConsecutiveLines]]]]:
        """
        :param matches: the matches of a search.
        :return: ``(groups, unsymboled)``: one ``(enclosing_symbol, hit_blocks)`` per enclosing symbol, which anchors a
            cursor, and one ``(relative_path, hit_blocks)`` per file with matches no symbol encloses, their lines
            surfaced verbatim; both in discovery order. Each file's symbol tree is requested once.
        """
        groups = _EnclosingSymbolGroups()
        trees: dict[str, _FileSymbolTree | None] = {}
        for match in matches:
            assert match.source_file_path is not None
            rel_path = match.source_file_path
            if rel_path not in trees:
                trees[rel_path] = self._file_symbol_tree(rel_path)
            tree = trees[rel_path]
            groups.add(rel_path, tree.enclosing_symbol(match.matched_lines[0]) if tree is not None else None, match)
        return groups.result()

    @staticmethod
    def _scope_glob(relative_path: str, abs_path: str, glob: str) -> str | None:
        """Return a caller's glob as a glob over project-relative paths, or ``None`` for an empty glob.

        :param relative_path: the search scope, relative to the project root.
        :param abs_path: the absolute path of the search scope.
        :param glob: a glob relative to the scope when the scope is a directory, relative to the project root otherwise.
        """
        if not glob:
            return None
        scope = os.path.normpath(relative_path).replace(os.sep, "/") if relative_path else "."
        if scope == "." or not os.path.isdir(abs_path):
            return glob
        # the directory name is literal: each of its glob metacharacters becomes a one-character class
        literal_scope = re.sub(r"[][{}*?]", lambda m: f"[{m.group()}]", scope)
        return f"{literal_scope}/{glob.lstrip('/')}"

    def _file_symbol_tree(self, relative_path: str) -> "_FileSymbolTree | None":
        """Request a file's symbol tree from its language server.

        :param relative_path: the file, relative to the project root.
        :return: the file's symbol tree, or ``None`` when the file is not read on the LSP rung or its language
            server cannot report its symbols. Only the LSP rung can anchor a hit to an enclosing symbol.
        """
        retriever = self._retriever
        if self.resolve_read_rung(relative_path, retriever=retriever) is not ReadRung.LSP:
            return None
        try:
            ls = retriever.get_language_server(relative_path)
            with ls.open_file(relative_path) as file_buffer:
                return _FileSymbolTree(ls.request_document_symbols(relative_path, file_buffer=file_buffer))
        except Exception as e:
            # best-effort: a file whose symbols cannot be reported surfaces its hits as file-level hits rather than
            # failing the whole search
            DescriptorExhaustion.report(e, f"the document symbols of {relative_path}")
            log.debug(f"Could not request the document symbols of {relative_path}: {e}")
            return None

    def register_cursor_at_symbol(
        self,
        symbol: LanguageServerSymbol,
        cursor_id: str | None = None,
        edge_types: frozenset[EdgeType] | None = None,
    ) -> tuple[str, CursorState]:
        """
        Register a cursor positioned on an already-resolved symbol (e.g. one returned by
        ``find_symbols``). Used by ``cursor_find`` when the search is unique.

        :param edge_types: edges the cursor should resolve when its
            neighborhood is rendered. ``None`` (default) leaves the cursor
            with the empty :data:`DEFAULT_EDGE_TYPES` set; pass an explicit
            frozenset to opt in. See :meth:`start_cursor` for the full
            rationale (per-symbol LSP cost on large indexed projects).
        """
        self._refuse_id_of_held_cursor(cursor_id)
        assigned_id = cursor_id if cursor_id is not None else self._generate_cursor_id()
        held = self._held_files.hold(symbol)
        state = CursorState(
            cursor_id=assigned_id,
            current_symbol=held.symbol,
            current_location=symbol.location,
            file_symbols=held.file,
            active_edge_types=edge_types if edge_types is not None else DEFAULT_EDGE_TYPES,
        )
        self._hold_cursor(assigned_id, state)
        return assigned_id, state

    def resolve_structural_name_path(
        self,
        relative_path: str,
        name_path: str,
    ) -> StructuralResolution | None:
        """Resolve ``name_path`` against the structural backend for ``relative_path``.

        Routes through the structural backend registry: if a backend is registered
        for the file's extension, the file is parsed (with per-file caching keyed
        on mtime) and ``walk_nodes`` is indexed by name path. Synthetic paths like
        ``Class/method/if_stmt#0`` resolve to the same dict -- the structural
        backend decides what is addressable.

        Returns ``None`` rather than raising when the file is outside a registered
        language, missing from disk, or when ``name_path`` has no match: callers
        are expected to fall back to LSP-based resolution on ``None``.

        :param relative_path: POSIX-style path relative to the project root.
        :param name_path: full name path of the target node as emitted by
            :meth:`~solidlsp.structural.base.StructuralLanguage.walk_nodes`.
        :return: a :class:`StructuralResolution` on match, or ``None``.
        """
        # route by the file's extension; no registered backend -> caller falls back
        backend = self._structural_registry.structural_backend_for(relative_path)
        if backend is None:
            return None

        # look up against the per-file cache, re-parsing on cache miss or mtime change
        cache_entry = self._structural_cache_entry(backend, relative_path)
        if cache_entry is None:
            return None

        # O(1) dict lookup -- walk_nodes already produced canonical name paths
        match = cache_entry.nodes_by_path.get(name_path)
        if match is None:
            return None
        kind, node = match
        return StructuralResolution(name_path=name_path, kind=kind, node=node)

    def structural_line_range(self, relative_path: str, name_path: str) -> tuple[int, int] | None:
        """Return the 0-based inclusive line span of the structural node at ``name_path``, or ``None``.

        :param relative_path: POSIX-style path relative to the project root.
        :param name_path: full name path of the node, as for :meth:`resolve_structural_name_path`.
        :return: the span; ``None`` when the path addresses no structural node or its backend does not locate nodes by line.
        """
        backend = self._structural_registry.structural_backend_for(relative_path)
        resolution = self.resolve_structural_name_path(relative_path, name_path)
        if backend is None or resolution is None:
            return None
        return backend.node_line_range(resolution.node)

    def _structural_cache_entry(
        self,
        backend: StructuralLanguage,
        relative_path: str,
    ) -> _StructuralNodeCacheEntry | None:
        """Return a per-file structural walk cache entry, populating or refreshing as needed.

        The cache is keyed on the relative path with the file's mtime as the
        invalidation signal. A missing file yields ``None`` so the public
        resolver can fall through to LSP-based handling.

        :param backend: backend to use for parsing and walking the file.
        :param relative_path: project-relative path of the file.
        :return: a fresh or reused :class:`_StructuralNodeCacheEntry`, or
            ``None`` when the file cannot be read.
        """
        # resolve to an absolute path so we can stat and read independently of cwd
        abs_path = os.path.join(self._project.project_root, relative_path)
        try:
            mtime_ns = os.stat(abs_path).st_mtime_ns
        except (FileNotFoundError, NotADirectoryError):
            # stale cache entries for deleted files are dropped so re-creation re-parses
            self._structural_nodes_cache.pop(relative_path, None)
            return None

        # hit the cache when the file has not changed since the last walk, making it the most recently used
        cached = self._structural_nodes_cache.pop(relative_path, None)
        if cached is not None and cached.mtime_ns == mtime_ns:
            self._structural_nodes_cache[relative_path] = cached
            return cached

        # miss or stale: re-read, re-parse, and re-index by canonical name path
        try:
            source = self._project.read_file(relative_path)
        except (FileNotFoundError, NotADirectoryError):
            self._structural_nodes_cache.pop(relative_path, None)
            return None
        tree = backend.parse(source)
        nodes_by_path: dict[str, tuple[KindName, Any]] = {}
        for node_name_path, kind, node in backend.walk_nodes(tree):
            nodes_by_path[node_name_path] = (kind, node)

        entry = _StructuralNodeCacheEntry(mtime_ns=mtime_ns, nodes_by_path=nodes_by_path)
        self._structural_nodes_cache[relative_path] = entry
        # the walk of the file used least recently, beyond the cap; an evicted file is read again when next used
        if len(self._structural_nodes_cache) > CursorManager.MAX_STRUCTURAL_FILES:
            del self._structural_nodes_cache[next(iter(self._structural_nodes_cache))]
        return entry

    def _validate_container_edit_positioning(
        self,
        state: StructuralCursorState,
        operation: str,
    ) -> None:
        """Raise a friendlier :class:`ValueError` for common op/cursor-position mismatches.

        Additive to the backend-level guard: :meth:`apply_container_edit`
        still dispatches when this method returns, and each backend keeps
        its own validation for subtler cases (e.g. a
        :class:`~solidlsp.structural.backends.python.PythonStructuralLanguage`
        ``container_member`` whose value happens to be a scalar). This check
        catches the two mismatches whose backend errors the user will hit
        most often and whose underlying cause is positional:

        * ``insert_start`` / ``insert_end`` on a cursor whose captured
          ``kind`` is a known scalar (``"string"`` / ``"number"`` /
          ``"boolean"`` / ``"null"`` / ``"scalar"``) -- the value is not a
          container so no member can be inserted into it.
        * ``insert_before`` / ``insert_after`` / ``replace`` / ``remove`` on
          a cursor whose ``name_path`` has no parent segment -- there is no
          enclosing container to host the edit.

        :param state: the structural cursor's state.
        :param operation: the validated operation name (already known to be
            a member of ``valid_ops`` in :meth:`apply_container_edit`).
        :raises ValueError: with a message naming the operation, the
            cursor's name path and kind, and a concrete retry hint.
        """
        # insert_start / insert_end need a container at the cursor's position
        if operation in _CONTAINER_POSITIONED_OPERATIONS:
            if state.kind in _STRUCTURAL_SCALAR_KINDS:
                parent = _parent_name_path(state.name_path)
                retry_hint = f" Use cursor_start on '{parent}' (the enclosing container) then retry." if parent is not None else ""
                raise ValueError(
                    f"{operation} requires a cursor positioned on a container, "
                    f"but cursor '{state.cursor_id}' is on '{state.name_path}' "
                    f"(kind {state.kind!r}, a scalar value).{retry_hint}"
                )
            return

        # before/after/replace/remove need the cursor on a member of some parent container
        if operation in _MEMBER_ANCHORED_OPERATIONS:
            parent = _parent_name_path(state.name_path)
            if parent is None:
                raise ValueError(
                    f"{operation} requires a cursor positioned on a container member, "
                    f"but cursor '{state.cursor_id}' is on top-level path "
                    f"'{state.name_path}' (kind {state.kind!r}); there is no parent "
                    f"container to anchor the edit against. Use cursor_start on a "
                    f"member path nested inside '{state.name_path}' then retry."
                )

    def apply_container_edit(
        self,
        cursor_id: str,
        operation: str,
        source: str,
        write_precondition: WritePrecondition | None = None,
    ) -> tuple[str, str]:
        """Apply a container-member edit at the position of a structural cursor.

        Used by the cursor edit tools to dispatch replace/insert/remove
        operations to the appropriate structural backend. The method reads
        the file, parses it, calls the matching backend method, serializes,
        and writes the result atomically. The structural cache is invalidated
        after the write so subsequent re-anchors see fresh node handles.

        :param cursor_id: the structural cursor whose position to edit.
        :param operation: one of ``"replace"``, ``"insert_before"``,
            ``"insert_after"``, ``"insert_start"``, ``"insert_end"``,
            ``"remove"``. ``"insert_start"`` / ``"insert_end"`` expect the
            cursor to be positioned on a *container* and insert at the
            beginning or end of that container. The member-anchored
            ``"insert_before"`` / ``"insert_after"`` expect the cursor to be
            on an existing member. ``"remove"`` deletes the member at the
            cursor's position.
        :param source: the source-text fragment passed to the backend. For
            replacements this is the bare value expression; for insertions
            it is the key/value pair (mapping containers) or a bare value
            (sequence containers). Ignored for ``"remove"``.
        :return: a tuple ``(before_contents, after_contents)`` letting the
            caller compute a unified-diff summary without re-reading the file.
        :param write_precondition: the condition the write evaluates immediately before it replaces the file
            (pg://serena/edit/version); ``None`` writes unconditionally.
        :raises TypeError: if ``cursor_id`` is not a structural cursor.
        :raises StaleWriteError: when ``write_precondition`` no longer holds; the file is then left as it was.
        :raises ValueError: for unknown operations or when the backend cannot
            service the request (e.g. no backend registered for the file).
        """
        state = self.get_cursor(cursor_id)
        if not isinstance(state, StructuralCursorState):
            raise TypeError(
                f"Cursor '{cursor_id}' is an LSP cursor; apply_container_edit requires a structural cursor",
            )
        valid_ops = {
            "replace",
            "insert_before",
            "insert_after",
            "insert_start",
            "insert_end",
            "remove",
        }
        if operation not in valid_ops:
            raise ValueError(f"unknown container edit operation: {operation!r}")

        # front-load two common op/cursor-position mismatches with a friendlier
        # message than the backend-level guard produces; the backend guards
        # still run for subtler cases this helper cannot detect
        self._validate_container_edit_positioning(state, operation)

        # route to a backend by file extension; no backend -> the cursor is stale
        backend = self._structural_registry.structural_backend_for(state.relative_path)
        if backend is None:
            raise ValueError(
                f"No structural backend registered for '{state.relative_path}'; "
                f"structural cursor '{cursor_id}' cannot dispatch a container edit.",
            )

        # read fresh content so concurrent on-disk edits are picked up on each call
        before_contents = self._project.read_file(state.relative_path)
        tree = backend.parse(before_contents)

        # dispatch to the matching ABC method; each returns a new tree handle
        if operation == "replace":
            new_tree = backend.container_replace_member(tree, state.name_path, source)
        elif operation == "remove":
            new_tree = backend.container_remove_member(tree, state.name_path)
        else:
            # insert_before | insert_after | insert_start | insert_end share
            # the container_insert_member signature; the position suffix maps
            # directly to the backend's position parameter.
            position = operation[len("insert_") :]
            new_tree = backend.container_insert_member(
                tree,
                state.name_path,
                source,
                position=position,
            )

        after_contents = backend.serialize(new_tree)
        # short-circuit writes when the backend round-trip is a no-op; this keeps
        # mtime stable for semantically empty operations and avoids a spurious diff.
        if after_contents != before_contents:
            self._write_file_contents(state.relative_path, after_contents, write_precondition)
        # invalidate the per-file structural cache so re-anchors see fresh node handles
        self._structural_nodes_cache.pop(state.relative_path, None)
        return before_contents, after_contents

    def _write_file_contents(self, relative_path: str, contents: str, write_precondition: WritePrecondition | None = None) -> None:
        """Write ``contents`` to ``relative_path`` using the project's encoding/line-ending.

        Structural edits bypass the LSP buffer (JSON/TOML/YAML have no LSP
        integration at all, and Python structural edits are semantic so the
        LSP will pick them up on the next open). We honor the project's
        configured encoding and newline so the file round-trips cleanly with
        other tools. The write is atomic: contents the encoding cannot
        represent, or a failed write, leave the file as it was.
        """
        abs_path = os.path.join(self._project.project_root, relative_path)
        encoding = self._project.project_config.encoding
        newline = self._project.line_ending.newline_str
        AtomicFileWriter().write_text(abs_path, contents, encoding, newline, write_precondition)

    def reanchor_cursor(
        self,
        cursor_id: str,
        name_path: str | None = None,
        relative_path: str | None = None,
    ) -> AnyCursorState:
        """
        Re-resolve the cursor's current symbol from the language server, after an edit
        potentially changed line numbers or the symbol's name. The cursor remains on the
        same logical symbol; its stored position is refreshed.

        For structural cursors, re-resolution routes through the backend's
        ``walk_nodes`` index after invalidating the per-file cache -- this
        catches the case where a container-member edit has rewritten the
        file on disk and we need the new node handle.

        :param cursor_id: the cursor to re-anchor
        :param name_path: override name path (e.g. after a rename); defaults to the current symbol's name path
        :param relative_path: override file path; defaults to the current cursor location's file
        :return: the updated cursor state (same kind as the stored one)
        """
        state = self.get_cursor(cursor_id)
        if isinstance(state, PlaintextCursorState):
            # plaintext cursors re-read the file on every projection, so there is
            # nothing to re-anchor
            return state
        if isinstance(state, StructuralCursorState):
            return self._reanchor_structural_cursor(state, name_path or state.name_path, relative_path or state.relative_path)

        resolved_name = name_path if name_path is not None else state.current_symbol.get_name_path()
        within_path = relative_path if relative_path is not None else state.current_location.relative_path
        symbol = self._retriever.find_unique(resolved_name, within_relative_path=within_path)
        held = self._held_files.hold(symbol)
        state.current_symbol, state.file_symbols = held.symbol, held.file
        state.current_location = symbol.location
        return state

    def _reanchor_structural_cursor(self, state: StructuralCursorState, name_path: str, relative_path: str) -> StructuralCursorState:
        """
        :param state: the cursor
        :param name_path: the name path of the node it is on from now on
        :param relative_path: the file of that node, whose structure is read anew
        :return: the cursor
        :raises ValueError: if the file has no node of the name path
        """
        self._structural_nodes_cache.pop(relative_path, None)
        resolution = self.resolve_structural_name_path(relative_path, name_path)
        if resolution is None:
            raise ValueError(
                f"Structural cursor '{state.cursor_id}' cannot re-anchor: path '{name_path}' no longer resolves in '{relative_path}'",
            )
        state.relative_path, state.name_path, state.kind = relative_path, resolution.name_path, resolution.kind
        return state

    def format_trail(self, cursor_id: str) -> str:
        """Format the cursor's visited trail as text."""
        state = self.get_cursor(cursor_id)
        if isinstance(state, PlaintextCursorState):
            # a whole-file plaintext cursor never navigates (cursor_move rejects it),
            # so its trail is always empty
            return f"Cursor {cursor_id}: no trail (at starting position)"
        if isinstance(state, StructuralCursorState):
            if not state.trail:
                return f"Cursor {cursor_id}: no trail (at starting position)"
            lines = [f"Cursor {cursor_id} trail ({len(state.trail)} steps):"]
            for i, prior_path in enumerate(state.trail):
                lines.append(f"  {i + 1}. {state.relative_path}:{prior_path}")
            lines.append(f"  -> {state.relative_path}:{state.name_path} (current)")
            return "\n".join(lines)

        if not state.trail:
            return f"Cursor {cursor_id}: no trail (at starting position)"

        lines = [f"Cursor {cursor_id} trail ({len(state.trail)} steps):"]
        for i, entry in enumerate(state.trail):
            loc_str = _format_loc_str(entry.relative_path, entry.line)
            lines.append(f"  {i + 1}. {loc_str}")

        # Current position
        cur = state.current_location
        cur_str = _format_loc_str(cur.relative_path, cur.line)
        lines.append(f"  -> {cur_str} (current)")

        return "\n".join(lines)

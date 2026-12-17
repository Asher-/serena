"""
Unit tests for cursor-based code navigation (CursorManager, CursorState, EdgeType, NeighborSymbol).

These tests mock the LSP layer to test cursor logic in isolation.
"""

import os
import tempfile
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock, patch

import pytest

from serena.cursor import (
    ALL_EDGE_TYPES,
    DEFAULT_EDGE_TYPES,
    CursorManager,
    CursorState,
    EdgeType,
    NeighborSymbol,
    _HeldSymbol,
)
from serena.symbol import LanguageServerSymbol, LanguageServerSymbolLocation, PositionInFile
from solidlsp.ls import SymbolBody
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.ls_types import SymbolKind
from solidlsp.ls_utils import PathUtils

if TYPE_CHECKING:
    from serena.agent import SerenaAgent
    from solidlsp.ls_types import UnifiedSymbolInformation

# ── Cross-platform test root ────────────────────────────────────────────
# Use the real temp directory so that file URIs resolve on all platforms
# (on Windows, /tmp is a UNC path on a different mount than D:).
_TEST_PROJECT_ROOT = os.path.join(tempfile.gettempdir(), "test_project")

# ── Helpers ──────────────────────────────────────────────────────────────


def _make_file_uri(relative_path: str) -> str:
    """Build a file:// URI for a path relative to the test project root."""
    return PathUtils.path_to_uri(os.path.join(_TEST_PROJECT_ROOT, relative_path))


def _make_symbol(
    name: str = "MyClass",
    kind_name: str = "Class",
    rel_path: str | None = "src/module.py",
    line: int | None = 10,
    col: int | None = 0,
    name_path: str | None = None,
    children: list | None = None,
    body: str | None = None,
) -> MagicMock:
    """Create a minimal mock LanguageServerSymbol."""
    sym = MagicMock(spec=LanguageServerSymbol)
    sym.name = name
    sym.symbol_kind_name = kind_name
    sym.symbol_kind = SymbolKind[kind_name]
    sym.symbol_root = {"name": name, "kind": SymbolKind[kind_name], "children": []}
    sym.relative_path = rel_path
    sym.line = line
    sym.column = col
    sym.body = body
    sym.get_name_path.return_value = name_path or name
    sym.location = LanguageServerSymbolLocation(relative_path=rel_path, line=line, column=col)
    sym.iter_children.return_value = iter([_make_symbol(**child) for child in children or []])
    _place_alone(sym)
    return sym


def _place_alone(sym: MagicMock) -> None:
    """Give a mock symbol no body extent, no ancestors and no parent, as the symbolic-projection helpers consult them."""
    # the --- body --- projection numbers each line from the symbol's body-start
    # line; default it to the identifier line so include_body tests get numbers
    sym.get_body_start_position.return_value = PositionInFile(line=sym.line, col=sym.column or 0) if sym.line is not None else None
    sym.body_end_position = None
    sym.iter_ancestors.return_value = iter([])
    sym.get_parent.return_value = None


def _make_project(project_root: str = _TEST_PROJECT_ROOT) -> MagicMock:
    """Create a minimal mock Project."""
    project = MagicMock()
    project.project_root = project_root
    return project


def _make_manager(project_root: str = _TEST_PROJECT_ROOT) -> CursorManager:
    return CursorManager(_make_project(project_root))


# ── EdgeType / NeighborSymbol ────────────────────────────────────────────


class TestEdgeType:
    def test_all_edge_types_contains_all_members(self):
        assert frozenset(EdgeType) == ALL_EDGE_TYPES

    def test_default_edge_types_subset_of_all(self):
        assert DEFAULT_EDGE_TYPES <= ALL_EDGE_TYPES

    def test_edge_type_values(self):
        assert EdgeType.CONTAINS.value == "contains"
        assert EdgeType.REFERENCES.value == "references"
        assert EdgeType.REFERENCED_BY.value == "referenced-by"
        assert EdgeType.CALLS.value == "calls"
        assert EdgeType.CALLED_BY.value == "called-by"
        assert EdgeType.INHERITS.value == "inherits"
        assert EdgeType.INHERITED_BY.value == "inherited-by"

    def test_seven_edge_types(self):
        assert len(EdgeType) == 7


class TestNeighborSymbol:
    def test_location_str_with_path_and_line(self):
        n = NeighborSymbol(name="foo", kind="Function", relative_path="src/a.py", line=9, column=4, edge_type=EdgeType.CONTAINS)
        assert n.location_str == "src/a.py:10"

    def test_location_str_with_path_no_line(self):
        n = NeighborSymbol(name="foo", kind="Module", relative_path="src/a.py", line=None, column=None, edge_type=EdgeType.CONTAINS)
        assert n.location_str == "src/a.py"

    def test_location_str_without_path(self):
        n = NeighborSymbol(name="foo", kind="Function", relative_path=None, line=None, column=None, edge_type=EdgeType.REFERENCES)
        assert n.location_str == "?"

    def test_format_compact_basic(self):
        n = NeighborSymbol(name="bar", kind="Method", relative_path="x.py", line=5, column=0, edge_type=EdgeType.CALLS)
        formatted = n.format_compact()
        assert formatted == "bar :Method@x.py:6:"

    def test_format_compact_no_kind(self):
        n = NeighborSymbol(name="bar", kind="", relative_path="x.py", line=5, column=0, edge_type=EdgeType.REFERENCES)
        formatted = n.format_compact()
        assert formatted == "bar @x.py:6:"

    def test_format_compact_with_detail(self):
        n = NeighborSymbol(
            name="bar", kind="Method", relative_path="x.py", line=5, column=0, edge_type=EdgeType.CALLS, detail="returns int"
        )
        assert n.format_compact() == "bar :Method@x.py:6:  -- returns int"


# ── CursorState ──────────────────────────────────────────────────────────


class TestCursorState:
    def test_initial_state_has_empty_trail(self):
        sym = _make_symbol()
        loc = sym.location
        state = CursorState(cursor_id="c1", current_symbol=sym, current_location=loc)
        assert state.trail == []
        assert state.cursor_id == "c1"
        assert state.active_edge_types == DEFAULT_EDGE_TYPES
        assert state.include_body is False

    def test_record_move_appends_to_trail(self):
        sym1 = _make_symbol(name="A", line=1)
        sym2 = _make_symbol(name="B", line=20)
        state = CursorState(cursor_id="c1", current_symbol=sym1, current_location=sym1.location)

        state.record_move(sym2, sym2.location)

        assert len(state.trail) == 1
        assert state.trail[0].line == 1
        assert state.current_symbol is sym2
        assert state.current_location is sym2.location

    def test_record_multiple_moves_builds_trail(self):
        syms = [_make_symbol(name=f"S{i}", line=i * 10) for i in range(4)]
        state = CursorState(cursor_id="c1", current_symbol=syms[0], current_location=syms[0].location)

        for s in syms[1:]:
            state.record_move(s, s.location)

        assert len(state.trail) == 3
        assert state.current_symbol is syms[3]

    def test_custom_edge_types(self):
        sym = _make_symbol()
        edges = frozenset({EdgeType.CONTAINS, EdgeType.CALLS})
        state = CursorState(cursor_id="c1", current_symbol=sym, current_location=sym.location, active_edge_types=edges)
        assert state.active_edge_types == edges


# ── CursorManager: start / get / list / close ────────────────────────────


class TestCursorManagerLifecycle:
    @patch("serena.cursor.LanguageServerSymbolRetriever")
    def test_start_cursor_auto_id(self, mock_retriever_cls):
        manager = _make_manager()
        sym = _make_symbol()
        mock_retriever_cls.return_value.find_unique.return_value = sym

        cid, state = manager.start_cursor("MyClass")

        assert cid == "c1"
        assert state.cursor_id == "c1"
        assert state.current_symbol is sym
        assert state.trail == []
        mock_retriever_cls.return_value.find_unique.assert_called_once_with("MyClass", within_relative_path=None)

    @patch("serena.cursor.LanguageServerSymbolRetriever")
    def test_start_cursor_explicit_id(self, mock_retriever_cls):
        manager = _make_manager()
        sym = _make_symbol()
        mock_retriever_cls.return_value.find_unique.return_value = sym

        cid, state = manager.start_cursor("MyClass", cursor_id="custom")

        assert cid == "custom"
        assert state.cursor_id == "custom"

    @patch("serena.cursor.LanguageServerSymbolRetriever")
    def test_start_cursor_with_relative_path(self, mock_retriever_cls):
        manager = _make_manager()
        sym = _make_symbol()
        mock_retriever_cls.return_value.find_unique.return_value = sym

        manager.start_cursor("MyClass", relative_path="src/module.py")

        mock_retriever_cls.return_value.find_unique.assert_called_once_with("MyClass", within_relative_path="src/module.py")

    @patch("serena.cursor.LanguageServerSymbolRetriever")
    def test_auto_id_increments(self, mock_retriever_cls):
        manager = _make_manager()
        sym = _make_symbol()
        mock_retriever_cls.return_value.find_unique.return_value = sym

        cid1, _ = manager.start_cursor("A")
        cid2, _ = manager.start_cursor("B")
        cid3, _ = manager.start_cursor("C")

        assert cid1 == "c1"
        assert cid2 == "c2"
        assert cid3 == "c3"

    @patch("serena.cursor.LanguageServerSymbolRetriever")
    def test_get_cursor_success(self, mock_retriever_cls):
        manager = _make_manager()
        sym = _make_symbol()
        mock_retriever_cls.return_value.find_unique.return_value = sym

        cid, _ = manager.start_cursor("MyClass")
        state = manager.get_cursor(cid)

        assert state.cursor_id == cid

    def test_get_cursor_nonexistent_raises(self):
        manager = _make_manager()
        with pytest.raises(ValueError, match="No cursor with id"):
            manager.get_cursor("nonexistent")

    @patch("serena.cursor.LanguageServerSymbolRetriever")
    def test_list_cursors(self, mock_retriever_cls):
        manager = _make_manager()
        sym = _make_symbol()
        mock_retriever_cls.return_value.find_unique.return_value = sym

        assert manager.list_cursors() == []

        manager.start_cursor("A")
        manager.start_cursor("B")

        assert sorted(manager.list_cursors()) == ["c1", "c2"]

    @patch("serena.cursor.LanguageServerSymbolRetriever")
    def test_close_cursor(self, mock_retriever_cls):
        manager = _make_manager()
        sym = _make_symbol()
        mock_retriever_cls.return_value.find_unique.return_value = sym

        cid, _ = manager.start_cursor("A")
        assert cid in manager.list_cursors()

        manager.close_cursor(cid)
        assert cid not in manager.list_cursors()

    def test_close_nonexistent_cursor_is_noop(self):
        manager = _make_manager()
        manager.close_cursor("nope")  # should not raise


# ── CursorManager: move ──────────────────────────────────────────────────


class TestCursorManagerMove:
    @patch("serena.cursor.LanguageServerSymbolRetriever")
    def test_move_cursor_to_neighbor(self, mock_retriever_cls):
        """Move cursor to a symbol by name, falling back to global lookup when not in neighbors."""
        manager = _make_manager()

        sym_a = _make_symbol(name="ClassA", line=10)
        sym_b = _make_symbol(name="method_b", line=20)
        mock_retriever = mock_retriever_cls.return_value
        mock_retriever.find_unique.return_value = sym_a

        cid, _ = manager.start_cursor("ClassA")

        # Now set up for move: find_unique returns sym_b for the fallback path
        mock_retriever.find_unique.return_value = sym_b

        state = manager.move_cursor(cid, "method_b")

        assert state.current_symbol is sym_b
        assert len(state.trail) == 1
        assert state.trail[0].line == 10  # original position

    @patch("serena.cursor.LanguageServerSymbolRetriever")
    def test_move_cursor_records_trail(self, mock_retriever_cls):
        """Each move appends the previous location to trail."""
        manager = _make_manager()
        mock_retriever = mock_retriever_cls.return_value

        syms = [_make_symbol(name=f"S{i}", line=i * 10) for i in range(4)]
        mock_retriever.find_unique.side_effect = syms

        cid, _ = manager.start_cursor("S0")
        manager.move_cursor(cid, "S1")
        manager.move_cursor(cid, "S2")
        manager.move_cursor(cid, "S3")

        state = manager.get_cursor(cid)
        assert len(state.trail) == 3
        assert state.current_symbol is syms[3]


# ── CursorManager: resolve_neighbors (mocked LSP) ───────────────────────


class TestResolveNeighbors:
    def _setup_manager_with_cursor(self, mock_retriever_cls, sym=None, children=None):
        """Helper that creates a manager, starts a cursor, and returns (manager, cursor_id, mock_ls)."""
        manager = _make_manager()
        if sym is None:
            child_specs = children or []
            sym = _make_symbol(name="MyClass", line=10, col=0, children=child_specs)
        mock_retriever = mock_retriever_cls.return_value
        mock_retriever.find_unique.return_value = sym

        mock_ls = MagicMock()
        mock_retriever.get_language_server.return_value = mock_ls

        # Default: all LSP methods return empty
        mock_ls.request_definition.return_value = []
        mock_ls.request_referencing_symbols.return_value = []
        mock_ls.request_call_hierarchy_outgoing.return_value = []
        mock_ls.request_call_hierarchy_incoming.return_value = []
        mock_ls.request_type_hierarchy_supertypes.return_value = []
        mock_ls.request_type_hierarchy_subtypes.return_value = []

        cid, _ = manager.start_cursor("MyClass", edge_types=ALL_EDGE_TYPES)
        return manager, cid, mock_ls
    @patch("serena.cursor.LanguageServerSymbolRetriever")
    def test_contains_edge_resolves_children(self, mock_retriever_cls):
        children = [
            {"name": "method_a", "kind_name": "Method", "line": 12, "col": 4},
            {"name": "method_b", "kind_name": "Method", "line": 20, "col": 4},
        ]
        manager, cid, _ = self._setup_manager_with_cursor(mock_retriever_cls, children=children)

        neighbors = manager.resolve_neighbors(cid)
        contains_neighbors = [n for n in neighbors if n.edge_type == EdgeType.CONTAINS]

        assert len(contains_neighbors) == 2
        names = {n.name for n in contains_neighbors}
        assert names == {"method_a", "method_b"}

    @patch("serena.cursor.LanguageServerSymbolRetriever")
    def test_references_edge(self, mock_retriever_cls):
        manager, cid, mock_ls = self._setup_manager_with_cursor(mock_retriever_cls)

        mock_ls.request_definition.return_value = [
            {
                "relativePath": "src/other.py",
                "range": {"start": {"line": 5, "character": 0}, "end": {"line": 5, "character": 10}},
            }
        ]
        # Stub _symbol_name_at to return a name
        manager._symbol_name_at = MagicMock(return_value="OtherClass")

        neighbors = manager.resolve_neighbors(cid)
        ref_neighbors = [n for n in neighbors if n.edge_type == EdgeType.REFERENCES]

        assert len(ref_neighbors) == 1
        assert ref_neighbors[0].name == "OtherClass"
        assert ref_neighbors[0].relative_path == "src/other.py"

    @patch("serena.cursor.LanguageServerSymbolRetriever")
    def test_referenced_by_edge(self, mock_retriever_cls):
        manager, cid, mock_ls = self._setup_manager_with_cursor(mock_retriever_cls)

        ref_mock = MagicMock()
        ref_mock.symbol = {
            "name": "caller_func",
            "kind": 12,  # SymbolKind.Function
            "location": {"relativePath": "src/caller.py"},
            "selectionRange": {"start": {"line": 30, "character": 4}},
        }
        mock_ls.request_referencing_symbols.return_value = [ref_mock]

        neighbors = manager.resolve_neighbors(cid)
        refby = [n for n in neighbors if n.edge_type == EdgeType.REFERENCED_BY]

        assert len(refby) == 1
        assert refby[0].name == "caller_func"

    @patch("serena.cursor.LanguageServerSymbolRetriever")
    def test_calls_edge(self, mock_retriever_cls):
        manager, cid, mock_ls = self._setup_manager_with_cursor(mock_retriever_cls)

        mock_ls.request_call_hierarchy_outgoing.return_value = [
            {
                "to": {
                    "name": "helper",
                    "kind": 12,
                    "uri": _make_file_uri("src/utils.py"),
                    "selectionRange": {"start": {"line": 5, "character": 0}},
                    "range": {"start": {"line": 5, "character": 0}, "end": {"line": 10, "character": 0}},
                }
            }
        ]

        neighbors = manager.resolve_neighbors(cid)
        calls = [n for n in neighbors if n.edge_type == EdgeType.CALLS]

        assert len(calls) == 1
        assert calls[0].name == "helper"

    @patch("serena.cursor.LanguageServerSymbolRetriever")
    def test_called_by_edge(self, mock_retriever_cls):
        manager, cid, mock_ls = self._setup_manager_with_cursor(mock_retriever_cls)

        mock_ls.request_call_hierarchy_incoming.return_value = [
            {
                "from": {
                    "name": "main",
                    "kind": 12,
                    "uri": _make_file_uri("src/main.py"),
                    "selectionRange": {"start": {"line": 1, "character": 0}},
                    "range": {"start": {"line": 1, "character": 0}, "end": {"line": 20, "character": 0}},
                }
            }
        ]

        neighbors = manager.resolve_neighbors(cid)
        called_by = [n for n in neighbors if n.edge_type == EdgeType.CALLED_BY]

        assert len(called_by) == 1
        assert called_by[0].name == "main"

    @patch("serena.cursor.LanguageServerSymbolRetriever")
    def test_inherits_edge(self, mock_retriever_cls):
        manager, cid, mock_ls = self._setup_manager_with_cursor(mock_retriever_cls)

        mock_ls.request_type_hierarchy_supertypes.return_value = [
            {
                "name": "BaseClass",
                "kind": 5,
                "uri": _make_file_uri("src/base.py"),
                "selectionRange": {"start": {"line": 3, "character": 0}},
                "range": {"start": {"line": 3, "character": 0}, "end": {"line": 30, "character": 0}},
            }
        ]

        neighbors = manager.resolve_neighbors(cid)
        inherits = [n for n in neighbors if n.edge_type == EdgeType.INHERITS]

        assert len(inherits) == 1
        assert inherits[0].name == "BaseClass"

    @patch("serena.cursor.LanguageServerSymbolRetriever")
    def test_inherited_by_edge(self, mock_retriever_cls):
        manager, cid, mock_ls = self._setup_manager_with_cursor(mock_retriever_cls)

        mock_ls.request_type_hierarchy_subtypes.return_value = [
            {
                "name": "ChildClass",
                "kind": 5,
                "uri": _make_file_uri("src/child.py"),
                "selectionRange": {"start": {"line": 1, "character": 0}},
                "range": {"start": {"line": 1, "character": 0}, "end": {"line": 15, "character": 0}},
            }
        ]

        neighbors = manager.resolve_neighbors(cid)
        inherited_by = [n for n in neighbors if n.edge_type == EdgeType.INHERITED_BY]

        assert len(inherited_by) == 1
        assert inherited_by[0].name == "ChildClass"

    @patch("serena.cursor.LanguageServerSymbolRetriever")
    def test_edge_type_filtering(self, mock_retriever_cls):
        """Only active edge types are resolved."""
        children = [{"name": "child", "kind_name": "Method", "line": 12, "col": 4}]
        manager, cid, mock_ls = self._setup_manager_with_cursor(mock_retriever_cls, children=children)

        mock_ls.request_call_hierarchy_outgoing.return_value = [
            {
                "to": {
                    "name": "helper",
                    "kind": 12,
                    "uri": _make_file_uri("src/utils.py"),
                    "selectionRange": {"start": {"line": 5, "character": 0}},
                    "range": {"start": {"line": 5, "character": 0}, "end": {"line": 10, "character": 0}},
                }
            }
        ]

        # Restrict to only CALLS
        state = manager.get_cursor(cid)
        state.active_edge_types = frozenset({EdgeType.CALLS})

        neighbors = manager.resolve_neighbors(cid)
        assert all(n.edge_type == EdgeType.CALLS for n in neighbors)
        assert len(neighbors) == 1
        # Contains should NOT appear despite having children
        assert not any(n.edge_type == EdgeType.CONTAINS for n in neighbors)

    @patch("serena.cursor.LanguageServerSymbolRetriever")
    def test_lsp_error_is_swallowed(self, mock_retriever_cls):
        """LSP errors for individual edge types are caught; other edges still resolve."""
        children = [{"name": "child", "kind_name": "Method", "line": 12, "col": 4}]
        manager, cid, mock_ls = self._setup_manager_with_cursor(mock_retriever_cls, children=children)

        mock_ls.request_definition.side_effect = SolidLSPException("LSP error")
        mock_ls.request_referencing_symbols.side_effect = SolidLSPException("LSP error")

        # Should still get contains neighbors despite reference errors
        neighbors = manager.resolve_neighbors(cid)
        assert any(n.edge_type == EdgeType.CONTAINS for n in neighbors)

    @patch("serena.cursor.LanguageServerSymbolRetriever")
    def test_incomplete_location_returns_empty(self, mock_retriever_cls):
        """Cursor with None location fields returns no neighbors."""
        manager = _make_manager()
        sym = _make_symbol(name="Orphan", rel_path=None, line=None, col=None)
        # Override the location to have None fields
        sym.location = LanguageServerSymbolLocation(relative_path=None, line=None, column=None)
        mock_retriever_cls.return_value.find_unique.return_value = sym

        cid, _ = manager.start_cursor("Orphan")
        neighbors = manager.resolve_neighbors(cid)
        assert neighbors == []


# ── CursorManager: format_cursor_view / format_trail ─────────────────────


class TestFormatting:
    @patch("serena.cursor.LanguageServerSymbolRetriever")

    def test_format_cursor_view_anchor(self, mock_retriever_cls):
        manager = _make_manager()
        sym = _make_symbol(name="MyClass", kind_name="Class", rel_path="src/m.py", line=10, name_path="MyClass")
        mock_retriever = mock_retriever_cls.return_value
        mock_retriever.find_unique.return_value = sym
        mock_retriever.get_language_server.return_value = MagicMock(
            request_definition=MagicMock(return_value=[]),
            request_referencing_symbols=MagicMock(return_value=[]),
            request_call_hierarchy_outgoing=MagicMock(return_value=[]),
            request_call_hierarchy_incoming=MagicMock(return_value=[]),
            request_type_hierarchy_supertypes=MagicMock(return_value=[]),
            request_type_hierarchy_subtypes=MagicMock(return_value=[]),
        )

        cid, _ = manager.start_cursor("MyClass")
        # the chain block is opt-in (default off); ask for it before asserting
        # the chain frame ends with the file path
        manager.get_cursor(cid).include_chain = True
        view = manager.format_cursor_view(cid)

        # anchor combines name, kind, and location into a parseable handle
        assert "@ MyClass :Class@src/m.py:11" in view
        # cursor metadata is no longer rendered into the view itself
        assert f"cursor: {cid}" not in view
        assert "trail: 0 steps" not in view
        # the chain frame ends with the file path
        assert "<- src/m.py" in view

    @patch("serena.cursor.LanguageServerSymbolRetriever")
    def test_format_trail_empty(self, mock_retriever_cls):
        manager = _make_manager()
        sym = _make_symbol()
        mock_retriever_cls.return_value.find_unique.return_value = sym

        cid, _ = manager.start_cursor("MyClass")
        trail = manager.format_trail(cid)

        assert "no trail" in trail

    @patch("serena.cursor.LanguageServerSymbolRetriever")
    def test_format_trail_with_moves(self, mock_retriever_cls):
        manager = _make_manager()
        mock_retriever = mock_retriever_cls.return_value

        sym_a = _make_symbol(name="A", rel_path="a.py", line=5)
        sym_b = _make_symbol(name="B", rel_path="b.py", line=15)
        mock_retriever.find_unique.side_effect = [sym_a, sym_b]

        cid, _ = manager.start_cursor("A")
        manager.move_cursor(cid, "B")

        trail = manager.format_trail(cid)
        assert "1 steps" in trail
        assert "a.py:6" in trail
        assert "b.py:16" in trail  # current position
        assert "(current)" in trail

    @patch("serena.cursor.LanguageServerSymbolRetriever")
    def test_format_cursor_view_with_body(self, mock_retriever_cls):
        manager = _make_manager()
        sym = _make_symbol(name="func", kind_name="Function", line=10, body="def func(): pass")
        mock_retriever = mock_retriever_cls.return_value
        mock_retriever.find_unique.return_value = sym
        mock_retriever.get_language_server.return_value = MagicMock(
            request_definition=MagicMock(return_value=[]),
            request_referencing_symbols=MagicMock(return_value=[]),
            request_call_hierarchy_outgoing=MagicMock(return_value=[]),
            request_call_hierarchy_incoming=MagicMock(return_value=[]),
            request_type_hierarchy_supertypes=MagicMock(return_value=[]),
            request_type_hierarchy_subtypes=MagicMock(return_value=[]),
        )

        cid, _ = manager.start_cursor("func")
        state = manager.get_cursor(cid)
        state.include_body = True
        view = manager.format_cursor_view(cid)

        assert "--- body ---" in view
        # body lines are numbered 1-based from the symbol's body-start line (0-based 10 -> displayed 11)
        assert "11: def func(): pass" in view

    @patch("serena.cursor.LanguageServerSymbolRetriever")
    def test_format_cursor_view_body_lines_numbered_from_body_start(self, mock_retriever_cls):
        """Regression for bug://serena/cursor-edit-non-symbol-regions-need-line-numbers.

        The --- body --- projection must prefix every line with its 1-based file
        line number (``cat -n`` equivalent, counting from the symbol's body-start
        line) so a non-symbol region (e.g. a switch ``case``) can be anchored for
        cursor_replace_range without hand-counting from the anchor range.
        """
        manager = _make_manager()
        # a Go file -> identity extent strategy, so the body is symbol.body sliced
        # from its LSP range start (0-based line 92); five lines displayed 1-based 93..97
        body = "func handler() {\n\tswitch x {\n\tcase 1:\n\t}\n}"
        sym = _make_symbol(name="handler", kind_name="Function", rel_path="src/handler.go", line=92, body=body)
        mock_retriever = mock_retriever_cls.return_value
        mock_retriever.find_unique.return_value = sym
        mock_retriever.get_language_server.return_value = MagicMock(
            request_definition=MagicMock(return_value=[]),
            request_referencing_symbols=MagicMock(return_value=[]),
            request_call_hierarchy_outgoing=MagicMock(return_value=[]),
            request_call_hierarchy_incoming=MagicMock(return_value=[]),
            request_type_hierarchy_supertypes=MagicMock(return_value=[]),
            request_type_hierarchy_subtypes=MagicMock(return_value=[]),
        )

        cid, _ = manager.start_cursor("handler")
        manager.get_cursor(cid).include_body = True
        view = manager.format_cursor_view(cid)

        assert "93: func handler() {" in view
        assert "94: \tswitch x {" in view
        assert "95: \tcase 1:" in view
        assert "97: }" in view

    def test_number_body_lines(self):
        """``_number_body_lines`` prefixes each line with its 1-based file line
        number; with no known start line it returns the text unchanged."""
        manager = _make_manager()
        assert manager._number_body_lines("a\nb\nc", 5) == ["6: a", "7: b", "8: c"]
        # unknown body-start line -> preserve the raw text rather than fabricate numbers
        assert manager._number_body_lines("a\nb", None) == ["a\nb"]

    @patch("serena.cursor.LanguageServerSymbolRetriever")
    def test_format_cursor_view_no_neighbors_silent(self, mock_retriever_cls):
        """When no neighbors are found, the projection omits edge blocks silently.

        The legacy ``(no neighbors found ...)`` filler was dropped along with
        the trailing ``Use cursor_move ...`` footer to keep the projection
        compact -- callers infer absence from the missing block.
        """
        manager = _make_manager()
        sym = _make_symbol(name="Leaf", children=[])
        mock_retriever = mock_retriever_cls.return_value
        mock_retriever.find_unique.return_value = sym
        mock_retriever.get_language_server.return_value = MagicMock(
            request_definition=MagicMock(return_value=[]),
            request_referencing_symbols=MagicMock(return_value=[]),
            request_call_hierarchy_outgoing=MagicMock(return_value=[]),
            request_call_hierarchy_incoming=MagicMock(return_value=[]),
            request_type_hierarchy_supertypes=MagicMock(return_value=[]),
            request_type_hierarchy_subtypes=MagicMock(return_value=[]),
        )

        cid, _ = manager.start_cursor("Leaf", edge_types=ALL_EDGE_TYPES)
        view = manager.format_cursor_view(cid)

        # absence of edge blocks is the signal -- no filler text
        assert "no neighbors found" not in view
        assert "no edges configured" not in view
        # the anchor still appears
        assert "@ Leaf :Class" in view



# ── CursorManager: opt-in projection toggles ─────────────────────────────


class TestProjectionToggles:
    """Verify that include_chain / include_trail / include_siblings / include_gist
    each independently gate their corresponding projection layer.

    The default is terse: a fresh cursor projects only its anchor (plus any
    edge blocks the active edge set produces). Each layer renders only
    when its toggle is on.
    """

    @patch("serena.cursor.LanguageServerSymbolRetriever")
    def test_default_renders_only_anchor(self, mock_retriever_cls):
        """A fresh cursor with no toggles set renders just the anchor + (empty) edge set."""
        manager = _make_manager()
        sym = _make_symbol(name="MyClass", kind_name="Class", rel_path="src/m.py", line=10)
        mock_retriever_cls.return_value.find_unique.return_value = sym

        cid, _ = manager.start_cursor("MyClass")
        view = manager.format_cursor_view(cid)

        # only the anchor line; no chain / trail / siblings / gist sections
        assert view.startswith("@ MyClass :Class@src/m.py:")
        assert "<-" not in view  # no chain frame
        assert "trail" not in view  # no trail header
        assert "siblings" not in view  # no siblings section
        assert "gist" not in view  # no gist section

    @patch("serena.cursor.LanguageServerSymbolRetriever")
    def test_include_chain_renders_chain(self, mock_retriever_cls):
        """include_chain=True restores the ascending containment chain."""
        manager = _make_manager()
        sym = _make_symbol(name="MyClass", kind_name="Class", rel_path="src/m.py", line=10)
        mock_retriever_cls.return_value.find_unique.return_value = sym

        cid, _ = manager.start_cursor("MyClass")
        manager.get_cursor(cid).include_chain = True
        view = manager.format_cursor_view(cid)

        # chain block ends with the file frame
        assert "<- src/m.py" in view

    @patch("serena.cursor.LanguageServerSymbolRetriever")
    def test_include_trail_renders_trail_after_move(self, mock_retriever_cls):
        """include_trail=True surfaces the prior-hop block once a move has happened."""
        manager = _make_manager()
        sym_a = _make_symbol(name="A", rel_path="a.py", line=5)
        sym_b = _make_symbol(name="B", rel_path="b.py", line=15)
        mock_retriever_cls.return_value.find_unique.side_effect = [sym_a, sym_b]

        cid, _ = manager.start_cursor("A")
        manager.move_cursor(cid, "B")
        manager.get_cursor(cid).include_trail = True
        view = manager.format_cursor_view(cid)

        # trail header + prior hop (A) + current marker
        assert "trail" in view
        assert "<- here" in view

    @patch("serena.cursor.LanguageServerSymbolRetriever")
    def test_include_siblings_renders_siblings(self, mock_retriever_cls):
        """include_siblings=True surfaces peer names alongside the current symbol."""
        manager = _make_manager()
        # parent with two children; the cursor sits on the first
        peer = _make_symbol(name="peer_method", line=20)
        target = _make_symbol(name="self_method", line=10)
        parent = MagicMock(spec=LanguageServerSymbol)
        parent.iter_children.return_value = iter([target, peer])
        target.get_parent.return_value = parent
        mock_retriever_cls.return_value.find_unique.return_value = target

        cid, _ = manager.start_cursor("self_method")
        manager.get_cursor(cid).include_siblings = True
        view = manager.format_cursor_view(cid)

        assert "siblings" in view
        assert "peer_method" in view

    @patch("serena.cursor.LanguageServerSymbolRetriever")
    def test_include_gist_renders_gist(self, mock_retriever_cls):
        """include_gist=True surfaces a one-line extract of the symbol body."""
        manager = _make_manager()
        sym = _make_symbol(name="func", kind_name="Function", line=10, body="def func():\n    return 'something'")
        mock_retriever_cls.return_value.find_unique.return_value = sym

        cid, _ = manager.start_cursor("func")
        manager.get_cursor(cid).include_gist = True
        view = manager.format_cursor_view(cid)

        assert "gist" in view

    @patch("serena.cursor.LanguageServerSymbolRetriever")
    def test_toggles_are_independent(self, mock_retriever_cls):
        """Turning on one toggle does not implicitly turn on others."""
        manager = _make_manager()
        sym = _make_symbol(name="MyClass", kind_name="Class", rel_path="src/m.py", line=10, body="class MyClass: pass")
        mock_retriever_cls.return_value.find_unique.return_value = sym

        cid, _ = manager.start_cursor("MyClass")
        # only chain on -- gist must stay off
        manager.get_cursor(cid).include_chain = True
        view = manager.format_cursor_view(cid)

        assert "<- src/m.py" in view  # chain present
        assert "gist" not in view  # gist absent



# ── CursorManager: per-edge LSP timing instrumentation ──────────────────


class TestResolveNeighborsTiming:
    """Verify that ``resolve_neighbors`` emits per-edge wall-clock telemetry.

    The instrumentation lets developers diagnose which LSP edges dominate
    cost on a given project (SourceKit-LSP REFERENCES / INHERITS can be
    multi-minutes per symbol on large indexed projects). Each edge logs
    its elapsed wall-clock + neighbor count at INFO level under the
    ``cursor.lsp_timing`` channel; a final summary line lists the total
    plus a per-edge breakdown.
    """

    @patch("serena.cursor.LanguageServerSymbolRetriever")
    def test_per_edge_timing_emitted_under_cursor_lsp_timing(self, mock_retriever_cls, caplog):
        """Each active edge type emits an info-level timing record under cursor.lsp_timing."""
        manager = _make_manager()
        sym = _make_symbol(name="MyClass", kind_name="Class", rel_path="src/m.py", line=10, col=0)
        mock_retriever = mock_retriever_cls.return_value
        mock_retriever.find_unique.return_value = sym
        mock_retriever.get_language_server.return_value = MagicMock(
            request_definition=MagicMock(return_value=[]),
            request_referencing_symbols=MagicMock(return_value=[]),
            request_call_hierarchy_outgoing=MagicMock(return_value=[]),
            request_call_hierarchy_incoming=MagicMock(return_value=[]),
            request_type_hierarchy_supertypes=MagicMock(return_value=[]),
            request_type_hierarchy_subtypes=MagicMock(return_value=[]),
        )

        cid, _ = manager.start_cursor("MyClass", edge_types=frozenset({EdgeType.CONTAINS, EdgeType.REFERENCES}))
        with caplog.at_level("INFO", logger="cursor.lsp_timing"):
            manager.resolve_neighbors(cid)

        records = [r for r in caplog.records if r.name == "cursor.lsp_timing"]
        # at minimum: one record per active edge + a final summary
        assert len(records) >= 3
        edge_lines = [r.getMessage() for r in records if "edge=" in r.getMessage()]
        # the two opted-in edges must each be timed
        assert any("edge=contains" in m for m in edge_lines)
        assert any("edge=references" in m for m in edge_lines)
        # an edge we did not opt into must NOT be timed (gating respected)
        assert not any("edge=inherits" in m for m in edge_lines)

    @patch("serena.cursor.LanguageServerSymbolRetriever")
    def test_timing_summary_lists_total_and_breakdown(self, mock_retriever_cls, caplog):
        """The final summary line includes a total_ms field and a per-edge breakdown."""
        manager = _make_manager()
        sym = _make_symbol(name="MyClass", kind_name="Class", rel_path="src/m.py", line=10, col=0)
        mock_retriever = mock_retriever_cls.return_value
        mock_retriever.find_unique.return_value = sym
        mock_retriever.get_language_server.return_value = MagicMock(
            request_definition=MagicMock(return_value=[]),
            request_referencing_symbols=MagicMock(return_value=[]),
            request_call_hierarchy_outgoing=MagicMock(return_value=[]),
            request_call_hierarchy_incoming=MagicMock(return_value=[]),
            request_type_hierarchy_supertypes=MagicMock(return_value=[]),
            request_type_hierarchy_subtypes=MagicMock(return_value=[]),
        )

        cid, _ = manager.start_cursor("MyClass", edge_types=frozenset({EdgeType.CONTAINS}))
        with caplog.at_level("INFO", logger="cursor.lsp_timing"):
            manager.resolve_neighbors(cid)

        # find the summary line
        summary = next(
            (r.getMessage() for r in caplog.records if "resolve_neighbors total_ms=" in r.getMessage()),
            None,
        )
        assert summary is not None, [r.getMessage() for r in caplog.records]
        assert "total_ms=" in summary
        assert "contains=" in summary  # per-edge breakdown contains the active edge

    @patch("serena.cursor.LanguageServerSymbolRetriever")
    def test_no_summary_when_no_active_edges(self, mock_retriever_cls, caplog):
        """A cursor with no active edges emits no summary line (and no per-edge records)."""
        manager = _make_manager()
        sym = _make_symbol(name="MyClass", kind_name="Class", rel_path="src/m.py", line=10, col=0)
        mock_retriever_cls.return_value.find_unique.return_value = sym

        cid, _ = manager.start_cursor("MyClass")  # default: no edges
        with caplog.at_level("INFO", logger="cursor.lsp_timing"):
            manager.resolve_neighbors(cid)

        timing_records = [r for r in caplog.records if r.name == "cursor.lsp_timing"]
        assert timing_records == []

# ── CursorManager: find_symbols / register_cursor_at_symbol / reanchor_cursor ──


class TestFindAndAnchor:
    @patch("serena.cursor.LanguageServerSymbolRetriever")
    def test_find_symbols_delegates_to_retriever(self, mock_retriever_cls):
        manager = _make_manager()
        syms = [_make_symbol(name="A"), _make_symbol(name="B")]
        mock_retriever_cls.return_value.find.return_value = syms

        results = manager.find_symbols("A", relative_path="src/x.py", substring_matching=True)

        assert results == syms
        mock_retriever_cls.return_value.find.assert_called_once()
        kwargs = mock_retriever_cls.return_value.find.call_args.kwargs
        assert kwargs["within_relative_path"] == "src/x.py"
        assert kwargs["substring_matching"] is True

    @patch("serena.cursor.LanguageServerSymbolRetriever")
    def test_register_cursor_at_symbol_auto_id(self, mock_retriever_cls):
        manager = _make_manager()
        sym = _make_symbol(name="Target", line=3)

        cid, state = manager.register_cursor_at_symbol(sym)

        assert cid == "c1"
        assert state.cursor_id == "c1"
        assert state.current_symbol is sym
        assert state.trail == []

    @patch("serena.cursor.LanguageServerSymbolRetriever")
    def test_register_cursor_at_symbol_duplicate_id_raises(self, mock_retriever_cls):
        manager = _make_manager()
        sym = _make_symbol()
        manager.register_cursor_at_symbol(sym, cursor_id="dup")
        with pytest.raises(ValueError, match="already exists"):
            manager.register_cursor_at_symbol(sym, cursor_id="dup")

    @patch("serena.cursor.LanguageServerSymbolRetriever")
    def test_reanchor_cursor_refreshes_position(self, mock_retriever_cls):
        """reanchor_cursor re-resolves the cursor's symbol via the retriever."""
        manager = _make_manager()
        orig_sym = _make_symbol(name="Target", line=10, name_path="Module/Target")
        new_sym = _make_symbol(name="Target", line=15, name_path="Module/Target")
        mock_retriever_cls.return_value.find_unique.return_value = orig_sym

        cid, _ = manager.start_cursor("Module/Target")

        # After an edit, the symbol moved to line 15
        mock_retriever_cls.return_value.find_unique.return_value = new_sym
        state = manager.reanchor_cursor(cid)

        assert state.current_symbol is new_sym
        assert state.current_location.line == 15

    @patch("serena.cursor.LanguageServerSymbolRetriever")
    def test_reanchor_cursor_with_new_name(self, mock_retriever_cls):
        """reanchor_cursor can look up a renamed symbol."""
        manager = _make_manager()
        orig_sym = _make_symbol(name="old_name", line=10)
        renamed_sym = _make_symbol(name="new_name", line=10, name_path="new_name")
        mock_retriever_cls.return_value.find_unique.return_value = orig_sym

        cid, _ = manager.start_cursor("old_name")

        mock_retriever_cls.return_value.find_unique.return_value = renamed_sym
        state = manager.reanchor_cursor(cid, name_path="new_name")

        assert state.current_symbol is renamed_sym
        # Verify the retriever was called with the new name
        assert mock_retriever_cls.return_value.find_unique.call_args.args == ("new_name",)

    @patch("serena.cursor.LanguageServerSymbolRetriever")
    def test_start_cursor_without_a_file_reraises_the_missed_lookup_and_holds_nothing(self, mock_retriever_cls):
        """start_cursor with no relative path has no structural backend to fall to, so the lookup's error is raised."""
        manager = _make_manager()
        mock_retriever_cls.return_value.find_unique.side_effect = ValueError("no symbol named Missing")

        with pytest.raises(ValueError, match="no symbol named Missing"):
            manager.start_cursor("Missing")

        assert manager.list_cursors() == []


# ── CursorFindTool: include_body on the unique-match path ─────────────────


class TestCursorFindIncludeBody:
    """``cursor_find`` must honor ``include_body`` on the unique-match path.

    Regression for ``bug://serena/cursor-find-include-body-ignored-on-unique-match``:
    a unique match started a cursor whose ``include_body`` defaulted to ``False``,
    so the documented flag was silently dropped and only the anchor was returned.
    """

    def _make_tool_with_unique_match(self, sym):
        from serena.cursor import CursorState
        from serena.tools.cursor_tools import CursorFindTool

        # bypass Tool.__init__ (needs a full Agent); inject just what apply() touches
        tool = object.__new__(CursorFindTool)
        manager = MagicMock()
        manager.find_symbols.return_value = [sym]
        state = CursorState(cursor_id="c1", current_symbol=sym, current_location=sym.location)
        manager.register_cursor_at_symbol.return_value = ("c1", state)
        manager.format_cursor_view.return_value = "view"
        agent = MagicMock()
        agent.get_cursor_manager.return_value = manager
        tool.agent = agent
        return tool, state

    def test_include_body_true_sets_state_include_body(self):
        sym = _make_symbol(name="Foo")
        tool, state = self._make_tool_with_unique_match(sym)
        tool.apply(name_path_pattern="Foo", because="x", include_body=True, relative_path="src")
        assert state.include_body is True

    def test_include_body_false_leaves_state_default(self):
        sym = _make_symbol(name="Foo")
        tool, state = self._make_tool_with_unique_match(sym)
        tool.apply(name_path_pattern="Foo", because="x", include_body=False, relative_path="src")
        assert state.include_body is False


@pytest.mark.python
def test_a_find_that_reaches_the_tool_deadline_returns_the_matches_found_so_far_and_says_so(
    python_serena_agent: "SerenaAgent", monkeypatch: pytest.MonkeyPatch
) -> None:
    from serena.tools.cursor_tools import CursorFindTool

    # a tool timeout of 5 s puts the call's search deadline, 5 s before it, at the call's start: the walk stops at once
    monkeypatch.setattr(python_serena_agent.serena_config, "tool_timeout", 5)
    out = python_serena_agent.get_tool(CursorFindTool).apply_ex(name_path_pattern="UserService", because="x", relative_path="test_repo")

    assert "The search stopped at its deadline of 0 s; these are the matches found before it." in out
    assert "Narrow it with relative_path to search the rest, or search the whole project with cursor_find and detach=true." in out
    assert "No symbols found matching 'UserService'." in out
    assert "started cursor" not in out


@pytest.mark.python
@pytest.mark.parametrize("tool_timeout", [3600, None])
def test_a_find_within_a_call_stops_at_the_cap_of_its_deadline_whatever_the_tool_timeout(
    python_serena_agent: "SerenaAgent", monkeypatch: pytest.MonkeyPatch, tool_timeout: float | None
) -> None:
    from serena.tools import tools_base
    from serena.tools.cursor_tools import CursorFindTool

    # a cap of 0 s stops the walk at once, though the tool timeout leaves an hour or there is none
    monkeypatch.setattr(python_serena_agent.serena_config, "tool_timeout", tool_timeout)
    monkeypatch.setattr(tools_base, "SEARCH_DEADLINE_CAP", 0)
    out = python_serena_agent.get_tool(CursorFindTool).apply_ex(name_path_pattern="UserService", because="x", relative_path="test_repo")

    assert "The search stopped at its deadline of 0 s; these are the matches found before it." in out
    assert "No symbols found matching 'UserService'." in out


def test_a_failed_find_job_messages_its_error() -> None:
    from serena.tools.cursor_tools import CursorFindJob

    notify = MagicMock(return_value="the-message")
    job = CursorFindJob(MagicMock(side_effect=ZeroDivisionError("division by zero")), lambda: 1, lambda symbols: "", notify)

    job.run()

    assert job.phase == "failed"
    assert "\nerror: ZeroDivisionError: division by zero" in job.status()
    notify.assert_called_once_with(job.status(), job.uri)


def test_a_find_job_cancelled_before_its_search_fails_ends_cancelled() -> None:
    from serena.tools.cursor_tools import CursorFindJob

    notify = MagicMock(return_value="the-message")
    job = CursorFindJob(MagicMock(side_effect=ZeroDivisionError("division by zero")), lambda: 1, lambda symbols: "", notify)

    job.cancel()
    job.run()

    assert job.phase == "cancelled"
    assert "\nerror: ZeroDivisionError: division by zero" in job.status()
    notify.assert_called_once_with(job.status(), job.uri)


def test_a_find_job_whose_message_cannot_be_sent_keeps_its_result() -> None:
    from serena.tools.cursor_tools import CursorFindJob

    job = CursorFindJob(lambda progress: [], lambda: 1, lambda symbols: "the candidates", MagicMock(side_effect=ConnectionError))

    job.run()

    assert (job.phase, job.percent, job.result) == ("ended", 100, "the candidates")
    assert job.status().endswith("ended; 100% done\n\nthe candidates")


def test_a_find_matching_more_than_max_matches_reports_the_name_paths_by_file():
    from serena.tools.cursor_tools import CursorFindTool

    tool = object.__new__(CursorFindTool)
    tool.agent = MagicMock()
    tool.agent.serena_config.tool_timeout = 240
    tool.agent.get_cursor_manager.return_value.find_symbols.return_value = [
        _make_symbol(name="Foo", rel_path="src/a.py"),
        _make_symbol(name="Foo", rel_path="src/b.py"),
        _make_symbol(name="Foo", rel_path="src/b.py", name_path="Bar/Foo"),
    ]

    out = tool.apply(name_path_pattern="Foo", because="x", max_matches=2, relative_path="src")

    assert "Matched 3>2 symbols" in out
    assert '"src/b.py": ["Foo", "Bar/Foo"]' in out.replace("\n", "").replace("  ", "")


class TestCursorGrepSurfacesNonSymbolHits:
    """``cursor_grep`` surfaces hits with no enclosing symbol as file-level
    blocks (matched line + number + context) instead of dropping them to a
    count or routing to the hook-gated ``search_for_pattern`` (spec-v2
    §5.1/§5.3). Supersedes the wording-only recovery for
    bug://serena/cursor-grep-skips-package-level-symbol-declarations and fixes
    bug://serena/cursor-grep-overview-no-content-for-non-lsp-files.
    """

    def _make_tool(self, groups, unsymboled):
        from serena.tools.cursor_tools import CursorGrepTool

        tool = object.__new__(CursorGrepTool)
        manager = MagicMock()
        manager.find_pattern_with_enclosing_symbols.return_value = (groups, unsymboled)
        agent = MagicMock()
        agent.get_cursor_manager.return_value = manager
        tool.agent = agent
        return tool, manager

    @staticmethod
    def _hit(display_line: int, content: str):
        from serena.util.text_utils import LineType, MatchedConsecutiveLines, TextLine

        return MatchedConsecutiveLines(lines=[TextLine(line_number=display_line - 1, line_content=content, match_type=LineType.MATCH)])

    def test_only_non_symbol_hits_surface_with_content(self):
        tool, _ = self._make_tool(groups=[], unsymboled=[("m.go", [self._hit(65, " rfaStart := compute()")])])
        out = tool.apply(
            substring_pattern="rfaStart", because="x", relative_path="m.go", max_answer_chars=1000000
        )
        # the matched line CONTENT is surfaced -- not a bare count, not a dead-end
        assert "rfaStart := compute()" in out
        assert "65:" in out
        assert "m.go" in out
        # never routes the agent to the hook-gated reader
        assert "search_for_pattern" not in out

    def test_no_hits_at_all_is_clean_no_match(self):
        tool, _ = self._make_tool(groups=[], unsymboled=[])
        out = tool.apply(substring_pattern="zzz", because="x", relative_path="m.go")
        assert "No matches" in out
        assert "search_for_pattern" not in out

    def test_symbol_and_non_symbol_hits_both_surface(self):
        from serena.cursor import CursorState

        sym = _make_symbol(name="Foo", kind_name="Function", rel_path="m.go", line=1)
        state = CursorState(cursor_id="c1", current_symbol=sym, current_location=sym.location)
        tool, manager = self._make_tool(
            groups=[(sym, [self._hit(1, " Foo()")])],
            unsymboled=[("conf.yaml", [self._hit(3, " name: Foo"), self._hit(9, " alias: Foo")])],
        )
        manager.register_cursor_at_symbol.return_value = ("c1", state)
        manager.format_cursor_view.return_value = "@ Foo :Function@m.go:1:"
        out = tool.apply(
            substring_pattern="Foo", because="x", relative_path="", max_answer_chars=1000000
        )
        # symbol-anchored hit
        assert "@ Foo :Function@m.go:1:" in out
        assert "1: Foo()" in out
        # file-level non-symbol hits, with content
        assert "conf.yaml" in out
        assert "3: name: Foo" in out
        assert "9: alias: Foo" in out
        assert "search_for_pattern" not in out


class TestCursorOverviewFallthrough:
    """``cursor_overview`` consults the read ladder and NEVER raises for a
    non-LSP file: it lists structural nodes when a backend exists, else emits a
    plaintext-floor message (spec-v2 §5.1/§5.3). Supersedes the old
    'Cannot extract symbols' raise (bug://serena/cursor-grep-overview-no-content-for-non-lsp-files).
    """

    def _make_tool(self, tmp_path, rel_path, source, rung, structural=None):
        from serena.tools.cursor_tools import CursorOverviewTool

        (tmp_path / rel_path).write_text(source, encoding="utf-8")
        tool = object.__new__(CursorOverviewTool)
        manager = MagicMock()
        manager.resolve_read_rung.return_value = rung
        manager.structural_overview.return_value = structural or []
        agent = MagicMock()
        agent.get_cursor_manager.return_value = manager
        tool.agent = agent
        project = MagicMock()
        project.project_root = str(tmp_path)
        return tool, project, manager

    def test_structural_rung_lists_nodes_no_raise(self, tmp_path):
        from unittest.mock import PropertyMock

        from serena.cursor import ReadRung
        from serena.tools.cursor_tools import CursorOverviewTool

        tool, project, _ = self._make_tool(
            tmp_path,
            "compose.yaml",
            "services:\n  serena:\n    image: x\n",
            ReadRung.STRUCTURAL,
            structural=[("services", "pair")],
        )
        with patch.object(CursorOverviewTool, "project", new_callable=PropertyMock, return_value=project):
            out = tool.apply(relative_path="compose.yaml", because="x", max_answer_chars=1000000)
        assert "services" in out
        assert "Cannot extract symbols" not in out

    def test_plaintext_floor_never_raises(self, tmp_path):
        from unittest.mock import PropertyMock

        from serena.cursor import ReadRung
        from serena.tools.cursor_tools import CursorOverviewTool

        tool, project, manager = self._make_tool(
            tmp_path,
            "LICENSE",
            "All rights reserved.\n",
            ReadRung.PLAINTEXT,
        )
        # rung-3 now renders the plaintext floor's line/size/encoding descriptor
        # (spec-v2 §5.1 rung3) instead of the old "use cursor_grep" signpost
        manager.plaintext_overview.return_value = "1 line, 21 bytes, utf-8, LF, trailing newline"
        with patch.object(CursorOverviewTool, "project", new_callable=PropertyMock, return_value=project):
            out = tool.apply(relative_path="LICENSE", because="x")
        # never raises; renders the descriptor
        assert "utf-8" in out
        assert "1 line" in out
        assert "Cannot extract symbols" not in out


# ── _HeldSymbol: the way down from the file to a symbol ─────────────────────


def _symbol_tree(index_of_method: int | None) -> "UnifiedSymbolInformation":
    """
    :param index_of_method: the child_index the method carries, or None for a method that carries none
    :return: the method of a class of a file, linked as a language server's answer links them, with its file's lines
    """
    lines = ["class A:", "    def other(self): ...", "    def m(self): ..."]
    file: dict[str, Any] = {"name": "module", "kind": SymbolKind.File, "children": [], "parent": None, "child_index": 0}
    cls: dict[str, Any] = {"name": "A", "kind": SymbolKind.Class, "children": [], "parent": file, "child_index": 0}
    other: dict[str, Any] = {"name": "other", "kind": SymbolKind.Method, "children": [], "parent": cls, "child_index": 0}
    method: dict[str, Any] = {
        "name": "m",
        "kind": SymbolKind.Method,
        "children": [],
        "parent": cls,
        "location": {"relativePath": "module.py"},
        "body": SymbolBody(lines, 2, 4, 2, 23),
    }
    if index_of_method is not None:
        method["child_index"] = index_of_method
    file["children"], cls["children"] = [cls], [other, method]
    return cast("UnifiedSymbolInformation", method)


def test_a_held_symbol_found_by_the_child_index_each_symbol_carries_names_its_files_symbols_for_sharing() -> None:
    held = _HeldSymbol(LanguageServerSymbol(_symbol_tree(1)))

    assert held.file.top["kind"] == SymbolKind.File
    key = held.content_key()
    assert key is not None
    assert key.relative_path == "module.py"


@pytest.mark.parametrize("index_of_method", [None, 0, 5], ids=["no index", "another child's index", "past the children"])
def test_a_held_symbol_whose_index_does_not_find_it_among_its_parents_children_shares_its_files_symbols_with_none(
    index_of_method: int | None,
) -> None:
    held = _HeldSymbol(LanguageServerSymbol(_symbol_tree(index_of_method)))

    assert held.file.top["kind"] == SymbolKind.File
    assert held.content_key() is None

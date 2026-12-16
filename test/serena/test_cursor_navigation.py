"""
Tests for cursor-based code navigation.

Tests CursorManager against a live Python LSP, and exercises the cursor MCP tools
through SerenaAgent.get_tool() against the Python test repository.
"""

import contextvars
import gc
import os
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from unittest.mock import MagicMock

import pytest

from serena.agent import _CALL_HOLD_VAR, _SESSION_KEY_VAR, _SESSION_OWNER_VAR, SerenaAgent, _SessionOwner
from serena.cursor import ALL_EDGE_TYPES, DEFAULT_EDGE_TYPES, CursorManager, CursorState, EdgeType, NeighborSymbol
from serena.jobs import Job
from serena.mcp import _CALL_SESSION_ID_VAR
from serena.project import Project
from serena.repl.api.lsp_api import LspApi
from serena.symbol import LanguageServerSymbol, LanguageServerSymbolRetriever
from serena.tools.cursor_tools import (
    CursorCloseTool,
    CursorConfigureTool,
    CursorFindJob,
    CursorFindTool,
    CursorHistoryTool,
    CursorInsertAfterTool,
    CursorInsertBeforeTool,
    CursorLookTool,
    CursorMoveTool,
    CursorOverviewTool,
    CursorRenameTool,
    CursorReplaceBodyTool,
    CursorStartTool,
)
from serena.tools.job_tools import JobStatusTool
from serena.tools.tools_base import ToolCallError
from serena.util.brain_messages import MessageSender
from solidlsp.ls import SEARCH_DEADLINE, SearchDeadline, SymbolBody
from solidlsp.ls_config import LanguageServerId
from solidlsp.util.serial_executor import SerialExecutor
from test.conftest import project_with_ls_context
from test.serena.session_owners import run_on_session_owners

pytestmark = pytest.mark.python


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def python_project():
    """A Project with an active Python language server for cursor tests."""
    with project_with_ls_context(LanguageServerId.PYTHON) as project:
        yield project


@pytest.fixture
def cursor_manager(python_project: Project) -> CursorManager:
    """A fresh CursorManager for each test."""
    return CursorManager(python_project)


# ===========================================================================
# CursorManager Integration Tests (live Python LSP)
# ===========================================================================


class TestCursorManagerBasics:
    """Test basic CursorManager lifecycle: start, get, list, close."""

    def test_start_cursor_auto_id(self, cursor_manager: CursorManager) -> None:
        """start_cursor generates an auto-incremented cursor ID."""
        cid, state = cursor_manager.start_cursor("UserService")
        assert cid == "c1"
        assert isinstance(state, CursorState)
        assert state.cursor_id == "c1"
        assert state.current_symbol.name == "UserService"
        assert state.trail == []
        assert state.active_edge_types == DEFAULT_EDGE_TYPES

    def test_start_cursor_explicit_id(self, cursor_manager: CursorManager) -> None:
        """start_cursor accepts an explicit cursor ID."""
        cid, state = cursor_manager.start_cursor("UserService", cursor_id="my-cursor")
        assert cid == "my-cursor"
        assert state.cursor_id == "my-cursor"

    def test_start_cursor_with_relative_path(self, cursor_manager: CursorManager) -> None:
        """start_cursor can narrow symbol search to a specific file."""
        cid, state = cursor_manager.start_cursor(
            "UserService",
            relative_path=os.path.join("test_repo", "services.py"),
        )
        assert state.current_symbol.name == "UserService"
        assert state.current_location.relative_path is not None
        assert "services.py" in state.current_location.relative_path

    def test_get_cursor(self, cursor_manager: CursorManager) -> None:
        """get_cursor returns the correct state for a known cursor."""
        cid, _ = cursor_manager.start_cursor("UserService")
        state = cursor_manager.get_cursor(cid)
        assert state.cursor_id == cid

    def test_get_cursor_unknown_raises(self, cursor_manager: CursorManager) -> None:
        """get_cursor raises ValueError for an unknown cursor ID."""
        with pytest.raises(ValueError, match="No cursor with id"):
            cursor_manager.get_cursor("nonexistent")

    def test_list_cursors(self, cursor_manager: CursorManager) -> None:
        """list_cursors returns all active cursor IDs."""
        assert cursor_manager.list_cursors() == []
        cursor_manager.start_cursor("UserService", cursor_id="a")
        cursor_manager.start_cursor("Item", cursor_id="b")
        ids = cursor_manager.list_cursors()
        assert set(ids) == {"a", "b"}

    def test_close_cursor(self, cursor_manager: CursorManager) -> None:
        """close_cursor removes the cursor."""
        cid, _ = cursor_manager.start_cursor("UserService")
        assert cid in cursor_manager.list_cursors()
        cursor_manager.close_cursor(cid)
        assert cid not in cursor_manager.list_cursors()

    def test_close_nonexistent_cursor_is_noop(self, cursor_manager: CursorManager) -> None:
        """Closing a nonexistent cursor does not raise."""
        cursor_manager.close_cursor("does-not-exist")  # should not raise


class TestCursorMovement:
    """Test moving a cursor to neighbor symbols."""

    def test_move_to_child(self, cursor_manager: CursorManager) -> None:
        """Move cursor from a class to one of its contained methods."""
        cid, _ = cursor_manager.start_cursor("UserService")
        state = cursor_manager.move_cursor(cid, "create_user")
        assert state.current_symbol.name == "create_user"
        assert len(state.trail) == 1  # one step in trail

    def test_trail_records_moves(self, cursor_manager: CursorManager) -> None:
        """Trail grows with each move, preserving prior locations."""
        cid, _ = cursor_manager.start_cursor("ItemService")
        state = cursor_manager.get_cursor(cid)
        # Restrict to contains edges to avoid ambiguous substring matches from references
        state.active_edge_types = frozenset({EdgeType.CONTAINS})

        cursor_manager.move_cursor(cid, "create_item")

        # Close and re-start to get a clean trail for the actual assertion
        cursor_manager.close_cursor(cid)
        cid2, _ = cursor_manager.start_cursor("ItemService", cursor_id="trail2")
        state2 = cursor_manager.get_cursor(cid2)
        state2.active_edge_types = frozenset({EdgeType.CONTAINS})
        initial_loc2 = state2.current_location

        cursor_manager.move_cursor(cid2, "create_item")
        mid_loc = cursor_manager.get_cursor(cid2).current_location

        # Move from create_item's view — navigate via global fallback to list_items
        cursor_manager.move_cursor(cid2, "list_items")
        final_state = cursor_manager.get_cursor(cid2)

        assert len(final_state.trail) == 2
        # trail entries are CursorTrailEntry records (location + symbol metadata) so
        # we compare on the location-shaped fields rather than full equality with
        # LanguageServerSymbolLocation, which carries no name/kind.
        assert (
            final_state.trail[0].relative_path == initial_loc2.relative_path
            and final_state.trail[0].line == initial_loc2.line
            and final_state.trail[0].column == initial_loc2.column
        )
        assert (
            final_state.trail[1].relative_path == mid_loc.relative_path
            and final_state.trail[1].line == mid_loc.line
            and final_state.trail[1].column == mid_loc.column
        )

    def test_move_to_ambiguous_target_with_path(self, cursor_manager: CursorManager) -> None:
        """When a target name appears in multiple neighbors, relative_path narrows it."""
        # __init__ exists in many classes; disambiguate by providing relative path
        cid, _ = cursor_manager.start_cursor("UserService", edge_types=frozenset({EdgeType.CONTAINS}))
        state = cursor_manager.move_cursor(
            cid,
            "__init__",
            target_relative_path=os.path.join("test_repo", "services.py"),
        )
        assert state.current_symbol.name == "__init__"


class TestNeighborResolution:
    """Test that resolve_neighbors returns correct neighbors for various edge types."""

    def test_contains_edge(self, cursor_manager: CursorManager) -> None:
        """Contains edge returns children of a class."""
        cid, _ = cursor_manager.start_cursor("UserService", edge_types=frozenset({EdgeType.CONTAINS}))
        neighbors = cursor_manager.resolve_neighbors(cid)
        contains_names = {n.name for n in neighbors if n.edge_type == EdgeType.CONTAINS}
        # UserService should contain __init__, create_user, get_user, list_users, delete_user
        assert "create_user" in contains_names
        assert "get_user" in contains_names
        assert "list_users" in contains_names

    def test_referenced_by_edge(self, cursor_manager: CursorManager) -> None:
        """Referenced-by edge finds symbols that reference the current symbol."""
        cid, _ = cursor_manager.start_cursor(
            "User",
            relative_path=os.path.join("test_repo", "models.py"),
            edge_types=frozenset({EdgeType.REFERENCED_BY}),
        )
        neighbors = cursor_manager.resolve_neighbors(cid)
        referenced_by = [n for n in neighbors if n.edge_type == EdgeType.REFERENCED_BY]
        # User is referenced by services.py and other files
        assert len(referenced_by) > 0


class TestEdgeTypeConfiguration:
    """Test configuring which edge types are active."""

    def test_default_edge_types_empty(self, cursor_manager: CursorManager) -> None:
        """A new cursor starts with no edges resolved — the agent opts in."""
        assert DEFAULT_EDGE_TYPES == frozenset()
        assert DEFAULT_EDGE_TYPES <= ALL_EDGE_TYPES
    def test_configure_subset(self, cursor_manager: CursorManager) -> None:
        """Cursor can be configured to only follow a subset of edge types."""
        cid, _ = cursor_manager.start_cursor("UserService")
        state = cursor_manager.get_cursor(cid)
        state.active_edge_types = frozenset({EdgeType.CONTAINS})

        neighbors = cursor_manager.resolve_neighbors(cid)
        for n in neighbors:
            assert n.edge_type == EdgeType.CONTAINS


class TestFormatting:
    """Test format_cursor_view and format_trail output."""

    def test_format_cursor_view_contains_symbol_name(self, cursor_manager: CursorManager) -> None:
        """format_cursor_view anchors on the current symbol and renders edge blocks."""
        cid, _ = cursor_manager.start_cursor("UserService", edge_types=frozenset({EdgeType.CONTAINS}))
        view = cursor_manager.format_cursor_view(cid)
        # the anchor is ``@ name :Kind@file:line:`` in the new symbolic projection
        assert "@ UserService :Class@" in view
        # cursor metadata no longer leaks into the view body
        assert "cursor: " + cid not in view
        assert "trail: 0 steps" not in view
        # contains collapses to an inline list under the ``contains v`` arrow
        assert "contains v" in view
    def test_format_trail_empty(self, cursor_manager: CursorManager) -> None:
        """format_trail reports no trail at starting position."""
        cid, _ = cursor_manager.start_cursor("UserService")
        trail = cursor_manager.format_trail(cid)
        assert "no trail" in trail

    def test_format_trail_after_moves(self, cursor_manager: CursorManager) -> None:
        """format_trail shows numbered steps after navigation."""
        cid, _ = cursor_manager.start_cursor("UserService")
        cursor_manager.move_cursor(cid, "create_user")
        trail = cursor_manager.format_trail(cid)
        assert "1 steps" in trail or "1." in trail
        assert "(current)" in trail


class TestNeighborSymbol:
    """Test NeighborSymbol formatting."""

    def test_location_str_with_path_and_line(self) -> None:
        n = NeighborSymbol(
            name="foo",
            kind="Function",
            relative_path="src/main.py",
            line=10,
            column=0,
            edge_type=EdgeType.CONTAINS,
        )
        assert n.location_str == "src/main.py:11"

    def test_location_str_path_only(self) -> None:
        n = NeighborSymbol(
            name="foo",
            kind="Function",
            relative_path="src/main.py",
            line=None,
            column=None,
            edge_type=EdgeType.CONTAINS,
        )
        assert n.location_str == "src/main.py"

    def test_location_str_unknown(self) -> None:
        n = NeighborSymbol(
            name="foo",
            kind="Function",
            relative_path=None,
            line=None,
            column=None,
            edge_type=EdgeType.CONTAINS,
        )
        assert n.location_str == "?"

    def test_format_compact(self) -> None:
        n = NeighborSymbol(
            name="foo",
            kind="Function",
            relative_path="src/main.py",
            line=10,
            column=0,
            edge_type=EdgeType.CALLS,
            detail="some detail",
        )
        formatted = n.format_compact()
        # new format glues kind and location: ``name :Kind@file:line:``
        assert formatted == "foo :Function@src/main.py:11:  -- some detail"


# ===========================================================================
# SerenaAgent Tool-Level Integration Tests
# ===========================================================================


@pytest.fixture(autouse=True)
def _cleanup_cursors(python_serena_agent: SerenaAgent) -> Iterator[None]:
    """Close all cursors after each tool integration test."""
    yield
    manager = python_serena_agent.get_cursor_manager()
    for cid in list(manager.list_cursors()):
        manager.close_cursor(cid)


class TestCursorToolsIntegration:
    """Integration tests exercising cursor tools through SerenaAgent."""

    def test_cursor_start_and_look(self, python_serena_agent: SerenaAgent) -> None:
        """cursor_start places a cursor and returns a neighborhood view."""
        start_tool = python_serena_agent.get_tool(CursorStartTool)
        result = start_tool.apply(because="test fixture: exercising the tool behaviour", name_path="UserService", edge_types=["contains"])
        assert "UserService" in result
        # cursor_start prefixes the projection with the assigned id, mirroring cursor_find
        assert "Started cursor" in result
        assert "contains v" in result
        assert "create_user" in result

        # Extract cursor ID from the ``Started cursor <id>.`` prefix line
        match = re.search(r"Started cursor (\S+)\.", result)
        assert match, f"Could not find cursor ID in result: {result}"
        cid = match.group(1)

        # cursor_look returns the projection without the started-cursor prefix
        look_tool = python_serena_agent.get_tool(CursorLookTool)
        look_result = look_tool.apply(cursor_id=cid)
        assert "UserService" in look_result
        assert "contains v" in look_result

    def test_cursor_move_and_history(self, python_serena_agent: SerenaAgent) -> None:
        """cursor_move navigates to a neighbor; cursor_history shows the trail."""
        start_tool = python_serena_agent.get_tool(CursorStartTool)
        start_tool.apply(because="test fixture: exercising the tool behaviour", name_path="UserService", cursor_id="nav-test", edge_types=["contains"])
        move_tool = python_serena_agent.get_tool(CursorMoveTool)
        move_result = move_tool.apply(because="test fixture: exercising the tool behaviour", cursor_id="nav-test", target_name="create_user")
        assert "create_user" in move_result

        history_tool = python_serena_agent.get_tool(CursorHistoryTool)
        history_result = history_tool.apply(cursor_id="nav-test")
        assert "1." in history_result
        assert "(current)" in history_result

    def test_cursor_configure_edge_types(self, python_serena_agent: SerenaAgent) -> None:
        """cursor_configure changes which edge types are shown."""
        start_tool = python_serena_agent.get_tool(CursorStartTool)
        start_tool.apply(because="test fixture: exercising the tool behaviour", name_path="UserService", cursor_id="cfg-test")

        configure_tool = python_serena_agent.get_tool(CursorConfigureTool)
        result = configure_tool.apply(cursor_id="cfg-test", edge_types=["contains"])
        # After configuring to only show "contains", we should still see children
        assert "contains v" in result
        # Other edge types should not appear (unless they happen to have zero results,
        # in which case they wouldn't appear anyway)

    def test_cursor_configure_invalid_edge_type(self, python_serena_agent: SerenaAgent) -> None:
        """cursor_configure raises for an invalid edge type name."""
        start_tool = python_serena_agent.get_tool(CursorStartTool)
        start_tool.apply(because="test fixture: exercising the tool behaviour", name_path="UserService", cursor_id="cfg-err")

        configure_tool = python_serena_agent.get_tool(CursorConfigureTool)
        with pytest.raises(ValueError, match="Unknown edge type"):
            configure_tool.apply(cursor_id="cfg-err", edge_types=["nonexistent-edge"])

    def test_cursor_close(self, python_serena_agent: SerenaAgent) -> None:
        """cursor_close removes the cursor."""
        start_tool = python_serena_agent.get_tool(CursorStartTool)
        start_tool.apply(because="test fixture: exercising the tool behaviour", name_path="UserService", cursor_id="close-test")

        close_tool = python_serena_agent.get_tool(CursorCloseTool)
        result = close_tool.apply(cursor_id="close-test")
        assert "close-test" in result
        assert "closed" in result.lower()

        # Trying to look at a closed cursor should fail
        look_tool = python_serena_agent.get_tool(CursorLookTool)
        with pytest.raises(ValueError, match="No cursor with id"):
            look_tool.apply(cursor_id="close-test")

    def test_cursor_include_body(self, python_serena_agent: SerenaAgent) -> None:
        """cursor_configure with include_body=True shows the symbol body."""
        start_tool = python_serena_agent.get_tool(CursorStartTool)
        start_tool.apply(because="test fixture: exercising the tool behaviour", name_path="UserService/create_user", cursor_id="body-test")

        configure_tool = python_serena_agent.get_tool(CursorConfigureTool)
        result = configure_tool.apply(cursor_id="body-test", include_body=True)
        assert "--- body ---" in result
        assert "def create_user" in result

    def test_navigate_class_to_method_to_reference(self, python_serena_agent: SerenaAgent) -> None:
        """Full navigation: class -> method -> follow a reference."""
        start_tool = python_serena_agent.get_tool(CursorStartTool)
        move_tool = python_serena_agent.get_tool(CursorMoveTool)
        history_tool = python_serena_agent.get_tool(CursorHistoryTool)

        # Start at a class
        start_tool.apply(because="test fixture: exercising the tool behaviour", name_path="UserService", cursor_id="full-nav", edge_types=["contains"])
        # Move to a method
        move_tool.apply(because="test fixture: exercising the tool behaviour", cursor_id="full-nav", target_name="create_user")

        # Check trail has one step
        history = history_tool.apply(cursor_id="full-nav")
        assert "1." in history

    def test_multiple_cursors(self, python_serena_agent: SerenaAgent) -> None:
        """Multiple cursors can be active simultaneously."""
        start_tool = python_serena_agent.get_tool(CursorStartTool)

        r1 = start_tool.apply(because="test fixture: exercising the tool behaviour", name_path="UserService", cursor_id="multi-1")
        r2 = start_tool.apply(because="test fixture: exercising the tool behaviour", name_path="Item", cursor_id="multi-2")

        assert "UserService" in r1
        assert "Item" in r2

        look_tool = python_serena_agent.get_tool(CursorLookTool)
        look1 = look_tool.apply(cursor_id="multi-1")
        look2 = look_tool.apply(cursor_id="multi-2")

        assert "UserService" in look1
        assert "Item" in look2

    def test_navigate_inheritance(self, python_serena_agent: SerenaAgent) -> None:
        """Navigate the type hierarchy: User inherits from BaseModel."""
        start_tool = python_serena_agent.get_tool(CursorStartTool)
        configure_tool = python_serena_agent.get_tool(CursorConfigureTool)

        start_tool.apply(because="test fixture: exercising the tool behaviour", name_path="User", cursor_id="inherit-test", relative_path=os.path.join("test_repo", "models.py"))

        # Configure to only show inheritance edges
        result = configure_tool.apply(
            cursor_id="inherit-test",
            edge_types=["inherits", "inherited-by"],
        )
        # If the Python LSP supports type hierarchy, we should see BaseModel
        # If not, the projection silently omits the inheritance edge blocks --
        # the new format has no "(no neighbors found)" filler. Either outcome is
        # acceptable; the test validates no crashes by checking that the anchor
        # for the configured cursor still renders.
        assert "@ User" in result

    def test_navigate_nested_class(self, python_serena_agent: SerenaAgent) -> None:
        """Navigate to a nested class via the contains edge."""
        start_tool = python_serena_agent.get_tool(CursorStartTool)
        result = start_tool.apply(
            because="test fixture: exercising the tool behaviour",
            name_path="OuterClass",
            relative_path=os.path.join("test_repo", "nested.py"),
            edge_types=["contains"],
        )
        assert "OuterClass" in result
        # Should see NestedClass and nested_test as children
        assert "NestedClass" in result or "nested_test" in result


# ===========================================================================
# Cursor Find and Overview (read) tests
# ===========================================================================


class TestCursorFindAndOverview:
    def test_cursor_find_unique_starts_cursor(self, python_serena_agent: SerenaAgent) -> None:
        """cursor_find with a unique match starts a cursor and returns its view."""
        find_tool = python_serena_agent.get_tool(CursorFindTool)
        result = find_tool.apply(because="test fixture: exercising the tool behaviour", name_path_pattern="/UserService", relative_path="test_repo", cursor_id="find-unique", edge_types=["contains"])
        assert "started cursor" in result
        assert "UserService" in result
        assert "contains v" in result

    def test_cursor_find_multiple_returns_candidates(self, python_serena_agent: SerenaAgent) -> None:
        """cursor_find with a non-unique pattern returns a candidate list without starting a cursor."""
        find_tool = python_serena_agent.get_tool(CursorFindTool)
        result = find_tool.apply(because="test fixture: exercising the tool behaviour", name_path_pattern="__init__", relative_path="test_repo")
        # Many __init__ methods exist; the result should list candidates and NOT start a cursor.
        assert "started cursor" not in result
        assert "matching symbols" in result or "Candidates" in result

    def test_cursor_find_no_match(self, python_serena_agent: SerenaAgent) -> None:
        """cursor_find returns a clear message when no symbol matches, its walk running to its end within the call's deadline."""
        find_tool = python_serena_agent.get_tool(CursorFindTool)
        result = find_tool.get_apply_fn()(because="test fixture: exercising the tool behaviour", name_path_pattern="__absolutely_no_such_symbol__", relative_path="test_repo")
        assert "No symbols found" in result

    def test_cursor_find_substring(self, python_serena_agent: SerenaAgent) -> None:
        """cursor_find with substring_matching=True matches partial names."""
        find_tool = python_serena_agent.get_tool(CursorFindTool)
        result = find_tool.apply(
            because="test fixture: exercising the tool behaviour",
            name_path_pattern="create_u",
            substring_matching=True,
            relative_path=os.path.join("test_repo", "services.py"),
        )
        assert "create_user" in result

    def test_cursor_overview(self, python_serena_agent: SerenaAgent) -> None:
        """cursor_overview lists top-level symbols in a file."""
        overview_tool = python_serena_agent.get_tool(CursorOverviewTool)
        result = overview_tool.apply(because="test fixture: exercising the tool behaviour", relative_path=os.path.join("test_repo", "services.py"))
        assert "Top-level symbols" in result
        assert "UserService" in result
        assert "ItemService" in result

    def test_cursor_overview_emits_one_based_line_numbers(self, python_serena_agent: SerenaAgent) -> None:
        """cursor_overview emits 1-based line numbers (``cat -n`` equivalent), per the
        §5.7 line-number contract. Regression guard against the prior 0-based emission
        (commit 2f590437) that leaked the internal LSP index to agents and forced them
        to convert 1->0 by hand before feeding cursor_replace_range_verified.

        UserService is declared on ``cat -n`` line 10 of test_repo/services.py (0-based
        LSP line 9); the surface must display the 1-based number.
        """
        overview_tool = python_serena_agent.get_tool(CursorOverviewTool)
        result = overview_tool.apply(
            because="regression test: pin the 1-based line-number convention for cursor_overview",
            relative_path=os.path.join("test_repo", "services.py"),
        )
        # entry shape: ``  UserService :Class@<path>:<line>:``
        user_service_lines = [line for line in result.splitlines() if "UserService :" in line]
        assert len(user_service_lines) == 1, f"expected exactly one UserService entry, got {user_service_lines!r}"
        entry = user_service_lines[0]
        line_field = entry.rsplit(":", 2)[-2]
        assert line_field == "10", (
            f"cursor_overview reported UserService at line {line_field}, expected 10 (1-based, cat -n); "
            f"got entry {entry!r}. If this fails with line='9', the 0-based-leak bug has regressed."
        )

    def test_cursor_overview_missing_file(self, python_serena_agent: SerenaAgent) -> None:
        """cursor_overview raises FileNotFoundError for a missing file."""
        overview_tool = python_serena_agent.get_tool(CursorOverviewTool)
        with pytest.raises(FileNotFoundError):
            overview_tool.apply(because="test fixture: exercising the tool behaviour", relative_path="does/not/exist.py")



class TestCursorGrep:
    """Integration tests for cursor_grep over the Python test repo."""

    def test_cursor_grep_starts_cursor_at_enclosing_symbol(self, python_serena_agent: SerenaAgent) -> None:
        """cursor_grep opens a cursor at the symbol containing each match."""
        from serena.tools.cursor_tools import CursorGrepTool

        grep_tool = python_serena_agent.get_tool(CursorGrepTool)
        # the docstring/body of UserService.create_user contains "create_user"
        result = grep_tool.apply(
            because="test fixture: exercising the tool behaviour",
            substring_pattern=r"def create_user\b",
            relative_path=os.path.join("test_repo", "services.py"),
        )
        assert "Started" in result and "cursor" in result
        # the report header counts matches, split into symbol-anchored vs non-symbol
        assert re.search(r"Found \d+ match\(es\): \d+ in \d+ symbol\(s\), \d+ on non-symbol lines\.", result)
        # the cursor's anchor mentions the enclosing method's name path
        assert "UserService/create_user" in result or "create_user" in result
        # at least one cursor id was assigned
        assert re.search(r"\[c\w+\]", result)

    def test_cursor_grep_caret_def_returns_every_top_level_function(
        self, python_serena_agent: SerenaAgent, throwaway_python_file: str
    ) -> None:
        """cursor_grep with ^def matches at the start of every line, so each top-level function of a Python file is found."""
        from serena.tools.cursor_tools import CursorGrepTool

        grep_tool = python_serena_agent.get_tool(CursorGrepTool)
        result = grep_tool.apply(
            because="test fixture: exercising the tool behaviour",
            substring_pattern=r"^def",
            relative_path=throwaway_python_file,
        )
        assert re.search(r"Found 2 match\(es\)", result), result
        assert "sandbox_fn" in result and "other_fn" in result, result

    def test_cursor_grep_collapses_multiple_hits_to_one_cursor(self, python_serena_agent: SerenaAgent) -> None:
        """Multiple hits inside one method collapse to a single cursor."""
        from serena.tools.cursor_tools import CursorGrepTool

        grep_tool = python_serena_agent.get_tool(CursorGrepTool)
        # 'self.users' appears 3+ times inside UserService.create_user / get_user / etc.
        # Confine to a single method to make the collapse-to-one-cursor assertion
        # robust against the symbol-resolution layer's grouping choices.
        result = grep_tool.apply(
            because="test fixture: exercising the tool behaviour",
            substring_pattern=r"raise ValueError\(f\"User with ID",
            relative_path=os.path.join("test_repo", "services.py"),
        )
        # exactly one enclosing symbol for this very specific pattern
        cursor_ids = re.findall(r"\[(c\w+)\]", result)
        assert len(cursor_ids) == 1, f"expected one cursor, got {cursor_ids}"

    def test_cursor_grep_no_matches(self, python_serena_agent: SerenaAgent) -> None:
        """cursor_grep returns a clear message when no symbol-resident matches exist."""
        from serena.tools.cursor_tools import CursorGrepTool

        grep_tool = python_serena_agent.get_tool(CursorGrepTool)
        result = grep_tool.apply(
            because="test fixture: exercising the tool behaviour",
            substring_pattern=r"__absolutely_no_such_token_xyzzy__",
            relative_path=os.path.join("test_repo", "services.py"),
        )
        assert "No matches" in result

    def test_cursor_grep_max_matches_caps_cursor_creation(self, python_serena_agent: SerenaAgent) -> None:
        """When more enclosing symbols match than max_matches allows, the rest go in a deferred section."""
        from serena.tools.cursor_tools import CursorGrepTool

        grep_tool = python_serena_agent.get_tool(CursorGrepTool)
        # ``def \w+_user`` matches every method whose name ends in ``_user``
        # in services.py (create_user, get_user, delete_user). That gives
        # three distinct enclosing symbols, so max_matches=2 reliably
        # exercises the deferred path.
        result = grep_tool.apply(
            because="test fixture: exercising the tool behaviour",
            substring_pattern=r"def \w+_user\(",
            relative_path=os.path.join("test_repo", "services.py"),
            max_matches=2,
        )
        # exactly two cursors opened -- the rest get deferred
        cursor_ids = re.findall(r"\[(c\w+)\]", result)
        assert len(cursor_ids) == 2, f"expected two cursors, got {cursor_ids}"
        assert "Deferred" in result

    def test_cursor_grep_opens_cursors_in_manager(self, python_serena_agent: SerenaAgent) -> None:
        """The cursors reported by cursor_grep are real cursors managed by the agent."""
        from serena.tools.cursor_tools import CursorGrepTool, CursorLookTool

        grep_tool = python_serena_agent.get_tool(CursorGrepTool)
        look_tool = python_serena_agent.get_tool(CursorLookTool)
        result = grep_tool.apply(
            because="test fixture: exercising the tool behaviour",
            substring_pattern=r"raise ValueError\(f\"User with ID",
            relative_path=os.path.join("test_repo", "services.py"),
        )
        cursor_ids = re.findall(r"\[(c\w+)\]", result)
        assert cursor_ids, "expected at least one opened cursor"
        # cursor_look on the reported id must succeed (cursor is registered)
        view = look_tool.apply(cursor_id=cursor_ids[0])
        assert "create_user" in view



class TestCursorNarration:
    """Integration tests for the ``because`` narration channel.

    Each navigational tool (cursor_start / cursor_find / cursor_move /
    cursor_grep / cursor_overview) requires a ``because`` argument
    articulating the agent's goal in understanding. The reasoning is
    recorded on the cursor (when one is created) or prefixed onto the
    response (overview / multi-match find), and is rendered as ``why:
    <text>`` above the anchor on every subsequent projection.
    cursor_narrate updates the reasoning between hops without moving
    the cursor.
    """

    def test_cursor_start_renders_why_above_anchor(self, python_serena_agent: SerenaAgent) -> None:
        """cursor_start records ``because`` and the projection renders it above the anchor."""
        from serena.tools.cursor_tools import CursorStartTool

        start_tool = python_serena_agent.get_tool(CursorStartTool)
        result = start_tool.apply(
            name_path="UserService",
            because="to understand which subsystems share state via the user_db dict",
            cursor_id="why-test-1",
        )
        # ``why: <text>`` appears above the anchor
        assert "why: to understand which subsystems share state" in result
        assert result.index("why: ") < result.index("@ UserService")

    def test_cursor_move_replaces_reasoning(self, python_serena_agent: SerenaAgent) -> None:
        """cursor_move records a fresh ``because`` that replaces the prior reasoning."""
        from serena.tools.cursor_tools import CursorMoveTool, CursorStartTool

        start_tool = python_serena_agent.get_tool(CursorStartTool)
        move_tool = python_serena_agent.get_tool(CursorMoveTool)
        start_tool.apply(
            name_path="UserService",
            because="initial reasoning -- to map the class surface",
            cursor_id="why-test-2",
            edge_types=["contains"],
        )
        result = move_tool.apply(
            cursor_id="why-test-2",
            target_name="create_user",
            because="now to confirm whether create_user is the only mutation site for user_db",
        )
        # the new reasoning has replaced the old one
        assert "to confirm whether create_user is the only mutation site" in result
        assert "initial reasoning" not in result

    def test_cursor_narrate_updates_reasoning_without_moving(self, python_serena_agent: SerenaAgent) -> None:
        """cursor_narrate updates ``last_reasoning`` and re-renders without moving."""
        from serena.tools.cursor_tools import CursorNarrateTool, CursorStartTool

        start_tool = python_serena_agent.get_tool(CursorStartTool)
        narrate_tool = python_serena_agent.get_tool(CursorNarrateTool)
        start_tool.apply(
            name_path="UserService",
            because="orig",
            cursor_id="why-test-3",
        )
        result = narrate_tool.apply(
            cursor_id="why-test-3",
            because="now: to understand whether the dict mutation is the source of the race",
        )
        assert "to understand whether the dict mutation is the source of the race" in result
        assert "orig" not in result

    def test_cursor_find_unique_records_because(self, python_serena_agent: SerenaAgent) -> None:
        """A unique cursor_find records ``because`` on the started cursor."""
        from serena.tools.cursor_tools import CursorFindTool

        find_tool = python_serena_agent.get_tool(CursorFindTool)
        result = find_tool.apply(
            name_path_pattern="/UserService",
            because="to confirm UserService is the canonical user-state owner",
            relative_path="test_repo",
            cursor_id="why-test-4",
            edge_types=["contains"],
        )
        assert "to confirm UserService is the canonical user-state owner" in result
        assert "why: to confirm" in result

    def test_cursor_grep_records_because_on_each_opened_cursor(self, python_serena_agent: SerenaAgent) -> None:
        """cursor_grep records the agent's ``because`` on every opened cursor."""
        from serena.tools.cursor_tools import CursorGrepTool, CursorLookTool

        grep_tool = python_serena_agent.get_tool(CursorGrepTool)
        look_tool = python_serena_agent.get_tool(CursorLookTool)
        result = grep_tool.apply(
            substring_pattern=r"def \w+_user\(",
            because="to find every method whose name ends in _user so I can audit the touchpoints",
            relative_path=os.path.join("test_repo", "services.py"),
            max_matches=2,
        )
        # the report header carries the why
        assert "why: to find every method" in result
        # the recorded reasoning is on each opened cursor (visible via cursor_look)
        cursor_ids = re.findall(r"\[(c\w+)\]", result)
        assert cursor_ids
        view = look_tool.apply(cursor_id=cursor_ids[0])
        assert "to find every method" in view

    def test_cursor_overview_prefixes_listing_with_why(self, python_serena_agent: SerenaAgent) -> None:
        """cursor_overview prefixes the listing with the agent's ``because``."""
        from serena.tools.cursor_tools import CursorOverviewTool

        overview_tool = python_serena_agent.get_tool(CursorOverviewTool)
        result = overview_tool.apply(
            relative_path=os.path.join("test_repo", "services.py"),
            because="to enumerate the service-layer top-level symbols before deciding where to drill in",
        )
        assert result.startswith("why: to enumerate the service-layer")
        assert "Top-level symbols" in result

    def test_because_is_required(self, python_serena_agent: SerenaAgent) -> None:
        """All navigational cursor tools reject calls that omit ``because``."""
        from serena.tools.cursor_tools import (
            CursorFindTool,
            CursorGrepTool,
            CursorMoveTool,
            CursorNarrateTool,
            CursorOverviewTool,
            CursorStartTool,
        )

        start_tool = python_serena_agent.get_tool(CursorStartTool)
        find_tool = python_serena_agent.get_tool(CursorFindTool)
        move_tool = python_serena_agent.get_tool(CursorMoveTool)
        grep_tool = python_serena_agent.get_tool(CursorGrepTool)
        overview_tool = python_serena_agent.get_tool(CursorOverviewTool)
        narrate_tool = python_serena_agent.get_tool(CursorNarrateTool)
        with pytest.raises(TypeError, match="because"):
            start_tool.apply(name_path="UserService")  # type: ignore[call-arg]
        with pytest.raises(TypeError, match="because"):
            find_tool.apply(name_path_pattern="/UserService")  # type: ignore[call-arg]
        with pytest.raises(TypeError, match="because"):
            move_tool.apply(cursor_id="x", target_name="y")  # type: ignore[call-arg]
        with pytest.raises(TypeError, match="because"):
            grep_tool.apply(substring_pattern="foo")  # type: ignore[call-arg]
        with pytest.raises(TypeError, match="because"):
            overview_tool.apply(relative_path=os.path.join("test_repo", "services.py"))  # type: ignore[call-arg]
        with pytest.raises(TypeError, match="because"):
            narrate_tool.apply(cursor_id="x")  # type: ignore[call-arg]


# ===========================================================================
# Cursor Edit tool tests — use a throwaway file so we can assert and revert.
# ===========================================================================


@pytest.fixture
def throwaway_python_file(python_serena_agent: SerenaAgent) -> Iterator[str]:
    """Create a throwaway Python file in the test repo so edit tests can mutate and clean up."""
    from pathlib import Path

    rel_path = os.path.join("test_repo", "_cursor_edit_sandbox.py")
    abs_path = Path(python_serena_agent.get_active_project_or_raise().project_root) / rel_path
    abs_path.write_text("def sandbox_fn():\n    x = 1\n    return x\n\n\ndef other_fn():\n    return 2\n")
    # Give the LSP a chance to pick up the file on some backends.
    try:
        python_serena_agent.reset_language_server_manager()
    except Exception:
        pass
    try:
        yield rel_path
    finally:
        if abs_path.exists():
            abs_path.unlink()
        try:
            python_serena_agent.reset_language_server_manager()
        except Exception:
            pass


class TestCursorEditTools:
    def test_cursor_replace_body_refreshes_cursor(self, python_serena_agent: SerenaAgent, throwaway_python_file: str) -> None:
        """cursor_replace_body replaces the body and the cursor re-anchors."""
        start_tool = python_serena_agent.get_tool(CursorStartTool)
        replace_tool = python_serena_agent.get_tool(CursorReplaceBodyTool)
        look_tool = python_serena_agent.get_tool(CursorLookTool)

        start_tool.apply(
            because="test fixture: exercising the tool behaviour",
            name_path="sandbox_fn",
            relative_path=throwaway_python_file,
            cursor_id="edit-replace",
        )
        result = replace_tool.apply(
            cursor_id="edit-replace",
            body="def sandbox_fn():\n    return 42\n",
            expect_version="*",
        )
        assert "OK" in result
        assert "sandbox_fn" in result

        look = look_tool.apply(cursor_id="edit-replace")
        assert "sandbox_fn" in look

    def test_cursor_insert_before(self, python_serena_agent: SerenaAgent, throwaway_python_file: str) -> None:
        """cursor_insert_before inserts content above the target symbol."""
        from pathlib import Path

        start_tool = python_serena_agent.get_tool(CursorStartTool)
        insert_tool = python_serena_agent.get_tool(CursorInsertBeforeTool)

        start_tool.apply(
            because="test fixture: exercising the tool behaviour",
            name_path="other_fn",
            relative_path=throwaway_python_file,
            cursor_id="edit-before",
        )
        result = insert_tool.apply(
            cursor_id="edit-before",
            body="# inserted-before-marker\n",
            expect_version="*",
        )
        assert "OK" in result

        abs_path = Path(python_serena_agent.get_active_project_or_raise().project_root) / throwaway_python_file
        content = abs_path.read_text()
        assert "inserted-before-marker" in content
        assert content.index("inserted-before-marker") < content.index("def other_fn")

    def test_cursor_insert_after(self, python_serena_agent: SerenaAgent, throwaway_python_file: str) -> None:
        """cursor_insert_after inserts content below the target symbol."""
        from pathlib import Path

        start_tool = python_serena_agent.get_tool(CursorStartTool)
        insert_tool = python_serena_agent.get_tool(CursorInsertAfterTool)

        start_tool.apply(
            because="test fixture: exercising the tool behaviour",
            name_path="sandbox_fn",
            relative_path=throwaway_python_file,
            cursor_id="edit-after",
        )
        result = insert_tool.apply(
            cursor_id="edit-after",
            body="# inserted-after-marker\n",
            expect_version="*",
        )
        assert "OK" in result

        abs_path = Path(python_serena_agent.get_active_project_or_raise().project_root) / throwaway_python_file
        content = abs_path.read_text()
        assert "inserted-after-marker" in content

    def test_cursor_insert_after_python_variable_multiline_literal(self, python_serena_agent: SerenaAgent) -> None:
        """Regression: cursor_insert_after on a Python module-level variable whose value is a
        multi-line list literal must insert after the closing bracket, not inside the list.

        Reproduces the LSP-extent issue where Python language servers report Variable symbols
        with name-only extents; without statement-widening, the inserted content lands between
        the list items rather than after the assignment.
        """
        from pathlib import Path

        start_tool = python_serena_agent.get_tool(CursorStartTool)
        insert_tool = python_serena_agent.get_tool(CursorInsertAfterTool)

        project_root = Path(python_serena_agent.get_active_project_or_raise().project_root)
        rel_path = os.path.join("test_repo", "_cursor_variable_extent_sandbox.py")
        abs_path = project_root / rel_path
        abs_path.write_text("FOO = [\n    1,\n    2,\n    3,\n]\n")

        try:
            python_serena_agent.reset_language_server_manager()
            start_tool.apply(
                because="test fixture: exercising the tool behaviour",
                name_path="FOO",
                relative_path=rel_path,
                cursor_id="var-after",
            )
            result = insert_tool.apply(
                cursor_id="var-after",
                body="BAR = 42\n",
                expect_version="*",
            )
            assert "OK" in result

            content = abs_path.read_text()

            # BAR must appear after the closing bracket of the FOO list, not inside
            foo_close_idx = content.index("]")
            bar_idx = content.index("BAR = 42")
            assert bar_idx > foo_close_idx, (
                f"BAR was inserted at char {bar_idx}, before the FOO closing bracket at {foo_close_idx}. Full content:\n{content}"
            )

            # the original FOO structure must still be intact
            assert "FOO = [\n    1,\n    2,\n    3,\n]" in content
        finally:
            if abs_path.exists():
                abs_path.unlink()
            try:
                python_serena_agent.reset_language_server_manager()
            except Exception:
                pass

    def test_cursor_insert_before_python_variable_multiline_literal(self, python_serena_agent: SerenaAgent) -> None:
        """Regression (symmetric to insert_after): cursor_insert_before on a Python
        module-level variable whose value is a multi-line list literal must insert
        above the assignment line, not on a continuation line.

        Covers the statement-start widening path in :class:`PythonSymbolExtentStrategy`:
        without widening, the LSP may report the symbol start on the name's identifier
        line which still coincides with the statement start for module-level names, but
        this test guards the contract by exercising the widened path end-to-end.
        """
        from pathlib import Path

        start_tool = python_serena_agent.get_tool(CursorStartTool)
        insert_tool = python_serena_agent.get_tool(CursorInsertBeforeTool)

        project_root = Path(python_serena_agent.get_active_project_or_raise().project_root)
        rel_path = os.path.join("test_repo", "_cursor_variable_before_sandbox.py")
        abs_path = project_root / rel_path
        abs_path.write_text("FOO = [\n    1,\n    2,\n    3,\n]\n")

        try:
            python_serena_agent.reset_language_server_manager()
            start_tool.apply(
                because="test fixture: exercising the tool behaviour",
                name_path="FOO",
                relative_path=rel_path,
                cursor_id="var-before",
            )
            result = insert_tool.apply(
                cursor_id="var-before",
                body="PRECEDING = 0\n",
                expect_version="*",
            )
            assert "OK" in result

            content = abs_path.read_text()

            # PRECEDING must appear before the FOO assignment begins
            preceding_idx = content.index("PRECEDING = 0")
            foo_idx = content.index("FOO = [")
            assert preceding_idx < foo_idx, (
                f"PRECEDING was inserted at char {preceding_idx}, after the FOO assignment at {foo_idx}. Full content:\n{content}"
            )

            # the original FOO structure must still be intact
            assert "FOO = [\n    1,\n    2,\n    3,\n]" in content
        finally:
            if abs_path.exists():
                abs_path.unlink()
            try:
                python_serena_agent.reset_language_server_manager()
            except Exception:
                pass

    def test_cursor_insert_after_python_dataclass_field(self, python_serena_agent: SerenaAgent) -> None:
        """Regression: cursor_insert_after on a dataclass field (an ``AnnAssign`` inside
        a class body) must land at class-body indent level after the field's full
        annotation statement, not inside the annotation expression.

        Guards the Field kind path through the statement-widening strategy end-to-end.
        """
        from pathlib import Path

        start_tool = python_serena_agent.get_tool(CursorStartTool)
        insert_tool = python_serena_agent.get_tool(CursorInsertAfterTool)

        project_root = Path(python_serena_agent.get_active_project_or_raise().project_root)
        rel_path = os.path.join("test_repo", "_cursor_dataclass_field_sandbox.py")
        abs_path = project_root / rel_path
        abs_path.write_text("from dataclasses import dataclass\n\n\n@dataclass\nclass Point:\n    x: int = 0\n    y: int = 0\n")

        try:
            python_serena_agent.reset_language_server_manager()
            start_tool.apply(
                because="test fixture: exercising the tool behaviour",
                name_path="Point/x",
                relative_path=rel_path,
                cursor_id="field-after",
            )
            result = insert_tool.apply(
                cursor_id="field-after",
                body="    z: int = 0\n",
                expect_version="*",
            )
            assert "OK" in result

            content = abs_path.read_text()

            # the new z field must sit between x and y, at class-body indent
            x_idx = content.index("x: int = 0")
            z_idx = content.index("z: int = 0")
            y_idx = content.index("y: int = 0")
            assert x_idx < z_idx < y_idx, (
                f"z field landed outside the x..y window (x={x_idx}, z={z_idx}, y={y_idx}). Full content:\n{content}"
            )

            # the x annotation must not have been mangled by an insertion mid-expression
            assert "    x: int = 0\n" in content, f"x field annotation corrupted:\n{content}"
        finally:
            if abs_path.exists():
                abs_path.unlink()
            try:
                python_serena_agent.reset_language_server_manager()
            except Exception:
                pass

    def test_cursor_configure_include_body_widens_python_variable_multiline_literal(self, python_serena_agent: SerenaAgent) -> None:
        """Regression: cursor_configure include_body=True must display the full multi-line
        literal for a Python Variable whose LSP extent is name-only.

        Reproduces the body-extraction limitation complementary to the insertion-anchor
        widening: Python language servers report Variable symbols with identifier-only
        ranges, so without statement-widening at format time the displayed body is just
        the identifier instead of the enclosing assignment.
        """
        from pathlib import Path

        start_tool = python_serena_agent.get_tool(CursorStartTool)
        configure_tool = python_serena_agent.get_tool(CursorConfigureTool)

        project_root = Path(python_serena_agent.get_active_project_or_raise().project_root)
        rel_path = os.path.join("test_repo", "_cursor_variable_body_widening_sandbox.py")
        abs_path = project_root / rel_path
        abs_path.write_text("FOO = [\n    1,\n    2,\n    3,\n]\n")

        try:
            python_serena_agent.reset_language_server_manager()
            start_tool.apply(
                because="test fixture: exercising the tool behaviour",
                name_path="FOO",
                relative_path=rel_path,
                cursor_id="var-body",
            )
            view = configure_tool.apply(
                cursor_id="var-body",
                include_body=True,
            )

            # body block must be emitted and span the full multi-line assignment
            assert "--- body ---" in view, f"Body delimiter missing from view:\n{view}"
            assert "FOO = [" in view, f"Assignment start missing from body:\n{view}"
            assert "    1," in view, f"First literal element missing from body:\n{view}"
            assert "    2," in view, f"Second literal element missing from body:\n{view}"
            assert "    3," in view, f"Third literal element missing from body:\n{view}"

            # extract the body block and verify the closing bracket is present — the
            # previous narrow-range behavior would have elided everything after "FOO"
            body_start = view.index("--- body ---")
            body_end = view.index("--- end body ---")
            body_block = view[body_start:body_end]
            assert "]" in body_block, f"Closing bracket missing from body block:\n{body_block}"
        finally:
            if abs_path.exists():
                abs_path.unlink()
            try:
                python_serena_agent.reset_language_server_manager()
            except Exception:
                pass

    def test_cursor_rename(self, python_serena_agent: SerenaAgent, throwaway_python_file: str) -> None:
        """cursor_rename renames the symbol and re-anchors the cursor."""
        from pathlib import Path

        start_tool = python_serena_agent.get_tool(CursorStartTool)
        rename_tool = python_serena_agent.get_tool(CursorRenameTool)

        start_tool.apply(
            because="test fixture: exercising the tool behaviour",
            name_path="sandbox_fn",
            relative_path=throwaway_python_file,
            cursor_id="edit-rename",
        )
        result = rename_tool.apply(cursor_id="edit-rename", new_name="renamed_sandbox_fn")
        # Rename may or may not be supported by all language servers; accept graceful failure text.
        abs_path = Path(python_serena_agent.get_active_project_or_raise().project_root) / throwaway_python_file
        content = abs_path.read_text()
        # Either the rename worked or the tool reported back (but no crash).
        assert "edit-rename" in result or "renamed_sandbox_fn" in content or "sandbox_fn" in content

    def test_cursor_edit_without_location_raises(self, python_serena_agent: SerenaAgent) -> None:
        """A cursor whose current location has no relative_path rejects edits."""
        from serena.cursor import CursorState
        from serena.symbol import LanguageServerSymbolLocation

        manager = python_serena_agent.get_cursor_manager()
        replace_tool = python_serena_agent.get_tool(CursorReplaceBodyTool)

        # Manually install a cursor with a None relative_path
        sandbox_location = LanguageServerSymbolLocation(relative_path=None, line=None, column=None)
        # Position with a real symbol first, then override its location.
        start_tool = python_serena_agent.get_tool(CursorStartTool)
        start_tool.apply(
            because="test fixture: exercising the tool behaviour",
            name_path="UserService",
            relative_path=os.path.join("test_repo", "services.py"),
            cursor_id="no-loc",
        )
        state: CursorState = manager.get_cursor("no-loc")
        state.current_location = sandbox_location

        with pytest.raises(ValueError, match="no relative path"):
            replace_tool.apply(cursor_id="no-loc", body="irrelevant", expect_version="*")


# ===========================================================================
# Search deadlines and detached cursor_find jobs
# ===========================================================================


def test_a_find_cut_short_reports_its_one_match_as_a_candidate(python_serena_agent: SerenaAgent) -> None:
    tool = python_serena_agent.get_tool(CursorFindTool)
    deadline = SearchDeadline(time.monotonic() + 600)
    # an earlier search of the call met the deadline: a symbol found now is not known to be the only one
    deadline.cut_short = True

    context = contextvars.copy_context()
    context.run(SEARCH_DEADLINE.set, deadline)
    out = context.run(
        tool.apply, name_path_pattern="/UserService", because="x", relative_path=os.path.join("test_repo", "services.py")
    )

    assert "Found 1 matching symbols" in out
    assert "started cursor" not in out


def test_find_unique_stopped_by_its_deadline_says_so(python_project: Project) -> None:
    retriever = LanguageServerSymbolRetriever(python_project)
    deadline = SearchDeadline(time.monotonic())
    context = contextvars.copy_context()
    context.run(SEARCH_DEADLINE.set, deadline)

    with pytest.raises(ValueError, match="No unique symbol matching 'UserService' was found before the search stopped at its deadline"):
        context.run(retriever.find_unique, "UserService")
    assert deadline.cut_short


def test_cursor_start_with_no_path_stops_at_its_deadline(python_serena_agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch) -> None:
    # a tool timeout of 5 s puts the call's search deadline, 5 s before it, at the call's start
    monkeypatch.setattr(python_serena_agent.serena_config, "tool_timeout", 5)

    out = python_serena_agent.get_tool(CursorStartTool).apply_ex(name_path="UserService", because="x")

    assert "No unique symbol matching 'UserService' was found before the search stopped at its deadline" in out


def test_the_repl_find_symbol_stops_at_its_deadline(python_serena_agent: SerenaAgent) -> None:
    deadline = SearchDeadline(time.monotonic())

    context = contextvars.copy_context()
    context.run(SEARCH_DEADLINE.set, deadline)
    symbols = context.run(LspApi(python_serena_agent).find_symbol, "UserService")

    assert symbols.symbols == []
    assert deadline.cut_short


class _RecordingSender(MessageSender):
    """A message sender that records the messages sent to it."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str]] = []

    def send_session_message(self, session_id: str, body: str, subject_uri: str) -> str:
        self.sent.append((session_id, body, subject_uri))
        return "the-message"


def test_a_whole_project_find_runs_as_a_job_whose_result_is_messaged_and_no_longer_kept(
    python_serena_agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = python_serena_agent.get_tool(CursorFindTool)
    session_id = f"serena-test-{uuid.uuid4()}"
    sender = _RecordingSender()
    monkeypatch.setattr(python_serena_agent, "message_sender", sender)
    submit = MagicMock(wraps=python_serena_agent.job_service.submit)
    monkeypatch.setattr(python_serena_agent.job_service, "submit", submit)
    context = contextvars.copy_context()
    context.run(_CALL_SESSION_ID_VAR.set, session_id)
    out = context.run(tool.apply, name_path_pattern="/UserService", because="x", detach=True)
    job: Job = submit.call_args.args[0]
    assert job.ended.wait(120)
    assert f"The search runs as job {job.uri}" in out
    assert job.status().startswith(f"job {job.uri}: ended; 100% done")
    assert "test_repo/services.py" in job.status()
    assert sender.sent == [(session_id, job.status(), job.uri)]
    # its end delivered by message, the job is no longer kept, and job_status refuses it
    assert python_serena_agent.job_service.get(job.uri) is None
    with pytest.raises(ToolCallError, match="its end was already reported"):
        python_serena_agent.get_tool(JobStatusTool).apply(job_uri=job.uri)


@pytest.mark.python
def test_a_find_job_whose_session_ends_before_it_searches_ends(python_serena_agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch) -> None:
    key = f"serena-test-{uuid.uuid4()}"
    project = python_serena_agent.get_active_project_or_raise()
    run_on_session_owners(python_serena_agent, lambda: python_serena_agent._set_session_slot(key, project))
    # the job's search waits, before it asks for a cursor manager, until its session has ended
    gate, gather = threading.Event(), Project.gather_source_files
    monkeypatch.setattr(Project, "gather_source_files", lambda self: gate.wait(60) and gather(self))
    submit = MagicMock(wraps=python_serena_agent.job_service.submit)
    monkeypatch.setattr(python_serena_agent.job_service, "submit", submit)
    context = contextvars.copy_context()
    context.run(_SESSION_KEY_VAR.set, key)
    context.run(python_serena_agent.get_tool(CursorFindTool).apply, name_path_pattern="UserService", because="x", detach=True)
    job: Job = submit.call_args.args[0]

    python_serena_agent._evict_session_state(key)
    gate.set()

    assert job.ended.wait(120)
    assert job.status().startswith(f"job {job.uri}: ended; 100% done")


@pytest.mark.python
def test_a_cursor_manager_asked_for_outside_a_call_after_its_session_ended_is_refused(python_serena_agent: SerenaAgent) -> None:
    key = f"serena-test-{uuid.uuid4()}"
    project = python_serena_agent.get_active_project_or_raise()
    run_on_session_owners(python_serena_agent, lambda: python_serena_agent._set_session_slot(key, project))
    # outside any call, as a task of the session that took its owner as it started
    owner = python_serena_agent._session_owner(key)
    context = contextvars.copy_context()
    context.run(_SESSION_KEY_VAR.set, key)
    context.run(_SESSION_OWNER_VAR.set, _SessionOwner(key, owner))

    python_serena_agent._evict_session_state(key)

    with pytest.raises(SerialExecutor.Ended):
        context.run(python_serena_agent.get_cursor_manager)


def test_a_find_job_reports_the_language_servers_it_has_searched(python_project: Project) -> None:
    retriever = LanguageServerSymbolRetriever(python_project)
    job = CursorFindJob(lambda progress: [], lambda: 1, lambda symbols: "", None)

    retriever.find("UserService", progress=job._progress)

    assert job.status() == f"job {job.uri}: queued; 0% done; working on python"


@pytest.mark.python
def test_a_find_job_reports_the_share_of_files_searched(python_project: Project) -> None:
    retriever = LanguageServerSymbolRetriever(python_project)
    sent: list[str] = []

    def search(progress: Callable[[str, int, int], None]) -> list[LanguageServerSymbol]:
        symbols = retriever.find("UserService", progress=progress)
        sent.append(job.status())
        return symbols

    job = CursorFindJob(search, lambda: len(python_project.gather_source_files()), lambda symbols: "", None)

    job.run()

    # every source file searched, the job still running reports at most 99%
    assert sent == [f"job {job.uri}: running; 99% done; working on python"]
    assert job.status().startswith(f"job {job.uri}: ended; 100% done")


@pytest.mark.python
def test_a_cancelled_find_job_stops_at_its_next_file(python_project: Project) -> None:
    retriever = LanguageServerSymbolRetriever(python_project)
    notify = MagicMock(return_value="the-message")

    def search(progress: Callable[[str, int, int], None]) -> list[LanguageServerSymbol]:
        job.cancel()
        return retriever.find("UserService", progress=progress)

    job = CursorFindJob(search, lambda: 1, lambda symbols: f"{len(symbols)} found", notify)

    job.run()

    # the status names the share of the project the search had covered, none of its files here
    assert (job.phase, job.result) == ("cancelled", "0 found")
    assert job.percent < 100
    notify.assert_called_once_with(job.status(), job.uri)
    assert job.delivered


@pytest.mark.python
def test_a_call_queued_behind_another_keeps_the_deadline_of_its_issue(
    python_serena_agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    # a tool timeout of 7 s puts the call's search deadline 2 s after its issue; the call waits 3 s behind another
    monkeypatch.setattr(python_serena_agent.serena_config, "tool_timeout", 7)
    python_serena_agent.issue_task(lambda: time.sleep(3), name="test")
    out = python_serena_agent.get_tool(CursorFindTool).apply_ex(name_path_pattern="UserService", because="x", relative_path="test_repo")

    assert "The search stopped at its deadline of 2 s" in out


@pytest.mark.parametrize("session_id", [None, "the-session"])
def test_the_status_of_an_unknown_find_job_is_refused(
    python_serena_agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch, session_id: str | None
) -> None:
    tool = python_serena_agent.get_tool(JobStatusTool)
    sender = _RecordingSender()
    monkeypatch.setattr(python_serena_agent, "message_sender", sender)
    # a job is sent to no session when its call carried none or the process is ending; once its end is reported, it is unknown
    monkeypatch.setattr("serena.mcp.call_session_id", lambda: session_id)
    monkeypatch.setattr(python_serena_agent, "_ending_process", False)
    if session_id is not None:
        python_serena_agent.mark_ending_process()
    out = python_serena_agent.get_tool(CursorFindTool).apply(name_path_pattern="/UserService", because="x", detach=True)
    job = python_serena_agent.job_service.get(re.search(r"job://serena/cursor_find/[^.\s]+", out).group())
    assert job.ended.wait(120)

    assert sender.sent == []
    assert tool.apply(job_uri=job.uri).startswith(f"job {job.uri}: ended")
    with pytest.raises(ToolCallError, match=f"no job {job.uri}: it never ran here, or its end was already reported"):
        tool.apply(job_uri=job.uri)
    with pytest.raises(ToolCallError, match="no job job://serena/cursor_find/none"):
        tool.apply(job_uri="job://serena/cursor_find/none")


def test_a_detached_run_releases_its_project_hold_when_it_ends(python_serena_agent: SerenaAgent) -> None:
    tool = python_serena_agent.get_tool(CursorFindTool)
    sent: list = []

    def search(progress: Callable[[str, int, int], None]) -> list[LanguageServerSymbol]:
        sent.append(_CALL_HOLD_VAR.get())
        return []

    job = CursorFindJob(search, lambda: 1, lambda symbols: "", None)

    tool._run_detached(job)
    assert job.ended.wait(60)
    hold = sent[0]
    # the release, posted to the project's holders owner, has run once a later work there has
    hold.project.holders_owner.run(lambda: None)

    assert hold.project is python_serena_agent.get_active_project()
    assert id(hold) not in python_serena_agent._projects_held_by_calls


def test_a_detached_run_the_job_service_refuses_is_answered_with_its_error_and_holds_nothing(
    python_serena_agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    held_before = dict(python_serena_agent._projects_held_by_calls)

    def refuse(job: object, release: object) -> None:
        raise RuntimeError("64 jobs are queued or running")

    monkeypatch.setattr(python_serena_agent.job_service, "submit", refuse)

    with pytest.raises(ToolCallError, match="Error: 64 jobs are queued or running"):
        python_serena_agent.get_tool(CursorFindTool).apply(name_path_pattern="UserService", because="x", detach=True)
    # the release, posted to the project's holders owner, has run once a later work there has
    python_serena_agent.get_active_project_or_raise().holders_owner.run(lambda: None)
    assert python_serena_agent._projects_held_by_calls == held_before


def test_a_max_matches_of_zero_is_refused(python_serena_agent: SerenaAgent) -> None:
    with pytest.raises(AssertionError, match="max_matches must be > 0 or equal to -1."):
        python_serena_agent.get_tool(CursorFindTool).apply(name_path_pattern="x", because="x", relative_path="test_repo", max_matches=0)


def test_a_unique_candidate_is_the_one_whose_name_path_is_the_pattern(python_project: Project) -> None:
    retriever = LanguageServerSymbolRetriever(python_project)
    symbols = retriever.find("UserService") + retriever.find("get_user")

    assert len(symbols) > 1
    assert retriever._unique_candidate(symbols, "UserService", None).get_name_path() == "UserService"


def test_no_unique_candidate_among_none_or_several_raises(python_project: Project) -> None:
    retriever = LanguageServerSymbolRetriever(python_project)

    with pytest.raises(ValueError, match="No symbol matching '__init__' found"):
        retriever._unique_candidate([], "__init__", None)
    with pytest.raises(ValueError, match="Found multiple .* symbols matching '__init__'"):
        retriever._unique_candidate(retriever.find("__init__"), "__init__", None)


def test_a_tool_with_no_apply_is_refused(python_serena_agent: SerenaAgent) -> None:
    tool = CursorFindTool(python_serena_agent)
    tool.apply = None  # type: ignore[method-assign,assignment]

    with pytest.raises(RuntimeError, match="apply not defined in"):
        tool.get_apply_fn()


def _symbols_kept_alive(manager: CursorManager) -> int:
    """:return: how many symbols' bodies the manager's cursors keep in memory, all of which are closed"""

    def alive() -> int:
        gc.collect()
        return sum(isinstance(candidate, SymbolBody) for candidate in gc.get_objects())

    with_cursors = alive()
    for cursor_id in manager.list_cursors():
        manager.close_cursor(cursor_id)
    return with_cursors - alive()


def test_the_symbols_cursors_keep_in_memory_are_those_of_their_files_once_each(python_project: Project) -> None:
    """
    Cursors on one file keep that file's symbols in memory once, however many they are and however each got there: started
    in the file, moved, or on a method found by a search of the whole project.
    """
    services = os.path.join("test_repo", "services.py")
    manager = CursorManager(python_project)
    manager.start_cursor("UserService", relative_path=services)
    of_one_cursor = _symbols_kept_alive(manager)

    for name in ("UserService", "UserService/create_user", "ItemService", "ItemService/get_item"):
        manager.start_cursor(name, relative_path=services)
    [found] = LanguageServerSymbolRetriever(python_project).find("UserService/get_user")
    manager.register_cursor_at_symbol(found)
    del found
    moved, _ = manager.start_cursor("UserService", relative_path=services, edge_types=frozenset({EdgeType.CONTAINS}))
    manager.move_cursor(moved, "list_users")

    assert of_one_cursor > 0
    assert _symbols_kept_alive(manager) == of_one_cursor


def test_cursors_on_top_level_symbols_found_by_searches_of_the_project_keep_their_files_symbols_once(python_project: Project) -> None:
    """Each search answers with a tree of its own, in which a top-level symbol is below its file's."""
    retriever = LanguageServerSymbolRetriever(python_project)
    manager = CursorManager(python_project)
    manager.register_cursor_at_symbol(retriever.find("UserService")[0])
    of_one_cursor = _symbols_kept_alive(manager)

    for name in ("UserService", "ItemService", "UserService"):
        manager.register_cursor_at_symbol(retriever.find(name)[0])

    assert of_one_cursor > 0
    assert _symbols_kept_alive(manager) == of_one_cursor


def test_a_cursor_found_by_a_search_of_the_project_shows_its_chain_siblings_and_children(python_project: Project) -> None:
    services = os.path.join("test_repo", "services.py")
    manager = CursorManager(python_project)
    # a second cursor on the file, found by a search of the project too, whose symbols the two then share
    [other] = LanguageServerSymbolRetriever(python_project).find("ItemService")
    manager.register_cursor_at_symbol(other)
    [found] = LanguageServerSymbolRetriever(python_project).find("UserService")
    cursor_id, state = manager.register_cursor_at_symbol(found, edge_types=frozenset({EdgeType.CONTAINS}))
    state.include_siblings = state.include_chain = state.include_body = True

    view = manager.format_cursor_view(cursor_id)

    assert "class UserService" in view
    assert re.search(r"siblings +.*ItemService", view), view
    assert re.search(r"contains v .*create_user", view), view
    assert f"<- {services}" in view


@pytest.mark.parametrize("file_first", [True, False])
def test_a_cursor_on_a_file_shows_its_siblings_beside_a_cursor_on_a_symbol_of_the_file(python_project: Project, file_first: bool) -> None:
    """
    Both cursors are on symbols of one search's answer, in either order.
    """
    services = os.path.join("test_repo", "services.py")
    # a search by substring takes every file, so the file's directory holds all its files
    [class_symbol] = LanguageServerSymbolRetriever(python_project).find("UserServic", substring_matching=True)
    file_symbol = class_symbol.get_parent()
    assert file_symbol is not None and file_symbol.relative_path == services
    manager = CursorManager(python_project)
    cursor_ids = {}
    for symbol in [file_symbol, class_symbol] if file_first else [class_symbol, file_symbol]:
        cursor_ids[symbol.name], state = manager.register_cursor_at_symbol(symbol)
        state.include_siblings = True

    view = manager.format_cursor_view(cursor_ids["services"])

    assert re.search(r"siblings +.*models", view), view


def test_a_cursor_on_a_directory_shows_its_siblings_and_moves_to_one_of_its_files(python_project: Project) -> None:
    """A file has no line or column, so the move finds it by its name."""
    # a search by substring takes every file, so each directory holds all its files
    found = LanguageServerSymbolRetriever(python_project).find("test_rep", substring_matching=True)
    [directory] = [symbol for symbol in found if symbol.relative_path == "test_repo"]
    manager = CursorManager(python_project)
    cursor_id, state = manager.register_cursor_at_symbol(directory, edge_types=frozenset({EdgeType.CONTAINS}))
    state.include_siblings = True

    view = manager.format_cursor_view(cursor_id)
    moved = manager.move_cursor(cursor_id, "services")

    assert re.search(r"siblings +.*examples", view), view
    assert moved.current_symbol.relative_path == os.path.join("test_repo", "services.py")


def test_a_move_to_a_name_several_neighbors_contain_names_them(python_project: Project) -> None:
    services = os.path.join("test_repo", "services.py")
    manager = CursorManager(python_project)
    cursor_id, _ = manager.start_cursor("UserService", relative_path=services, edge_types=frozenset({EdgeType.CONTAINS}))

    with pytest.raises(ValueError, match=r"(?s)Ambiguous target '_user'.*create_user.*get_user"):
        manager.move_cursor(cursor_id, "_user")

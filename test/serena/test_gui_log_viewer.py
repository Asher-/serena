"""
Tests of the GUI log viewer's queue-processing tick on a real Tk root, run on the test's own thread.
"""

from __future__ import annotations

import os
import queue
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from serena.gui_log_viewer import GuiLogViewer


def _bundled_library(name: str, marker: str) -> Path | None:
    """
    :param name: the library's directory prefix, ``tcl`` or ``tk``
    :param marker: the script that marks the library directory, ``init.tcl`` or ``tk.tcl``
    :return: the Tcl or Tk script library bundled with the interpreter, if there is one
    """
    for candidate in sorted(Path(sys.base_prefix, "lib").glob(f"{name}[89].*")):
        if (candidate / marker).is_file():
            return candidate
    return None


class _SentinelAfterFirstTickQueue(queue.Queue):
    """
    A message queue that is empty at the first tick and holds only the exit sentinel from the second tick on.
    """

    def __init__(self) -> None:
        super().__init__()
        self.empty_checks = 0

    def empty(self) -> bool:
        self.empty_checks += 1
        if self.empty_checks == 1:
            return True
        if self.empty_checks == 2:
            self.put(None)
        return super().empty()


class TestProcessTick:
    """
    The viewer's tick, driven by run_gui's event loop on the test's thread until the queued exit sentinel stops it,
    and observed through the viewer's menu bar, its text widget and stderr.
    """

    _URL = "http://localhost:1/dashboard/index.html"

    @pytest.fixture
    def viewer(self, monkeypatch: pytest.MonkeyPatch) -> Iterator[GuiLogViewer]:
        """
        A dashboard-mode viewer whose Tk root is destroyed during teardown. The interpreter's bundled Tcl and Tk
        libraries are named through TCL_LIBRARY and TK_LIBRARY, which Tk needs to find them.
        """
        if sys.platform.startswith("linux") and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            pytest.skip("no display: neither DISPLAY nor WAYLAND_DISPLAY is set, so Tk cannot open a window")
        for variable, name, marker in (("TCL_LIBRARY", "tcl", "init.tcl"), ("TK_LIBRARY", "tk", "tk.tcl")):
            library = _bundled_library(name, marker)
            if library is not None and variable not in os.environ:
                monkeypatch.setenv(variable, str(library))
        viewer = GuiLogViewer("dashboard")
        yield viewer
        root = getattr(viewer, "root", None)
        if root is not None:
            root.destroy()

    @staticmethod
    def _menu_labels(viewer: GuiLogViewer) -> list[str]:
        """
        :param viewer: a viewer whose event loop has run
        :return: the labels of the viewer's menu bar
        """
        assert viewer.menubar is not None
        return [viewer.menubar.entrycget(index, "label") for index in range(viewer.menubar.index("end") + 1)]

    def test_a_posted_url_adds_the_dashboard_menu_and_queued_logs_are_drained(self, viewer: GuiLogViewer) -> None:
        viewer.post_dashboard_url(self._URL)
        viewer.message_queue.put("INFO first log line")
        viewer.message_queue.put(None)

        viewer.run_gui()

        assert self._menu_labels(viewer) == ["Server", "Dashboard"]
        assert "INFO first log line" in viewer.text_widget.get("1.0", "end")

    def test_without_a_posted_url_no_dashboard_menu_is_added(self, viewer: GuiLogViewer) -> None:
        viewer.message_queue.put(None)

        viewer.run_gui()

        assert self._menu_labels(viewer) == ["Server"]

    def test_a_tick_finding_the_queue_empty_schedules_the_next_tick(self, viewer: GuiLogViewer) -> None:
        messages = _SentinelAfterFirstTickQueue()
        viewer.message_queue = messages

        viewer.run_gui()

        assert messages.empty_checks >= 2

    def test_a_message_that_fails_to_render_is_reported_and_the_next_tick_continues(
        self, viewer: GuiLogViewer, capsys: pytest.CaptureFixture[str]
    ) -> None:
        viewer.message_queue.put(123)
        viewer.message_queue.put("INFO after the failure")
        viewer.message_queue.put(None)

        viewer.run_gui()

        assert "Error processing message queue" in capsys.readouterr().err
        assert "INFO after the failure" in viewer.text_widget.get("1.0", "end")

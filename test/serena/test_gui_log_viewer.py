"""
Tests of the GUI log viewer's queue-processing tick on a real Tk root, run on the test's own thread, and of the window
an agent opens.
"""

from __future__ import annotations

import contextlib
import logging
import os
import platform
import sys
import threading
import tkinter as tk
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from serena import gui_log_viewer
from serena.agent import SerenaAgent
from serena.config.serena_config import SerenaConfig
from serena.gui_log_viewer import GuiLogViewer
from serena.util.logging import MemoryLogHandler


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


def _intercept_dashboard_cascade(monkeypatch: pytest.MonkeyPatch, on_dashboard: Callable[[tk.Menu], None]) -> None:
    """
    Makes the menu bar call ``on_dashboard`` with itself, on the Tk thread, as the Dashboard cascade is added; any other
    cascade is added as before. The menu bar first schedules the end of the event loop after
    :data:`_EVENT_LOOP_BOUND_MS`, so a tick chain that breaks ends run_gui instead of hanging the test.

    :param monkeypatch: the test's monkeypatch
    :param on_dashboard: called with the menu bar before the Dashboard cascade is added; may raise
    """
    add_cascade = tk.Menu.add_cascade

    def add_cascade_intercepted(menubar: tk.Menu, cnf: dict[str, Any] | None = None, **kw: Any) -> None:
        if kw.get("label") == "Dashboard":
            menubar.after(_EVENT_LOOP_BOUND_MS, menubar.quit)
            on_dashboard(menubar)
        add_cascade(menubar, cnf or {}, **kw)

    monkeypatch.setattr(tk.Menu, "add_cascade", add_cascade_intercepted)


class _LoggedMessage(logging.Handler):
    """
    A root log handler that records the thread of the first record whose message contains a text, and sets
    :attr:`emitted` once it does.
    """

    def __init__(self, text: str) -> None:
        super().__init__()
        self._text = text
        self.thread: int | None = None
        self.emitted = threading.Event()

    def emit(self, record: logging.LogRecord) -> None:
        if self._text in record.getMessage() and not self.emitted.is_set():
            self.thread = record.thread
            self.emitted.set()

    @contextlib.contextmanager
    def attached(self) -> Iterator[None]:
        """
        Attaches the handler to the root logger for the duration of the block.
        """
        root = logging.getLogger()
        root.addHandler(self)
        try:
            yield
        finally:
            root.removeHandler(self)


_EVENT_LOOP_BOUND_MS = 5000
"""
The longest a test's event loop runs once the Dashboard cascade is being added.
"""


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

    def test_an_agent_starting_its_dashboard_manager_posts_the_url_to_its_viewer(self, viewer: GuiLogViewer) -> None:
        config = SerenaConfig(
            gui_log_window=False,
            web_dashboard=False,
            web_dashboard_open_on_launch=False,
            web_dashboard_interface="browser",
            # a dashboard listening on all addresses is reached through localhost, as _URL names it
            web_dashboard_listen_address="0.0.0.0",
            log_level=logging.ERROR,
        )
        agent = SerenaAgent(project=None, serena_config=config, gui_log_viewer=viewer)
        try:
            url = agent.start_dashboard_manager(1)
            viewer.message_queue.put(None)
            viewer.run_gui()
        finally:
            agent.on_shutdown(timeout=5)

        assert self._menu_labels(viewer) == ["Server", "Dashboard"]
        assert url == self._URL

    def test_a_tick_finding_the_queue_empty_schedules_the_next_tick(self, viewer: GuiLogViewer, monkeypatch: pytest.MonkeyPatch) -> None:
        def log_once_idle(menubar: tk.Menu) -> None:
            # runs on the Tk thread once the tick that applies the URL, and finds no message, has returned
            menubar.after_idle(lambda: (viewer.message_queue.put("INFO logged after an empty tick"), viewer.message_queue.put(None)))

        _intercept_dashboard_cascade(monkeypatch, log_once_idle)
        viewer.post_dashboard_url(self._URL)

        viewer.run_gui()

        assert "INFO logged after an empty tick" in viewer.text_widget.get("1.0", "end")

    def test_a_url_that_fails_to_apply_is_logged_off_the_tk_thread_and_the_next_tick_continues(
        self, viewer: GuiLogViewer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def refuse(menubar: tk.Menu) -> None:
            raise tk.TclError("the menu bar refused the Dashboard cascade")

        logged = _LoggedMessage("the menu bar refused the Dashboard cascade")
        _intercept_dashboard_cascade(monkeypatch, refuse)
        viewer.post_dashboard_url(self._URL)
        viewer.message_queue.put("INFO after the refused URL")
        viewer.message_queue.put(None)
        with logged.attached():
            # run_gui runs Tk on the test's thread
            viewer.run_gui()
            assert logged.emitted.wait(timeout=5.0), "the refused URL was not logged"

        assert logged.thread != threading.get_ident()
        assert "INFO after the refused URL" in viewer.text_widget.get("1.0", "end")

    def test_the_shutdown_command_returns_while_the_shutdown_it_starts_is_held(
        self, viewer: GuiLogViewer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        released, finished = threading.Event(), threading.Event()
        finished_at_return: list[bool] = []

        def held_shutdown() -> None:
            released.wait(timeout=2.0)
            finished.set()

        def invoke_shutdown(menubar: tk.Menu) -> None:
            # runs on the Tk thread, as a click on Server → Shutdown does
            menubar.nametowidget(menubar.entrycget(0, "menu")).invoke(0)
            finished_at_return.append(finished.is_set())
            viewer.message_queue.put(None)

        viewer.shutdown_handler = held_shutdown
        _intercept_dashboard_cascade(monkeypatch, invoke_shutdown)
        viewer.post_dashboard_url(self._URL)
        viewer.run_gui()
        released.set()

        assert finished_at_return == [False]
        assert finished.wait(timeout=2.0)

    def test_the_shutdown_command_without_a_shutdown_handler_leaves_the_event_loop_running(
        self, viewer: GuiLogViewer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def invoke_shutdown(menubar: tk.Menu) -> None:
            menubar.nametowidget(menubar.entrycget(0, "menu")).invoke(0)
            viewer.message_queue.put("INFO after the shutdown command")
            viewer.message_queue.put(None)

        _intercept_dashboard_cascade(monkeypatch, invoke_shutdown)
        viewer.post_dashboard_url(self._URL)
        viewer.run_gui()

        assert "INFO after the shutdown command" in viewer.text_widget.get("1.0", "end")

    def test_a_viewer_over_a_memory_log_handler_shows_its_earlier_and_later_messages(self, viewer: GuiLogViewer) -> None:
        handler, earlier, later = MemoryLogHandler(), threading.Event(), threading.Event()
        handler.add_emit_callback(lambda message: earlier.set())
        handler.handle(logging.makeLogRecord({"msg": "logged before the viewer", "levelno": logging.INFO}))
        assert earlier.wait(timeout=5.0), "the earlier message was not buffered"
        over_handler = GuiLogViewer("dashboard", memory_log_handler=handler)
        # runs after the viewer's own callback, which queues the message
        handler.add_emit_callback(lambda message: later.set())
        handler.handle(logging.makeLogRecord({"msg": "logged after the viewer", "levelno": logging.INFO}))
        assert later.wait(timeout=5.0), "the later message was not emitted"
        over_handler.message_queue.put(None)
        try:
            over_handler.run_gui()
            text = over_handler.text_widget.get("1.0", "end")
        finally:
            over_handler.root.destroy()
            # the handler's worker thread holds the viewer through its callback, so it ends here, letting the viewer's Tk
            # objects be freed on this thread
            handler.close()
            handler.worker_thread.join(timeout=5.0)

        assert "logged before the viewer" in text
        assert "logged after the viewer" in text

    def test_an_error_viewer_has_no_menu_bar_and_shows_its_messages(self, viewer: GuiLogViewer) -> None:
        error_viewer = GuiLogViewer("error")
        error_viewer.message_queue.put("ERROR the fatal error")
        error_viewer.message_queue.put(None)
        try:
            error_viewer.run_gui()
            text = error_viewer.text_widget.get("1.0", "end")
        finally:
            error_viewer.root.destroy()

        assert error_viewer.menubar is None
        assert "ERROR the fatal error" in text

    def test_a_window_tk_cannot_open_is_reported_and_the_viewer_stops_running(
        self, viewer: GuiLogViewer, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        def refuse_window() -> tk.Tk:
            raise tk.TclError("no display name and no $DISPLAY environment variable")

        monkeypatch.setattr(tk, "Tk", refuse_window)

        viewer.run_gui()

        assert "Error in GUI thread: no display name" in capsys.readouterr().err
        assert not viewer.running

    def test_a_logo_tk_cannot_load_is_reported_and_the_window_still_shows_messages(
        self, viewer: GuiLogViewer, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        photo_image = tk.PhotoImage

        def refuse_logo(*args: Any, **kwargs: Any) -> tk.PhotoImage:
            if str(kwargs.get("file", "")).endswith("serena-logs.png"):
                raise tk.TclError("the logo is unreadable")
            return photo_image(*args, **kwargs)

        monkeypatch.setattr(tk, "PhotoImage", refuse_logo)
        viewer.message_queue.put("INFO shown without the logo")
        viewer.message_queue.put(None)

        viewer.run_gui()

        assert "Error loading logo image: the logo is unreadable" in capsys.readouterr().err
        assert "INFO shown without the logo" in viewer.text_widget.get("1.0", "end")

    def test_a_message_that_fails_to_render_is_reported_and_the_next_tick_continues(
        self, viewer: GuiLogViewer, capsys: pytest.CaptureFixture[str]
    ) -> None:
        viewer.message_queue.put(123)
        viewer.message_queue.put("INFO after the failure")
        viewer.message_queue.put(None)

        viewer.run_gui()

        assert "Error processing message queue" in capsys.readouterr().err
        assert "INFO after the failure" in viewer.text_widget.get("1.0", "end")


class TestAgentGuiLogWindow:
    """
    The GUI log window an agent opens on construction, observed through the windows a stand-in for the window's Tk
    thread records as started, their message queues and the agent's log.
    """

    @pytest.fixture
    def opened(self, monkeypatch: pytest.MonkeyPatch) -> list[GuiLogViewer]:
        """
        The started windows, each recorded by a stand-in for the window's Tk thread, an external boundary, instead of
        running it. The platform is Linux unless the test patches it.
        """
        opened: list[GuiLogViewer] = []

        class StandInWindow(GuiLogViewer):
            def start(self) -> bool:
                opened.append(self)
                self.running = True
                return True

        monkeypatch.setattr(gui_log_viewer, "GuiLogViewer", StandInWindow)
        monkeypatch.setattr(platform, "system", lambda: "Linux")
        return opened

    @staticmethod
    def _agent(gui_log_window: bool) -> SerenaAgent:
        """
        :param gui_log_window: whether the agent's configuration enables the GUI log window
        :return: an agent with no project and no dashboard
        """
        return SerenaAgent(project=None, serena_config=SerenaConfig(gui_log_window=gui_log_window, web_dashboard=False))

    def test_an_agent_with_the_window_enabled_opens_it_and_ends_it_on_shutdown(self, opened: list[GuiLogViewer]) -> None:
        agent = self._agent(gui_log_window=True)
        agent.on_shutdown(timeout=0.2)

        assert len(opened) == 1
        assert None in opened[0].message_queue.queue

    def test_an_agent_with_the_window_disabled_opens_none(self, opened: list[GuiLogViewer]) -> None:
        self._agent(gui_log_window=False).on_shutdown(timeout=0.2)

        assert opened == []

    def test_an_agent_on_macos_opens_no_window_and_logs_that_it_is_unsupported(
        self, opened: list[GuiLogViewer], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr(platform, "system", lambda: "Darwin")
        with caplog.at_level(logging.WARNING):
            self._agent(gui_log_window=True).on_shutdown(timeout=0.2)

        assert opened == []
        assert "GUI log window is not supported on macOS" in caplog.text

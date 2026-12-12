"""
Tests of the GUI log viewer's queue-processing tick on a real Tk root, run on the test's own thread, and of the window
an agent opens.
"""

from __future__ import annotations

import contextlib
import gc
import linecache
import logging
import os
import platform
import sys
import threading
import tkinter as tk
import types
import urllib.parse
import weakref
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, Literal
from unittest.mock import MagicMock

import pytest

from serena import gui_log_viewer
from serena.agent import SerenaAgent
from serena.config.serena_config import SerenaConfig
from serena.gui_log_viewer import GuiLogViewer, GuiLogViewerHandler
from serena.util.logging import MemoryLogHandler


def _skip_unless_a_window_may_open() -> None:
    """
    Skips the test unless it runs on Linux with a display (Xvfb in the Linux container), the one place a test may open
    a real Tk window: on a developer's macOS desktop a window would take the foreground, and there Tk cannot run off the
    main thread either.
    """
    if not sys.platform.startswith("linux"):
        pytest.skip("a real Tk window is opened only on Linux under Xvfb; this platform's desktop is not a test display")
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        pytest.skip("no display: neither DISPLAY nor WAYLAND_DISPLAY is set (run under xvfb-run), so Tk cannot open a window")


def _bundled_library(name: str, version: float, marker: str) -> Path | None:
    """
    :param name: the library's directory prefix, ``tcl`` or ``tk``
    :param version: the library's version, :data:`tkinter.TclVersion` or :data:`tkinter.TkVersion`
    :param marker: the script that marks the library directory, ``init.tcl`` or ``tk.tcl``
    :return: the Tcl or Tk script library of that version bundled with the interpreter, if there is one
    """
    library = Path(sys.base_prefix, "lib", f"{name}{version}")
    return library if (library / marker).is_file() else None


def _menu_labels(menubar: tk.Menu) -> list[str]:
    """
    :param menubar: a menu bar, read on its Tk thread or after its event loop has run
    :return: the labels of the menu bar's entries, without any tear-off entry
    """
    return [menubar.entrycget(index, "label") for index in range(menubar.index("end") + 1) if menubar.type(index) != "tearoff"]


class _LoggedMessage(logging.Handler):
    """
    A root log handler that records, for each record whose message contains a text, the thread that handles it and the
    message, and sets :attr:`emitted` once it has handled ``count`` of them.
    """

    def __init__(self, text: str, count: int = 1) -> None:
        super().__init__()
        self._text = text
        self._count = count
        self.threads: list[threading.Thread] = []
        self.messages: list[str] = []
        self.emitted = threading.Event()

    def emit(self, record: logging.LogRecord) -> None:
        if self._text in record.getMessage():
            self.threads.append(threading.current_thread())
            self.messages.append(record.getMessage())
            if len(self.threads) >= self._count:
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


class _HeldLoggedMessage(_LoggedMessage):
    """
    A :class:`_LoggedMessage` that holds the thread handing it a record whose message contains its text until
    ``released`` is set, then records whether ``returned`` was set by then.
    """

    def __init__(self, text: str, returned: threading.Event, released: threading.Event) -> None:
        super().__init__(text)
        self._returned, self._released = returned, released
        self.returned_when_released: list[bool] = []

    def emit(self, record: logging.LogRecord) -> None:
        if self._text in record.getMessage():
            self._released.wait(timeout=5.0)
            self.returned_when_released.append(self._returned.is_set())
        super().emit(record)


_EVENT_LOOP_BOUND_MS = 5000
"""
The longest a test's event loop runs once its menu bar shows the Dashboard cascade.
"""


def _on_dashboard_shown(
    monkeypatch: pytest.MonkeyPatch, viewer: GuiLogViewer, on_dashboard: Callable[[tk.Menu], None], bound_ms: int | None
) -> None:
    """
    Calls ``on_dashboard`` with the viewer's menu bar, on the viewer's Tk thread, when the viewer's root first receives
    the ``<<DashboardMenuShown>>`` virtual event, once the menu bar shows the Dashboard cascade as Tk's menu query
    reports it.

    :param monkeypatch: the test's monkeypatch
    :param viewer: the viewer whose Dashboard menu is observed
    :param on_dashboard: called with the menu bar once the Dashboard cascade is shown
    :param bound_ms: if given, the event loop ends this long after, so a broken tick chain cannot hang the test
    """
    shown = threading.Event()

    def menu_shown(event: tk.Event) -> None:
        menubar = viewer.menubar
        if menubar is not None and not shown.is_set() and "Dashboard" in _menu_labels(menubar):
            shown.set()
            if bound_ms is not None:
                menubar.after(bound_ms, menubar.quit)
            on_dashboard(menubar)

    _bind_on_each_root(monkeypatch, "<<DashboardMenuShown>>", menu_shown)


def _bind_on_each_root(monkeypatch: pytest.MonkeyPatch, sequence: str, handler: Callable[[tk.Event], None]) -> None:
    """
    Binds ``handler`` to ``sequence`` on each Tk root the test creates from now on, through a subclass of
    :class:`tkinter.Tk`.

    :param monkeypatch: the test's monkeypatch
    :param sequence: the event sequence to bind
    :param handler: the handler bound on each root
    """

    class _BoundTk(tk.Tk):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.bind(sequence, handler)

    monkeypatch.setattr(tk, "Tk", _BoundTk)


def _on_idle_once_running(monkeypatch: pytest.MonkeyPatch, callbacks: list[Callable[[], object]]) -> None:
    """
    Calls the callbacks in order, on the Tk thread, once the event loop of each Tk root the test creates from now on is
    idle, through a subclass of :class:`tkinter.Tk`.

    :param monkeypatch: the test's monkeypatch
    :param callbacks: the callbacks to call
    """

    class _IdleTk(tk.Tk):
        def __init__(self, *arguments: Any, **keyword_arguments: Any) -> None:
            super().__init__(*arguments, **keyword_arguments)
            for callback in callbacks:
                self.after_idle(callback)

    monkeypatch.setattr(tk, "Tk", _IdleTk)


class _WindowAtClose:
    """
    What the window of the last Tk root destroyed since the test began showed as it was destroyed: the text of its text
    widgets, the spans of that text highlighted as tool names, the fractions of the text at which its view begins and
    ends, the number of labels showing an image, the labels of its menu bar and the text on the clipboard. It is
    recorded on the root's Tk thread through a subclass of :class:`tkinter.Tk`, so a root made by a later
    :func:`_bind_on_each_root` is recorded too.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.text = ""
        self.highlighted: list[str] = []
        self.view: tuple[float, float] | None = None
        self.image_labels = 0
        self.menu_labels: list[str] | None = None
        self.clipboard: str | None = None
        window_at_close = self

        class _RecordedTk(tk.Tk):
            def destroy(self) -> None:
                window_at_close._record(self)
                super().destroy()

        monkeypatch.setattr(tk, "Tk", _RecordedTk)

    def _record(self, root: tk.Tk) -> None:
        """
        :param root: the root about to be destroyed, on its Tk thread
        """
        widgets = list(self._descendants(root))
        for text_widget in (widget for widget in widgets if isinstance(widget, tk.Text)):
            self.text += text_widget.get("1.0", "end")
            ranges = text_widget.tag_ranges("TOOL_NAME")
            self.highlighted += [text_widget.get(start, end) for start, end in zip(ranges[::2], ranges[1::2], strict=True)]
            self.view = text_widget.yview()
        self.image_labels = sum(1 for widget in widgets if isinstance(widget, tk.Label) and widget.cget("image"))
        menu = root.cget("menu")
        self.menu_labels = _menu_labels(root.nametowidget(menu)) if menu else None
        try:
            self.clipboard = root.clipboard_get()
        except tk.TclError:
            # the clipboard holds no text
            self.clipboard = None

    @classmethod
    def _descendants(cls, widget: tk.Misc) -> Iterator[tk.Misc]:
        """
        :param widget: a widget
        :return: the widget's descendants, depth first
        """
        for child in widget.winfo_children():
            yield child
            yield from cls._descendants(child)


class _TkObjectLifetimes:
    """
    The threads on which the Tk objects that the test creates from now on are released: each root, widget, image and
    variable is counted as tkinter constructs it, and the thread that releases it is recorded by a finalizer.
    """

    _CONSTRUCTED_TYPES = (tk.Tk, tk.BaseWidget, tk.Image, tk.Variable)

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.created = 0
        self.released_on: list[threading.Thread] = []
        for constructed_type in self._CONSTRUCTED_TYPES:
            monkeypatch.setattr(constructed_type, "__init__", self._counting(constructed_type.__init__))

    def _counting(self, constructor: Callable[..., None]) -> Callable[..., None]:
        """
        :param constructor: a tkinter constructor
        :return: the constructor, counting each object it constructs and recording the thread that releases it
        """

        def counting_constructor(instance: object, *arguments: Any, **keyword_arguments: Any) -> None:
            constructor(instance, *arguments, **keyword_arguments)
            self.created += 1
            weakref.finalize(instance, lambda: self.released_on.append(threading.current_thread()))

        return counting_constructor


_TCL_TK_LIBRARIES = (("TCL_LIBRARY", "tcl", tk.TclVersion, "init.tcl"), ("TK_LIBRARY", "tk", tk.TkVersion, "tk.tcl"))
"""
For the Tcl and Tk script libraries: the environment variable that names one, its directory prefix, its version and the
script that marks its directory.
"""


@pytest.fixture
def real_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Admits a test that opens a real window, which is skipped unless :func:`_skip_unless_a_window_may_open` admits it.
    The interpreter's bundled Tcl and Tk libraries are named through TCL_LIBRARY and TK_LIBRARY, which Tk needs to find
    them.
    """
    _skip_unless_a_window_may_open()
    for variable, name, version, marker in _TCL_TK_LIBRARIES:
        library = _bundled_library(name, version, marker)
        if library is not None and variable not in os.environ:
            monkeypatch.setenv(variable, str(library))


@pytest.fixture
def viewer(real_window: None) -> GuiLogViewer:
    """
    :return: a dashboard-mode viewer, for a test that opens a real window
    """
    return GuiLogViewer("dashboard")


@pytest.fixture
def tk_object_lifetimes(real_window: None, monkeypatch: pytest.MonkeyPatch) -> _TkObjectLifetimes:
    """
    :return: the threads on which the Tk objects that the test creates from now on are released, for a test that opens a
        real window
    """
    return _TkObjectLifetimes(monkeypatch)


@pytest.fixture
def window_at_close(monkeypatch: pytest.MonkeyPatch) -> _WindowAtClose:
    """
    :return: what the window of the last Tk root the test destroys shows as it is destroyed
    """
    return _WindowAtClose(monkeypatch)


@pytest.fixture
def started_threads(monkeypatch: pytest.MonkeyPatch) -> list[threading.Thread]:
    """
    :return: the threads the viewer's module starts from here on, each recorded as it starts; a thread started by any
        other module of the process is not recorded
    """
    started: list[threading.Thread] = []

    class RecordedThread(threading.Thread):
        def start(self) -> None:
            started.append(self)
            super().start()

    monkeypatch.setattr(gui_log_viewer, "threading", types.SimpleNamespace(Thread=RecordedThread))
    return started


class TestProcessTick:
    """
    The viewer's tick, driven by run_gui's event loop on the test's thread until the queued exit sentinel stops it,
    and observed through what its window shows as it closes, its menu bar while the event loop runs, and stderr. Every
    test opens a real window.
    """

    _URL = "http://localhost:1/dashboard/index.html"

    def test_a_posted_url_adds_the_dashboard_menu_and_queued_logs_are_drained(
        self, viewer: GuiLogViewer, window_at_close: _WindowAtClose
    ) -> None:
        viewer.post_dashboard_url(self._URL)
        viewer.message_queue.put("INFO first log line")
        viewer.message_queue.put(None)

        viewer.run_gui()

        assert window_at_close.menu_labels == ["Server", "Dashboard"]
        assert "INFO first log line" in window_at_close.text

    def test_the_tick_that_adds_the_dashboard_menu_tells_the_root_it_is_shown(
        self, viewer: GuiLogViewer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        labels: list[list[str]] = []
        _on_dashboard_shown(monkeypatch, viewer, lambda menubar: labels.append(_menu_labels(menubar)), None)
        viewer.post_dashboard_url(self._URL)
        viewer.message_queue.put(None)

        viewer.run_gui()

        assert labels == [["Server", "Dashboard"]]

    def test_without_a_posted_url_no_dashboard_menu_is_added(self, viewer: GuiLogViewer, window_at_close: _WindowAtClose) -> None:
        viewer.message_queue.put(None)

        viewer.run_gui()

        assert window_at_close.menu_labels == ["Server"]

    def test_an_agent_starting_its_dashboard_manager_posts_the_url_to_its_viewer(
        self, viewer: GuiLogViewer, window_at_close: _WindowAtClose
    ) -> None:
        config = SerenaConfig(
            gui_log_window=False,
            web_dashboard=True,
            web_dashboard_open_on_launch=False,
            web_dashboard_interface="browser",
            # a dashboard listening on all addresses is reached through localhost, as _URL names it
            web_dashboard_listen_address="0.0.0.0",
            log_level=logging.ERROR,
        )
        agent = SerenaAgent(project=None, serena_config=config, gui_log_viewer=viewer)
        try:
            url = agent.wait_for_dashboard_url()
            viewer.message_queue.put(None)
            viewer.run_gui()
        finally:
            agent.on_shutdown(timeout=5)

        assert window_at_close.menu_labels == ["Server", "Dashboard"]
        assert url is not None and urllib.parse.urlsplit(url).hostname == "localhost"

    def test_a_tick_finding_the_queue_empty_schedules_the_next_tick(
        self, viewer: GuiLogViewer, window_at_close: _WindowAtClose, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def log_once_idle(menubar: tk.Menu) -> None:
            # runs on the Tk thread once the tick that applies the URL, and finds no message, has returned
            menubar.after_idle(lambda: (viewer.message_queue.put("INFO logged after an empty tick"), viewer.message_queue.put(None)))

        _on_dashboard_shown(monkeypatch, viewer, log_once_idle, _EVENT_LOOP_BOUND_MS)
        viewer.post_dashboard_url(self._URL)

        viewer.run_gui()

        assert "INFO logged after an empty tick" in window_at_close.text

    def test_a_url_that_fails_to_apply_is_logged_off_the_tk_thread_and_the_next_tick_continues(
        self, viewer: GuiLogViewer, window_at_close: _WindowAtClose, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def refuse(url: str) -> None:
            raise tk.TclError("the menu bar refused the Dashboard cascade")

        logged = _LoggedMessage("the menu bar refused the Dashboard cascade")
        monkeypatch.setattr(viewer, "set_dashboard_url", refuse)
        viewer.post_dashboard_url(self._URL)
        viewer.message_queue.put("INFO after the refused URL")
        viewer.message_queue.put(None)
        with logged.attached():
            # run_gui runs Tk on the test's thread
            viewer.run_gui()
            assert logged.emitted.wait(timeout=5.0), "the refused URL was not logged"

        assert logged.threads[0] is not threading.current_thread()
        assert "INFO after the refused URL" in window_at_close.text

    def test_a_url_refused_while_the_viewers_logger_is_above_error_is_not_logged(
        self,
        viewer: GuiLogViewer,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        started_threads: list[threading.Thread],
    ) -> None:
        def refuse(url: str) -> None:
            raise tk.TclError(f"the menu bar refused {url}")

        logged = _LoggedMessage("the menu bar refused")
        monkeypatch.setattr(viewer, "set_dashboard_url", refuse)
        viewer.post_dashboard_url(self._URL)
        viewer.message_queue.put(None)
        # caplog restores the logger's level when the block ends, once the log thread has handed over every message
        with caplog.at_level(logging.CRITICAL, logger="serena.gui_log_viewer"), logged.attached():
            viewer.run_gui()
            for thread in started_threads:
                thread.join(timeout=5.0)
            assert [thread.name for thread in started_threads if thread.is_alive()] == []

        assert logged.messages == []

    def test_run_gui_returns_while_its_log_thread_is_held_handing_a_record_to_a_handler(
        self, viewer: GuiLogViewer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        returned, released = threading.Event(), threading.Event()
        held = _HeldLoggedMessage("the menu bar refused", returned, released)

        def refuse(url: str) -> None:
            raise tk.TclError("the menu bar refused the Dashboard cascade")

        monkeypatch.setattr(viewer, "set_dashboard_url", refuse)
        viewer.post_dashboard_url(self._URL)
        viewer.message_queue.put(None)
        with held.attached():
            viewer.run_gui()
            returned.set()
            released.set()
            assert held.emitted.wait(timeout=5.0), "the refused URL was not handled"

        assert held.returned_when_released == [True]

    def test_two_copy_url_commands_copy_the_url_and_are_logged_by_one_thread_other_than_the_tk_thread(
        self, viewer: GuiLogViewer, window_at_close: _WindowAtClose, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        def copy_url_twice(menubar: tk.Menu) -> None:
            # runs on the Tk thread, as two clicks on Dashboard → Copy URL do
            dashboard_menu = menubar.nametowidget(menubar.entrycget("Dashboard", "menu"))
            dashboard_menu.invoke("Copy URL")
            dashboard_menu.invoke("Copy URL")
            viewer.message_queue.put(None)

        logged = _LoggedMessage("Copied dashboard URL to clipboard", count=2)
        _on_dashboard_shown(monkeypatch, viewer, copy_url_twice, _EVENT_LOOP_BOUND_MS)
        viewer.post_dashboard_url(self._URL)
        with caplog.at_level(logging.INFO, logger="serena.gui_log_viewer"), logged.attached():
            # run_gui runs Tk on the test's thread
            viewer.run_gui()
            assert logged.emitted.wait(timeout=5.0), "the copied URL was not logged twice"

        assert logged.threads[0] is logged.threads[1]
        assert logged.threads[0] is not threading.current_thread()
        assert window_at_close.clipboard == self._URL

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
            menubar.nametowidget(menubar.entrycget("Server", "menu")).invoke("Shutdown")
            finished_at_return.append(finished.is_set())
            viewer.message_queue.put(None)

        viewer.shutdown_handler = held_shutdown
        _on_dashboard_shown(monkeypatch, viewer, invoke_shutdown, _EVENT_LOOP_BOUND_MS)
        viewer.post_dashboard_url(self._URL)
        viewer.run_gui()
        released.set()

        assert finished_at_return == [False]
        assert finished.wait(timeout=2.0)

    def test_the_shutdown_command_without_a_shutdown_handler_leaves_the_event_loop_running(
        self, viewer: GuiLogViewer, window_at_close: _WindowAtClose, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def invoke_shutdown(menubar: tk.Menu) -> None:
            menubar.nametowidget(menubar.entrycget("Server", "menu")).invoke("Shutdown")
            viewer.message_queue.put("INFO after the shutdown command")
            viewer.message_queue.put(None)

        _on_dashboard_shown(monkeypatch, viewer, invoke_shutdown, _EVENT_LOOP_BOUND_MS)
        viewer.post_dashboard_url(self._URL)
        viewer.run_gui()

        assert "INFO after the shutdown command" in window_at_close.text

    def test_an_error_viewer_has_no_menu_bar_and_shows_its_messages(self, viewer: GuiLogViewer, window_at_close: _WindowAtClose) -> None:
        error_viewer = GuiLogViewer("error")
        # a posted URL finds no menu bar to add the Dashboard menu to
        error_viewer.post_dashboard_url(self._URL)
        error_viewer.message_queue.put("ERROR the fatal error")
        error_viewer.message_queue.put(None)

        error_viewer.run_gui()

        assert window_at_close.menu_labels is None
        assert "ERROR the fatal error" in window_at_close.text

    def test_a_logo_tk_cannot_load_is_reported_and_the_window_still_shows_messages(
        self,
        viewer: GuiLogViewer,
        window_at_close: _WindowAtClose,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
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
        assert "INFO shown without the logo" in window_at_close.text
        assert window_at_close.image_labels == 0

    def test_a_window_shows_its_logo(self, viewer: GuiLogViewer, window_at_close: _WindowAtClose) -> None:
        viewer.message_queue.put(None)

        viewer.run_gui()

        assert window_at_close.image_labels == 1

    def test_each_tool_name_in_a_message_is_highlighted_on_whichever_line_it_is(
        self, viewer: GuiLogViewer, window_at_close: _WindowAtClose
    ) -> None:
        viewer.set_tool_names(["find_symbol", "rename"])
        viewer.message_queue.put("INFO calling find_symbol\nthen find_symbol again and rename")
        viewer.message_queue.put(None)

        viewer.run_gui()

        assert window_at_close.highlighted == ["find_symbol", "find_symbol", "rename"]

    def test_a_view_at_the_end_of_the_text_follows_the_messages_added(self, viewer: GuiLogViewer, window_at_close: _WindowAtClose) -> None:
        for index in range(300):
            viewer.message_queue.put(f"INFO message {index}")
        viewer.message_queue.put(None)

        viewer.run_gui()

        assert window_at_close.view is not None and window_at_close.view[1] == 1.0
        assert window_at_close.highlighted == []

    def test_a_view_scrolled_away_from_the_end_stays_where_it_is_as_messages_are_added(
        self, viewer: GuiLogViewer, window_at_close: _WindowAtClose, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def scroll_to_the_top_then_add_a_message() -> None:
            # runs on the Tk thread once the tick that showed the first messages has returned
            assert viewer.text_widget is not None
            viewer.text_widget.yview_moveto(0.0)
            viewer.message_queue.put("INFO added while the view is at the top")
            viewer.message_queue.put(None)

        for index in range(300):
            viewer.message_queue.put(f"INFO message {index}")
        _on_dashboard_shown(monkeypatch, viewer, lambda menubar: menubar.after_idle(scroll_to_the_top_then_add_a_message), None)
        viewer.post_dashboard_url(self._URL)

        viewer.run_gui()

        assert "INFO added while the view is at the top" in window_at_close.text
        assert window_at_close.view is not None and window_at_close.view[0] == 0.0

    def test_a_message_that_fails_to_render_is_reported_and_the_next_tick_continues(
        self, viewer: GuiLogViewer, window_at_close: _WindowAtClose, capsys: pytest.CaptureFixture[str]
    ) -> None:
        viewer.message_queue.put(123)
        viewer.message_queue.put("INFO after the failure")
        viewer.message_queue.put(None)

        viewer.run_gui()

        assert "Error processing message queue" in capsys.readouterr().err
        assert "INFO after the failure" in window_at_close.text


def _raise_caused_by_a_first_failure() -> None:
    try:
        raise KeyError("the first failure")
    except KeyError as error:
        raise RuntimeError("the Tk callback failed") from error


def _raise_while_handling_a_first_failure() -> None:
    try:
        raise KeyError("the first failure")
    except KeyError:
        raise RuntimeError("the Tk callback failed")


def _raise_caused_by_a_failure_it_caused() -> None:
    failure, first_failure = RuntimeError("the Tk callback failed"), KeyError("the first failure")
    first_failure.__cause__ = failure
    raise failure from first_failure


def _raise_caused_by_a_failure_it_caused_while_handling_a_first_failure() -> None:
    failure = RuntimeError("the Tk callback failed")
    try:
        raise KeyError("the first failure")
    except KeyError:
        try:
            raise ValueError("the second failure")
        except ValueError as second_failure:
            second_failure.__cause__ = failure
            second_failure.__suppress_context__ = False
            failure.__cause__ = second_failure
    raise failure


class _UnprintableError(Exception):
    def __str__(self) -> str:
        raise ValueError("this exception cannot be printed")


class TestWindowRelease:
    """
    The Tk objects of a viewer's window run on a thread of its own, observed through the thread each is released on.
    Every test opens a real window.
    """

    @staticmethod
    def _run_on_its_own_thread(viewer: GuiLogViewer) -> threading.Thread:
        """
        :param viewer: a viewer whose event loop the test has arranged to end
        :return: the thread that ``start()`` ran the viewer on, once it has ended; garbage is not collected automatically
            meanwhile, so a Tk object is released only when its last reference is dropped
        """
        gc.disable()
        try:
            viewer.start()
            assert viewer.log_thread is not None
            viewer.log_thread.join(timeout=5.0)
        finally:
            gc.enable()
        assert not viewer.log_thread.is_alive(), "the viewer's thread did not end"
        return viewer.log_thread

    @pytest.mark.parametrize("mode", ["dashboard", "error"])
    def test_a_viewer_stopped_on_its_own_thread_releases_every_tk_object_on_that_thread_before_it_ends(
        self, monkeypatch: pytest.MonkeyPatch, tk_object_lifetimes: _TkObjectLifetimes, mode: Literal["dashboard", "error"]
    ) -> None:
        viewer = GuiLogViewer(mode)
        viewer.post_dashboard_url("http://localhost:1/dashboard/index.html")
        viewer.message_queue.put("INFO shown before the window closes")
        _on_idle_once_running(monkeypatch, [viewer.stop])

        thread = self._run_on_its_own_thread(viewer)

        assert tk_object_lifetimes.created > 0
        assert tk_object_lifetimes.released_on == [thread] * tk_object_lifetimes.created

    def test_a_tk_callback_that_raises_is_logged_off_the_tk_thread_and_leaves_no_tk_object_alive(
        self, monkeypatch: pytest.MonkeyPatch, tk_object_lifetimes: _TkObjectLifetimes
    ) -> None:
        def fail() -> None:
            raise RuntimeError("the Tk callback failed")

        viewer, logged = GuiLogViewer("dashboard"), _LoggedMessage("the Tk callback failed")
        _on_idle_once_running(monkeypatch, [fail, viewer.stop])
        with logged.attached():
            thread = self._run_on_its_own_thread(viewer)
            assert logged.emitted.wait(timeout=5.0), "the callback's exception was not logged"

        assert tk_object_lifetimes.released_on == [thread] * tk_object_lifetimes.created
        assert logged.threads[0] not in (thread, threading.current_thread())

    def test_a_tk_callback_that_raises_is_logged_with_its_traceback_and_the_source_line_that_raised(
        self, monkeypatch: pytest.MonkeyPatch, real_window: None
    ) -> None:
        def fail() -> None:
            raise RuntimeError("the Tk callback failed")

        viewer, logged = GuiLogViewer("dashboard"), _LoggedMessage("the Tk callback failed")
        _on_idle_once_running(monkeypatch, [fail, viewer.stop])
        with logged.attached():
            self._run_on_its_own_thread(viewer)
            assert logged.emitted.wait(timeout=5.0), "the callback's exception was not logged"

        assert "Traceback (most recent call last):" in logged.messages[0]
        assert 'raise RuntimeError("the Tk callback failed")' in logged.messages[0]
        assert logged.messages[0].rstrip().endswith("RuntimeError: the Tk callback failed")

    @pytest.mark.parametrize(
        ("fail", "joint"),
        [
            (_raise_caused_by_a_first_failure, "The above exception was the direct cause of the following exception:"),
            (_raise_while_handling_a_first_failure, "During handling of the above exception, another exception occurred:"),
            (_raise_caused_by_a_failure_it_caused, "The above exception was the direct cause of the following exception:"),
            (
                _raise_caused_by_a_failure_it_caused_while_handling_a_first_failure,
                "During handling of the above exception, another exception occurred:",
            ),
        ],
    )
    def test_a_tk_callback_that_raises_from_another_exception_is_logged_with_each_exception_once_in_the_order_raised(
        self, monkeypatch: pytest.MonkeyPatch, real_window: None, fail: Callable[[], None], joint: str
    ) -> None:
        viewer, logged = GuiLogViewer("dashboard"), _LoggedMessage("the Tk callback failed")
        _on_idle_once_running(monkeypatch, [fail, viewer.stop])
        with logged.attached():
            self._run_on_its_own_thread(viewer)
            assert logged.emitted.wait(timeout=5.0), "the callback's exception was not logged"

        lines = logged.messages[0].splitlines()
        first_failure, joined, failure = (
            lines.index("KeyError: 'the first failure'"),
            lines.index(joint),
            lines.index("RuntimeError: the Tk callback failed"),
        )
        assert first_failure < joined < failure
        assert lines.count("RuntimeError: the Tk callback failed") == lines.count("KeyError: 'the first failure'") == 1

    @pytest.mark.parametrize(
        ("exception", "last_line"),
        [
            (RuntimeError(), "RuntimeError"),
            (_UnprintableError(), f"{__name__}._UnprintableError: <exception str() failed>"),
        ],
    )
    def test_a_tk_callback_that_raises_an_exception_without_a_printable_message_is_logged_with_its_type_last(
        self, monkeypatch: pytest.MonkeyPatch, real_window: None, exception: Exception, last_line: str
    ) -> None:
        def fail() -> None:
            raise exception

        viewer, logged = GuiLogViewer("dashboard"), _LoggedMessage("Exception in a Tk callback")
        _on_idle_once_running(monkeypatch, [fail, viewer.stop])
        with logged.attached():
            self._run_on_its_own_thread(viewer)
            assert logged.emitted.wait(timeout=5.0), "the callback's exception was not logged"

        assert logged.messages[0].splitlines()[-1] == last_line

    def test_a_tk_callback_that_raises_is_reported_without_the_tk_thread_reading_a_source_file(
        self, monkeypatch: pytest.MonkeyPatch, real_window: None
    ) -> None:
        def fail() -> None:
            raise RuntimeError("the Tk callback failed")

        stat, read_on = os.stat, []

        def recording_stat(path: Any, *arguments: Any, **keyword_arguments: Any) -> os.stat_result:
            if isinstance(path, str) and path == __file__:
                read_on.append(threading.current_thread())
            return stat(path, *arguments, **keyword_arguments)

        linecache.getline(__file__, 1)
        monkeypatch.setattr(os, "stat", recording_stat)
        viewer, logged = GuiLogViewer("dashboard"), _LoggedMessage("the Tk callback failed")
        _on_idle_once_running(monkeypatch, [fail, viewer.stop])
        with logged.attached():
            thread = self._run_on_its_own_thread(viewer)
            assert logged.emitted.wait(timeout=5.0), "the callback's exception was not logged"

        assert thread not in read_on


class TestViewerWithoutWindow:
    """
    What a viewer does before and without a Tk window, observed through its message queue, stderr and its running
    flag; none of these tests opens a window.
    """

    def test_a_viewer_over_a_memory_log_handler_queues_its_earlier_and_later_messages(self) -> None:
        handler, earlier, later = MemoryLogHandler(), threading.Event(), threading.Event()
        handler.add_emit_callback(lambda message: earlier.set())
        handler.handle(logging.makeLogRecord({"msg": "logged before the viewer", "levelno": logging.INFO}))
        assert earlier.wait(timeout=5.0), "the earlier message was not buffered"
        viewer = GuiLogViewer("dashboard", memory_log_handler=handler)
        # runs after the viewer's own callback, which queues the message
        handler.add_emit_callback(lambda message: later.set())
        handler.handle(logging.makeLogRecord({"msg": "logged after the viewer", "levelno": logging.INFO}))
        assert later.wait(timeout=5.0), "the later message was not emitted"
        handler.close()

        queued = "\n".join(str(viewer.message_queue.get_nowait()) for _ in range(viewer.message_queue.qsize()))
        assert "logged before the viewer" in queued
        assert "logged after the viewer" in queued

    def test_a_record_a_logger_hands_a_viewers_handler_is_queued_on_the_viewer(self) -> None:
        viewer = GuiLogViewer("dashboard")
        viewer.running = True  # the handler then starts no window
        logger = logging.getLogger("test.gui.viewer")
        logger.propagate = False
        logger.handlers = [GuiLogViewerHandler(viewer)]
        logger.setLevel(logging.INFO)

        logger.info("logged to the viewer")

        assert str(viewer.message_queue.get_nowait()).endswith("logged to the viewer")

    def test_a_viewer_without_a_memory_log_handler_queues_nothing(self) -> None:
        assert GuiLogViewer("dashboard").message_queue.empty()

    def test_a_window_tk_cannot_open_is_reported_and_the_viewer_stops_running(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        def refuse_window() -> tk.Tk:
            raise tk.TclError("no display name and no $DISPLAY environment variable")

        monkeypatch.setattr(tk, "Tk", refuse_window)
        viewer = GuiLogViewer("dashboard")

        viewer.run_gui()

        assert "Error in GUI thread: no display name" in capsys.readouterr().err
        assert not viewer.running

    def test_a_viewer_that_is_built_starts_no_thread(self, started_threads: list[threading.Thread]) -> None:
        GuiLogViewer("dashboard")

        assert started_threads == []

    def test_each_run_gui_whose_window_tk_cannot_open_starts_a_log_thread_of_its_own_that_ends(
        self, monkeypatch: pytest.MonkeyPatch, started_threads: list[threading.Thread]
    ) -> None:
        def refuse_window() -> tk.Tk:
            raise tk.TclError("no display name and no $DISPLAY environment variable")

        monkeypatch.setattr(tk, "Tk", refuse_window)
        viewer = GuiLogViewer("dashboard")

        viewer.run_gui()
        viewer.run_gui()

        for thread in started_threads:
            thread.join(timeout=1.0)
        assert len(started_threads) == 2
        assert [thread.name for thread in started_threads if thread.is_alive()] == []


class TestAgentGuiLogWindow:
    """
    The GUI log window an agent opens on construction, observed through the agent's log and the viewer's Tk thread.
    Only the tests that open a real window are gated to Linux with a display.
    """

    @staticmethod
    def _agent(gui_log_window: bool, gui_log_viewer: GuiLogViewer | None = None) -> SerenaAgent:
        """
        :param gui_log_window: whether the agent's configuration enables the GUI log window
        :param gui_log_viewer: the viewer to give the agent, if any
        :return: an agent with no project and no dashboard
        """
        config = SerenaConfig(gui_log_window=gui_log_window, web_dashboard=False)
        return SerenaAgent(project=None, serena_config=config, gui_log_viewer=gui_log_viewer)

    def test_an_agent_with_the_window_disabled_opens_none(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.DEBUG, logger="serena.agent"):
            self._agent(gui_log_window=False).on_shutdown(timeout=0.2)

        assert "GUI window is disabled" in caplog.text
        assert "Opening GUI window" not in caplog.text

    def test_an_agent_given_a_viewer_gives_it_its_tool_names(self) -> None:
        viewer = GuiLogViewer("dashboard")

        agent = self._agent(gui_log_window=False, gui_log_viewer=viewer)
        agent.on_shutdown(timeout=0.2)

        assert agent.get_exposed_tool_instances() != []
        assert {tool.get_name() for tool in agent.get_exposed_tool_instances()} <= set(viewer.tool_names)

    def test_an_agent_on_macos_opens_no_window_and_logs_that_it_is_unsupported(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr(platform, "system", lambda: "Darwin")
        with caplog.at_level(logging.WARNING):
            self._agent(gui_log_window=True).on_shutdown(timeout=0.2)

        assert "GUI log window is not supported on macOS" in caplog.text

    def test_an_agent_with_the_window_enabled_opens_it(self, viewer: GuiLogViewer, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.INFO, logger="serena.agent"):
            agent = self._agent(gui_log_window=True)
        try:
            opened = agent.gui_log_viewer
            window_running = opened is not None and opened.log_thread is not None and opened.log_thread.is_alive()
        finally:
            agent.on_shutdown(timeout=0.2)

        assert "Opening GUI window" in caplog.text
        assert window_running

    def test_an_agent_shut_down_ends_the_window_it_posts_to(self, viewer: GuiLogViewer, monkeypatch: pytest.MonkeyPatch) -> None:
        shown = threading.Event()
        # a viewer of its own, whose Tk objects live and end on its own thread; the fixture only gates the test
        own = GuiLogViewer("dashboard")
        _on_dashboard_shown(monkeypatch, own, lambda menubar: shown.set(), None)
        own.post_dashboard_url("http://localhost:1/dashboard/index.html")
        agent = self._agent(gui_log_window=False, gui_log_viewer=own)
        own.start()
        assert shown.wait(timeout=5.0), "the window did not show the posted URL"

        agent.on_shutdown(timeout=0.2)

        assert own.log_thread is not None
        own.log_thread.join(timeout=5.0)
        assert not own.log_thread.is_alive()


def test_a_gui_log_viewer_handler_log_call_returns_while_another_thread_holds_the_handlers_lock() -> None:
    added: list[str] = []
    viewer = MagicMock(running=True, add_log=added.append)
    handler = GuiLogViewerHandler(viewer)
    logger = logging.getLogger("test.gui.unlocked")
    logger.propagate = False
    logger.handlers = [handler]
    logger.setLevel(logging.INFO)
    handler.acquire()
    try:
        logging_call = threading.Thread(target=lambda: logger.info("logged past the lock"))
        logging_call.start()
        logging_call.join(timeout=2)
        returned = not logging_call.is_alive()
    finally:
        handler.release()

    assert returned, "the log call waited for the handler's lock"
    assert added[0].endswith("logged past the lock")


def test_a_gui_log_viewer_handler_does_not_send_a_record_its_filter_rejects() -> None:
    added: list[str] = []
    handler = GuiLogViewerHandler(MagicMock(running=True, add_log=added.append))
    handler.addFilter(lambda record: record.getMessage() != "rejected")
    logger = logging.getLogger("test.gui.filtered")
    logger.propagate = False
    logger.handlers = [handler]
    logger.setLevel(logging.INFO)
    for message in ("kept", "rejected"):
        logger.info(message)

    assert [message.rsplit(" - ", 1)[-1] for message in added] == ["kept"]

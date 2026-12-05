# SPDX-License-Identifier: GPL-3.0-or-later

import logging
import queue
import sys
import threading
import tkinter as tk
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum, auto
from pathlib import Path
from types import TracebackType
from typing import ClassVar, Literal

from serena import constants
from serena.util.logging import MemoryLogHandler

log = logging.getLogger(__name__)


class LogLevel(Enum):
    DEBUG = auto()
    INFO = auto()
    WARNING = auto()
    ERROR = auto()
    DEFAULT = auto()


@dataclass(frozen=True)
class _LogMessage:
    """
    A message to log as the Tk thread gives it, before any record is built.
    """

    level: int
    msg: str
    args: tuple[object, ...]


@dataclass(frozen=True)
class _CapturedException:
    """
    An exception of the chain a Tk callback raised, captured on the Tk thread without reading a file: the summaries of
    its traceback's frames, the line naming its type and message, and the text that joins it to the exception rendered
    before it. It renders as its part of the formatted traceback, reading the source lines.
    """

    introduction: str
    stack: traceback.StackSummary
    line: str

    _CAUSE: ClassVar[str] = "\nThe above exception was the direct cause of the following exception:\n\n"
    _CONTEXT: ClassVar[str] = "\nDuring handling of the above exception, another exception occurred:\n\n"

    @classmethod
    def capture(cls, exception: BaseException, predecessor: BaseException | None) -> "_CapturedException":
        """
        Captures an exception and releases its traceback's frames, clearing the local variables of each frame that has
        finished, so that no reference cycle through them keeps a Tk object for a collection on another thread.

        :param exception: the exception to capture
        :param predecessor: the exception rendered before it, which it was raised from or while handling, if any
        :return: the captured exception
        """
        introduction = ""
        if predecessor is not None:
            introduction = cls._CAUSE if predecessor is exception.__cause__ else cls._CONTEXT
        frames = [
            traceback.FrameSummary(frame.f_code.co_filename, line_number, frame.f_code.co_name, lookup_line=False)
            for frame, line_number in traceback.walk_tb(exception.__traceback__)
        ]
        traceback.clear_frames(exception.__traceback__)
        exception.__traceback__ = None
        return cls(introduction, traceback.StackSummary.from_list(frames), cls._line(exception))

    @staticmethod
    def _line(exception: BaseException) -> str:
        """
        :param exception: an exception
        :return: the line naming the exception's type, qualified by its module unless it is built in, and its message
        """
        exception_type = type(exception)
        name = exception_type.__qualname__
        if exception_type.__module__ not in ("__main__", "builtins"):
            name = f"{exception_type.__module__}.{name}"
        try:
            message = str(exception)
        except Exception:
            message = "<exception str() failed>"
        return f"{name}: {message}\n" if message else f"{name}\n"

    def __str__(self) -> str:
        header = "Traceback (most recent call last):\n" if self.stack else ""
        return self.introduction + header + "".join(self.stack.format()) + self.line


@dataclass(frozen=True)
class _CallbackFailure:
    """
    An exception a Tk callback raised, captured on the Tk thread with the exceptions it was raised from or while
    handling, without their frames and without reading a file. It renders as their formatted traceback, the exception
    raised first rendered first, reading the source lines.
    """

    chain: tuple[_CapturedException, ...]

    @classmethod
    def capture(cls, exception: BaseException) -> "_CallbackFailure":
        """
        :param exception: the exception the callback raised
        :return: the captured chain, which ends at an exception with no predecessor not already captured
        """
        chain: list[_CapturedException] = []
        captured: set[int] = set()
        current: BaseException | None = exception
        while current is not None:
            captured.add(id(current))
            predecessor = cls._predecessor(current, captured)
            chain.append(_CapturedException.capture(current, predecessor))
            current = predecessor
        return cls(tuple(reversed(chain)))

    @staticmethod
    def _predecessor(exception: BaseException, captured: set[int]) -> BaseException | None:
        """
        :param exception: an exception
        :param captured: the identities of the exceptions of the chain already captured
        :return: the exception before it in its chain, unless already captured: the one it was raised from, else, unless
            suppressed, the one being handled when it was raised
        """
        if exception.__cause__ is not None and id(exception.__cause__) not in captured:
            return exception.__cause__
        if exception.__context__ is not None and not exception.__suppress_context__ and id(exception.__context__) not in captured:
            return exception.__context__
        return None

    def __str__(self) -> str:
        return "".join(str(captured) for captured in self.chain)


class _OffTkThreadLog:
    """
    Logs on behalf of a viewer's Tk thread from a listener thread of its own, since building and handling a record may
    format the message and write a file: the Tk thread only queues each raw message, and the listener, running from
    :meth:`start` to :meth:`stop`, builds its record and hands it to this module's logger.
    """

    def __init__(self) -> None:
        self._messages: queue.Queue[_LogMessage | None] = queue.Queue()

    def start(self) -> None:
        """
        Starts a fresh listener thread with a queue of its own; called on the Tk thread, as it starts.
        """
        self._messages = queue.Queue()
        threading.Thread(target=self._hand_over, args=(self._messages,), name="GuiLogViewer-log", daemon=True).start()

    def log(self, level: int, msg: str, *args: object) -> None:
        """
        Logs the message at the level, as this module's logger would, but from the listener's thread; called on the
        Tk thread only, between :meth:`start` and :meth:`stop`.
        """
        self._messages.put_nowait(_LogMessage(level, msg, args))

    def stop(self) -> None:
        """
        Ends the listener thread once it has handed the messages queued so far to the logger, without waiting for it;
        called once per :meth:`start`, on the Tk thread.
        """
        self._messages.put_nowait(None)

    @staticmethod
    def _hand_over(messages: "queue.Queue[_LogMessage | None]") -> None:
        """
        :param messages: the queue whose messages to log at the levels the logger is enabled for, until its end is queued
        """
        while (message := messages.get()) is not None:
            if log.isEnabledFor(message.level):
                log.handle(log.makeRecord(log.name, message.level, __file__, 0, message.msg, message.args, None))


class GuiLogViewer:
    """
    A class that creates a Tkinter GUI for displaying log messages in a separate thread.
    The log viewer supports coloring based on log levels (DEBUG, INFO, WARNING, ERROR).
    It can also highlight tool names in boldface when they appear in log messages.
    """

    # colors for the different log levels
    log_colors: ClassVar[dict[LogLevel, str]] = {
        LogLevel.DEBUG: "#808080",  # Gray
        LogLevel.INFO: "#000000",  # Black
        LogLevel.WARNING: "#FF8C00",  # Dark Orange
        LogLevel.ERROR: "#FF0000",  # Red
        LogLevel.DEFAULT: "#000000",  # Black
    }

    # the Tk objects of the window, which exist only while run_gui runs, on its thread
    root: tk.Tk | None = None
    text_widget: tk.Text | None = None
    logo_image: tk.PhotoImage | None = None
    logo_label: tk.Label | None = None

    def __init__(
        self,
        mode: Literal["dashboard", "error"],
        title="Log Viewer",
        memory_log_handler: MemoryLogHandler | None = None,
        width=800,
        height=600,
        shutdown_handler: Callable[[], None] | None = None,
    ):
        """
        :param mode: the mode; if "dashboard", run a dashboard with logs and some control options; if "error", run
            a simple error log viewer (for fatal exceptions)
        :param title: the window title
        :param memory_log_handler: an optional log handler from which to obtain log messages; If not provided,
            must pass the instance to a `GuiLogViewerHandler` to add log messages.
        :param width: the initial window width
        :param height: the initial window height
        """
        self.mode = mode
        self.title = title
        self.width = width
        self.height = height
        self.message_queue: queue.SimpleQueue = queue.SimpleQueue()
        self._dashboard_url_queue: queue.Queue[str] = queue.Queue()
        self.running = False
        self.log_thread = None
        self.menubar: tk.Menu | None = None
        self.tool_names = []  # List to store tool names for highlighting
        self.shutdown_handler = shutdown_handler
        self._off_tk_log = _OffTkThreadLog()

        if memory_log_handler is not None:
            for msg in memory_log_handler.get_log_messages().messages:
                self.message_queue.put(msg)
            memory_log_handler.add_emit_callback(lambda msg: self.message_queue.put(msg))

    def start(self):
        """Start the log viewer in a separate thread."""
        if not self.running:
            self.log_thread = threading.Thread(target=self.run_gui)
            self.log_thread.daemon = True
            self.log_thread.start()
            return True
        return False

    def stop(self):
        """Stop the log viewer."""
        if self.running:
            # Add a sentinel value to the queue to signal the GUI to exit
            self.message_queue.put(None)
            return True
        return False

    def set_tool_names(self, tool_names):
        """
        Set or update the list of tool names to be highlighted in log messages.

        Args:
            tool_names (list): A list of tool name strings to highlight

        """
        self.tool_names = tool_names

    def post_dashboard_url(self, url: str) -> None:
        """
        Hands the dashboard URL to the viewer from any thread; the viewer's own thread applies it through
        :meth:`set_dashboard_url` on its next queue-processing tick.

        :param url: the URL of the dashboard
        """
        self._dashboard_url_queue.put(url)

    def set_dashboard_url(self, url: str) -> None:
        def copy_url():
            assert self.root is not None, "the Copy URL command runs only while the window is open"
            self.root.clipboard_clear()
            self.root.clipboard_append(url)
            self._off_tk_log.log(logging.INFO, "Copied dashboard URL to clipboard: %s", url)

        if self.menubar is not None:
            dashboard_menu = tk.Menu(self.menubar, tearoff=0)
            dashboard_menu.add_command(label="Copy URL", command=copy_url)
            self.menubar.add_cascade(label="Dashboard", menu=dashboard_menu)

    def add_log(self, message):
        """
        Add a log message to the viewer.

        Args:
            message (str): The log message to display

        """
        self.message_queue.put(message)

    def _determine_log_level(self, message):
        """
        Determine the log level from the message.

        Args:
            message (str): The log message

        Returns:
            LogLevel: The determined log level

        """
        message_upper = message.upper()
        if message_upper.startswith("DEBUG"):
            return LogLevel.DEBUG
        elif message_upper.startswith("INFO"):
            return LogLevel.INFO
        elif message_upper.startswith("WARNING"):
            return LogLevel.WARNING
        elif message_upper.startswith("ERROR"):
            return LogLevel.ERROR
        else:
            return LogLevel.DEFAULT

    def _process_tick(self) -> None:
        """
        One tick of the viewer's queue processing on its own thread: applies the dashboard URLs posted since the last
        tick, firing ``<<DashboardMenuShown>>`` on the root for each Dashboard menu it builds and logging any URL that Tk
        refuses from a thread of its own, since a log handler may write a file, then processes the queued log messages,
        which schedules the next tick.
        """
        assert self.root is not None, "a tick runs only while the window is open"
        while not self._dashboard_url_queue.empty():
            url = self._dashboard_url_queue.get_nowait()
            try:
                self.set_dashboard_url(url)
                if self.menubar is not None:
                    self.root.event_generate("<<DashboardMenuShown>>")
            except tk.TclError as error:
                # the error's text, so that no traceback carries this thread's frames and their Tk objects to the listener
                self._off_tk_log.log(logging.ERROR, "Could not apply the dashboard URL %s: %s", url, str(error))
        self._process_queue()

    def _process_queue(self):
        """Process messages from the queue and update the text widget."""
        assert self.root is not None and self.text_widget is not None, "the queue is processed only while the window is open"
        try:
            while not self.message_queue.empty():
                message = self.message_queue.get_nowait()

                # Check for sentinel value to exit
                if message is None:
                    self.root.quit()
                    return

                self._show_message(self.text_widget, message)

            # Schedule to check the queue again
            if self.running:
                self.root.after(100, self._process_tick)

        except Exception as error:
            print(f"Error processing message queue: {error}", file=sys.stderr)
            if self.running:
                self.root.after(100, self._process_tick)

    def _show_message(self, text_widget: tk.Text, message: str) -> None:
        """
        Appends a log message to the text widget, tagged with its log level and with its tool names highlighted, and
        keeps the widget scrolled to its end if it was there.

        :param text_widget: the window's text widget
        :param message: the log message
        """
        # whether the view is at the bottom (allowing for small floating point differences) before the message is added
        was_at_bottom = text_widget.yview()[1] > 0.99

        text_widget.configure(state=tk.NORMAL)
        start_index = text_widget.index("end-1c")
        text_widget.insert(tk.END, message + "\n", self._determine_log_level(message).name)
        self._highlight_tool_names(text_widget, message, start_index)
        text_widget.configure(state=tk.DISABLED)

        # auto-scroll to the bottom only if it was already at the bottom
        if was_at_bottom:
            text_widget.see(tk.END)

    def _highlight_tool_names(self, text_widget: tk.Text, message: str, start_index: str) -> None:
        """
        :param text_widget: the window's text widget
        :param message: a log message just inserted into the text widget
        :param start_index: the text widget's index at which the message was inserted, in line.char format
        """
        line, column = map(int, start_index.split("."))
        for tool_name in self.tool_names:
            start_offset = 0
            while (found_at := message.find(tool_name, start_offset)) != -1:
                # line/column of the tool name, from its offset in the message
                offset_line, offset_column = line, column
                for character in message[:found_at]:
                    if character == "\n":
                        offset_line, offset_column = offset_line + 1, 0
                    else:
                        offset_column += 1
                text_widget.tag_add("TOOL_NAME", f"{offset_line}.{offset_column}", f"{offset_line}.{offset_column + len(tool_name)}")
                start_offset = found_at + len(tool_name)

    def run_gui(self):
        """
        Runs the GUI on the calling thread, the viewer's Tk thread, until its event loop ends. Then it destroys the window
        and drops the viewer's references to its Tk objects, so that they and their Tcl interpreter are released on that
        thread as run_gui returns, and only then does the viewer stop running.
        """
        self.running = True
        try:
            self._off_tk_log.start()
            self._set_application_identifier()
            self.root = tk.Tk()
            self.root.report_callback_exception = self._report_callback_exception
            self._build_window(self.root)
            self.root.mainloop()
        except Exception as error:
            print(f"Error in GUI thread: {error}", file=sys.stderr)
        finally:
            self._off_tk_log.stop()
            root = self.root
            self.root = self.text_widget = self.menubar = self.logo_label = self.logo_image = None
            if root is not None:
                root.destroy()
            self.running = False

    @staticmethod
    def _set_application_identifier() -> None:
        """
        Sets the process's application user model identifier on Windows, so that the taskbar does not group the
        application with other Python-based applications; does nothing on any other platform.
        """
        if sys.platform == "win32":
            import ctypes

            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("oraios.serena")

    def _build_window(self, root: tk.Tk) -> None:
        """
        Builds the viewer's window on its root, on the Tk thread, and schedules the first queue-processing tick.

        :param root: the window's root
        """
        # its title and size, resizable, with two rows: one for the logo and one for the text
        root.title(self.title)
        root.geometry(f"{self.width}x{self.height}")
        root.columnconfigure(0, weight=1)
        root.rowconfigure(0, weight=0)
        root.rowconfigure(1, weight=1)

        # its content, its queue processing, and its close event and menu bar, depending on mode
        dashboard_path = Path(constants.SERENA_DASHBOARD_DIR)
        self._show_logo(root, dashboard_path)
        self.text_widget = self._build_text_widget(root)
        root.after(100, self._process_tick)
        if self.mode == "dashboard":
            root.protocol("WM_DELETE_WINDOW", root.iconify)
            self.menubar = self._build_menubar(root)
        else:
            root.protocol("WM_DELETE_WINDOW", self.stop)
        self._set_icons(root, dashboard_path)

    def _show_logo(self, root: tk.Tk, dashboard_path: Path) -> None:
        """
        Shows the logo in the window's first row, or reports on stderr that it cannot be loaded.

        :param root: the window's root
        :param dashboard_path: the directory holding the dashboard's images
        """
        try:
            self.logo_image = tk.PhotoImage(master=root, file=dashboard_path / "serena-logs.png")
            self.logo_label = tk.Label(root, image=self.logo_image)
            self.logo_label.grid(row=0, column=0, sticky="ew")
        except Exception as error:
            print(f"Error loading logo image: {error}", file=sys.stderr)

    def _build_text_widget(self, root: tk.Tk) -> tk.Text:
        """
        :param root: the window's root
        :return: the read-only text widget showing the log messages, with scrollbars, in the window's second row
        """
        frame = tk.Frame(root)
        frame.grid(row=1, column=0, sticky="nsew")
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        text_widget = tk.Text(frame, wrap=tk.NONE, width=self.width, height=self.height)
        text_widget.grid(row=0, column=0, sticky="nsew")
        horizontal_scrollbar = tk.Scrollbar(frame, orient=tk.HORIZONTAL, command=text_widget.xview)
        horizontal_scrollbar.grid(row=1, column=0, sticky="ew")
        vertical_scrollbar = tk.Scrollbar(frame, orient=tk.VERTICAL, command=text_widget.yview)
        vertical_scrollbar.grid(row=0, column=1, sticky="ns")
        text_widget.configure(xscrollcommand=horizontal_scrollbar.set, yscrollcommand=vertical_scrollbar.set, state=tk.DISABLED)
        for level, color in self.log_colors.items():
            text_widget.tag_configure(level.name, foreground=color)
        text_widget.tag_configure("TOOL_NAME", background="#ffff00")
        return text_widget

    def _build_menubar(self, root: tk.Tk) -> tk.Menu:
        """
        :param root: the window's root
        :return: the window's menu bar, with the Server menu and its Shutdown command
        """
        menubar = tk.Menu(root)
        server_menu = tk.Menu(menubar, tearoff=0)
        server_menu.add_command(label="Shutdown", command=self._shutdown_server)
        menubar.add_cascade(label="Server", menu=server_menu)
        root.config(menu=menubar)
        return menubar

    @staticmethod
    def _set_icons(root: tk.Tk, dashboard_path: Path) -> None:
        """
        :param root: the window's root
        :param dashboard_path: the directory holding the dashboard's images
        """
        icon_16 = tk.PhotoImage(master=root, file=dashboard_path / "serena-icon-16.png")
        icon_32 = tk.PhotoImage(master=root, file=dashboard_path / "serena-icon-32.png")
        icon_48 = tk.PhotoImage(master=root, file=dashboard_path / "serena-icon-48.png")
        root.iconphoto(False, icon_48, icon_32, icon_16)

    def _report_callback_exception(
        self, exception_type: type[BaseException], exception_value: BaseException, exception_traceback: TracebackType | None
    ) -> None:
        """
        Reports an exception that a Tk callback of the window raised from the listener's thread, in place of tkinter's
        report, which keeps the traceback, and with it the callback's Tk objects, in ``sys.last_traceback`` past the
        window's end. The Tk thread only captures the exception and its chain, without reading a file; the listener's
        log handlers format it, reading the source lines.
        """
        failure = _CallbackFailure.capture(exception_value)
        self._off_tk_log.log(logging.ERROR, "Exception in a Tk callback of the GUI log viewer:\n%s", failure)

    def _shutdown_server(self) -> None:
        """
        Starts the shutdown handler on a thread of its own, so the Tk thread returns to its event loop at once.
        """
        if self.shutdown_handler is not None:
            threading.Thread(target=self.shutdown_handler, name="GuiLogViewer-shutdown", daemon=True).start()


class GuiLogViewerHandler(logging.Handler):
    """
    A logging handler that sends log records to a ThreadedLogViewer instance.
    This handler can be integrated with Python's standard logging module
    to direct log entries to a GUI log viewer.
    """

    def __init__(
        self,
        log_viewer: GuiLogViewer,
        level=logging.NOTSET,
        format_string: str | None = "%(levelname)-5s %(asctime)-15s %(name)s:%(funcName)s:%(lineno)d - %(message)s",
    ):
        """
        Initialize the handler with a ThreadedLogViewer instance.

        Args:
            log_viewer: A ThreadedLogViewer instance that will display the logs
            level: The logging level (default: NOTSET which captures all logs)
            format_string: the format string

        """
        super().__init__(level)
        self.log_viewer = log_viewer
        self.formatter = logging.Formatter(format_string)

        # Start the log viewer if it's not already running
        if not self.log_viewer.running:
            self.log_viewer.start()

    @classmethod
    def is_instance_registered(cls) -> bool:
        for h in logging.Logger.root.handlers:
            if isinstance(h, cls):
                return True
        return False

    def handle(self, record: logging.LogRecord) -> bool:
        """
        Sends the record to the viewer unless a filter rejects it, taking no handler lock.
        """
        accepted = bool(self.filter(record))
        if accepted:
            self.emit(record)
        return accepted

    def emit(self, record):
        """
        Emit a log record to the ThreadedLogViewer.

        Args:
            record: The log record to emit

        """
        try:
            # Format the record according to the formatter
            msg = self.format(record)

            # Convert the level name to a standard format for the viewer
            level_prefix = record.levelname

            # Add the appropriate prefix if it's not already there
            if not msg.startswith(level_prefix):
                msg = f"{level_prefix}: {msg}"

            self.log_viewer.add_log(msg)

        except Exception:
            self.handleError(record)

    def close(self):
        """
        Close the handler and optionally stop the log viewer.
        """
        # We don't automatically stop the log viewer here as it might
        # be used by other handlers or directly by the application
        super().close()

    def stop_viewer(self):
        """
        Explicitly stop the associated log viewer.
        """
        if self.log_viewer.running:
            self.log_viewer.stop()


def show_fatal_exception(e: Exception):
    """
    Makes sure the given exception is shown in the GUI log viewer,
    either an existing instance or a new one.

    :param e: the exception to display
    """
    # show in new window in main thread (user must close it)
    log_viewer = GuiLogViewer("error")
    exc_info = "".join(traceback.format_exception(type(e), e, e.__traceback__))
    log_viewer.add_log(f"ERROR Fatal exception: {e}\n{exc_info}")
    log_viewer.run_gui()

# SPDX-License-Identifier: GPL-3.0-or-later

import contextlib
import functools
import http.client
import importlib
import io
import itertools
import json
import operator
import os
import queue
import selectors
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
from typing import Any, cast

import psutil
from flask import Flask, request
from PIL import Image
from sensai.util import logging
from werkzeug.serving import ThreadedWSGIServer, WSGIRequestHandler, make_server

from serena.config.serena_paths import SerenaPaths
from serena.constants import SERENA_DASHBOARD_DIR, SerenaPorts
from serena.dashboard.dashboard_viewer import SerenaDashboardViewer, open_url_in_browser
from solidlsp.util import supervise

log = logging.getLogger(__name__)


def _process(pid: int, start: str) -> psutil.Process:
    """
    :param pid: the pid of a process, learned from another process.
    :param start: that process's start time, learned with the pid, as :func:`supervise.start_time` gives it.
    :return: the process; the start time tells it from a process the kernel gave the pid to after it exited.
    :raises psutil.NoSuchProcess: when it has exited.
    """
    process = psutil.Process(pid)
    if not supervise.alive(pid, start):
        raise psutil.NoSuchProcess(pid)
    return process


def status_item_image(path: Path, thickness: float) -> Any:
    """
    Converts an image file into the NSImage a macOS status item shows, so the main thread only sets it; called off the
    main thread, where it loads AppKit and Foundation.

    :param path: the image file.
    :param thickness: the status bar's thickness, in points.
    :return: the image, scaled to a square of the thickness, as an NSImage.
    """
    side = int(thickness)
    with Image.open(path) as image:
        scaled = image.convert("RGBA").resize((side, side), Image.Resampling.LANCZOS)
    png = io.BytesIO()
    scaled.save(png, "png")
    foundation = cast(Any, importlib.import_module("Foundation"))
    appkit = cast(Any, importlib.import_module("AppKit"))
    return appkit.NSImage.alloc().initWithData_(foundation.NSData.dataWithBytes_length_(png.getvalue(), len(png.getvalue())))


@dataclass
class TrayManagedInstance:
    """A registered Serena dashboard instance managed by the tray manager."""

    port: int
    """the port on which the dashboard API is listening"""

    parent_process: psutil.Process
    """the process of the Serena agent owning this dashboard instance"""

    dashboard_url: str
    """the full URL to the dashboard frontend"""

    project: str | None
    """the name of the active project, or None if no project is activated"""

    started_at: str
    """ISO 8601 timestamp of when the agent instance was started"""


@dataclass
class _MenuEntry:
    """An item of a status item's menu."""

    title: str
    """the item's title"""

    action: Callable[[Any, Any], None] | None
    """called on the UI thread with the menu's delegate and the item when the item is chosen; None disables the item"""


def _status_item_menu_item(appkit: Any, delegate: Any, entry: _MenuEntry, tag: int) -> Any:
    """
    :param appkit: the AppKit module.
    :param delegate: the menu's delegate, whose ``open_`` runs the entry's action by the item's tag.
    :param entry: the entry the item shows.
    :param tag: the item's index among the menu's items.
    :return: the NSMenuItem of the entry, disabled when the entry has no action.
    """
    item = appkit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(entry.title, "open:" if entry.action else None, "")
    item.setEnabled_(entry.action is not None)
    item.setTarget_(delegate)
    item.setTag_(tag)
    return item


@functools.cache
def _status_item_menu_class() -> Any:
    """
    :return: the Objective-C class, defined once per process, of the delegate that fills a status item's menu from its
        ``entries`` each time it opens; called off the main thread, where it loads AppKit and objc.
    """
    appkit = cast(Any, importlib.import_module("AppKit"))
    objc = cast(Any, importlib.import_module("objc"))

    class SerenaStatusItemMenu(appkit.NSObject, protocols=[objc.protocolNamed("NSMenuDelegate")]):
        def menuNeedsUpdate_(self, menu):
            menu.removeAllItems()
            self.actions = []
            for entry in self.entries():
                menu.addItem_(_status_item_menu_item(appkit, self, entry, len(self.actions)))
                self.actions.append(entry.action)

        def open_(self, sender):
            self.actions[sender.tag()](self, sender)

    return SerenaStatusItemMenu


class _TrayIcon(ABC):
    """The icon a tray manager shows in the system tray or menu bar, with a menu of the instances it holds."""

    @abstractmethod
    def begin(self, setup: Callable[[], None]) -> None:
        """
        Arranges for the setup to run on a thread of its own once the UI loop can show the icon; called off the main
        thread, before :meth:`run`.

        :param setup: shows the icon, or stops it.
        """

    @abstractmethod
    def run(self) -> None:
        """Runs the icon's UI loop on this thread, the main thread, until :meth:`stop` (blocking)."""

    @abstractmethod
    def show(self, image_path: Path) -> bool:
        """
        Shows the icon with an image read and converted on the calling thread, off the UI thread.

        :param image_path: the image file.
        :return: whether the icon was shown; False when the loop was stopped first.
        """

    @abstractmethod
    def update_menu(self) -> None:
        """
        Shows a change of the menu's items. Called on any thread; it runs on the UI thread only what the platform's UI
        toolkit requires there.
        """

    @abstractmethod
    def stop(self) -> None:
        """Ends the UI loop; called on the UI thread."""


class _PystrayTrayIcon(_TrayIcon):
    """A tray icon pystray drives, whose module :meth:`SerenaDashboardTrayManager.start` loaded."""

    def __init__(self, menu_items: Callable[[], tuple[Any, ...]]) -> None:
        """:param menu_items: gives the menu's items each time the menu is shown."""
        self._menu_items = menu_items
        self._setup: Callable[[], None] = lambda: None
        self._icon: Any = None
        """the pystray icon, made on the thread that runs it; a stop before it is made has no effect, as pystray's own
        stop of an icon not yet running has none"""

    def begin(self, setup: Callable[[], None]) -> None:
        # pystray starts the setup's thread as its loop starts
        self._setup = setup

    def run(self) -> None:
        pystray = sys.modules["pystray"]
        self._icon = pystray.Icon("serena_tray_manager", None, "Serena", menu=pystray.Menu(self._menu_items))
        self._icon.run(setup=lambda _icon: self._setup())

    def show(self, image_path: Path) -> bool:
        image = Image.open(image_path)
        image.load()
        self._icon.icon = image
        self._icon.visible = True
        return True

    def update_menu(self) -> None:
        # off darwin, pystray takes a menu update on any thread
        if self._icon is not None:
            self._icon.update_menu()

    def stop(self) -> None:
        if self._icon is not None:
            self._icon.stop()


class _StatusItemTrayIcon(_TrayIcon):
    """
    A macOS menu bar item driven through AppKit directly. It is made off the main thread, and :meth:`run` makes its
    AppKit objects on the main thread, under the accessory activation policy, so no Dock icon shows. A click opens its
    menu, which is filled each time it opens. Its modules are those :meth:`SerenaDashboardTrayManager.start` loaded, off
    the main thread.
    """

    def __init__(self, entries: Callable[[], list[_MenuEntry]]) -> None:
        """:param entries: gives the menu's entries each time the menu opens."""
        self._entries = entries
        self._app: Any = None
        self._status_bar: Any = None
        self._item: Any = None
        self._delegate: Any = None
        self._thickness = 0.0
        self._made = threading.Event()
        """set on the main thread once the AppKit objects are made and the status bar's thickness is known"""
        self._settled = threading.Event()
        """set on the main thread once the item is shown, or once the UI loop is stopped first"""
        self._shown = False

    def begin(self, setup: Callable[[], None]) -> None:
        threading.Thread(target=setup, name="tray-setup", daemon=True).start()

    def run(self) -> None:
        self._make()
        try:
            self._app.run()
        finally:
            self._status_bar.removeStatusItem_(self._item)

    def _make(self) -> None:
        """Makes the application's accessory policy, the hidden status item and its menu; called on the main thread."""
        appkit = sys.modules["AppKit"]
        self._app = appkit.NSApplication.sharedApplication()
        self._app.setActivationPolicy_(appkit.NSApplicationActivationPolicyAccessory)
        self._status_bar = appkit.NSStatusBar.systemStatusBar()
        self._thickness = self._status_bar.thickness()
        self._item = self._status_bar.statusItemWithLength_(appkit.NSVariableStatusItemLength)
        self._item.button().setHidden_(True)
        self._delegate = _status_item_menu_class().alloc().init()
        self._delegate.entries = self._entries
        menu = appkit.NSMenu.alloc().init()
        menu.setAutoenablesItems_(False)
        menu.setDelegate_(self._delegate)
        self._item.setMenu_(menu)
        self._made.set()

    def show(self, image_path: Path) -> bool:
        self._made.wait()
        image = status_item_image(image_path, self._thickness)

        def show_image() -> None:
            if not self._settled.is_set():
                self._item.button().setImage_(image)
                self._item.button().setHidden_(False)
                self._shown = True
            self._settled.set()

        sys.modules["PyObjCTools.AppHelper"].callAfter(show_image)
        self._settled.wait()
        return self._shown

    def update_menu(self) -> None:
        """Does nothing: the menu is filled each time it opens."""

    def stop(self) -> None:
        self._settled.set()
        self._app.stop_(None)

        # stop_ takes effect once the loop handles an event, so one is posted
        appkit = sys.modules["AppKit"]
        event = appkit.NSEvent.otherEventWithType_location_modifierFlags_timestamp_windowNumber_context_subtype_data1_data2_(
            appkit.NSEventTypeApplicationDefined, appkit.NSMakePoint(0, 0), 0, 0.0, 0, None, 0, 0, 0
        )
        self._app.postEvent_atStart_(event, False)


class TrayManagerReadiness:
    """
    The report a starting tray manager gives the process that started it once its HTTP server listens: one line on a
    loopback connection the starter listens for. The manager connects as it starts, so a manager that ends before
    reporting closes the connection, and that ends the starter's wait at once.
    """

    _HOST = "127.0.0.1"

    _READY = b"ready\n"

    class Reporter:
        """The manager's side of the report, connected to the starter when made."""

        def __init__(self, port: int) -> None:
            """
            :param port: the loopback port the starter listens on.
            :raises OSError: when the starter does not accept the connection.
            """
            self._connection = socket.create_connection((TrayManagerReadiness._HOST, port))

        def ready(self) -> None:
            """Reports the manager ready and closes the connection; a starter that no longer waits gets no report."""
            with self._connection:
                try:
                    self._connection.sendall(TrayManagerReadiness._READY)
                except OSError as e:
                    log.info("The tray manager's starter no longer waits for its readiness report: %s", e)

        def close(self) -> None:
            """Closes the connection without reporting."""
            self._connection.close()

    def __init__(self) -> None:
        self._listener = socket.create_server((self._HOST, 0))

    def __enter__(self) -> "TrayManagerReadiness":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    @property
    def port(self) -> int:
        """The loopback port the manager reports on"""
        return self._listener.getsockname()[1]

    def await_ready(self, timeout: float) -> bool:
        """
        :param timeout: the longest to wait, in seconds.
        :return: whether a manager reported ready within the timeout; False when none connected within it, or the one
            that connected closed its connection without reporting.
        """
        deadline = time.monotonic() + timeout
        connection = self._accept(timeout)
        if connection is None:
            return False
        with connection:
            return self._receive(connection, deadline) == self._READY

    def _accept(self, timeout: float) -> socket.socket | None:
        """
        :param timeout: the longest to wait, in seconds.
        :return: the manager's connection, or None when none connected within the timeout.
        """
        self._listener.settimeout(timeout)
        try:
            connection, _ = self._listener.accept()
        except TimeoutError:
            return None
        return connection

    def _receive(self, connection: socket.socket, deadline: float) -> bytes:
        """
        :param connection: the manager's connection.
        :param deadline: the monotonic time after which nothing more is read.
        :return: what the manager sent until its line ended, its connection ended or the deadline passed.
        """
        received = b""
        while not received.endswith(b"\n"):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return received
            connection.settimeout(remaining)
            try:
                chunk = connection.recv(len(self._READY))
            except TimeoutError:
                return received
            if not chunk:
                return received
            received += chunk
        return received

    def close(self) -> None:
        """Stops listening."""
        self._listener.close()


class TrayInstances:
    """
    The dashboard instances a tray manager serves, each held while its agent's process runs: the kernel's report of
    that process's exit drops it. The manager is ended once a drop or a removal leaves no instance, or once the process
    that started the manager exits while none is held. An instance is refused only by a manager that ends, so no
    instance the registry accepts is held by a manager that ends, and no instance is refused by one that runs on.

    Each instance is held under a token of its own, so a drop takes that instance and no other. An end moves a gate from
    open to closing, looks at the instances again, and moves the gate on to closed or back to open, setting its closing
    event either way; an addition holds its instance first and reads the gate after, and on a closing gate waits on that
    event and reads the gate again. Either the end's second look sees the addition, which reopens the gate, or the
    addition came after that look, and the end closes the gate. Every step on the instances and the gate is one atomic
    operation on a dictionary or a counter; an addition waits on the end's outcome in its closing event.
    """

    _CLOSING = "closing"

    _CLOSED = "closed"

    def __init__(self, on_empty: Callable[[], None], on_change: Callable[[], None] = lambda: None) -> None:
        """
        :param on_empty: ends the manager; called at most once.
        :param on_change: shows a change of the instances held.
        """
        self._on_empty = on_empty
        self._on_change = on_change
        self._instances: dict[int, TrayManagedInstance] = {}
        self._tokens = itertools.count()
        self._gate: dict[str, threading.Event] = {}

    def add(self, instance: TrayManagedInstance) -> bool:
        """
        Holds an instance, in place of any held on its port, until its process exits or it is removed.

        :param instance: the instance.
        :return: whether the instance is held; False when the manager ends.
        """
        token = next(self._tokens)
        self._instances[token] = instance
        # an end under way sees this instance in its second look, or has looked already; its outcome decides
        while (closing := self._gate.get(self._CLOSING)) is not None:
            if self._CLOSED in self._gate:
                self._instances.pop(token, None)
                return False
            closing.wait()
        self._take(lambda held: held.port == instance.port, keep_newest=True)
        self._on_change()
        threading.Thread(target=self._drop_on_exit, args=(token, instance), name=f"tray-instance-{instance.port}", daemon=True).start()
        return True

    def remove(self, port: int) -> None:
        """
        :param port: the port of the instance no longer held; a port that holds none is ignored.
        """
        if not self._take(lambda held: held.port == port):
            return
        self._on_change()
        self._end_if_empty()

    def set_project(self, port: int, project: str | None) -> None:
        """
        :param port: the port of the instance whose project changed; an instance not held is ignored.
        :param project: the instance's active project, or None.
        """
        for held in list(self._instances.values()):
            if held.port == port:
                held.project = project
        self._on_change()

    def list(self) -> list[TrayManagedInstance]:
        """:return: the instances held."""
        return list(self._instances.values())

    def hold_for(self, spawner_pid: int, spawner_start: str) -> None:
        """
        Ends the manager when the process that started it exits while no instance is held.

        :param spawner_pid: the pid of the process that started the manager.
        :param spawner_start: the start time of that process.
        """
        try:
            spawner = _process(spawner_pid, spawner_start)
        except psutil.NoSuchProcess:
            self._end_if_empty()
            return
        threading.Thread(target=self._end_on_spawner_exit, args=(spawner,), name="tray-spawner", daemon=True).start()

    def _take(self, matches: Callable[[TrayManagedInstance], bool], keep_newest: bool = False) -> bool:
        """
        :param matches: selects the instances to drop.
        :param keep_newest: whether the matching instance of the highest token stays held, so of instances offered on
            one port at once the one offered last stays: the last of them to look sees them all.
        :return: whether an instance was dropped.
        """
        found = [(token, held) for token, held in list(self._instances.items()) if matches(held)]
        newest = max((token for token, _ in found), default=None) if keep_newest else None
        taken = False
        for token, _ in found:
            if token != newest and self._instances.pop(token, None) is not None:
                taken = True
        return taken

    def _drop_on_exit(self, token: int, instance: TrayManagedInstance) -> None:
        try:
            supervise.await_exit(instance.parent_process)
        except Exception as e:
            log.error("Error waiting for the exit of the agent of the instance on port %d: %s", instance.port, e, exc_info=e)
            return

        # the instance, unless it was removed or replaced by now
        if self._instances.pop(token, None) is None:
            return
        log.info("Removed the instance on port %d, whose agent exited", instance.port)
        self._on_change()
        self._end_if_empty()

    def _end_on_spawner_exit(self, spawner: psutil.Process) -> None:
        try:
            supervise.await_exit(spawner)
        except Exception as e:
            log.error("Error waiting for the exit of the tray manager's starter: %s", e, exc_info=e)
            return
        self._end_if_empty()

    def _end_if_empty(self) -> None:
        """Ends the manager if no instance is held, unless another end is under way or done."""
        while not self._instances:
            # the gate, closing for this end only; an addition that reads it waits for the end's outcome
            closing = threading.Event()
            if self._gate.setdefault(self._CLOSING, closing) is not closing:
                return

            # the second look, which an addition made before it shows
            if not self._instances:
                self._gate[self._CLOSED] = closing
                closing.set()
                log.info("No dashboard instances remaining; shutting down tray manager")
                self._on_empty()
                return
            del self._gate[self._CLOSING]
            closing.set()


class _TrayRequestHandler(WSGIRequestHandler):
    """
    Answers one request per connection to the tray manager, giving it up once its client sends nothing for 2 s, the time
    every client of the manager waits for an answer, so an ended manager outlives no request longer than its client waits
    on it.
    """

    # werkzeug serves HTTP/1.1 from a threaded server unless the handler names its own version
    protocol_version = "HTTP/1.0"

    timeout = 2


class SerenaDashboardTrayManager:
    """
    Singleton process managing a system tray icon for all Serena dashboard instances.

    Runs a Flask backend on a fixed port and displays a single tray icon that
    aggregates all running Serena instances. Individual dashboard viewers are
    spawned on demand when the user clicks a menu item.

    The manager is started as a detached process by the first Serena agent that
    needs it and terminates automatically when no dashboard instances remain.
    """

    DEBUG = False

    PORT = SerenaPorts.TRAY_MANAGER_PORT

    HOST = "127.0.0.1"
    """listen address (local only)"""

    TRUSTED_HOSTS = ["localhost", "127.0.0.1"]

    READY_SECONDS = 3
    """the longest a starter waits for a manager it started to report ready, in seconds"""

    _registrations: dict[int, dict[str, Any]] = {}
    """The instances this process registered and has not unregistered, by port, each as last stated to a manager."""

    def __init__(self) -> None:
        """
        Holds no resource: the HTTP thread builds the HTTP service, and the main thread only the tray icon.

        NOTE: This constructor is called in the program `_spawn` runs (string execution)
        """
        self._instances = TrayInstances(on_empty=self._end, on_change=self._update_menu)
        self._tray_icon: _TrayIcon | None = None
        self._ended = False
        """whether the manager was ended, which a tray icon set up after the end stops at once"""
        self._started = threading.Event()
        """set once the manager serves HTTP and holds itself for its starter, or has ended before that"""
        self._reporter: TrayManagerReadiness.Reporter | None = None
        """the readiness report the tray icon's setup gives once the icon runs, or None when nothing waits for it"""
        self._server: ThreadedWSGIServer | None = None
        """the HTTP server, once it listens; the end closes it, freeing the port for a manager started after"""
        self._wake: tuple[socket.socket, socket.socket] | None = None
        """the reading and writing ends of the connection whose writing wakes the HTTP thread to see the end, held open
        here for the life of the manager process, so the end's write never meets a closed end"""
        self._opens: queue.SimpleQueue[TrayManagedInstance] = queue.SimpleQueue()
        """the instances whose dashboards the menu asked to open, which the opener thread takes in turn"""
        self._use_pywebview = False
        """whether to use pywebview-based viewer applications (separate child processes) for opening dashboards; if False,
        open them directly in the user's default web browser."""

    def _make_app(self) -> Flask:
        """:return: the HTTP service's application, which answers the agents' requests."""
        app = Flask(self.__class__.__name__)
        app.config["TRUSTED_HOSTS"] = self.TRUSTED_HOSTS
        app.add_url_rule("/health", view_func=self._serve_health, methods=["GET"])
        app.add_url_rule("/register", view_func=self._serve_register, methods=["POST"])
        app.add_url_rule("/update_project", view_func=self._serve_update_project, methods=["POST"])
        app.add_url_rule("/unregister", view_func=self._serve_unregister, methods=["POST"])
        return app

    def _serve_health(self) -> tuple[dict[str, str | int], int]:
        if self._ended:
            return {"status": "ending", "pid": os.getpid(), "start": supervise.own_start_time()}, 503
        return {"status": "alive", "pid": os.getpid(), "start": supervise.own_start_time()}, 200

    def _serve_register(self) -> tuple[dict[str, str | int], int]:
        data = request.get_json()
        try:
            agent = _process(data["pid"], data.get("start", ""))
        except psutil.NoSuchProcess:
            log.info("Refused the instance on port %d: its agent has exited", data["port"])
            return {"status": "gone"}, 410
        instance = TrayManagedInstance(
            port=data["port"],
            parent_process=agent,
            dashboard_url=data["dashboard_url"],
            project=data.get("project"),
            started_at=data["started_at"],
        )
        log.info("Registering instance on port %d (project=%s)", instance.port, instance.project)
        if not self._instances.add(instance):
            log.info("Refused the instance on port %d: the tray manager ends", instance.port)
            return {"status": "ending", "pid": os.getpid(), "start": supervise.own_start_time()}, 503

        # open a viewer immediately if requested
        if data.get("open_viewer", False):
            self._open_dashboard(instance)
        return {"status": "registered", "pid": os.getpid(), "start": supervise.own_start_time()}, 200

    def _serve_update_project(self) -> dict[str, str]:
        data = request.get_json()
        port = data["port"]
        project = data.get("project")
        self._instances.set_project(port, project)
        log.info("Updated project for instance on port %d to '%s'", port, project)
        return {"status": "updated"}

    def _serve_unregister(self) -> dict[str, str]:
        data = request.get_json()
        port = data["port"]
        log.info("Unregistered instance on port %d", port)
        self._instances.remove(port)
        return {"status": "unregistered"}

    @staticmethod
    def _run_in_ui_thread(fn: Callable[[], None]) -> None:
        """
        Runs a UI mutation in the thread in which the platform's UI toolkit requires it to run (where necessary).

        On macOS, AppKit demands that mutations of the status item happen on the main thread, and
        recent macOS versions terminate the process with SIGTRAP when they do not. The tray manager
        stops the tray icon from its HTTP thread and from the icon's setup thread, so the call has to be
        marshalled. On other platforms it is made directly.

        :param fn: the UI mutation to run
        """
        if sys.platform == "darwin":
            from PyObjCTools import AppHelper  # ty: ignore[unresolved-import]

            AppHelper.callAfter(fn)
        else:
            fn()

    def _update_menu(self) -> None:
        if self._tray_icon:
            self._tray_icon.update_menu()

    def _build_menu_items(self) -> tuple[Any, ...]:
        """
        Callable that returns the current tray menu items.

        Invoked dynamically by pystray each time the menu is shown.
        When there is exactly one instance, it is marked as the default action
        so that a left-click on the tray icon opens the viewer immediately.
        When there are multiple instances, a hidden default item forces the menu
        to appear on left-click (Windows only; macOS always shows the menu).
        """
        Item = sys.modules["pystray"].MenuItem  # loaded off this thread by start

        instances = sorted(self._instances.list(), key=lambda i: i.started_at)
        if not instances:
            return (Item("No instances", None, enabled=False),)

        is_single = len(instances) == 1
        items = [Item(self._menu_title(inst), self._opener(inst), default=is_single) for inst in instances]
        if not is_single:
            # a hidden default item that opens the menu on left-click
            items.insert(0, Item("Instances", self._force_show_menu, default=True, visible=False))
        return tuple(items)

    def _menu_entries(self) -> list[_MenuEntry]:
        """:return: the entries of the status item's menu: one per instance held, by start, or a disabled one for none."""
        instances = sorted(self._instances.list(), key=lambda i: i.started_at)
        if not instances:
            return [_MenuEntry("No instances", None)]
        return [_MenuEntry(self._menu_title(inst), self._opener(inst)) for inst in instances]

    @staticmethod
    def _menu_title(instance: TrayManagedInstance) -> str:
        """:return: the title of the menu item of the instance."""
        return f"{instance.project or 'SerenaAgent'} ({instance.started_at})"

    @staticmethod
    def _force_show_menu(icon: Any, _item: Any) -> None:
        if hasattr(icon, "_show_menu"):
            icon._show_menu()

    def _opener(self, instance: TrayManagedInstance) -> Callable[[Any, Any], None]:
        """
        :param instance: the instance whose menu item the callback serves.
        :return: the menu item's callback, which hands the instance to the opener thread without waiting, so its dashboard
            opens off the UI thread.
        """

        def _callback(_icon: Any, _item: Any) -> None:
            self._opens.put(instance)

        return _callback

    def _open_each(self) -> None:
        """Opens the dashboard of each instance the menu hands over, each on a thread of its own, as each arrives (blocking)."""
        while True:
            instance = self._opens.get()
            threading.Thread(target=self._open_dashboard, args=(instance,), name="tray-open-dashboard", daemon=True).start()

    def _open_dashboard(self, instance: TrayManagedInstance) -> None:
        """Opens the dashboard of the given instance."""
        if self._use_pywebview:
            # spawn pywebview process showing the dashboard
            # no call waits on it
            program = "import sys; from serena.dashboard.dashboard_tray_manager import SerenaDashboardTrayManager; SerenaDashboardTrayManager._run_viewer(sys.argv[1])"
            supervise.Popen(
                [sys.executable, "-c", program, instance.dashboard_url],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                call_id="",
            )
        else:
            open_url_in_browser(instance.dashboard_url)

    @staticmethod
    def _run_viewer(url: str) -> None:
        """Process target for running a dashboard viewer window."""
        SerenaDashboardViewer(url, tray=False, start_minimized=False).run()

    def _end(self) -> None:
        """
        Ends the manager: closes its HTTP server, so a manager started after it can listen on the port, and wakes the
        HTTP thread, which stops the tray icon once every request it accepted is answered; an end before the HTTP service
        starts leaves the stop to the icon's setup.
        """
        self._ended = True
        server, wake = self._server, self._wake
        if server is not None:
            server.server_close()
        if wake is not None:
            wake[1].send(b"\0")

    def _set_up_tray_icon(self, tray_icon: _TrayIcon) -> None:
        """
        Shows the tray icon once the manager serves HTTP, its image read here, off the UI thread, and then reports the
        manager ready, so a manager reported ready ends at once; for a manager that ended first, stops the icon unreported.

        :param tray_icon: the tray icon, whose run calls this on a thread of its own.
        """
        self._started.wait()
        reporter = self._reporter
        if self._ended:
            if reporter is not None:
                reporter.close()
            self._run_in_ui_thread(tray_icon.stop)
            return
        # an end from here on has the HTTP thread stop the icon
        shown = tray_icon.show(
            Path(SERENA_DASHBOARD_DIR) / ("serena-icon-tray-mac.png" if sys.platform == "darwin" else "serena-icon-48.png")
        )
        if reporter is None:
            return
        if shown:
            reporter.ready()
        else:
            reporter.close()

    def start(self, ready_port: int | None = None, spawner: tuple[int, str] | None = None) -> None:
        """
        Starts serving HTTP and opening the dashboards the menu asks for, each on a thread of its own, loads the modules the tray icon needs, makes the tray icon and begins
        its setup, so that :meth:`run`, on the main thread, does only the work AppKit requires there. Called off the main
        thread.

        :param ready_port: the loopback port the process that started the manager waits for its readiness report on
            (see :class:`TrayManagerReadiness`), or None when nothing waits.
        :param spawner: the pid and start time of the process that started the manager, which ends the manager by exiting
            while no instance is held, or None.
        """
        threading.Thread(target=self._serve, args=(ready_port, spawner), name="tray-manager-http", daemon=True).start()
        threading.Thread(target=self._open_each, name="tray-opener", daemon=True).start()
        if sys.platform == "darwin":
            importlib.import_module("PyObjCTools.AppHelper")
            _status_item_menu_class()
        else:
            importlib.import_module("pystray")

        # the icon is held before its setup begins, so an end either finds it to stop or is seen by the setup
        tray_icon = self._make_tray_icon()
        self._tray_icon = tray_icon
        tray_icon.begin(lambda: self._set_up_tray_icon(tray_icon))

    def run(self) -> None:
        """
        Runs the tray icon on this thread, the main thread, until the manager ends (blocking); :meth:`start` comes first.
        """
        # blocks until stop() is called; the icon's setup waits for the HTTP service, off this thread
        cast(_TrayIcon, self._tray_icon).run()

    def _serve(self, ready_port: int | None, spawner: tuple[int, str] | None) -> None:
        """
        Serves HTTP until the manager ends, leaving the readiness report to the tray icon's setup once the server listens;
        a server that cannot listen, or that fails to start serving, ends the manager.

        :param ready_port: the loopback port the starter waits for the readiness report on, or None.
        :param spawner: the pid and start time of the process that started the manager, or None.
        """
        reporter = self._connect_reporter(ready_port)
        try:
            serving = self._start_serving(reporter, spawner)
        except Exception as e:
            log.error("The tray manager failed to start serving: %s", e, exc_info=e)
            serving = None
        if serving is None:
            if reporter is not None:
                reporter.close()
            self._end()
            self._started.set()
            return
        self._started.set()
        self._serve_until_ended(*serving)

    def _start_serving(
        self, reporter: TrayManagerReadiness.Reporter | None, spawner: tuple[int, str] | None
    ) -> tuple[ThreadedWSGIServer, selectors.BaseSelector] | None:
        """
        :param reporter: the readiness report the tray icon's setup sends, or None.
        :param spawner: the pid and start time of the process that started the manager, or None.
        :return: the listening server and the selector that waits on it and on the wake connection, registered before the
            starter is watched, so an end its exit makes finds them; None when the server cannot listen.
        """
        self._configure_logging()
        server = self._listen()
        if server is None:
            return None
        self._wake = socket.socketpair()
        selector = selectors.DefaultSelector()
        selector.register(server.socket, selectors.EVENT_READ)
        selector.register(self._wake[0], selectors.EVENT_READ)
        self._reporter = reporter
        if spawner is not None:
            self._instances.hold_for(*spawner)
        return server, selector

    def _serve_until_ended(self, server: ThreadedWSGIServer, selector: selectors.BaseSelector) -> None:
        """
        Serves each request as it arrives, each on a thread of its own, until the end, which closes the server and wakes
        this thread through the wake connection; then stops the tray icon once every request accepted is answered or given
        up by its handler's timeout, so the manager process outlives no request and no request outlives it.

        :param server: the HTTP server, listening, or closed by an end.
        :param selector: the selector that waits on the server socket and on the end of the wake connection this thread
            reads.
        """
        handlers: dict[int, threading.Thread] = {}
        tokens = itertools.count()
        with selector:
            while not self._ended:
                if self._holds_connection(selector, server):
                    self._accept(server, handlers, next(tokens))
        for handler in list(handlers.values()):
            handler.join()
        tray_icon = self._tray_icon
        if tray_icon is not None:
            self._run_in_ui_thread(tray_icon.stop)

    def _holds_connection(self, selector: selectors.BaseSelector, server: ThreadedWSGIServer) -> bool:
        """
        :param selector: the selector the HTTP thread waits in, on the server socket and the wake connection.
        :param server: the HTTP server.
        :return: whether the server socket holds a connection to accept; False when the wake connection woke the thread,
            or when the end closed the server socket as the thread began to wait on it, which Windows' select refuses, or
            when the wait failed otherwise, which ends the manager.
        """
        try:
            events = selector.select()
        except OSError as e:
            if not self._ended:
                log.error("The tray manager's HTTP service failed to wait for requests; the manager ends: %s", e, exc_info=e)
                self._end()
            return False
        return any(key.fileobj is server.socket for key, _ in events)

    @staticmethod
    def _accept(server: ThreadedWSGIServer, handlers: dict[int, threading.Thread], token: int) -> None:
        """
        Hands a connection the server holds to a thread of its own, held in the handlers until it has answered.

        :param server: the HTTP server, whose socket has a connection to accept, or which the end closed.
        :param handlers: the threads of the requests not yet answered, by token; each removes itself as it ends.
        :param token: the token the request's thread is held under, which no other request has.
        """
        try:
            request, client_address = server.get_request()
        except OSError as e:
            log.debug("No connection accepted: the end closed the server, or the client left first: %s", e)
            return

        def answer() -> None:
            try:
                server.process_request_thread(request, client_address)
            finally:
                handlers.pop(token, None)

        handlers[token] = threading.Thread(target=answer, name=f"tray-request-{token}", daemon=True)
        handlers[token].start()

    def _listen(self) -> ThreadedWSGIServer | None:
        """:return: the HTTP server, listening on the manager's port, or None when it cannot listen there."""
        try:
            # threaded=True makes a ThreadedWSGIServer, whose process_request_thread answers a request on the calling thread
            self._server = cast(
                ThreadedWSGIServer, make_server(self.HOST, self.PORT, self._make_app(), threaded=True, request_handler=_TrayRequestHandler)
            )
            return self._server
        except (OSError, SystemExit) as e:
            # werkzeug's make_server exits, rather than raising, when the port is in use
            log.error("The tray manager cannot serve HTTP on port %d: %s", self.PORT, e)
            return None

    @staticmethod
    def _connect_reporter(ready_port: int | None) -> TrayManagerReadiness.Reporter | None:
        """
        :param ready_port: the loopback port the starter waits for the readiness report on, or None.
        :return: the manager's side of the readiness report, or None when nothing waits for it.
        """
        if ready_port is None:
            return None
        try:
            return TrayManagerReadiness.Reporter(ready_port)
        except OSError as e:
            log.warning("The tray manager's starter no longer waits for its readiness report: %s", e)
            return None

    def _make_tray_icon(self) -> _TrayIcon:
        """
        :return: the tray icon, with a menu whose items are built each time it opens; its image is set as it is set up:
            on macOS a menu bar item driven through AppKit directly, elsewhere a pystray icon.
        """
        if sys.platform == "darwin":
            return _StatusItemTrayIcon(self._menu_entries)
        return _PystrayTrayIcon(self._build_menu_items)

    def _configure_logging(self) -> None:
        """Logs at debug level to stderr and a log file of its own when the manager runs in debug mode."""
        if self.DEBUG:
            logging.configure(level=logging.DEBUG, stream=sys.stderr)
            logging.add_file_logger(SerenaPaths().get_next_log_file_path("tray-manager"))
        log.info("Starting tray manager")

    # ------------------------------------------------------------------
    # Class-level helpers (used by agents to interact with the manager)
    # ------------------------------------------------------------------

    @classmethod
    def is_current_platform_supported(cls) -> bool:
        """
        :return: whether the current platform supports the tray manager
        """
        # supported_platforms = ["win32", "darwin"]
        # return sys.platform in supported_platforms
        # TODO: Enable all platforms for the time being for users to try out (only Windows tested)
        return True

    @classmethod
    def is_running(cls) -> bool:
        """
        :return: True if a tray manager process is already listening on the fixed port
        """
        try:
            url = f"http://{cls.HOST}:{cls.PORT}/health"
            req = urllib.request.Request(url, method="GET")
            urllib.request.urlopen(req, timeout=2)
            return True
        except Exception:
            return False

    @classmethod
    def ensure_running(cls) -> None:
        """Ensure a tray manager process is running, starting one if necessary."""
        log.info("Ensuring dashboard tray manager availability")
        if cls.is_running():
            log.info("Dashboard tray manager is already running")
            return

        # a manager of this process's own, or one another agent started first
        log.info("Starting new dashboard tray manager process")
        with TrayManagerReadiness() as readiness:
            cls._spawn(readiness.port)
            if readiness.await_ready(cls.READY_SECONDS) or cls.is_running():
                log.info("Dashboard tray manager started successfully")
                return
        log.warning("Dashboard tray manager did not start within the expected time")

    @classmethod
    def _spawn(cls, ready_port: int) -> None:
        """
        Starts a detached manager process, which serves on this class's port.

        :param ready_port: the loopback port the manager reports its readiness on.
        """
        # no call waits on it, and no instance holds it: it serves every instance and ends once none is held
        supervise.Popen(
            cls.command(ready_port, (os.getpid(), supervise.own_start_time())),
            call_id="",
            held=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **cls._detachment(),
        )

    @classmethod
    def command(cls, ready_port: int, spawner: tuple[int, str]) -> list[str]:
        """
        :param ready_port: the loopback port the manager reports its readiness on.
        :param spawner: the pid and start time of the process that starts the manager, whose exit while no instance is
            held ends it.
        :return: the command that runs a manager serving on this class's port. A thread of its own imports, makes and
            starts the manager; the main thread, which the tray icon's UI loop runs on, waits for it and then runs the icon.
        """
        program = (
            "import importlib, sys, threading; made = []; "
            "make = lambda: (M := importlib.import_module('serena.dashboard.dashboard_tray_manager').SerenaDashboardTrayManager, "
            "setattr(M, 'PORT', int(sys.argv[3])), made.append(M()), made[0].start(int(sys.argv[1]), (int(sys.argv[2]), sys.argv[4]))); "
            "maker = threading.Thread(target=make); maker.start(); maker.join(); made[0].run()"
        )
        return [sys.executable, "-c", program, str(ready_port), str(spawner[0]), str(cls.PORT), spawner[1]]

    @staticmethod
    def _detachment() -> dict[str, Any]:
        """:return: the process options that detach a manager from its starter's console and signals."""
        if sys.platform == "win32":
            # CREATE_NO_WINDOW suppresses the console; CREATE_NEW_PROCESS_GROUP
            # isolates the child from the parent's Ctrl+C group.
            # Note: DETACHED_PROCESS must NOT be combined with CREATE_NO_WINDOW.
            CREATE_NEW_PROCESS_GROUP = 0x00000200
            CREATE_NO_WINDOW = 0x08000000
            return {"creationflags": CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW}
        return {"start_new_session": True}

    @classmethod
    def register_instance(cls, port: int, dashboard_url: str, project: str | None, started_at: str, open_viewer: bool = False) -> None:
        """Register a dashboard instance with the running tray manager, and again with a manager made to run whenever the
        manager it is registered with exits, until it is unregistered. A manager that refuses it as it ends is waited for
        until its process exits, freeing the port; then, as when no manager answers, a manager is made sure to run and is
        asked once more.

        :param port: the port of the dashboard API, which identifies the instance
        :param dashboard_url: the full URL to the dashboard frontend
        :param project: the currently active project name, or None
        :param started_at: ISO 8601 timestamp of when the agent was started
        :param open_viewer: whether the tray manager should immediately open a viewer for this instance
        """
        agent = {"pid": os.getpid(), "start": supervise.own_start_time()}
        cls._registrations[port] = {**agent, "port": port, "dashboard_url": dashboard_url, "project": project, "started_at": started_at}
        cls._register(port, open_viewer)

    @classmethod
    def _register(cls, port: int, open_viewer: bool = False) -> None:
        """
        Registers the instance on the port as this process last stated it, and watches the manager that holds it.

        :param port: the port of the instance.
        :param open_viewer: whether the tray manager should immediately open a viewer for this instance.
        """
        data = json.dumps({**cls._registrations.get(port, {}), "open_viewer": open_viewer}).encode()
        again, manager = cls._post_registration(data)
        if again:
            if manager is not None:
                # OSError: no kernel exit event on this system (await_exit's ENOSYS), so the end is not awaited
                with contextlib.suppress(psutil.NoSuchProcess, OSError):
                    supervise.await_exit(_process(*manager))
            cls.ensure_running()
            again, manager = cls._post_registration(data)
        if again:
            log.warning("The tray manager refused the instance on port %d once more; it is not registered", port)
        elif manager is not None:
            threading.Thread(target=cls._register_again, args=(port, manager), name=f"tray-manager-watch-{port}", daemon=True).start()

    @classmethod
    def _register_again(cls, port: int, manager: tuple[int, str]) -> None:
        """
        Registers the instance on the port again once the manager holding it exits, unless it was unregistered by then.

        :param port: the port of the instance.
        :param manager: the pid and start time of the manager holding it.
        """
        try:
            supervise.await_exit(_process(*manager))
        except psutil.NoSuchProcess:
            pass
        except OSError as e:
            log.warning("The exit of the tray manager holding the instance on port %d is not watched: %s", port, e)
            return
        if port in cls._registrations:
            log.info("The tray manager holding the instance on port %d exited; registering it again", port)
            cls._register(port)

    @classmethod
    def _post_registration(cls, data: bytes) -> tuple[bool, tuple[int, str] | None]:
        """
        :param data: the registration, as JSON.
        :return: whether to ask again, as when a manager refused the registration as it ends or none answered, and the
            pid and start time of the manager that holds the registration or refused it as it ends, or None.
        """
        req = urllib.request.Request(
            f"http://{cls.HOST}:{cls.PORT}/register", data=data, headers={"Content-Type": "application/json"}, method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=2) as answer:
                return False, cls._manager_named(answer.read())
        except urllib.error.HTTPError as e:
            log.warning("The tray manager refused the registration: %s", e)
            if e.code != HTTPStatus.SERVICE_UNAVAILABLE:
                return False, None
            return True, cls._manager_named(e.read())
        except (OSError, http.client.HTTPException) as e:
            # urllib raises a reset or timeout awaiting the answer unwrapped, as when an end resets an unaccepted connection
            log.warning("No tray manager answered the registration: %s", e)
            return True, None

    @staticmethod
    def _manager_named(body: bytes) -> tuple[int, str] | None:
        """
        :param body: a manager's answer to a registration.
        :return: the pid and start time of the manager it names, or None for an answer that names none.
        """
        try:
            return operator.itemgetter("pid", "start")(json.loads(body))
        except (ValueError, KeyError, TypeError):
            return None

    @classmethod
    def update_project(cls, port: int, project: str | None) -> None:
        """Notify the tray manager of a project change for the given instance.

        :param port: the port of the dashboard API
        :param project: the new active project name, or None
        """
        registration = cls._registrations.get(port)
        if registration is not None:
            registration["project"] = project
        url = f"http://{cls.HOST}:{cls.PORT}/update_project"
        data = json.dumps({"port": port, "project": project}).encode()
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
        try:
            urllib.request.urlopen(req, timeout=2)
        except Exception as e:
            log.warning("Failed to update project with tray manager: %s", e)

    @classmethod
    def unregister_instance(cls, port: int) -> None:
        """Unregister a dashboard instance from the tray manager.

        :param port: the port of the dashboard API to unregister
        """
        cls._registrations.pop(port, None)
        url = f"http://{cls.HOST}:{cls.PORT}/unregister"
        data = json.dumps({"port": port}).encode()
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
        try:
            urllib.request.urlopen(req, timeout=2)
        except Exception as e:
            log.warning("Failed to unregister from tray manager: %s", e)

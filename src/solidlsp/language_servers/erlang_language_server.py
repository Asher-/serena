"""Erlang Language Server implementation using the Erlang Language Platform (ELP)."""
# SPDX-License-Identifier: MIT

import itertools
import logging
import os
import subprocess
import time
from collections.abc import Iterator
from typing import Any, ClassVar

from overrides import override

from solidlsp.dependency_provider import (
    DownloadedDependency,
    DownloadedDependencyHashDatabase,
    LanguageServerDependencyProvider,
    LanguageServerDependencyProviderSinglePath,
)
from solidlsp.ls import RawDocumentSymbol, SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.ls_utils import PlatformId, PlatformUtils, is_running_in_ci
from solidlsp.settings import SolidLSPSettings
from solidlsp.util import supervise

log = logging.getLogger(__name__)

ARITY_SEPARATOR = "#"
"""
The character that replaces the `/` in the `name/arity` identifiers reported by ELP.

`#` was chosen because it cannot occur in an unquoted Erlang atom, so it can never collide with a
real function, type or macro name (unlike `@`, which is a legal atom character).
"""

# NOTE: after bumping the ELP version, re-run scripts/update_downloaded_dependency_hashes.py and
# commit the resulting changes to src/solidlsp/resources/downloaded_dependency_hashes.json; a stale
# hash database means unverified downloads locally and a CI failure.
ELP_VERSION = "2026-08-10"
_ELP_LOAD = "serena/elp-load"
"""
the name of ELP's work from the start of a load until it runs: until then ELP answers every request with ContentModified,
including while it reports no progress (crates/elp/src/server.rs:658-667 at ELP 2026-08-10). ELP loads again after it has
run, so each load is begun under a token of its own, (_ELP_LOAD, number). ELP begins no load until a file is opened: its
first load is begun as the client sends ELP its first didOpen, so a read before then waits for none
"""
_CACHE_VERSION_RAW_DOCUMENT_SYMBOLS = 2
"""
bumped from the implicit 1 used while Erlang was served by the archived erlang_ls: ELP reports a different raw document-symbol
shape, so cache entries written by the old server must not be reused for unchanged files
"""
_ELP_LOADING_STATUS = "Loading"
"""the elp/status value with which ELP loads; every other value (Running, ShuttingDown, or any other) ends a load"""
_ELP_LOADING_BAR_TITLES = frozenset({"Loading source files", "Reloading source files"})
"""the titles of the progress bar ELP holds while it loads and drops as it starts running (server.rs:982-991, 1214)"""
ELP_OTP_BUILD = "27.3"
ELP_ALLOWED_HOSTS = (
    "github.com",
    "release-assets.githubusercontent.com",
    "objects.githubusercontent.com",
)

# ELP publishes platform-specific builds. The OTP 27.3 build is the oldest currently available
# release asset and can run on newer Erlang/OTP versions, as documented by ELP.
ELP_ASSET_PLATFORM_BY_ID: dict[PlatformId, str] = {
    PlatformId.LINUX_x64: "linux-x86_64-unknown-linux-gnu",
    PlatformId.LINUX_arm64: "linux-aarch64-unknown-linux-gnu",
    PlatformId.OSX_x64: "macos-x86_64-apple-darwin",
    PlatformId.OSX_arm64: "macos-aarch64-apple-darwin",
    PlatformId.WIN_x64: "windows-x86_64-pc-windows-msvc",
}

ELP_EXECUTABLE_NAME_BY_PLATFORM_ID: dict[PlatformId, str] = {
    platform_id: "elp.exe" if platform_id.is_windows() else "elp" for platform_id in ELP_ASSET_PLATFORM_BY_ID
}


class ErlangLanguageServer(SolidLanguageServer):
    """Language server for Erlang using the official Erlang Language Platform."""

    class DependencyProvider(LanguageServerDependencyProviderSinglePath):
        """Downloads the pinned official ELP release asset for the current platform."""

        _SUPPORTED_PLATFORM_IDS: ClassVar[frozenset[PlatformId]] = frozenset(ELP_ASSET_PLATFORM_BY_ID)

        @classmethod
        def _create_dep_elp(cls, platform_id: PlatformId, elp_version: str | None = None) -> DownloadedDependency:
            elp_version = elp_version or ELP_VERSION
            asset_platform = ELP_ASSET_PLATFORM_BY_ID[platform_id]
            asset_name = f"elp-{asset_platform}-otp-{ELP_OTP_BUILD}.tar.gz"
            return DownloadedDependency(
                url=f"https://github.com/WhatsApp/erlang-language-platform/releases/download/{elp_version}/{asset_name}",
                archive_type="gztar",
                allowed_hosts=ELP_ALLOWED_HOSTS,
            )

        @classmethod
        def update_dep_hashes(cls) -> None:
            deps = [cls._create_dep_elp(platform_id) for platform_id in ELP_ASSET_PLATFORM_BY_ID]
            with DownloadedDependencyHashDatabase.get_instance().update_context() as db:
                for dep in deps:
                    db.update(dep)

        def _get_or_install_core_dependency(self) -> str:
            """Return the managed ELP executable, downloading the pinned release asset if necessary."""
            platform_id = PlatformUtils.get_platform_id()
            if platform_id not in self._SUPPORTED_PLATFORM_IDS:
                raise RuntimeError(
                    f"ELP is not available for platform {platform_id}. Install a compatible ELP binary "
                    "from https://github.com/WhatsApp/erlang-language-platform/releases and set "
                    "ls_specific_settings.erlang.ls_path."
                )

            install_dir = os.path.join(self._ls_resources_dir, f"elp-{ELP_VERSION}-{platform_id.value}")
            executable_path = os.path.join(install_dir, ELP_EXECUTABLE_NAME_BY_PLATFORM_ID[platform_id])

            if not os.path.exists(executable_path):
                log.info("Downloading ELP %s for %s", ELP_VERSION, platform_id.value)
                self._create_dep_elp(platform_id).download_to(install_dir)

            if not os.path.exists(executable_path):
                raise FileNotFoundError(f"ELP executable not found at {executable_path} after installation")

            if not platform_id.is_windows():
                os.chmod(executable_path, 0o755)

            log.info("ELP binary ready at: %s", executable_path)
            return executable_path

        def _create_launch_command(self, core_path: str) -> list[str]:
            return [core_path, "server"]

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        """
        Creates an ErlangLanguageServer instance. This class is not meant to be instantiated directly.
        Use LanguageServer.create() instead.

        Serena manages the ELP installation and downloads the pinned official release asset.
        The ``ls_path`` setting under ``ls_specific_settings.erlang`` can override the executable.
        """
        if not self._check_erlang_installation():
            raise RuntimeError("Erlang/OTP not found. Install from: https://www.erlang.org/downloads")

        super().__init__(
            config,
            repository_root_path,
            None,
            "erlang",
            solidlsp_settings,
            cache_version_raw_document_symbols=_CACHE_VERSION_RAW_DOCUMENT_SYMBOLS,
        )

        self.set_request_timeout(120.0)
        self._init_elp_load_tracking()

    def _init_elp_load_tracking(self) -> None:
        """
        Sets up the tracking of ELP's loads (see _ELP_LOAD) and puts _did_open_beginning_first_load in place of the server's
        didOpen sender. ELP answers ContentModified until it is running, so a read resends once that work has ended (see
        LanguageServerInterface._await_server_work) and the default attempt bound suffices.
        """
        self._elp_loads = itertools.count()
        self._elp_load: tuple[str, int] | None = None
        """the token of ELP's load in flight, None while ELP runs"""
        self._first_elp_load: Iterator[tuple[str, int]] = iter([])
        """
        the token of the started ELP's first load, taken once: by the first didOpen, which begins it, or by the first elp/status
        other than Loading, after which no didOpen begins a load; next() on it is atomic under the GIL, so exactly one takes it
        """
        self._elp_loading_bars: set[Any] = set()
        """the tokens of the started ELP's loading bars (for an ELP without elp/status)"""
        self._send_did_open = self.server.notify.did_open_text_document
        self.server.notify.did_open_text_document = self._did_open_beginning_first_load  # type: ignore[method-assign]

    def _did_open_beginning_first_load(self, params: Any) -> None:
        """
        Sends ELP a didOpen, beginning ELP's first load before ELP has it, and so before any elp/status that ends it; ELP sends
        none before its first open.
        """
        self._begin_first_elp_load()
        self._send_did_open(params)

    @override
    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return self.DependencyProvider(self._custom_settings, self._ls_resources_dir)

    @override
    def _normalize_symbol_name(self, symbol: RawDocumentSymbol, relative_file_path: str) -> str:
        """
        Replaces the `/` in Erlang's `name/arity` identifiers, which would otherwise be interpreted
        as Serena's name path separator.

        ELP names functions, types and parameterised macros `name/arity` (e.g. `create_user/2`).
        Since `/` separates name path components, such a name is parsed as "symbol `2` nested inside
        `create_user`" and can never be matched, not even by the very name path that Serena itself
        reports for the symbol. The arity is not simply dropped because it is part of a function's
        identity in Erlang: `create_user/2` and `create_user/3` are different functions which may
        both be defined in the same module.
        """
        return symbol["name"].replace("/", ARITY_SEPARATOR)

    @staticmethod
    def _check_erlang_installation() -> bool:
        """Check if Erlang/OTP is available."""
        try:
            result = supervise.run(["erl", "-version"], check=False, capture_output=True, text=True, timeout=10)
            return result.returncode == 0
        except (subprocess.SubprocessError, FileNotFoundError):
            return False

    @classmethod
    def _get_erlang_version(cls) -> str | None:
        """Get the installed Erlang/OTP version or None if not found."""
        try:
            result = supervise.run(["erl", "-version"], check=False, capture_output=True, text=True, timeout=10)
            if result.returncode == 0:
                return result.stderr.strip()  # erl -version outputs to stderr
        except (subprocess.SubprocessError, FileNotFoundError):
            return None
        return None

    @classmethod
    def _check_rebar3_available(cls) -> bool:
        """Check if rebar3 build tool is available."""
        try:
            result = supervise.run(["rebar3", "version"], check=False, capture_output=True, text=True, timeout=10)
            return result.returncode == 0
        except (subprocess.SubprocessError, FileNotFoundError):
            return False

    def _create_base_initialize_params(self) -> dict:
        """Returns ELP's base initialize params; the builder adds processId, rootPath, rootUri, clientInfo and workspaceFolders."""
        return {
            "capabilities": {
                "general": {
                    "staleRequestSupport": {
                        "cancel": True,
                        "retryOnContentModified": [
                            "textDocument/documentSymbol",
                            "textDocument/definition",
                            "textDocument/references",
                            "textDocument/hover",
                            "workspace/symbol",
                        ],
                    },
                },
                "window": {"workDoneProgress": True},
                # ELP then reports each status change in an elp/status notification, Running once it serves requests
                "experimental": {"serverStatusNotification": True},
                "textDocument": {
                    "synchronization": {"didSave": True},
                    "completion": {"dynamicRegistration": True},
                    "definition": {"dynamicRegistration": True},
                    "references": {"dynamicRegistration": True},
                    "documentSymbol": {"dynamicRegistration": True},
                    "hover": {"dynamicRegistration": True},
                },
            },
        }

    def _start_server(self) -> None:
        """Start the ELP server process with LSP initialization."""

        def register_capability_handler(params: dict) -> None:
            return

        def window_log_message(msg: dict) -> None:
            """Handle window/logMessage notifications from ELP."""
            log.info("LSP: window/logMessage: %s", msg.get("message", ""))

        def do_nothing(params: dict) -> None:
            return

        self.server.on_request("client/registerCapability", register_capability_handler)
        self.server.on_notification("window/logMessage", window_log_message)
        self._track_elp_load()
        self.server.on_notification("$/workDoneProgress", do_nothing)
        self.server.on_notification("textDocument/publishDiagnostics", do_nothing)

        log.info("Starting ELP server process")
        self.server.start()

        log.info("Sending initialize request to ELP")
        init_response = self.server.send.initialize(self._create_initialize_params())
        if "capabilities" in init_response:
            log.info("ELP capabilities: %s", list(init_response["capabilities"].keys()))

        self.server.notify.initialized({})

        # The initialize response means the LSP is ready to receive requests. ELP continues its project indexing
        # asynchronously, so retain a short settling period without the old Erlang-LS-specific readiness timeout.
        is_ci = is_running_in_ci()
        settling_time = 15.0 if is_ci else 5.0
        log.info("ELP initialized; allowing %.1f seconds for indexing to settle", settling_time)
        time.sleep(settling_time)

    def _track_elp_load(self) -> None:
        """
        Registers the handlers that begin a load of ELP's (_ELP_LOAD) as ELP loads, and end it as ELP runs or shuts down:
        the client's first didOpen, which begins ELP's first load; elp/status, Loading or any other value; or, from an ELP
        without elp/status, its loading bar, dropped as it starts running.
        """
        # the process started next loads nothing until its first didOpen
        self._elp_load = None
        self._first_elp_load = iter([(_ELP_LOAD, next(self._elp_loads))])
        self._elp_loading_bars = set()
        # a progress token ELP creates is accepted; the interface tracks the progress itself before these handlers run
        self.server.on_request("window/workDoneProgress/create", lambda params: None)
        self.server.on_notification("$/progress", self._track_load)
        self.server.on_notification("elp/status", self._track_status)

    def _track_load(self, params: dict) -> None:
        """ELP's $/progress handler: a loading bar's begin begins a load, and its end ends the load in flight."""
        value = params.get("value", {})
        if value.get("kind") == "begin" and value.get("title") in _ELP_LOADING_BAR_TITLES:
            self._elp_loading_bars.add(params.get("token"))
            self._begin_elp_load()
        elif value.get("kind") == "end" and params.get("token") in self._elp_loading_bars:
            self._end_elp_load()

    def _track_status(self, params: dict) -> None:
        """ELP's elp/status handler: Loading begins a load; every other status ends the load in flight."""
        if params.get("status") == _ELP_LOADING_STATUS:
            self._begin_elp_load()
        else:
            next(self._first_elp_load, None)  # ELP has loaded: no later didOpen begins its first load
            self._end_elp_load()

    def _begin_first_elp_load(self) -> None:
        """
        Begins ELP's first load, unless it has been begun or ELP has reported a status other than Loading. Runs on the thread
        sending the didOpen, before ELP has it.
        """
        first = next(self._first_elp_load, None)
        if first is not None:
            self._elp_load = first
            self.server.begin_work(first)

    def _begin_elp_load(self) -> None:
        """
        Begins the server work of a load of ELP's under a token of its own, unless a load is already in flight. Runs on the
        reader.
        """
        if self._elp_load is None:
            self._elp_load = (_ELP_LOAD, next(self._elp_loads))
            self.server.begin_work(self._elp_load)

    def _end_elp_load(self) -> None:
        """
        Ends the server work of ELP's load in flight, if any, waking the reads awaiting it; runs on the reader alone.
        """
        if self._elp_load is not None:
            self.server.end_work(self._elp_load)
            self._elp_load = None

    @override
    def is_ignored_dirname(self, dirname: str) -> bool:
        # For Erlang projects, we should ignore:
        # - _build: rebar3 build artifacts
        # - deps: dependencies
        # - ebin: compiled beam files
        # - .rebar3: rebar3 cache
        # - logs: log files
        # - node_modules: if the project has JavaScript components
        return super().is_ignored_dirname(dirname) or dirname in [
            "_build",
            "deps",
            "ebin",
            ".rebar3",
            "logs",
            "node_modules",
            "_checkouts",
            "cover",
        ]

    def is_ignored_filename(self, filename: str) -> bool:
        """Check if a filename should be ignored."""
        if filename.endswith(".beam"):
            return True
        return False

import logging
import logging as std_logging
import os
import platform
import re
import shutil as _sh
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.parse
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from _pytest.mark import Mark, MarkDecorator
from sensai.util.logging import configure

from .process_scratch import ProcessScratch, scratch_base

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
"""The root of the serena repository."""

SCRATCH_BASE = scratch_base(REPOSITORY_ROOT / "build" / "test")
"""
The directory under which every test process keeps its scratch directory: the directory SERENA_TEST_SCRATCH_BASE names
when it is set and not blank, and otherwise ``build/test`` in the repository, which ``.gitignore`` excludes; never a
system temp directory (convention://global/organization/script/project/temp).
"""

_PROCESS_SCRATCH = ProcessScratch(SCRATCH_BASE)
"""
the scratch directory of this process, the temp directory of this process and of every process a test starts: tempfile
and pytest's tmp_path and tmp_path_factory, whose numbered base directory pytest takes from tempfile, all make their
files in it
"""

SCRATCH_ROOT = _PROCESS_SCRATCH.directory
"""The directory under which every test of this process keeps its files, removed with them when the process ends."""
# the serena home of this process and of every process a test starts, so that no test reads or writes the developer's
# configuration (bug://serena/config/file/write/atomicity) or installs a language server into the developer's home.
# It is set before any serena module is imported: importing serena.agent instantiates the SerenaPaths singleton, which
# reads SERENA_HOME once, so a later assignment would leave this process on the developer's home.
SERENA_HOME = Path(tempfile.mkdtemp(prefix="serena-home-", dir=SCRATCH_ROOT))
os.environ["SERENA_HOME"] = str(SERENA_HOME)

# brain-supervise keeps each record as a row of the database its spec or STRONGAI_DATABASE_URL names, and a program
# built for use, as BRAIN_SUPERVISE names it, that is given neither keeps it in the live claude_brain database
# (shared-core supervise/live.go DSN and defaultDSN), so a run names a test database or runs nothing.
_RECORDS_DSN = os.environ.get("STRONGAI_DATABASE_URL", "")
if not _RECORDS_DSN or urllib.parse.urlparse(_RECORDS_DSN).path.strip("/") in ("", "claude_brain"):
    raise pytest.UsageError(
        "STRONGAI_DATABASE_URL must name a test database for the records brain-supervise keeps, not "
        f"{_RECORDS_DSN or 'nothing'}; the live claude_brain database is never one"
    )

from serena.agent import SerenaAgent
from serena.config.serena_config import ProjectConfig, SerenaConfig, SerenaPaths
from serena.constants import SERENA_MANAGED_DIR_NAME
from serena.project import Project
from serena.util.file_system import IgnoreSpecs
from solidlsp.ls import SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
from solidlsp.settings import SolidLSPSettings
from solidlsp.util.symbol_store import SymbolStore

from .fixture_repositories import FixtureRepositories
from .language_server_installation import TestLanguageServerInstallation
from .owner_leak_guard import _owner_threads_end_with_their_test, pytest_fixture_setup  # noqa: F401  (the guard, installed here)
from .restart_root import isolate_restart_root
from .solidlsp.clojure import is_clojure_cli_available
from .solidlsp.elixir import EXPERT_UNAVAILABLE
from .solidlsp.erlang import ERLANG_UNAVAILABLE

# the restart root of this process and of every process a test starts, so that no supervised process a test starts, such
# as a language server, is recorded under the daemon's restart root
isolate_restart_root(SCRATCH_BASE, SCRATCH_ROOT)

configure(level=logging.INFO)

log = logging.getLogger(__name__)

TestLanguageServerInstallation().link_into(SERENA_HOME)

_FIXTURE_REPOSITORIES = FixtureRepositories(Path(tempfile.mkdtemp(prefix="repos-", dir=SCRATCH_ROOT)))


@pytest.fixture(scope="session")
def resources_dir() -> Path:
    """Path to the test resources directory."""
    current_dir = Path(__file__).parent
    return current_dir / "resources"


class LanguageParamRequest:
    param: LanguageServerId


_LANGUAGE_REPO_ALIASES: dict[LanguageServerId, LanguageServerId] = {
    LanguageServerId.CPP_CCLS: LanguageServerId.CPP,
    LanguageServerId.PHP_PHPACTOR: LanguageServerId.PHP,
    LanguageServerId.PHP_PHPANTOM: LanguageServerId.PHP,
    LanguageServerId.JULIA_FATOU: LanguageServerId.JULIA,
    LanguageServerId.LUA_EMMYLUA: LanguageServerId.LUA,
    LanguageServerId.PYTHON_JEDI: LanguageServerId.PYTHON,
    LanguageServerId.PYTHON_BASEDPYRIGHT: LanguageServerId.PYTHON,
    LanguageServerId.RUBY_SOLARGRAPH: LanguageServerId.RUBY,
    LanguageServerId.PYTHON_TY: LanguageServerId.PYTHON,
    LanguageServerId.PYTHON_PYREFLY: LanguageServerId.PYTHON,
    LanguageServerId.TYPESCRIPT_TSGO: LanguageServerId.TYPESCRIPT,
}


def get_repos_dir(name: str) -> Path:
    """
    :param name: the name of a directory under ``test/resources/repos``, e.g. ``python``
    :return: this process's copy of the directory
    """
    return _FIXTURE_REPOSITORIES.get_dir(name)


def get_repo_path(language: LanguageServerId) -> Path:
    """
    :param language: the language server
    :return: this process's copy of the language's fixture repository ``test/resources/repos/<language>/test_repo``
    """
    repo_language = _LANGUAGE_REPO_ALIASES.get(language, language)
    return get_repos_dir(repo_language.get_key()) / "test_repo"


def saved_root_symbol_names(server: SolidLanguageServer, relative_path: str) -> list[str] | None:
    """
    :param server: a language server, whose raw document symbols are read as it saved them
    :param relative_path: the relative path of the file
    :return: the names of the file's raw root symbols that a new store on the server's cache file reads, or None if it
        reads no entry of the file
    """
    store = SymbolStore(
        server.cache_dir / server.RAW_DOCUMENT_SYMBOL_STORE_FILENAME, server._raw_document_symbols_cache_version(), server._cache_loader
    )
    try:
        row = store.get(relative_path)
    finally:
        store.close()
    return None if row is None else [symbol["name"] for symbol in row[1]]


def _create_ls(
    ls_id: LanguageServerId,
    repo_path: str | None = None,
    ignored_paths: list[str] | None = None,
    trace_lsp_communication: bool = False,
    ls_specific_settings: dict[LanguageServerId, dict[str, Any]] | None = None,
    workspace_folders: list[str] | None = None,
    additional_workspace_folders: list[str] | None = None,
    solidlsp_dir: Path | None = None,
) -> SolidLanguageServer:
    if repo_path is None:
        repo_path = str(get_repo_path(ls_id))
    ignore_specs = IgnoreSpecs(str(repo_path), ignored_paths or [], read_gitignore_files=True)
    config = LanguageServerConfig(
        ls_id=ls_id,
        ignore_spec_of=ignore_specs.spec_of,
        trace_lsp_communication=trace_lsp_communication,
        workspace_folders=workspace_folders or ["."],
        additional_workspace_folders=additional_workspace_folders or [],
    )
    effective_solidlsp_dir = solidlsp_dir if solidlsp_dir is not None else SerenaPaths().serena_user_home_dir
    project_data_path = os.path.join(repo_path, SERENA_MANAGED_DIR_NAME)
    return SolidLanguageServer.create(
        config,
        repo_path,
        solidlsp_settings=SolidLSPSettings(
            solidlsp_dir=effective_solidlsp_dir,
            project_data_path=project_data_path,
            ls_specific_settings=ls_specific_settings or {},
        ),
    )


@contextmanager
def start_ls_context(
    ls_id: LanguageServerId,
    repo_path: str | None = None,
    ignored_paths: list[str] | None = None,
    trace_lsp_communication: bool = False,
    ls_specific_settings: dict[LanguageServerId, dict[str, Any]] | None = None,
    workspace_folders: list[str] | None = None,
    additional_workspace_folders: list[str] | None = None,
    solidlsp_dir: Path | None = None,
) -> Iterator[SolidLanguageServer]:
    ls = _create_ls(
        ls_id,
        repo_path,
        ignored_paths,
        trace_lsp_communication,
        ls_specific_settings,
        workspace_folders,
        additional_workspace_folders,
        solidlsp_dir,
    )
    log.info(f"Starting language server for {ls_id} {repo_path}")
    try:
        ls.start()  # a start that fails stops the server too, which ends the owners it was built with
        log.info(f"Language server started for {ls_id} {repo_path}")
        yield ls
    finally:
        log.info(f"Stopping language server for {ls_id} {repo_path}")
        try:
            ls.stop(shutdown_timeout=5)
        except Exception as e:
            log.warning(f"Warning: Error stopping language server: {e}")
            # try to force cleanup
            process = getattr(getattr(ls, "server", None), "process", None)
            if process is not None:
                try:
                    process.terminate()
                except:
                    pass


@contextmanager
def start_default_ls_context(language: LanguageServerId) -> Iterator[SolidLanguageServer]:
    with start_ls_context(language) as ls:
        yield ls


def create_default_serena_config():
    return SerenaConfig(gui_log_window=False, web_dashboard=False)


def _project_root_stating_its_language(language: LanguageServerId, repo_root_override: str | None = None) -> str:
    """
    :param language: the language server
    :param repo_root_override: a project root to use instead of the language's fixture repository
    :return: the project root; one without a project configuration is given one that states the language of the
        language's fixture repository
    """
    project_root = str(get_repo_path(language)) if repo_root_override is None else repo_root_override
    serena_config = create_default_serena_config()
    if not os.path.exists(serena_config.get_project_yml_location(project_root)):
        ProjectConfig.autogenerate(project_root, serena_config, languages=[_LANGUAGE_REPO_ALIASES.get(language, language)])
    return project_root


def _create_default_project(language: LanguageServerId, repo_root_override: str | None = None) -> Project:
    return Project.load(_project_root_stating_its_language(language, repo_root_override), serena_config=create_default_serena_config())


@pytest.fixture(scope="session")
def repo_path(request: LanguageParamRequest) -> Path:
    """Get the repository path for a specific language.

    This fixture requires a language parameter via pytest.mark.parametrize:

    Example:
    ```
    @pytest.mark.parametrize("repo_path", [LanguageServerId.PYTHON], indirect=True)
    def test_python_repo(repo_path):
        assert (repo_path / "src").exists()
    ```

    """
    if not hasattr(request, "param"):
        raise ValueError("Language parameter must be provided via pytest.mark.parametrize")

    language = request.param
    return get_repo_path(language)


# Note: using module scope here to avoid restarting LS for each test function but still terminate between test modules
@pytest.fixture(scope="module")
def language_server(request: LanguageParamRequest):
    """Create a language server instance configured for the specified language.

    This fixture requires a language parameter via pytest.mark.parametrize:

    Example:
    ```
    @pytest.mark.parametrize("language_server", [LanguageServerId.PYTHON], indirect=True)
    def test_python_server(language_server: SyncLanguageServer) -> None:
        # Use the Python language server
        pass
    ```

    You can also test multiple languages in a single test:
    ```
    @pytest.mark.parametrize("language_server", [LanguageServerId.PYTHON, LanguageServerId.TYPESCRIPT], indirect=True)
    def test_multiple_languages(language_server: SyncLanguageServer) -> None:
        # This test will run once for each language
        pass
    ```

    """
    if not hasattr(request, "param"):
        raise ValueError("Language parameter must be provided via pytest.mark.parametrize")

    language = request.param
    with start_default_ls_context(language) as ls:
        yield ls


@contextmanager
def project_context(language: LanguageServerId, repo_root_override: str | None = None) -> Iterator[Project]:
    """Context manager that creates a Project for the specified language and ensures proper cleanup."""
    project = _create_default_project(language, repo_root_override)
    try:
        yield project
    finally:
        project.shutdown(timeout=5)


@pytest.fixture(scope="module")
def project(request: LanguageParamRequest, repo_root_override: str | None = None) -> Iterator[Project]:
    """Create a Project for the specified language.

    This fixture requires a language parameter via pytest.mark.parametrize:

    Example:
    ```
    @pytest.mark.parametrize("project", [LanguageServerId.PYTHON], indirect=True)
    def test_python_project(project: Project) -> None:
        # Use the Python project to test something
        pass
    ```

    You can also test multiple languages in a single test:
    ```
    @pytest.mark.parametrize("project", [LanguageServerId.PYTHON, LanguageServerId.TYPESCRIPT], indirect=True)
    def test_multiple_languages(project: SyncLanguageServer) -> None:
        # This test will run once for each language
        pass
    ```

    """
    if not hasattr(request, "param"):
        raise ValueError("Language parameter must be provided via pytest.mark.parametrize")
    language = request.param
    with project_context(language, repo_root_override) as project:
        yield project


@contextmanager
def project_with_ls_context(language: LanguageServerId, repo_root_override: str | None = None) -> Iterator[Project]:
    """Context manager that creates a Project with an active language server for the specified language."""
    with project_context(language, repo_root_override) as project:
        project.create_language_server_manager()
        yield project


@pytest.fixture(scope="module")
def project_with_ls(request: LanguageParamRequest) -> Iterator[Project]:
    if not hasattr(request, "param"):
        raise ValueError("Language parameter must be provided via pytest.mark.parametrize")
    language = request.param
    with project_with_ls_context(language) as project:
        yield project


is_ci = os.getenv("CI") == "true" or os.getenv("GITHUB_ACTIONS") == "true"
"""
Flag indicating whether the tests are running in the GitHub CI environment.
"""

is_windows = platform.system() == "Windows"


_LANGUAGE_PYTEST_MARKERS: dict[LanguageServerId, list[MarkDecorator | Mark]] = {
    LanguageServerId.CLOJURE: [
        pytest.mark.clojure,
        pytest.mark.skipif(not is_clojure_cli_available(), reason="clojure CLI is not installed"),
    ],
    LanguageServerId.CPP: [pytest.mark.cpp],
    LanguageServerId.CPP_CCLS: [pytest.mark.cpp],
    LanguageServerId.CSHARP: [pytest.mark.csharp],
    LanguageServerId.FSHARP: [pytest.mark.fsharp],
    LanguageServerId.GO: [pytest.mark.go],
    LanguageServerId.HAXE: [pytest.mark.haxe, pytest.mark.skipif(_sh.which("haxe") is None, reason="haxe compiler is not installed")],
    LanguageServerId.JAVA: [pytest.mark.java],
    LanguageServerId.KOTLIN: [pytest.mark.kotlin, pytest.mark.skipif(is_ci, reason="Kotlin LSP JVM crashes on restart in CI")],
    LanguageServerId.LEAN4: [pytest.mark.lean4, pytest.mark.skipif(_sh.which("lean") is None, reason="Lean is not installed")],
    LanguageServerId.MSL: [pytest.mark.msl],
    LanguageServerId.NIX: [pytest.mark.nix, pytest.mark.skipif(_sh.which("nix") is None, reason="nix CLI is not installed")],
    LanguageServerId.PHP: [pytest.mark.php],
    LanguageServerId.PHP_PHPACTOR: [pytest.mark.php],
    LanguageServerId.POWERSHELL: [pytest.mark.powershell, pytest.mark.skipif(_sh.which("pwsh") is None, reason="pwsh is not installed")],
    LanguageServerId.PYTHON: [pytest.mark.python],
    LanguageServerId.PYTHON_JEDI: [pytest.mark.python],
    LanguageServerId.PYTHON_TY: [pytest.mark.python],
    LanguageServerId.RUST: [
        pytest.mark.rust,
        pytest.mark.skipif(_sh.which("rust-analyzer") is None, reason="rust-analyzer is not installed"),
    ],
    LanguageServerId.TYPESCRIPT: [pytest.mark.typescript],
    LanguageServerId.ADA: [pytest.mark.ada],
    LanguageServerId.CUE: [pytest.mark.cue],
    LanguageServerId.DENO: [pytest.mark.deno],
    LanguageServerId.JULIA_FATOU: [pytest.mark.julia],
    LanguageServerId.LATEX: [pytest.mark.latex],
    LanguageServerId.LUA_EMMYLUA: [pytest.mark.lua],
    LanguageServerId.PHP_PHPANTOM: [pytest.mark.php],
    LanguageServerId.PYTHON_PYREFLY: [pytest.mark.python],
    LanguageServerId.PYTHON_BASEDPYRIGHT: [pytest.mark.python],
    LanguageServerId.TYPESCRIPT_TSGO: [pytest.mark.typescript],
    LanguageServerId.BSL: [pytest.mark.bsl],
    LanguageServerId.SVELTE: [pytest.mark.svelte],
    LanguageServerId.ANGULAR: [pytest.mark.angular],
    LanguageServerId.HTML: [pytest.mark.html],
    LanguageServerId.SCSS: [pytest.mark.scss],
    LanguageServerId.GRAPHQL: [pytest.mark.graphql],
    LanguageServerId.ASTRO: [pytest.mark.astro],
}


def get_pytest_markers(language: LanguageServerId) -> list[MarkDecorator | Mark]:
    """Pytest markers for a language.

    The returned list contains the primary language marker and any
    environment-dependent skip markers shared across the test suite.
    """
    return _LANGUAGE_PYTEST_MARKERS[language]


def _determine_disabled_languages() -> list[LanguageServerId]:
    """
    Determine which language tests should be disabled (based on the environment)

    :return: the list of disabled languages
    """
    result: list[LanguageServerId] = []

    java_tests_enabled = True
    if not java_tests_enabled:
        result.append(LanguageServerId.JAVA)

    clojure_tests_enabled = is_clojure_cli_available()
    if not clojure_tests_enabled:
        result.append(LanguageServerId.CLOJURE)

    # Disable CPP_CCLS tests if ccls is not available
    ccls_tests_enabled = _sh.which("ccls") is not None
    if not ccls_tests_enabled:
        result.append(LanguageServerId.CPP_CCLS)

    # Disable CPP (clangd) tests if clangd is not available
    clangd_tests_enabled = _sh.which("clangd") is not None
    if not clangd_tests_enabled:
        result.append(LanguageServerId.CPP)

    # Disable PHP_PHPACTOR tests if php is not available
    php_tests_enabled = _sh.which("php") is not None
    if not php_tests_enabled:
        result.append(LanguageServerId.PHP_PHPACTOR)

    # Disable PowerShell tests if pwsh is not available
    if _sh.which("pwsh") is None:
        result.append(LanguageServerId.POWERSHELL)

    # Disable Lean4 tests if lean is not available
    if _sh.which("lean") is None:
        result.append(LanguageServerId.LEAN4)

    # Disable Nix tests if nix is not available
    if _sh.which("nix") is None:
        result.append(LanguageServerId.NIX)

    # Disable Rust tests if rust-analyzer is not available
    if _sh.which("rust-analyzer") is None:
        result.append(LanguageServerId.RUST)

    # Disable Haxe tests if haxe compiler is not available (haxe-language-server
    # requires the haxe toolchain to resolve references/symbols; without it the
    # server starts but responds -32601 to textDocument/references).
    if _sh.which("haxe") is None:
        result.append(LanguageServerId.HAXE)

    al_tests_enabled = True
    if not al_tests_enabled:
        result.append(LanguageServerId.AL)

    return result


_disabled_languages = _determine_disabled_languages()


def language_tests_enabled(language: LanguageServerId) -> bool:
    """
    Check if tests for the given language are enabled in the current environment.

    :param language: the language to check
    :return: True if tests for the language are enabled, False otherwise
    """
    return language not in _disabled_languages


PYTEST_LOG_LEVEL = logging.DEBUG


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    if os.getenv("PYCHARM_HOSTED") == "1":
        config.option.patch_pycharm_diff = True


def pytest_unconfigure(config: pytest.Config) -> None:
    # the scratch directory of this process, with everything its tests and the processes they started made there
    _PROCESS_SCRATCH.remove()


@pytest.fixture(autouse=True)
def _restore_root_logging() -> Iterator[None]:
    """
    Restore the root logger's handlers around every test.

    Serena's CLI configures process-wide logging: `serena.cli` calls `logging.configure` (which
    drops the handlers already installed, pytest's own capture handlers included) and attaches its
    own stderr and file handlers to the root logger. Tests that invoke those commands in-process
    through click's runner leave that state behind, and the leaked stderr handler is bound to the
    capture stream pytest closes once the test ends. Every later record in the session then fails
    inside the stale handler with `ValueError: I/O operation on closed file.`: the records are lost,
    and the logging machinery prints a `--- Logging error ---` block whenever stderr happens to be
    live, which is why CI output carried tracebacks that no test was responsible for.
    """
    root = std_logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    yield
    for handler in list(root.handlers):
        if handler not in saved_handlers:
            root.removeHandler(handler)
            try:
                handler.close()
            except Exception:
                pass
    for handler in saved_handlers:
        if handler not in root.handlers:
            root.addHandler(handler)
    root.setLevel(saved_level)


PYTHON_LANGUAGE_BACKENDS = [LanguageServerId.PYTHON, LanguageServerId.PYTHON_TY, LanguageServerId.PYTHON_BASEDPYRIGHT]


TYPESCRIPT_LANGUAGE_BACKENDS = [LanguageServerId.TYPESCRIPT, LanguageServerId.TYPESCRIPT_TSGO]


@contextmanager
def agent_for_project_context(ls_id: LanguageServerId, repo_root_override: str | None = None) -> Iterator[SerenaAgent]:
    project_root = _project_root_stating_its_language(ls_id, repo_root_override)
    agent = SerenaAgent(project=project_root, serena_config=create_default_serena_config())

    # wait for agent to be ready
    agent.execute_task(lambda: None)

    try:
        yield agent
    finally:
        shut_down_agent(agent)


def shut_down_agent(agent: SerenaAgent, timeout: float = 2.0) -> None:
    """
    Shuts the agent down, then closes the registry of its configuration: an agent given its configuration leaves the
    registry to whoever made the configuration.
    """
    agent.on_shutdown(timeout=timeout)
    agent.serena_config.projects.close().result(timeout=5)


is_macos = platform.system() == "Darwin"


is_linux = platform.system() == "Linux"


def _is_perl_language_server_available() -> bool:
    """
    Whether Perl::LanguageServer is installed.

    Perl itself ships with most base systems, so checking for the ``perl`` binary is not enough;
    we verify that the ``Perl::LanguageServer`` module can be loaded -- which is exactly what the
    Perl language server launcher requires to start.
    """
    if _sh.which("perl") is None:
        return False
    try:
        return subprocess.run(["perl", "-MPerl::LanguageServer", "-e", "1"], capture_output=True, timeout=30, check=False).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _is_matlab_available() -> bool:
    """Whether a MATLAB installation can be located (env var or a known install path)."""
    if os.environ.get("MATLAB_PATH") is not None:
        return True
    return any(
        os.path.exists(p)
        for p in (
            "/Applications/MATLAB_R2024b.app",
            "/Applications/MATLAB_R2025b.app",
            "/Volumes/S1/Applications/MATLAB_R2024b.app",
            "/Volumes/S1/Applications/MATLAB_R2025b.app",
        )
    )


def _is_r_language_server_available() -> bool:
    """Whether R *and* its ``languageserver`` package are installed.

    The R binary alone is not enough -- the language server runs as ``R -e "languageserver::run()"``,
    which fails (RuntimeError) if the package is missing -- so check the package, not just ``which("R")``.
    """
    if _sh.which("R") is None:
        return False
    try:
        return (
            subprocess.run(
                ["R", "--vanilla", "-e", 'quit(status = as.integer(!requireNamespace("languageserver", quietly = TRUE)))'],
                capture_output=True,
                timeout=60,
                check=False,
            ).returncode
            == 0
        )
    except (OSError, subprocess.SubprocessError):
        return False


def _is_ocaml_lsp_available() -> bool:
    """Whether opam *and* the ``ocaml-lsp-server`` (``ocamllsp``) are installed.

    opam alone is not enough -- the language server is launched via ``opam exec -- ocamllsp`` and
    raises if the package is missing -- so verify ocamllsp resolves in the active switch.
    """
    if _sh.which("opam") is None:
        return False
    try:
        return (
            subprocess.run(
                ["opam", "exec", "--", "ocamllsp", "--version"],
                capture_output=True,
                timeout=60,
                check=False,
            ).returncode
            == 0
        )
    except (OSError, subprocess.SubprocessError):
        return False


def _is_nextflow_jdk_available() -> bool:
    """Whether the Nextflow language server, with no settings of its own, finds a JDK it can run on.

    A ``java`` on PATH is not enough -- macOS ships ``/usr/bin/java`` as a stub that fails when no JDK is installed --
    so the server's own resolution decides, which runs the java it finds and checks the version it reports.
    """
    from solidlsp.language_servers.nextflow_language_server import NextflowLanguageServer
    from solidlsp.ls_exceptions import SolidLSPException

    provider = NextflowLanguageServer.DependencyProvider(SolidLSPSettings.CustomLSSettings(None), str(SERENA_HOME))
    try:
        provider._resolve_java()
    except SolidLSPException:
        return False
    return True


def _determine_disabled_language_servers() -> list[LanguageServerId]:
    """
    Determine which language server tests are disabled in the current environment.

    Every language falls into exactly ONE of the categories below; a language that is not appended
    here is **category 4 (enabled everywhere)**, e.g. python, typescript, go, java, kotlin-locally.

    1. ALWAYS DISABLED -- flaky/broken; not worth running anywhere.
    2. DISABLED OFF-CI when a precondition (toolchain/LS) is missing, but EXPECTED ON CI -- guarded
       with ``and not is_ci`` so a missing tool *on CI* fails loudly (catches a CI setup regression)
       instead of silently skipping.
    3. DISABLED WHEREVER the precondition is missing, INCLUDING on CI -- the precondition may or may
       not be provided on CI (e.g. via the maximal container, see Dockerfile.maximal); if it isn't,
       the tests just skip gracefully rather than fail.
    4. ENABLED EVERYWHERE -- not listed in this function at all.
    5. DISABLED ONLY ON CI (resource/stability reasons) even though the precondition holds locally.
    """
    result: list[LanguageServerId] = []

    # === 1. Always disabled (flaky / broken everywhere) ===
    result.append(LanguageServerId.BSL)  # 1C:Enterprise; niche and the tests are slow and flaky
    result.append(LanguageServerId.FSHARP)  # F# language server is currently unreliable

    # === 2. Disabled off-CI if the precondition is missing; expected to be present on CI ===
    if _sh.which("terraform") is None and not is_ci:
        result.append(LanguageServerId.TERRAFORM)
    if _sh.which("regal") is None and not is_ci:
        result.append(LanguageServerId.REGO)
    if _sh.which("elm") is None and not is_ci:
        result.append(LanguageServerId.ELM)
    # qmlls is installed (standalone build; see pytest.yml) only on the Ubuntu other-langs CI batch. It is
    # expected there, so a missing binary on Linux CI is NOT skipped here -- the test runs and fails loudly,
    # catching a CI setup regression. On Windows/macOS CI (never installed) and off-CI without the binary it skips.
    if (_sh.which("qmlls6") is None and _sh.which("qmlls") is None) and not (is_ci and is_linux):
        result.append(LanguageServerId.QML)
    # gleam is installed (see pytest.yml) on the Ubuntu other-langs CI batch. Same rationale as
    # qmlls: a missing binary on Linux CI is NOT skipped (fails loudly on a CI setup regression);
    # Windows/macOS CI and off-CI without the binary skip.
    if _sh.which("gleam") is None and not (is_ci and is_linux):
        result.append(LanguageServerId.GLEAM)

    # === 3. Disabled wherever the precondition is missing (including on CI) ===
    # 3a. Platform precondition: these language servers have no native Windows support.
    if is_windows:
        result.append(LanguageServerId.ANSIBLE)  # ansible-language-server has no native Windows support
    if not is_macos:
        result.append(LanguageServerId.SWIFT)  # swiftly toolchain is only set up on the macOS native batch
    # 3b. Toolchain / language-server availability (the LS/compiler must be on PATH or installed).
    if _sh.which("clangd") is None:
        result.append(LanguageServerId.CPP)
    if _sh.which("ccls") is None or is_windows:  # no recent ccls binary is available for Windows
        result.append(LanguageServerId.CPP_CCLS)
    if _sh.which("php") is None:
        result.append(LanguageServerId.PHP_PHPACTOR)
        result.append(LanguageServerId.PHP_PHPANTOM)
    if not is_clojure_cli_available():
        result.append(LanguageServerId.CLOJURE)
    if _sh.which("verible-verilog-ls") is None:
        result.append(LanguageServerId.SYSTEMVERILOG)
    if not _is_matlab_available():
        result.append(LanguageServerId.MATLAB)
    if ERLANG_UNAVAILABLE:  # no Erlang/OTP / no rebar3 / unsupported platform -- see test/solidlsp/erlang
        result.append(LanguageServerId.ERLANG)
    if EXPERT_UNAVAILABLE:  # Elixir not installed -- see test/solidlsp/elixir
        result.append(LanguageServerId.ELIXIR)
    if _sh.which("lean") is None:
        result.append(LanguageServerId.LEAN4)
    if _sh.which("crystalline") is None:
        result.append(LanguageServerId.CRYSTAL)
    if _sh.which("julia") is None:  # LanguageServer.jl is auto-installed by the LS when julia is present
        result.append(LanguageServerId.JULIA)
    if _sh.which("nixd") is None:
        result.append(LanguageServerId.NIX)
    if _sh.which("haskell-language-server-wrapper") is None:
        result.append(LanguageServerId.HASKELL)
    if not _is_r_language_server_available():  # `which("R")` isn't enough -- needs the languageserver package
        result.append(LanguageServerId.R)
    if not _is_ocaml_lsp_available():  # opam alone isn't enough -- needs the ocaml-lsp-server package
        result.append(LanguageServerId.OCAML)
    if not _is_perl_language_server_available():  # perl ships with the OS; the LS module is the real signal
        result.append(LanguageServerId.PERL)
    if _sh.which("deno") is None:  # deno bundles the language server (`deno lsp`); skip where the CLI is absent
        result.append(LanguageServerId.DENO)

    # === 4. Enabled everywhere: every language NOT listed in this function (python, go, java, ...) ===

    # === 5. Disabled only on CI (works locally; too unstable/costly on the CI runners) ===
    if is_ci:
        result.append(LanguageServerId.KOTLIN)  # IntelliJ-based Kotlin LSP crashes on JVM restart under CI memory limits

    # Disable Wolfram tests if WolframKernel is not available (checked with the same
    # discovery logic used by the language server itself)
    from solidlsp.language_servers.wolfram_language_server import _find_wolfram_kernel

    try:
        _find_wolfram_kernel()
    except FileNotFoundError:
        result.append(LanguageServerId.WOLFRAM)

    return result


_disabled_language_servers = _determine_disabled_language_servers()
# disabled wherever the precondition is missing, including on CI: a java on PATH isn't enough -- macOS's /usr/bin/java
# is a stub without a JDK
if not _is_nextflow_jdk_available():
    _disabled_language_servers.append(LanguageServerId.NEXTFLOW)


def language_server_tests_enabled(ls_id: LanguageServerId) -> bool:
    """
    Check if tests for the given language server are enabled in the current environment.

    :param ls_id: the language server to check
    :return: True if tests for the language are enabled, False otherwise
    """
    return ls_id not in _disabled_language_servers


def ls_supports_implementation(language: LanguageServerId) -> bool:
    return language.supports_implementation_request()


def language_servers_supporting_implementation(*languages: LanguageServerId) -> list[LanguageServerId]:
    return [language for language in languages if ls_supports_implementation(language)]


_VERIFIED_IMPLEMENTATION_LANGUAGES = {
    LanguageServerId.ANGULAR,
    LanguageServerId.CSHARP,
    LanguageServerId.GO,
    LanguageServerId.JAVA,
    LanguageServerId.RUST,
    LanguageServerId.TYPESCRIPT,
}


def ls_has_verified_implementation_support(language: LanguageServerId) -> bool:
    """
    True only for languages where the server advertises implementation support and
    the repo fixtures contain a verified working go-to-implementation scenario.
    """
    return language in _VERIFIED_IMPLEMENTATION_LANGUAGES and ls_supports_implementation(language)


def find_identifier_position(file_path: Path, identifier: str) -> tuple[int, int] | None:
    pattern = re.compile(r"\b" + re.escape(identifier) + r"\b")
    with file_path.open(encoding="utf-8") as f:
        for line_idx, line in enumerate(f):
            match = pattern.search(line)
            if match:
                return line_idx, match.start()
    return None


def find_identifier_pos(
    file_path: Path,
    identifier: str,
    occurrence_index: int = 0,
    column_offset: int = 0,
) -> tuple[int, int] | None:
    if occurrence_index < 0:
        raise ValueError("occurrence_index must be non-negative")
    if column_offset < 0:
        raise ValueError("column_offset must be non-negative")

    pattern = re.compile(r"\b" + re.escape(identifier) + r"\b")
    current_index = 0
    with file_path.open(encoding="utf-8") as f:
        for line_idx, line in enumerate(f):
            for match in pattern.finditer(line):
                if current_index == occurrence_index:
                    return line_idx, match.start() + column_offset
                current_index += 1
    return None


def _await_waiting(thread: threading.Thread) -> None:
    """
    Returns once the thread is blocked in a wait of :mod:`threading`, which shows the wait without timing it; fails when
    the thread has not waited within a minute.

    :param thread: a started thread.
    """
    deadline = time.monotonic() + 60.0
    while ", in wait\n" not in "".join(traceback.format_stack(sys._current_frames()[thread.ident])):
        assert time.monotonic() < deadline, f"{thread.name} did not wait"
        time.sleep(0.01)

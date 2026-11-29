# SPDX-License-Identifier: GPL-3.0-or-later

import functools
import logging
import os
import threading
from collections.abc import Callable
from concurrent.futures import Future
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional, TypeVar

import pathspec
from sensai.util.logging import LogTime
from sensai.util.string import TextBuilder, ToStringMixin

from serena.config.serena_config import (
    ProjectConfig,
    ProjectConfigAutoGenerationMode,
    ProjectHolds,
    RegisteredProject,
    RegistrationOwnership,
    SerenaConfig,
)
from serena.language_backend import LanguageBackend
from serena.ls_manager import LanguageServerFactory, LanguageServerManager
from serena.memories.memory_manager import MemoryManager
from serena.util.file_proxy import FileCollection, FileProxy
from serena.util.file_system import GitignoreParser, ScanResult, dir_entry_from_path, match_path, walk_dir_entries
from serena.util.inspection import compute_language_server_support_composition
from serena.util.text_utils import MatchedConsecutiveLines, search_files
from solidlsp import SolidLanguageServer
from solidlsp.ls_config import LanguageServerIdLike
from solidlsp.util.serial_executor import SerialExecutor

if TYPE_CHECKING:
    from serena.agent import SerenaAgent

log = logging.getLogger(__name__)

T = TypeVar("T")


def merge_ls_specific_settings(global_settings: dict, project_settings: dict) -> dict:
    """
    Merge project-level LS-specific settings on top of the global ones, language block by language block.

    The merge is per language and not per key: a project-level block for a language replaces the
    global block for that language entirely, so keys the project block omits silently fall back to
    the language server's own defaults. That is easy to misread as a small override, so any global
    key hidden this way is logged.

    :param global_settings: the ``ls_specific_settings`` from the global configuration
    :param project_settings: the ``ls_specific_settings`` from the project configuration
    :return: a new dict containing the merged settings
    """
    merged_settings = dict(global_settings)
    for ls_key, project_ls_settings in project_settings.items():
        global_ls_settings = global_settings.get(ls_key)
        if isinstance(global_ls_settings, dict) and isinstance(project_ls_settings, dict):
            hidden_keys = sorted(set(global_ls_settings) - set(project_ls_settings))
            if hidden_keys:
                log.warning(
                    f"Project-level settings for language server '{ls_key}' replace the global settings for the same "
                    f"language and hide: {', '.join(hidden_keys)}. Copy the global values into the project "
                    f"configuration to keep them."
                )
        merged_settings[ls_key] = project_ls_settings
    return merged_settings


class UnconfiguredLanguageServersError(Exception):
    """
    Error raised for a project that is configured for no language server while its tree contains recognised source files.
    """


class UnregisteredProjectInstanceError(RuntimeError):
    """
    The failure of taking a hold on a project instance that belongs to no registration.
    """


class Project(ToStringMixin):
    def __init__(
        self,
        *,
        project_root: str,
        project_config: ProjectConfig,
        serena_config: SerenaConfig,
        is_newly_created: bool = False,
        replaced_project: Optional["Project"] = None,
        registration: Optional["RegisteredProject"] = None,
    ):
        """
        :param project_root: path to the project's root folder; it is assumed to be fully resolved
        :param project_config: the project's configuration
        :param serena_config: the global Serena configuration
        :param is_newly_created: whether the project was newly created
        :param replaced_project: the instance of the same root that this instance replaces after a change to the project
            configuration, if any; this instance creates no language server manager until that one has stopped its
            language servers
        :param registration: the registration this instance is built for, which owns its holders; None for an
            instance of no registration, which nothing may hold
        """
        assert serena_config is not None
        self.project_root = project_root
        self.project_config = project_config
        self.serena_config = serena_config
        self._serena_data_folder = serena_config.get_project_serena_folder(self.project_root)
        log.info("Serena project data folder: %s", self._serena_data_folder)

        read_only_memory_patterns = serena_config.read_only_memory_patterns + project_config.read_only_memory_patterns
        ignored_memory_patterns = serena_config.ignored_memory_patterns + project_config.ignored_memory_patterns
        self.memory_manager = MemoryManager(
            self._serena_data_folder,
            read_only_memory_patterns=read_only_memory_patterns,
            ignored_memory_patterns=ignored_memory_patterns,
        )

        # resolve line ending (project -> global)
        self.line_ending = project_config.line_ending or serena_config.line_ending

        self._init_language_server_manager_state(replaced_project)
        # the registration owns the owner of the holders of all its instances and their holds; an unregistered instance
        # starts no owner
        self._registration = registration
        self.is_newly_created = is_newly_created
        self._agent: Optional["SerenaAgent"] = None
        self._ensure_data_folder_gitignore()

        # prepare ignore spec asynchronously, ensuring immediate project activation.
        self.__ignored_patterns: list[str] | None = None
        self.__ignore_spec: pathspec.PathSpec | None = None
        self._ignore_spec_available = threading.Event()
        threading.Thread(name=f"gather-ignorespec[{self.project_config.project_name}]", target=self._gather_ignorespec, daemon=True).start()

    def _init_language_server_manager_state(self, replaced_project: Optional["Project"]) -> None:
        """
        Creates the state of the project's language server manager: the manager slot, its readiness, the instance it
        replaces (``replaced_project``, as in :meth:`__init__`), and the owner of the work on the manager.
        """
        self.language_server_manager: LanguageServerManager | None = None
        self._language_server_manager_init_error: Exception | None = None
        # set once a construction of the manager has been attempted, so that get_language_server_manager_or_raise waits on it
        # rather than read a transient None; kept per project, so the sessions of one daemon share it
        self._lsm_ready_event = threading.Event()
        # the instance of the same root this instance replaces, dropped once its language servers have stopped; until
        # then this instance creates no language server manager, so that two instances of one root never both run
        # language servers over its tree (pg://serena/session/project/instance/uniqueness)
        self._replaced_project = replaced_project
        # the owner and holds of the registration this instance's holders took, kept once its registration was registered
        # anew while it was held (see keep_ownership); None while the instance follows its registration's pair
        self._kept_ownership: RegistrationOwnership | None = None
        # set once this instance's language servers have been stopped for want of any holder (see
        # mark_language_servers_stopped), cleared when it creates a language server manager
        self._language_servers_stopped = threading.Event()
        self._language_server_manager_work = SerialExecutor(
            f"LanguageServerManagerWork[{self.project_config.project_name}]", starts_on_first_work=True
        )

    def _ensure_data_folder_gitignore(self) -> None:
        """
        Creates the .gitignore file of the project's Serena data folder if it is not yet present.
        """
        serena_data_gitignore_path = os.path.join(self._serena_data_folder, ".gitignore")
        if not os.path.exists(serena_data_gitignore_path):
            os.makedirs(os.path.dirname(serena_data_gitignore_path), exist_ok=True)
            log.info(f"Creating .gitignore file in {serena_data_gitignore_path}")
            with open(serena_data_gitignore_path, "w", encoding="utf-8") as f:
                f.write(f"/{SolidLanguageServer.CACHE_FOLDER_NAME}\n")
                f.write(f"/{ProjectConfig.SERENA_LOCAL_PROJECT_FILE}\n")

    def _gather_ignorespec(self) -> None:
        with LogTime(f"Gathering ignore spec for project {self.project_config.project_name}", logger=log):
            # gather ignored paths from the global configuration, project configuration, and gitignore files
            try:
                # extend the ignored paths from the global config with ".git" to ensure that .git folders (anywhere in the project)
                # are always ignored
                global_ignored_paths = [".git"] + self.serena_config.ignored_paths

                # Only configured paths need separator normalization; gitignore patterns already use POSIX syntax and escapes.
                configured_patterns = [
                    pattern.replace(os.path.sep, "/") for pattern in [*global_ignored_paths, *self.project_config.ignored_paths]
                ]

                ignored_patterns = list(configured_patterns)
                if len(global_ignored_paths) > 0:
                    log.info(f"Using {len(global_ignored_paths)} ignored paths from the global configuration.")
                    log.debug(f"Global ignored paths: {list(global_ignored_paths)}")
                if len(self.project_config.ignored_paths) > 0:
                    log.info(f"Using {len(self.project_config.ignored_paths)} ignored paths from the project configuration.")
                    log.debug(f"Project ignored paths: {self.project_config.ignored_paths}")
                log.debug(f"Combined ignored patterns: {ignored_patterns}")
                if self.project_config.ignore_all_files_in_gitignore:
                    # Directories excluded by the configured patterns are never entered by the .gitignore
                    # discovery walk (the configured patterns have the final say, see below, so nested
                    # .gitignore rules under such a directory could never change a verdict anyway).
                    prune_spec = pathspec.PathSpec.from_lines(pathspec.patterns.GitWildMatchPattern, configured_patterns)
                    gitignore_parser = GitignoreParser(self.project_root, prune_spec=prune_spec)
                    for spec in gitignore_parser.get_ignore_specs():
                        log.debug(f"Adding {len(spec.patterns)} patterns from {spec.file_path} to the ignored paths.")
                        ignored_patterns.extend(spec.patterns)
                    # Explicit configuration has the final say, in its configured order: re-appending it after
                    # the .gitignore patterns means neither a .gitignore negation can re-include a configured
                    # exclusion nor a .gitignore rule can narrow a configured re-inclusion. This is what keeps
                    # discovery pruning (by configuration) and the final verdict consistent by construction.
                    ignored_patterns.extend(configured_patterns)
                self.__ignored_patterns = ignored_patterns

                # Set up the pathspec matcher for the ignored paths
                log.debug(f"Processing {len(ignored_patterns)} ignored paths")
                self.__ignore_spec = pathspec.PathSpec.from_lines(pathspec.patterns.GitWildMatchPattern, ignored_patterns)
            except Exception as e:
                log.error(f"Error while gathering ignore spec for project {self.project_config.project_name}: {e}", exc_info=e)

        self._ignore_spec_available.set()

    def _tostring_includes(self) -> list[str]:
        return []

    def _tostring_additional_entries(self) -> dict[str, Any]:
        return {"root": self.project_root, "name": self.project_name}

    def set_agent(self, agent: "SerenaAgent") -> None:
        self._agent = agent

    @property
    def project_name(self) -> str:
        return self.project_config.project_name

    @property
    def language_backend(self) -> LanguageBackend:
        # The backend configuration is fundamentally owned by the agent, so it takes
        # precedence. (Note: The agent does not necessarily honour the project's choice,
        # as it may be invalid.)
        if self._agent is not None:
            return self._agent.get_language_backend()
        else:
            return self.serena_config.determine_language_backend(self.project_config)

    @classmethod
    def load(
        cls,
        project_root: str | Path,
        serena_config: "SerenaConfig",
        autogen: ProjectConfigAutoGenerationMode = ProjectConfigAutoGenerationMode.SYNCHRONOUS,
    ) -> "Project":
        assert serena_config is not None
        project_root = Path(project_root).resolve()
        if not project_root.exists():
            raise FileNotFoundError(f"Project root not found: {project_root}")
        project_config = ProjectConfig.load(project_root, serena_config=serena_config, autogen=autogen)
        return Project(project_root=str(project_root), project_config=project_config, serena_config=serena_config)

    def save_config(self) -> None:
        """
        Saves the current project configuration to disk.
        """
        self.project_config.save(self.path_to_project_yml())

    def path_to_serena_data_folder(self) -> str:
        return self._serena_data_folder

    def path_to_project_yml(self) -> str:
        return self.serena_config.get_project_yml_location(self.project_root)

    def is_trusted(self) -> bool:
        """
        Checks whether the project is trusted, based on the global configuration.

        :return: True if the project is trusted, False otherwise
        """
        return self.serena_config.is_trusted_project_path(self.project_root)

    def read_file(self, relative_path: str) -> str:
        """
        Reads a project file.

        :param relative_path: the path to the file relative to the project root or an external
            path token like "<ext:FileUtil.class|472e0a13>"
        :return: the content of the file
        """
        return FileProxy.from_project_relative_path(self, relative_path).get_contents()

    @property
    def _ignore_spec(self) -> pathspec.PathSpec:
        """
        :return: the pathspec matcher for the paths that were configured to be ignored,
            either explicitly or implicitly through .gitignore files, with explicit configuration taking precedence.
        """
        if not self._ignore_spec_available.is_set():
            log.info("Waiting for ignore spec to become available ...")
            self._ignore_spec_available.wait()
            if self.__ignore_spec is not None:
                log.info("Ignore spec is now available for project; proceeding")
        if self.__ignore_spec is None:
            raise ValueError(
                "The ignore spec could not be computed; please check the log for errors and report here: https://github.com/oraios/serena/issues"
            )
        return self.__ignore_spec

    @property
    def _ignored_patterns(self) -> list[str]:
        """
        :return: the list of ignored path patterns
        """
        if not self._ignore_spec_available.is_set():
            log.info("Waiting for ignored patterns to become available ...")
            self._ignore_spec_available.wait()
            if self.__ignored_patterns is not None:
                log.info("Ignored patterns are now available for project; proceeding")
        if self.__ignored_patterns is None:
            raise ValueError(
                "The ignored patterns could not be computed; please check the log for errors and report here: https://github.com/oraios/serena/issues"
            )
        return self.__ignored_patterns

    def _is_ignored_relative_path(
        self, relative_path: str | Path, ignore_non_source_files: bool = True, is_file: bool | None = None
    ) -> bool:
        """
        Determine whether a path should be ignored based on file type and ignore patterns.
        Returns False for non-existent paths since they cannot be matched by ignore patterns.

        :param relative_path: Relative path to check
        :param ignore_non_source_files: whether files that are not source files (according to the file masks
            determined by the project's programming language) shall be ignored
        :param is_file: whether the path exists and is a file, for callers that already know

        :return: whether the path should be ignored
        """
        # special case, never ignore the project root itself
        # If the user ignores hidden files, "." might match against the corresponding PathSpec pattern.
        # The empty string also points to the project root and should never be ignored.
        if str(relative_path) in [".", ""]:
            return False

        abs_path = os.path.join(self.project_root, relative_path)
        if is_file is None:
            if not os.path.exists(abs_path):
                log.debug(f"Path {abs_path} does not exist, skipping ignore check")
                return False

        # check code file restriction (depending on backend)
        if ignore_non_source_files:
            if is_file is None:
                is_file = os.path.isfile(abs_path)
            if is_file:
                # non-source files are ignored
                if not self.language_backend.is_source_file(abs_path, self):
                    return True

        is_dir = None if is_file is None else not is_file
        return match_path(str(relative_path), self._ignore_spec, root_path=self.project_root, is_dir=is_dir)

    def is_ignored_path(self, path: str | Path, ignore_non_source_files: bool = False, is_file: bool | None = None) -> bool:
        """
        Checks whether the given path is ignored

        :param path: the path to check, can be absolute or relative
        :param ignore_non_source_files: whether to ignore files that are not source files
            (according to the file masks determined by the project's programming language)
        :param is_file: whether the path exists and is a file, for callers that already know;
            see :meth:`_is_ignored_relative_path`. `None` determines it from the filesystem.
        """
        if os.path.isabs(path):
            try:
                relative_path = os.path.relpath(path, start=self.project_root)
            except ValueError:
                # If the path is not relative to the project root, we consider it as an absolute path outside the project
                # (which we ignore)
                log.warning(f"Path {path} is not relative to the project root {self.project_root} and was therefore ignored")
                return True
        else:
            relative_path = path

        return self._is_ignored_relative_path(str(relative_path), ignore_non_source_files=ignore_non_source_files, is_file=is_file)

    def scan_directory(
        self,
        relative_path: str = "",
        *,
        recursive: bool = False,
        skip_ignored_paths: bool = False,
        is_matching_file: Callable[[os.DirEntry], bool] | None = None,
    ) -> ScanResult:
        """
        Scans the directory at the given path, returning the directories and files it contains
        as paths relative to the project root.

        In an untrusted project, symbolic links are ignored entirely: they are neither followed nor
        contained in the result, so that a link cannot lead the scan outside of the project root.

        :param relative_path: the path of the directory to scan, relative to the project root
        :param recursive: whether to scan subdirectories recursively
        :param skip_ignored_paths: whether to skip paths that are ignored according to the project's
            ignore settings; has no effect if the given path is itself ignored
        :param is_matching_file: an optional additional filter; if given, only files for which this
            function returns True are included in the result
        :return: the directories and files found by the scan
        """
        abs_path = os.path.join(self.project_root, relative_path)
        if not self.is_path_in_project(abs_path):
            raise ValueError(f"Path {relative_path} points outside the project root ({self.project_root})")

        follow_links = self.is_trusted()

        # ignore rules can only be applied if the start path is not itself ignored
        # (if it is, we return everything below it, since the caller explicitly requested it)
        apply_ignore_rules = skip_ignored_paths and not self.is_ignored_path(abs_path)

        def is_ignored_dir(entry: os.DirEntry) -> bool:
            # links to directories are already excluded by the walk when links are not followed
            return apply_ignore_rules and self.is_ignored_path(entry.path, is_file=False)

        def is_ignored_file(entry: os.DirEntry) -> bool:
            if not follow_links and entry.is_symlink():
                return True
            if apply_ignore_rules and self.is_ignored_path(entry.path, is_file=True):
                return True
            return is_matching_file is not None and not is_matching_file(entry)

        def log_scan_error(error: OSError) -> None:
            log.debug(f"Skipping directory {error.filename} which cannot be scanned", exc_info=error)

        def relpath(e: os.DirEntry) -> str:
            try:
                return os.path.relpath(e.path, start=self.project_root)
            except ValueError:
                log.debug("Could not convert %s to project-relative path; returning absolute path", e.path)
                return e.path

        directories: list[str] = []
        files: list[str] = []
        for _root, dir_entries, file_entries in walk_dir_entries(
            abs_path, followlinks=follow_links, recursive=recursive, is_ignored_dir=is_ignored_dir, onerror=log_scan_error
        ):
            directories.extend(relpath(entry) for entry in dir_entries)
            for entry in file_entries:
                if not is_ignored_file(entry):
                    files.append(relpath(entry))

        return ScanResult(directories, files)

    def _is_symlink_escaping_project_trust_boundary(self, path: str | Path) -> bool:
        """
        Checks whether the given path escapes the project's trust boundary through a symlink.
        An untrusted project cannot contain symlinks that point outside of the project root,
        whereas it is allowed for trusted projects.

        :param path: the path to check, absolute or relative to the project root
        :return: whether the path escapes the trust boundary
        """
        if self.is_trusted():
            return False

        if not os.path.isabs(path):
            path = os.path.join(self.project_root, path)

        # resolve symlinks to determine the location the path actually refers to
        resolved_path = os.path.realpath(path)

        try:
            escapes = os.path.commonpath([self.project_root, resolved_path]) != self.project_root
        except ValueError:
            # occurs, in particular, if paths are on different drives on Windows
            escapes = True

        if escapes:
            log.debug(f"Path {path} resolves outside the project root {self.project_root} and the project is not trusted")
        return escapes

    def is_path_in_project(self, path: str | Path) -> bool:
        """
        Checks if the given (absolute or relative) path is within the project's trust boundary.

        Containment is decided based on the lexically normalized path, which catches ".." segments, and,
        for untrusted projects, the path with symlinks resolved (symlinks that point outside the project root
        are only allowed in trusted projects).
        """
        if not os.path.isabs(path):
            path = os.path.join(self.project_root, path)

        # collapse any ".." or "." segments (purely lexically)
        path = os.path.normpath(path)

        try:
            if os.path.commonpath([self.project_root, path]) != self.project_root:
                return False
        except ValueError:
            # occurs, in particular, if paths are on different drives on Windows
            return False

        return not self._is_symlink_escaping_project_trust_boundary(path)

    def relative_path_exists(self, relative_path: str, require_file: bool = False) -> bool:
        """
        Checks if the given relative path exists in the project directory.

        :param relative_path: the path to check, relative to the project root
        :param require_file: whether to return True only if the path exists and is a file
        :return: True if the path exists, False otherwise
        """
        abs_path = Path(self.project_root) / relative_path
        exists = abs_path.exists()
        if require_file:
            return exists and abs_path.is_file()
        else:
            return exists

    def validate_relative_path(self, relative_path: str, require_not_ignored: bool = False) -> None:
        """
        Validates that the given relative path is within the project directory
        (and, optionally, not ignored according to the project's ignore settings),
        raising a ValueError if the validation fails.

        :param relative_path: the path to validate, relative to the project root
        :param require_not_ignored: if True, the path must not be ignored according to the project's ignore settings
        """
        if FileProxy.is_external_path(relative_path, self):
            return

        if not self.is_path_in_project(relative_path):
            raise ValueError(f"{relative_path=} points outside the project root ({self.project_root})")

        if require_not_ignored:
            if self.is_ignored_path(relative_path):
                raise ValueError(f"Path {relative_path} is ignored")

    class ProjectFile(ToStringMixin):
        def __init__(self, dir_entry: os.DirEntry, rel_path: str):
            self.dir_entry = dir_entry
            """
            the directory entry which can be used to retrieve metadata
            """
            self.rel_path = rel_path
            """
            the path relative to the project root
            """

        @staticmethod
        def from_abs_path(abs_path: str, project: "Project") -> "Project.ProjectFile":
            rel_path = os.path.relpath(abs_path, start=project.project_root)
            dir_entry = dir_entry_from_path(abs_path)
            return Project.ProjectFile(dir_entry, rel_path)

        def _tostring_includes(self) -> list[str]:
            return ["rel_path"]

    def gather_source_files(self, relative_path: str = "", skipped_links: list[str] | None = None) -> list[ProjectFile]:
        """
        Retrieves all (non-ignored) project source files, optionally limited to the given path.
        The limitation to source files depends on the language backend and its identification of
        source files.

        :param relative_path: if provided, restrict search to this path
        :param skipped_links: a list to which the relative path of every non-ignored symbolic link to a directory is
            appended; such a link is never entered, so a link to an ancestor cannot make the walk repeat the tree
        :return: list of project files
        """
        return self.gather_project_files(relative_path=relative_path, code_files_only=True, skipped_links=skipped_links)

    def gather_project_files(
        self,
        relative_path: str = "",
        code_files_only: bool = False,
        skip_ignored_files: bool = True,
        skipped_links: list[str] | None = None,
    ) -> list[ProjectFile]:
        """
        Retrieves all (non-ignored) project files, optionally limited to the given path

        In an untrusted project, symbolic links are ignored entirely: they are neither followed nor
        contained in the result, so that a link cannot lead the discovery outside of the project root.

        :param relative_path: if provided, restrict search to this path
        :param code_files_only: whether to ignore files that are not source files.
            The identification of source files depends on the language backend.
        :param skipped_links: a list to which the relative path of every non-ignored symbolic link to a directory is
            appended; such a link is never entered, so a link to an ancestor cannot make the walk repeat the tree
        :return: list of project files
        """
        start_path = os.path.join(self.project_root, relative_path)
        if not self.is_path_in_project(start_path):
            raise ValueError(f"Path {relative_path} points outside the project root ({self.project_root})")
        if not os.path.exists(start_path):
            raise FileNotFoundError(f"Root directory {start_path} not found.")

        # in an untrusted project, links are not part of the project's file set, since they may
        # point outside of the project root
        follow_links = self.is_trusted()

        if os.path.isfile(start_path):
            if not self.is_ignored_path(start_path, ignore_non_source_files=code_files_only, is_file=True):
                return [self.ProjectFile.from_abs_path(start_path, self)]
            else:
                return []
        else:
            # we can only apply the ignore rules if the start path is not itself ignored
            # (if the root is ignored, we return all files under it, since the caller explicitly requested them)
            can_apply_ignore_rules = not self.is_ignored_path(start_path)

            if skip_ignored_files and can_apply_ignore_rules:

                def is_ignored_dir(d: os.DirEntry) -> bool:
                    try:
                        rel_path = os.path.relpath(d.path, start=self.project_root)
                    except ValueError:
                        log.warning(
                            "Ignoring directory '%s' because it appears to be outside of the project root (%s)", d.path, self.project_root
                        )
                        return True
                    return self._is_ignored_relative_path(rel_path, is_file=False)

                def is_ignored_file(rel_path: str, abs_path: str) -> bool:
                    return self._is_ignored_relative_path(rel_path, ignore_non_source_files=code_files_only, is_file=True)
            else:

                def is_ignored_dir(d: os.DirEntry) -> bool:
                    return False

                language_backend = self.language_backend

                def is_ignored_file(rel_path: str, abs_path: str) -> bool:
                    if code_files_only:
                        return not language_backend.is_source_file(abs_path, self)
                    else:
                        return False

            def is_skipped_dir(d: os.DirEntry) -> bool:
                if is_ignored_dir(d):
                    return True
                if d.is_symlink():
                    if skipped_links is not None:
                        skipped_links.append(os.path.relpath(d.path, start=self.project_root))
                    return True
                return False

            # collect non-ignored files
            result = []
            # is_skipped_dir refuses every symbolic link to a directory, reporting it, so no link is followed; the walk must
            # hand it the links, which it drops unasked when not following them
            for root, dirs, files in walk_dir_entries(start_path, followlinks=True, is_ignored_dir=is_skipped_dir):
                for file in files:
                    if not follow_links and file.is_symlink():
                        continue
                    abs_file_path = file.path
                    try:
                        try:
                            rel_file_path = os.path.relpath(abs_file_path, start=self.project_root)
                        except Exception:
                            log.warning(
                                "Ignoring file '%s' because it appears to be outside of the project root (%s)",
                                abs_file_path,
                                self.project_root,
                            )
                            continue
                        if not is_ignored_file(rel_file_path, abs_file_path):
                            result.append(self.ProjectFile(file, rel_file_path))
                    except FileNotFoundError:
                        log.warning(
                            f"File {abs_file_path} not found (possibly due it being a symlink), skipping it in request_parsed_files",
                        )

            return result

    def create_file_collection(
        self, relative_path: str, *, code_files_only: bool, skip_ignored_files: bool, skipped_links: list[str] | None = None
    ) -> FileCollection:
        """
        Creates the file collection for the given relative path.

        :param relative_path: the relative path to create the file collection for, relative to the project root
        :param code_files_only: whether to include only (non-ignored) code files
        :param skip_ignored_files: whether to skip ignored files; has no effect if `code_files_only` is True
        :param skipped_links: a list to which the relative path of every symbolic link to a directory the walk did not enter
            is appended
        :return:
        """
        if FileProxy.is_external_path(relative_path, self):
            # single external path: create appropriate proxy
            file_collection = FileCollection([FileProxy.from_project_relative_path(self, relative_path)])
        else:
            project_files = self.gather_project_files(
                relative_path=relative_path,
                code_files_only=code_files_only,
                skip_ignored_files=skip_ignored_files,
                skipped_links=skipped_links,
            )
            file_collection = FileCollection.from_project_files(project_files, self)

        return file_collection

    def search_project_files_for_pattern(
        self,
        pattern: str,
        relative_path: str = "",
        context_lines_before: int = 0,
        context_lines_after: int = 0,
        paths_include_glob: str | None = None,
        paths_exclude_glob: str | None = None,
        multiline: bool = True,
        code_files_only: bool = True,
        skip_ignored_files: bool = True,
        skipped_links: list[str] | None = None,
    ) -> list[MatchedConsecutiveLines]:
        """
        Search for a pattern across all (non-ignored) source files

        :param pattern: regular expression pattern to search for, either as a compiled Pattern or string
        :param relative_path: the relative path to search in, relative to the project root; if empty, search in the entire project
        :param context_lines_before: number of lines of context to include before each match
        :param context_lines_after: number of lines of context to include after each match
        :param paths_include_glob: glob pattern to filter which files to include in the search
        :param paths_exclude_glob: glob pattern to filter which files to exclude from the search. Takes precedence over paths_include_glob.
        :param multiline: whether to compile the regex with the DOTALL flag (`.` matches newlines).
        :param code_files_only: whether to include only (non-ignored) code files
        :param skip_ignored_files: whether to skip ignored files; has no effect if `code_files_only` is True
        :param skipped_links: a list to which the relative path of every symbolic link to a directory the search did not
            enter is appended
        :return: list of matches
        """
        file_collection = self.create_file_collection(
            relative_path, code_files_only=code_files_only, skip_ignored_files=skip_ignored_files, skipped_links=skipped_links
        )
        return search_files(
            file_collection,
            pattern,
            context_lines_before=context_lines_before,
            context_lines_after=context_lines_after,
            paths_include_glob=paths_include_glob,
            paths_exclude_glob=paths_exclude_glob,
            multiline=multiline,
        )

    def retrieve_content_around_line(
        self, relative_file_path: str, line: int, context_lines_before: int = 0, context_lines_after: int = 0
    ) -> MatchedConsecutiveLines:
        """
        Retrieve the content of the given file around the given line.

        :param relative_file_path: The relative path of the file to retrieve the content from
        :param line: The line number to retrieve the content around
        :param context_lines_before: The number of lines to retrieve before the given line
        :param context_lines_after: The number of lines to retrieve after the given line

        :return MatchedConsecutiveLines: A container with the desired lines.
        """
        file_contents = self.read_file(relative_file_path)
        return MatchedConsecutiveLines.from_file_contents(
            file_contents,
            line=line,
            context_lines_before=context_lines_before,
            context_lines_after=context_lines_after,
            source_file_path=relative_file_path,
        )

    def verify_language_servers_configured(self) -> None:
        """
        Verifies that the project is configured for at least one language server, unless its tree contains no recognised
        source file (as determined by :func:`compute_language_server_support_composition` for its default languages).

        :raises UnconfiguredLanguageServersError: if the project is configured for no language server while its tree
            contains recognised source files
        """
        self.project_config.await_asynchronous_completion()
        if self.project_config.language_servers:
            return

        # the languages of the recognised source files, the most frequent first
        composition = compute_language_server_support_composition(self.project_root)
        if not composition:
            return
        detected_keys = [ls_id.get_key() for ls_id, _ in sorted(composition.items(), key=lambda item: item[1], reverse=True)]

        project_yml_path = self.serena_config.get_project_yml_location(self.project_root)
        raise UnconfiguredLanguageServersError(
            f"Cannot activate project '{self.project_name}': it is configured for no language server "
            f"(language_servers: [], legacy key: languages), but its tree contains source files of: {', '.join(detected_keys)}. "
            f"Every symbolic tool would fail for this project. Set the languages in {project_yml_path}, "
            f"e.g. language_servers: [{', '.join(detected_keys)}], and activate the project again."
        )

    def create_language_server_manager(self, force_recreate: bool = False) -> LanguageServerManager:
        """
        Returns the project's language server manager, creating it lazily on first call.

        By default this is idempotent: if a manager has already been built for this project,
        that manager is returned without disruption. Multiple MCP sessions in the same daemon
        may concurrently activate the same project, and a destructive stop+recreate cycle in
        one session would otherwise surface to other sessions as "language server manager
        could not be constructed" during the brief window in which
        ``self.language_server_manager`` is ``None``.

        The destructive recreate semantic is preserved for explicit reset paths
        (:meth:`SerenaAgent.reset_language_server_manager`, :meth:`SerenaAgent.add_language`,
        :meth:`SerenaAgent.remove_language`, :class:`RestartLanguageServerTool`) via
        ``force_recreate=True``. Even on the forced path, the new manager is built first and
        the previous one is torn down only after the swap, so concurrent readers always
        observe a healthy manager (either the previous one or the new one), never ``None``.

        On every exit from the construction body — success or failure — this method sets
        :attr:`_lsm_ready_event` so read-path callers blocked in
        :meth:`get_language_server_manager_or_raise` wake up and re-check the manager slot.

        :param force_recreate: when True, replace any existing manager with a freshly built
            one. Default False (idempotent get-or-create).
        :return: the language server manager, also stored in ``self.language_server_manager``.
        :raises SerialExecutor.Ended: if the project has been shut down.
        """
        # an instance replacing another of the same root starts no language servers while that one still runs its own; the
        # wait comes before the serialised work, so it never blocks a release of this instance
        self.wait_for_replaced_project()

        # the creation, serialised with every other creation and release so two activations cannot race through the
        # create path and leak managers
        created: Future[LanguageServerManager] = Future()
        self.post_language_server_manager_work(
            lambda: self.begin_language_server_manager_creation(created, force_recreate), on_ended=created.set_exception
        )
        return created.result()

    def begin_language_server_manager_creation(self, created: "Future[LanguageServerManager]", force_recreate: bool = False) -> None:
        """
        Begins the get-or-create of :meth:`create_language_server_manager` without waiting for it; must run as work on
        the project's language server manager (see :meth:`post_language_server_manager_work`). The new manager is built,
        and its servers started, on a thread of its own; the work submitted after this piece is held back until the new
        manager is in place and the one it replaces has stopped, so the project's owner thread waits on neither.

        :param created: set to the manager, or to the failure to build it, once the creation has ended
        :param force_recreate: when True, replace any existing manager with a freshly built one
        """
        # idempotent get-or-create: a non-None manager satisfies the same contract as
        # :meth:`get_language_server_manager_or_raise` (the read path), so return early
        if self.language_server_manager is not None and not force_recreate:
            created.set_result(self.language_server_manager)
            return
        self._language_server_manager_init_error = None
        self._language_server_manager_work.hold_while(
            f"CreateLanguageServerManager[{self.project_name}]",
            self._build_language_server_manager,
            lambda new_manager, error: self._install_built_language_server_manager(created, new_manager, error),
        )

    def _install_built_language_server_manager(
        self, created: "Future[LanguageServerManager]", new_manager: LanguageServerManager | None, error: BaseException | None
    ) -> None:
        """
        Puts a newly built manager (None if building it failed with ``error``) in place of the project's, then stops the
        one it replaced; or fails ``created`` if none was built. Runs as work on the project's language server manager.
        """
        if new_manager is None:
            self._fail_language_server_manager_creation(created, error)
            return

        # atomic swap then post-swap teardown of the previous manager (if any), so the slot goes from old to new, never None
        previous_manager = self.language_server_manager
        self.language_server_manager = new_manager
        self._language_servers_stopped.clear()
        self._lsm_ready_event.set()
        if previous_manager is None:
            created.set_result(new_manager)
            return
        log.info("Stopping previous language server manager (post-swap) ...")
        end = functools.partial(self._end_language_server_manager_creation, created, new_manager)
        self._language_server_manager_work.hold_while(
            f"StopLanguageServerManager[{self.project_name}]", previous_manager.close, lambda result, stop_error: end(stop_error)
        )

    def _ls_timeout(self) -> float | None:
        """
        :return: the timeout of a single language server call, shorter than the tool timeout, or None for no timeout
        :raises ValueError: if the tool timeout is shorter than 10 seconds
        """
        tool_timeout = self.serena_config.tool_timeout
        if tool_timeout is None or tool_timeout < 0:
            return None
        if tool_timeout < 10:
            raise ValueError(f"Tool timeout must be at least 10 seconds, but is {tool_timeout} seconds")
        return tool_timeout - 5

    def _ls_specific_settings(self, is_trusted: bool) -> dict:
        """
        :param is_trusted: whether the project is trusted
        :return: the global language-server-specific settings, merged with the project's if the project is trusted
        """
        if not self.project_config.ls_specific_settings:
            return dict(self.serena_config.ls_specific_settings)
        if is_trusted:
            return merge_ls_specific_settings(self.serena_config.ls_specific_settings, self.project_config.ls_specific_settings)
        log.warning(
            f"Project path {self.project_root} is not trusted, ignoring LS-specific settings from project configuration. "
            "To trust the project, modify the trusted path patterns in the global configuration."
        )
        return dict(self.serena_config.ls_specific_settings)

    def _build_language_server_manager(self) -> LanguageServerManager:
        """
        :return: a new language server manager for the project, its servers started; the project does not hold it yet
        """
        # ensure that the project configuration, particularly the list of languages is complete,
        # despite asynchronous first-time project configuration generation (which may not have completed yet)
        self.project_config.await_asynchronous_completion()
        ls_timeout = self._ls_timeout()

        log.info(f"Creating language server manager for {self.project_root}")
        is_trusted = self.is_trusted()
        ls_specific_settings = self._ls_specific_settings(is_trusted)
        factory = LanguageServerFactory(
            project_root=self.project_root,
            project_config=self.project_config,
            project_data_path=self._serena_data_folder,
            encoding=self.project_config.encoding,
            ignored_patterns=self._ignored_patterns,
            ls_timeout=ls_timeout,
            ls_specific_settings=ls_specific_settings,
            trace_lsp_communication=self.serena_config.trace_lsp_communication,
            is_project_trusted=is_trusted,
        )
        return LanguageServerManager.from_languages(self.project_config.language_servers, factory, self)

    def _fail_language_server_manager_creation(self, created: "Future[LanguageServerManager]", error: BaseException | None) -> None:
        """
        Records the failure to build a language server manager and wakes the read-path waiters, which re-check the
        manager slot; runs on the project's owner thread.

        :param created: set to the failure
        :param error: the failure
        """
        assert error is not None
        if isinstance(error, Exception):
            self._language_server_manager_init_error = error
        self._lsm_ready_event.set()
        created.set_exception(error)

    @staticmethod
    def _end_language_server_manager_creation(
        created: "Future[LanguageServerManager]", new_manager: LanguageServerManager, stop_error: BaseException | None
    ) -> None:
        """
        Ends a creation that replaced a previous manager, once the previous manager's servers have stopped.

        :param created: set to the new manager
        :param new_manager: the new manager, in place
        :param stop_error: what the stop of the previous manager raised, or None; it is logged, not raised
        """
        if stop_error is not None:
            log.warning(f"Error stopping previous language server manager: {stop_error}", exc_info=stop_error)
        created.set_result(new_manager)

    def serialize_language_server_manager_work(self, work: Callable[[], T]) -> T:
        """
        Runs work on the creation and release of this project's language server manager one piece at a time, in
        submission order, on the project's owner thread. Work submitted from within such work runs at once.

        :param work: the work to run
        :return: the value the work returned
        :raises BaseException: whatever the work raised
        """
        return self._language_server_manager_work.run(work)

    def post_language_server_manager_work(
        self, work: Callable[[], None], on_ended: Callable[[SerialExecutor.Ended], None] | None = None
    ) -> None:
        """
        Queues work on the creation and release of this project's language server manager to run on the project's owner
        thread after every piece submitted before it, and returns without waiting for it; an exception it raises is
        logged.

        :param work: the work to run
        :param on_ended: called with the failure instead of the work, when the work is not run because the project's owner
            thread has ended
        """
        self._language_server_manager_work.post(work, on_ended)

    def hold_language_server_manager_work_while(
        self, name: str, phase: Callable[[], T], then: Callable[[T | None, BaseException | None], None]
    ) -> None:
        """
        Runs a phase of the work on this project's language server manager now running, such as the stop of its servers,
        on a thread of its own, and holds back the work submitted after it until the phase has ended (see
        :meth:`SerialExecutor.hold_while`); must be called by such work.

        :param name: the name of the phase's thread
        :param phase: the phase
        :param then: run on the project's owner thread once the phase has ended, with what it returned and None, or with
            None and what it raised
        """
        self._language_server_manager_work.hold_while(name, phase, then)

    def detach_language_server_manager(self) -> LanguageServerManager | None:
        """
        Removes this project's language server manager without stopping it, so that the caller can stop it, and
        re-arms the readiness signal first, so that a reader arriving after the removal waits for a new manager
        rather than failing on the absent one.

        :return: the removed manager, or None if the project had none
        """
        self._lsm_ready_event.clear()
        manager = self.language_server_manager
        self.language_server_manager = None
        return manager

    def wait_for_replaced_project(self) -> None:
        """
        Waits until the language servers of the instance this instance replaces (see :attr:`replaced_project`) have
        stopped, if it replaces one, and then forgets that instance. An instance replaced before it started language servers
        of its own still waits for the one it replaces, so the wait follows that chain until it reaches an instance whose
        servers have stopped and which waits for none. Called before work is submitted to
        :meth:`serialize_language_server_manager_work`, so the wait never blocks a release of this instance's language
        servers.
        """
        replaced_project = self._replaced_project
        if replaced_project is not None:
            log.info(f"Waiting for the language servers of the replaced instance of {self.project_root} to stop ...")

            # the replaced instances, back to the last one that started language servers; each stops its own, and one
            # still waiting for the instance it replaces never started any. Each is dropped once its servers have
            # stopped, and its owner of language server manager work ends with it
            while replaced_project is not None:
                replaced_project._language_servers_stopped.wait()
                replaced_project._language_server_manager_work.retire()
                replaced_project = replaced_project._replaced_project

            self._replaced_project = None

    def mark_language_servers_stopped(self) -> None:
        """
        Records that this instance's language servers have been stopped because nothing holds it any longer, which lets
        an instance replacing it start its own (see :attr:`replaced_project`).
        """
        self._language_servers_stopped.set()

    @property
    def replaced_project(self) -> Optional["Project"]:
        """
        :return: the instance of the same root that this instance replaces after a change to the project configuration,
            until that instance's language servers have stopped and this instance has waited for them to;
            None otherwise
        """
        return self._replaced_project

    @property
    def holders_owner(self) -> SerialExecutor:
        """
        :return: the owner thread of what holds the instances of this project's registration, which the registration
            owns: one for every instance of the registered root, another once the root is registered anew. Work on it
            waits on no session's owner.
        :raises UnregisteredProjectInstanceError: for an instance of no registration, which nothing may hold
        """
        return self.ownership.owner

    def attach_registration(self, registration: "RegisteredProject") -> None:
        """
        Makes an instance built before its registration belong to that registration; an instance that belongs to one
        already keeps it.

        :param registration: the registration built from this instance
        """
        if self._registration is None:
            self._registration = registration

    @property
    def holds(self) -> "ProjectHolds":
        """
        :return: the holds on the instances of this project's registration, counted per instance; changed on
            :attr:`holders_owner`
        :raises UnregisteredProjectInstanceError: for an instance of no registration, which nothing may hold
        """
        return self.ownership.holds

    @property
    def ownership(self) -> "RegistrationOwnership":
        """
        :return: the owner of this project's registration together with the holds on its instances, which every holder of
            this instance takes and releases on: the registration's pair, or, for an instance its registration left held as
            it was registered anew, the pair kept then (see :meth:`keep_ownership`)
        :raises UnregisteredProjectInstanceError: for an instance of no registration, which nothing may hold
        """
        ownership = self._kept_ownership
        if ownership is None and self._registration is not None:
            ownership = self._registration.ownership
        if ownership is None:
            raise UnregisteredProjectInstanceError(f"Project instance {self.project_root} belongs to no registration; nothing may hold it")
        return ownership

    def keep_ownership(self, ownership: "RegistrationOwnership") -> None:
        """
        Binds this instance for good to the owner and holds of its removed registration, which its holders took, as the
        registration is registered anew with a new pair and a new instance; so no instance is held under two pairs
        (decision://serena/lock_removal/reregistration_held_replaces_slot). Applied on that pair's owner.

        :param ownership: the removed registration's owner and holds
        """
        self._kept_ownership = ownership

    def get_language_server_manager_status(self) -> str:
        """
        :return: a status string describing the state of the language server manager; if its initialisation resulted in an
            error, the error message is included in the status string
        """
        if self.language_server_manager is None:
            if self._language_server_manager_init_error is not None:
                return f"error ({self._language_server_manager_init_error})"
            else:
                return "not initialized"
        else:
            return "ready"

    def get_unavailable_languages(self) -> dict[LanguageServerIdLike, BaseException]:
        """
        :return: the configured languages whose servers are not running, each mapped to the exception that keeps it
            from running: the failure of its own (re)start, or else the failure to construct the language server manager
        """
        manager = self.language_server_manager
        unavailable = manager.get_unavailable_languages() if manager is not None else {}

        # languages left without a server by a failed manager construction
        init_error = self._language_server_manager_init_error
        if init_error is not None:
            active = manager.get_active_language_server_ids() if manager is not None else []
            for language in self.project_config.language_servers:
                if language not in active and language not in unavailable:
                    unavailable[language] = init_error

        return unavailable

    def get_language_server_manager_or_raise(self) -> LanguageServerManager:
        # block on the in-flight construction signalled by :meth:`create_language_server_manager`.
        # The ready event is set in that method's ``finally`` so we wake regardless of success
        # or failure; the post-wait check below then either returns the now-ready manager or
        # raises with the captured init error. Bounding the wait by ``tool_timeout`` ensures a
        # genuinely stuck construction surfaces as the caller's normal tool timeout rather than
        # an indefinite block; a ``None`` / negative ``tool_timeout`` means "wait indefinitely",
        # matching the same convention used inside :meth:`create_language_server_manager`.
        if self.language_server_manager is None:
            tool_timeout = self.serena_config.tool_timeout
            wait_timeout = None if (tool_timeout is None or tool_timeout < 0) else tool_timeout
            self._lsm_ready_event.wait(timeout=wait_timeout)

        # this error path fires only when the entire manager could not be constructed, which is distinct from
        # the (now expected) case where the manager came up with partial coverage. Per-language startup failures
        # no longer surface here: the manager is still constructed with the healthy languages, and calls into
        # the manager for an unavailable language raise a :class:`LanguageUnavailableError` at the call site.
        # Reaching this branch means construction itself raised, typically a project-wide configuration problem.
        if self.language_server_manager is None:
            msg = TextBuilder(
                "The language server manager could not be constructed at all, indicating a project-wide "
                "initialisation problem (as opposed to a single language failing to start, which is handled "
                "by the manager itself)."
            )
            if self._language_server_manager_init_error is not None:
                msg.with_text(str(self._language_server_manager_init_error))
            if self._agent is not None:
                msg.with_text("For details, please check the logs. " + self._agent.get_log_inspection_instructions())
            msg.with_text(
                "IMPORTANT: Stop, do not attempt workarounds. Inform the user and wait for further instructions before you continue!"
            )
            raise Exception(msg.build())
        return self.language_server_manager

    def add_language_server(self, ls_id: LanguageServerIdLike) -> None:
        """
        Adds a new language server to the project configuration, starting the corresponding
        server instance if the LS manager is active.
        The project configuration is saved to disk after adding the language.

        :param ls_id: the language server to add
        """
        if ls_id in self.project_config.language_servers:
            log.info(f"Language server {ls_id.get_key()} is already present in the project configuration.")
            return

        # start the language server (if the LS manager is active)
        if self.language_server_manager is None:
            log.info("Language server manager is not active; skipping language server startup for the new language.")
        else:
            log.info("Adding and starting the language server '%s' ...", ls_id.get_key())
            self.language_server_manager.add_language_server(ls_id)

        # update the project configuration
        self.project_config.language_servers.append(ls_id)
        self.save_config()

    def remove_language_server(self, ls_id: LanguageServerIdLike) -> None:
        """
        Removes a language server from the project configuration, stopping the corresponding
        server instance if the LS manager is active.
        The project configuration is saved to disk after removing the language.

        :param ls_id: the language server to remove
        """
        if ls_id not in self.project_config.language_servers:
            log.info(f"Language {ls_id.get_key()} is not present in the project configuration.")
            return
        # update the project configuration
        self.project_config.language_servers.remove(ls_id)
        self.save_config()

        # stop the language server (if the LS manager is active)
        if self.language_server_manager is None:
            log.info("Language server manager is not active; skipping language server shutdown for the removed language.")
        else:
            log.info("Removing and stopping the language server for language %s ...", ls_id.get_key())
            self.language_server_manager.remove_language_server(ls_id)

    def ls_sync_file_system_changes(self) -> int:
        """
        Synchronizes file system changes with the project's associated language server(s), if applicable
        """
        if self.language_server_manager:
            return self.language_server_manager.sync_file_system_changes()
        return 0

    def shutdown(self, timeout: float = 2.0) -> None:
        """
        Shuts down the project, calling the language backend-specific shutdown of the active project.

        :param timeout: the timeout, in seconds
        """
        # trigger additional backend-specific shutdown
        self.language_backend.shutdown_active_project(self, timeout=timeout)

        # the owner of the language server manager work ends, and the manager closes, as one piece of work on that owner:
        # a creation submitted before it has put its manager in place, which this piece closes, and work submitted after it
        # is refused
        def close_and_retire() -> None:
            self._language_server_manager_work.retire()
            if self.language_server_manager is not None:
                self.language_server_manager.close(save_cache=True, timeout=timeout)
                self.language_server_manager = None

        try:
            self.serialize_language_server_manager_work(close_and_retire)
        except SerialExecutor.Ended:
            pass

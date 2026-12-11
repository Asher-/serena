"""
The Serena Model Context Protocol (MCP) Server
"""
# SPDX-License-Identifier: GPL-3.0-or-later

import dataclasses
import functools
import hashlib
import itertools
import os
import re
import shutil
import stat
import threading
import time
from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
from concurrent import futures
from concurrent.futures import Future
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Optional, Self, TypeVar
from uuid import uuid4

from ruamel.yaml.comments import CommentedMap
from sensai.util import logging
from sensai.util.logging import LogTime
from sensai.util.string import ToStringMixin

from serena.constants import (
    DEFAULT_SOURCE_FILE_ENCODING,
    FILE_TIMESTAMP_GRANULARITY_NS,
    PROJECT_LOCAL_TEMPLATE_FILE,
    PROJECT_TEMPLATE_FILE,
    REPO_ROOT,
    SERENA_CONFIG_TEMPLATE_FILE,
    SERENA_MANAGED_DIR_NAME,
)
from serena.util.inspection import compute_language_server_support_composition
from serena.util.text_utils import GlobMatcher
from serena.util.yaml import YamlCommentNormalisation, load_yaml, save_yaml, transfer_yaml_comments
from solidlsp.ls_config import LanguageServerIdLike, LanguageServerRegistry
from solidlsp.util.elected_slot import ElectedSlot
from solidlsp.util.serial_executor import IdleEndingExecutor, SerialExecutor

from ..analytics import RegisteredTokenCountEstimator
from ..language_backend import BuiltinLanguageBackend, LanguageBackend, LanguageBackendRegistry
from ..util.dataclass import get_dataclass_default
from .config_records import ProjectRegistrations, SavedSetting, SavedSettings
from .serena_paths import SerenaPaths

if TYPE_CHECKING:
    from ..project import Project

log = logging.getLogger(__name__)
T = TypeVar("T")

DEFAULT_TOOL_TIMEOUT: float = 240
DictType = dict | CommentedMap
TDict = TypeVar("TDict", bound=DictType)


@dataclass
class ToolInclusionDefinition:
    """
    Defines which tools to include/exclude in Serena's operation.
    This can mean either
      * defining exclusions/inclusions to apply to an existing set of tools [incremental mode], or
      * defining a fixed set of tools to use [fixed mode].
    """

    excluded_tools: Sequence[str] = ()
    """
    the names of tools (or markers) to exclude from use [incremental mode]
    """
    included_optional_tools: Sequence[str] = ()
    """
    the names of (optional/disabled) tools (or markers) to include [incremental mode]
    """
    fixed_tools: Sequence[str] = ()
    """
    the names of tools to use as a fixed set of tools [fixed mode]
    """

    def is_fixed_tool_set(self) -> bool:
        num_fixed = len(self.fixed_tools)
        num_incremental = len(self.excluded_tools) + len(self.included_optional_tools)
        if num_fixed > 0 and num_incremental > 0:
            raise ValueError("Cannot use both fixed_tools and excluded_tools/included_optional_tools at the same time.")
        return num_fixed > 0


@dataclass
class NamedToolInclusionDefinition(ToolInclusionDefinition):
    name: str | None = None

    def __str__(self) -> str:
        return f"ToolInclusionDefinition[{self.name}]"


@dataclass
class ApiInclusionDefinition:
    """
    Defines which APIs to include/exclude in Serena's operation.
    A single API inclusion/exclusion can either be a full facade (facade name, which encompasses all of its methods, e.g. "lsp")
    or a method of a facade (facade name + method name, e.g. "lsp.find_symbol").
    Exclusions can additionally define `marker:editing` to exclude functions capable of modifying the project.
    """

    MARKER_EDITING = "marker:editing"

    included_apis: Sequence[str] = ()
    excluded_apis: Sequence[str] = ()


@dataclass
class NamedApiInclusionDefinition(ApiInclusionDefinition):
    name: str | None = None

    def __str__(self) -> str:
        return f"ApiInclusionDefinition[{self.name}]"


@dataclass
class ModeSelectionDefinition:
    default_modes: Sequence[str] | None = None


@dataclass
class ModeSelectionDefinitionWithBaseModes(ModeSelectionDefinition):
    base_modes: Sequence[str] | None = ("interactive", "editing")
    """
    the base modes to use, which are always guaranteed to be included
    """


@dataclass
class ModeSelectionDefinitionWithAddedModes(ModeSelectionDefinition):
    added_modes: Sequence[str] | None = None


class AgentInterface(Enum):
    """
    The interface through which the agent (LLM) accesses Serena's functionality.
    """

    TOOLS = "tools"
    """
    The classic tool interface: each operation is a separate tool, and the set of tools is configurable
    (via tool inclusions/exclusions in the configuration, context, modes and project).
    """
    REPL = "REPL"
    """
    The REPL interface: operations are accessed programmatically via the serena_repl tool, which executes Python code.
    The set of tools is fixed (the REPL tool and the tools required for session management) and tool inclusions/exclusions
    do not apply; the operations available in the REPL are configured via API inclusions/exclusions instead.
    """

    @staticmethod
    def from_str(interface_str: str) -> "AgentInterface":
        for interface in AgentInterface:
            if interface.value.lower() == interface_str.lower():
                return interface
        raise ValueError(f"Unknown agent interface '{interface_str}': valid values are {[i.value for i in AgentInterface]}")

    def is_tools(self) -> bool:
        return self == AgentInterface.TOOLS

    def is_repl(self) -> bool:
        return self == AgentInterface.REPL


class LineEnding(Enum):
    """Line ending convention for file writes."""

    LF = "lf"
    CRLF = "crlf"
    NATIVE = "native"

    @property
    def newline_str(self) -> str | None:
        """The newline parameter value for :func:`open` and :meth:`Path.write_text`.

        Returns ``None`` for native mode (platform default).
        """
        if self is LineEnding.LF:
            return "\n"
        elif self is LineEnding.CRLF:
            return "\r\n"
        return None

    @classmethod
    def from_str(cls, value: str) -> "LineEnding":
        """Parse a string value into a :class:`LineEnding`."""
        try:
            return cls(value.lower())
        except ValueError as e:
            valid = [le.value for le in cls]
            raise ValueError(f"Invalid line_ending: {value!r}. Valid values are: {valid}") from e


@dataclass
class SharedConfig(ToolInclusionDefinition, ApiInclusionDefinition, ToStringMixin):
    """Shared between SerenaConfig and ProjectConfig, the latter used to override values in the form
    (same as in ModeSelectionDefinition).
    The defaults here shall be none and should be set to the global default values in SerenaConfig.
    """

    symbol_info_budget: float | None = None
    language_backend: LanguageBackend | None = None
    agent_interface: AgentInterface | None = None
    line_ending: LineEnding | None = None
    read_only_memory_patterns: list[str] = field(default_factory=list)
    ignored_memory_patterns: list[str] = field(default_factory=list)
    ls_specific_settings: dict = field(default_factory=dict)
    """Advanced configuration option allowing to configure language server implementation specific options, see SolidLSPSettings for more info."""


class SerenaConfigError(Exception):
    pass


DEFAULT_PROJECT_SERENA_FOLDER_LOCATION = "$projectDir/" + SERENA_MANAGED_DIR_NAME
"""
The default template for the project Serena folder location.
Uses $projectDir and $projectFolderName as placeholders.
"""


class _ProjectFileOwners:
    """
    The owners of the projects' configuration files: one :class:`IdleEndingExecutor` per resolved project.yml path,
    elected by one setdefault and kept for the life of the process (decision://serena/lock_removal/r2_b_k_permanent_owner_maps),
    which applies the writes of that project's files one at a time in the order of submission, so that no write falls
    between the read and the write of another. The writes of different projects never wait on each other, and an owner
    with no write to apply holds no thread. A process forked from this one gets owners of its own (see :meth:`_renew`),
    since it holds none of this process's threads.
    """

    _owners: dict[str, IdleEndingExecutor]

    @classmethod
    def run(cls, project_yml_path: str, action: Callable[[], T]) -> T:
        """
        Applies a change to a project's configuration files on the owner of its project.yml, waiting for it to end.

        :param project_yml_path: the path of the project's project.yml
        :param action: the change
        :return: the change's result
        """
        key = str(Path(project_yml_path).resolve())
        owner = cls._owners.get(key)
        if owner is None:
            owner = cls._owners.setdefault(key, IdleEndingExecutor(f"serena-project-config[{key}]"))
        # a named run exception (decision://serena/lock_removal/registry_posts_ba934_user_ruled, Q3-a): the caller reads
        # the files back once the change returns, so the change is applied before it does
        return owner.run(action)

    @classmethod
    def _renew(cls) -> None:
        cls._owners = {}


class _ProjectRootOwners:
    """
    The owners of the changes of the projects' roots in every :class:`ProjectRegistry`: one :class:`IdleEndingExecutor` per
    resolved root path, elected by one setdefault and kept for the life of the process
    (decision://serena/lock_removal/registry_root_owners_process_wide_coordinator_ruled), so that the changes of one root
    apply one at a time in the order of submission whichever registry they change. The changes of different roots never
    wait on each other, and an owner with no change to apply holds no thread. A process forked from this one gets owners of
    its own (see :meth:`_renew`), since it holds none of this process's threads.
    """

    _owners: dict[str, IdleEndingExecutor]

    @classmethod
    def of(cls, root: str) -> IdleEndingExecutor:
        """
        :param root: a resolved project root path
        :return: the owner of the root's changes
        """
        owner = cls._owners.get(root)
        if owner is None:
            owner = cls._owners.setdefault(root, IdleEndingExecutor(f"serena-project-root[{root}]"))
        return owner

    @classmethod
    def _renew(cls) -> None:
        cls._owners = {}


def _renew_config_owners() -> None:
    _ProjectFileOwners._renew()
    _ProjectRootOwners._renew()


_renew_config_owners()
if hasattr(os, "register_at_fork"):
    # a forked child holds no owner thread, so it starts owners of its own
    os.register_at_fork(after_in_child=_renew_config_owners)


class ProjectConfigAutoGenerationMode(Enum):
    NONE = "none"
    """
    no auto-generation
    """
    SYNCHRONOUS = "sync"
    """
    synchronous auto-generation, i.e. the configuration is fully generated before returning from the function call
    """

    def is_autogen_enabled(self):
        return self != ProjectConfigAutoGenerationMode.NONE


@dataclass(kw_only=True)
class ProjectConfig(SharedConfig, ModeSelectionDefinitionWithAddedModes):
    project_name: str
    language_servers: list[LanguageServerIdLike]
    ignored_paths: list[str] = field(default_factory=list)
    ls_workspace_folders: list[str] = field(default_factory=lambda: ["."])
    ls_additional_workspace_folders: list[str] = field(default_factory=list)
    read_only: bool = False
    ignore_all_files_in_gitignore: bool = True
    initial_prompt: str = ""
    encoding: str = DEFAULT_SOURCE_FILE_ENCODING
    activation_command: str | None = None
    activation_command_timeout: float = 180.0

    # internal fields which are not mapped to/from the configuration file (must start with "_")
    _local_override_keys: list[str] = field(default_factory=list)
    _legacy_migration: Callable[[str], None] | None = field(default=None, compare=False, repr=False)
    """
    for a configuration read from a legacy project configuration file, the migration of that file, which the first save
    performs, given the path the save writes to; None otherwise
    """

    # class-level members
    SERENA_PROJECT_FILE = "project.yml"
    SERENA_LOCAL_PROJECT_FILE = "project.local.yml"
    LANGUAGE_DETECTION_PENDING_FILE = "language-detection.pending"
    """the marker beside project.yml of a detection of the project's languages that has not yet written them"""
    _detections: ClassVar[dict[str, threading.Thread]] = {}
    """the running detection of each project's languages, by the project's resolved root"""
    FIELDS_WITHOUT_DEFAULTS = {"project_name", "language_servers"}
    RENAMED_FIELDS = {"additional_workspace_folders": "ls_additional_workspace_folders", "languages": "language_servers"}
    YAML_COMMENT_NORMALISATION = YamlCommentNormalisation.LEADING
    """
    the comment normalisation strategy to use when loading/saving project configuration files.
    The template file must match this configuration (i.e. it must use leading comments if this is set to LEADING).
    """

    def _tostring_includes(self) -> list[str]:
        return ["project_name"]

    @classmethod
    def autogenerate(
        cls,
        project_root: str | Path,
        serena_config: "SerenaConfig",
        project_name: str | None = None,
        languages: list[LanguageServerIdLike] | None = None,
        save_to_disk: bool = True,
    ) -> Self:
        """
        :param project_root: the path to the project root
        :param serena_config: the global Serena configuration
        :param project_name: the project's name; if None, the name of the directory containing the project
        :param languages: the project's languages; if None, its main checkout's, else none, a saved project's detected after
        :param save_to_disk: whether to save the project configuration to disk
        """
        if not (project_root := Path(project_root).resolve()).exists():
            raise FileNotFoundError(f"Project root not found: {project_root}")
        with LogTime("Project configuration auto-generation", logger=log):
            config_with_comments = cls._new_config_dict(project_root, serena_config, project_name, languages)
            project_yml_path = serena_config.get_project_yml_location(str(project_root))
            if save_to_disk:
                cls._save_new_project_files(project_yml_path, config_with_comments)
            return cls._from_dict(config_with_comments, local_override_keys=[])

    @classmethod
    def _new_config_dict(
        cls, project_root: Path, serena_config: "SerenaConfig", project_name: str | None, languages: list[LanguageServerIdLike] | None
    ) -> CommentedMap:
        """
        :param project_root: the resolved root of the project being configured
        :param serena_config: the global Serena configuration
        :param project_name: the project's name; if None, the name of ``project_root``
        :param languages: the project's languages; if None, those of its main checkout (:meth:`_languages_of_main_checkout`)
        :return: the project template, with the project's name and languages filled in
        """
        log.info("Project root: %s", project_root)
        if languages is None:
            # the languages a checkout of the same repository is registered with; the tree itself is never scanned
            languages_to_use = cls._languages_of_main_checkout(project_root, serena_config)
        else:
            languages_to_use = [lang.get_key() for lang in languages]
        config_with_comments, _ = cls._load_yaml_dict(PROJECT_TEMPLATE_FILE)
        config_with_comments["project_name"] = project_name or project_root.name
        config_with_comments["language_servers"] = languages_to_use
        return config_with_comments

    @classmethod
    def _save_new_project_files(cls, project_yml_path: str, config_with_comments: CommentedMap) -> None:
        """
        Writes a new project's configuration file and, beside it, the local project file copied from its template. A
        configuration naming no language is written with :attr:`LANGUAGE_DETECTION_PENDING_FILE` beside it.

        :param project_yml_path: the path of the project's configuration file
        :param config_with_comments: the project's configuration
        """
        log.info("Saving project configuration to %s", project_yml_path)
        if not config_with_comments["language_servers"]:
            Path(project_yml_path).parent.mkdir(parents=True, exist_ok=True)
            Path(project_yml_path).with_name(cls.LANGUAGE_DETECTION_PENDING_FILE).touch()
        _ProjectFileOwners.run(project_yml_path, lambda: save_yaml(project_yml_path, config_with_comments))
        project_local_yml_path = os.path.join(os.path.dirname(project_yml_path), cls.SERENA_LOCAL_PROJECT_FILE)
        shutil.copy(PROJECT_LOCAL_TEMPLATE_FILE, project_local_yml_path)

    @classmethod
    def _resume_pending_detection(cls, project_root: str | Path, yaml_path: str, serena_config: "SerenaConfig") -> None:
        """
        Starts, on the thread ``language-detection``, the detection of the languages of a project whose configuration file
        has :attr:`LANGUAGE_DETECTION_PENDING_FILE` beside it, as one a process ended before finishing leaves, unless a
        detection of that project runs already.

        :param project_root: the root of the project
        :param yaml_path: the path of the project's configuration file
        :param serena_config: the global Serena configuration
        """
        if Path(yaml_path).with_name(cls.LANGUAGE_DETECTION_PENDING_FILE).exists():
            thread = threading.Thread(
                target=cls._detect_languages_in_background,
                args=(Path(project_root).resolve(), yaml_path, serena_config),
                name="language-detection",
                daemon=False,
            )
            # one detection per project at a time, elected by the root's entry in _detections
            if cls._detections.setdefault(str(Path(project_root).resolve()), thread) is thread:
                thread.start()

    @classmethod
    def _detect_languages_in_background(cls, project_root: Path, project_yml_path: str, serena_config: "SerenaConfig") -> None:
        """
        Writes the language the tree under ``project_root`` holds most into the project's configuration file, unless the
        file names a language by then, and then calls :attr:`SerenaConfig.on_languages_detected`. Runs on the non-daemon
        thread ``language-detection``, for which no caller waits and a process ends only once it has ended.

        :param project_root: the resolved root of a project whose configuration file was just first written
        :param project_yml_path: the path of that file
        :param serena_config: the global Serena configuration
        """
        try:
            if languages := cls._languages_detected_in_tree(project_root):
                _ProjectFileOwners.run(project_yml_path, functools.partial(cls._write_detected_languages, project_yml_path, languages))
            Path(project_yml_path).with_name(cls.LANGUAGE_DETECTION_PENDING_FILE).unlink(missing_ok=True)
            if serena_config.on_languages_detected is not None:
                serena_config.on_languages_detected(str(project_root))
        except Exception as e:
            log.exception("Detecting the languages of %s failed: %s", project_root, e)
        finally:
            cls._detections.pop(str(project_root), None)

    @staticmethod
    def _write_detected_languages(project_yml_path: str, languages: list[str]) -> None:
        """
        Writes ``languages`` into the project's configuration file, unless the file names a language by then.

        :param project_yml_path: the path of the project's configuration file
        :param languages: the keys of the language servers detected in the project's tree
        """
        config = load_yaml(project_yml_path)
        if not (config.get("language_servers") or config.get("languages")):
            config["language_servers"] = languages
            save_yaml(project_yml_path, config)

    @classmethod
    def _languages_detected_in_tree(cls, project_root: Path) -> list[str]:
        """
        :param project_root: the resolved root of a project whose project.yml is first written
        :return: the key of the language server reading the most of the files under ``project_root`` that its .gitignore
            files leave, ties going to the server :class:`LanguageServerId` lists first; empty when no server reads one
        """
        with LogTime("Language detection in the project's tree", logger=log):
            composition = compute_language_server_support_composition(str(project_root))
        if not composition:
            log.warning("No source file of a supported language was found in %s; the project is configured with no language", project_root)
            return []
        # max keeps the first of equal shares, and the composition lists the servers in LanguageServerId's order
        return [max(composition, key=composition.__getitem__).get_key()]

    @classmethod
    def _languages_of_main_checkout(cls, project_root: Path, serena_config: "SerenaConfig") -> list[str]:
        """
        :param project_root: the resolved root of a project being configured for the first time
        :param serena_config: the global Serena configuration, whose registered projects are consulted
        :return: the language server keys of the registered project at the main checkout of the git repository whose
            linked worktree ``project_root`` is, read through the worktree's ``.git`` file and ``commondir``; empty when
            ``project_root`` is no linked worktree or its main checkout is not registered
        """
        worktree_git_dir = cls._git_dir_of_worktree(project_root)
        main_checkout_root = None if worktree_git_dir is None else cls._main_checkout_of_git_dir(worktree_git_dir)
        main_checkout = None if main_checkout_root is None else serena_config.get_registered_project(str(main_checkout_root))
        if main_checkout is None:
            return []
        return [ls_id.get_key() for ls_id in main_checkout.project_config.language_servers]

    @staticmethod
    def _git_dir_of_worktree(project_root: Path) -> Path | None:
        """
        :param project_root: the resolved root of a project
        :return: the git directory named by the ``gitdir:`` pointer of ``project_root``'s ``.git`` file; None when ``.git``
            is no file, cannot be read or decoded, or holds no such pointer
        """
        git_file = project_root / ".git"
        if not git_file.is_file():
            return None
        try:
            pointer = git_file.read_text().strip()
        except (OSError, UnicodeDecodeError):
            return None
        if not pointer.startswith("gitdir:"):
            return None
        return (project_root / pointer[len("gitdir:") :].strip()).resolve()

    @staticmethod
    def _main_checkout_of_git_dir(worktree_git_dir: Path) -> Path | None:
        """
        :param worktree_git_dir: the git directory of a linked worktree
        :return: the root of the main checkout, the parent of the common directory named by ``worktree_git_dir``'s
            ``commondir`` file; None when that file is absent, cannot be read or decoded, or names a directory not
            called ``.git``
        """
        commondir_file = worktree_git_dir / "commondir"
        if not commondir_file.is_file():
            return None
        try:
            common_dir = (worktree_git_dir / commondir_file.read_text().strip()).resolve()
        except (OSError, UnicodeDecodeError):
            return None
        if common_dir.name != ".git":
            return None
        return common_dir.parent

    @classmethod
    def default_project_yml_path(cls, project_root: str | Path) -> str:
        """
        :return: the default path to the project.yml file (inside ``$projectDir/.serena/``).
            This is suitable as a fallback when no ``SerenaConfig`` is available to resolve
            a potentially customised location.
        """
        return os.path.join(str(project_root), SERENA_MANAGED_DIR_NAME, cls.SERENA_PROJECT_FILE)

    @classmethod
    def _load_yaml_dict(
        cls,
        yml_path: str,
        comment_normalisation: YamlCommentNormalisation = YamlCommentNormalisation.NONE,
        apply_defaults: bool = True,
    ) -> tuple[CommentedMap, bool]:
        """
        Load the project configuration as a CommentedMap, preserving comments and ensuring
        completeness of the configuration by applying default values for missing fields
        and backward compatibility adjustments.

        :param yml_path: the path to the project.yml file
        :param comment_normalisation: the strategy to use for normalising comments in the loaded YAML
        :param apply_defaults: whether to apply default values for missing fields
        :return: a tuple `(dict, was_complete)` where dict is a CommentedMap representing a
          full project configuration and `was_complete` indicates whether the loaded configuration
          was complete (i.e., did not require any default values to be applied) for the case where
          `apply_defaults` is True; If `apply_defaults` is False, the returned dict may be incomplete
          and `was_complete` will always be True.
        """
        data = load_yaml(yml_path, comment_normalisation=comment_normalisation)
        was_complete = True

        # backward compatibility
        # NOTE: This must also work for project.local.yml files, which may be highly incomplete
        # * handle single "language" field
        if "language" in data and not ("languages" in data or "language_servers" in data):
            data["language_servers"] = [data["language"]]
            del data["language"]
        # * handle renamed fields
        for old_key, new_key in cls.RENAMED_FIELDS.items():
            if old_key in data and new_key not in data:
                data[new_key] = data[old_key]
                del data[old_key]
                was_complete = False

        # apply defaults
        if apply_defaults:
            for field_info in dataclasses.fields(cls):
                key = field_info.name
                if key.startswith("_"):
                    continue
                if key in cls.FIELDS_WITHOUT_DEFAULTS:
                    continue
                if key not in data:
                    was_complete = False
                    default_value = get_dataclass_default(cls, key)
                    data.setdefault(key, default_value)

        # Note: Checks for validity of fields must not happen here but in _from_dict.
        # Here, the data may be incomplete, because this function is also used for
        # loading project.local.yml files.

        return data, was_complete

    @classmethod
    def _from_dict(cls, data: dict[str, Any], local_override_keys: list[str]) -> Self:
        """
        Create a ProjectConfig instance from a (full) configuration dictionary

        :param data: the configuration dictionary; must contain all required fields and use the same field names as
            the ProjectConfig dataclass
        :param local_override_keys: the list of keys that have been overridden from project.local.yml
        """
        # map languages to list of enum items, checking for errors
        lang_name_mapping = {"javascript": "typescript"}
        ls_ids: list[LanguageServerIdLike] = []
        ls_registry = LanguageServerRegistry.get_instance()
        for ls_str in data["language_servers"]:
            ls_str = ls_str.lower()
            if ls_str in lang_name_mapping:
                ls_str = lang_name_mapping[ls_str]
            ls_id = ls_registry.resolve(ls_str)
            ls_ids.append(ls_id)

        # Validate activation_command_timeout
        activation_command_timeout_raw = data.get("activation_command_timeout", 180.0)
        try:
            activation_command_timeout = float(activation_command_timeout_raw)
        except (TypeError, ValueError) as e:
            raise ValueError(f"activation_command_timeout must be a number, got: {activation_command_timeout_raw}") from e
        if activation_command_timeout <= 0:
            raise ValueError(f"activation_command_timeout must be positive, got: {activation_command_timeout}")

        # Validate symbol_info_budget
        symbol_info_budget_raw = data["symbol_info_budget"]
        symbol_info_budget = symbol_info_budget_raw
        if symbol_info_budget is not None:
            try:
                symbol_info_budget = float(symbol_info_budget_raw)
            except (TypeError, ValueError) as e:
                raise ValueError(f"symbol_info_budget must be a number or null, got: {symbol_info_budget_raw}") from e
            if symbol_info_budget < 0:
                raise ValueError(f"symbol_info_budget cannot be negative, got: {symbol_info_budget}")

        language_backend_value = data.get("language_backend")
        language_backend = LanguageBackendRegistry.get_instance().resolve(language_backend_value) if language_backend_value else None
        agent_interface_value = data.get("agent_interface")
        agent_interface = AgentInterface.from_str(agent_interface_value) if agent_interface_value else None

        line_ending_value = data.get("line_ending")
        line_ending = LineEnding.from_str(line_ending_value) if line_ending_value else None

        # gracefully handle user errors: incorrect use of None/empty where a list is required
        ignored_paths = data["ignored_paths"] or []
        fixed_tools = data["fixed_tools"] or []
        excluded_tools = data["excluded_tools"] or []
        included_optional_tools = data["included_optional_tools"] or []
        excluded_apis = data.get("excluded_apis") or []
        included_apis = data.get("included_apis") or []
        additional_workspace_folders = data.get("ls_additional_workspace_folders") or []

        if "base_modes" in data and data["base_modes"] is not None:
            log.warning("The base_modes setting in project.yml is deprecated and will be ignored.")

        return cls(
            project_name=data["project_name"],
            language_servers=ls_ids,
            ignored_paths=ignored_paths,
            ls_workspace_folders=data["ls_workspace_folders"],
            ls_additional_workspace_folders=additional_workspace_folders,
            excluded_tools=excluded_tools,
            fixed_tools=fixed_tools,
            included_optional_tools=included_optional_tools,
            excluded_apis=excluded_apis,
            included_apis=included_apis,
            read_only=data["read_only"],
            read_only_memory_patterns=data.get("read_only_memory_patterns", []),
            ignored_memory_patterns=data.get("ignored_memory_patterns", []),
            ignore_all_files_in_gitignore=data["ignore_all_files_in_gitignore"],
            initial_prompt=data["initial_prompt"],
            encoding=data["encoding"],
            line_ending=line_ending,
            language_backend=language_backend,
            agent_interface=agent_interface,
            added_modes=data["added_modes"],
            default_modes=data["default_modes"],
            symbol_info_budget=symbol_info_budget,
            ls_specific_settings=data.get("ls_specific_settings", {}),
            activation_command=data.get("activation_command"),
            activation_command_timeout=activation_command_timeout,
            _local_override_keys=local_override_keys,
        )

    def _to_yaml_dict(self) -> dict:
        """
        :return: a yaml-serializable dictionary representation of this configuration
        """
        d = dataclasses.asdict(self)

        # drop internal fields starting with underscore
        keys = list(d.keys())
        for k in keys:
            if k.startswith("_"):
                del d[k]

        # map fields using non-primitive types to a YAML-compatible representation
        d["language_servers"] = [lang.get_key() for lang in self.language_servers]
        d["language_backend"] = self.language_backend.get_key() if self.language_backend is not None else None
        d["agent_interface"] = self.agent_interface.value if self.agent_interface is not None else None
        d["line_ending"] = self.line_ending.value if self.line_ending is not None else None

        return d

    @classmethod
    def _project_local_yml_path(cls, project_yml_path: str) -> str:
        return os.path.join(os.path.dirname(project_yml_path), cls.SERENA_LOCAL_PROJECT_FILE)

    @classmethod
    def load(
        cls,
        project_root: Path | str,
        serena_config: "SerenaConfig",
        autogen: ProjectConfigAutoGenerationMode = ProjectConfigAutoGenerationMode.NONE,
    ) -> Self:
        """
        Load a ProjectConfig instance from the path to the project root.

        :param project_root: the path to the project root
        :param serena_config: the global Serena configuration
        :param autogen: the auto-generation mode to apply if the project configuration does not yet exist
        """
        project_root = Path(project_root)
        yaml_path = serena_config.get_project_yml_location(project_root)
        log.debug("Loading project configuration from %s", yaml_path)

        # auto-generate if necessary
        if not os.path.exists(yaml_path):
            if autogen.is_autogen_enabled():
                return cls.autogenerate(project_root, serena_config)
            else:
                raise FileNotFoundError(f"Project configuration file not found: {yaml_path}")
        return cls._load_existing(project_root, yaml_path, serena_config)

    @classmethod
    def _load_existing(cls, project_root: Path, yaml_path: str, serena_config: "SerenaConfig") -> Self:
        """
        :param project_root: the root of the project
        :param yaml_path: the path of the project's existing configuration file
        :param serena_config: the global Serena configuration
        :return: the configuration the file holds, overridden by project.local.yml; a pending language detection is resumed
        """
        # load the configuration dictionary, with the overrides of project.local.yml applied
        yaml_data, was_complete = cls._load_yaml_dict(str(yaml_path))
        if "project_name" not in yaml_data:
            yaml_data["project_name"] = project_root.name
        local_yaml_data = cls._local_overrides(str(yaml_path))
        yaml_data.update(local_yaml_data)
        project_config = cls._from_dict(yaml_data, local_override_keys=list(local_yaml_data.keys()))

        # if the configuration was incomplete, re-save it to disk
        if not was_complete:
            log.info("Project configuration in %s was incomplete, re-saving with default values for missing fields", yaml_path)
            project_config.save(str(yaml_path), save_project_local_yml=False)

        cls._resume_pending_detection(project_root, str(yaml_path), serena_config)
        return project_config

    @classmethod
    def _local_overrides(cls, yaml_path: str) -> dict[str, Any]:
        """
        :param yaml_path: the path of the project's configuration file
        :return: the settings project.local.yml beside it overrides, by key; empty when there is no such file
        """
        local_yaml_path = cls._project_local_yml_path(yaml_path)
        if not os.path.exists(local_yaml_path):
            return {}
        local_yaml_data, _ = cls._load_yaml_dict(local_yaml_path, apply_defaults=False)
        if local_yaml_data:
            log.debug("Applying project configuration overrides from %s with keys %s", local_yaml_path, list(local_yaml_data.keys()))
        return local_yaml_data or {}

    def save(self, project_yml_path: str, save_project_local_yml: bool = True) -> None:
        """
        Saves the project configuration to disk, updating both the project.yml file and, optionally,
        the project.local.yml file to reflect overridden keys.

        Keys that are overridden by project.local.yml are not updated in project.yml.
        Only keys that are overridden are updated in project.local.yml.

        :param project_yml_path: the path to the project.yml file
        :param save_project_local_yml: whether to also update the project.local.yml file to reflect overridden keys
        """
        config_path = project_yml_path
        log.info("Saving updated project configuration to %s", config_path)

        def write() -> None:
            # a configuration read from a legacy project configuration file moves that file into place first
            migration = self._legacy_migration
            if migration is not None:
                migration(config_path)
                self._legacy_migration = None

            # the current configuration as a dictionary, written to project.yml and, if asked, to project.local.yml
            cur_dict = self._to_yaml_dict()
            self._write_project_yml(config_path, cur_dict)
            if save_project_local_yml:
                self._write_project_local_yml(self._project_local_yml_path(project_yml_path), cur_dict)

        _ProjectFileOwners.run(config_path, write)

    def _write_project_yml(self, config_path: str, cur_dict: dict[str, Any]) -> None:
        """
        Updates every key of project.yml that project.local.yml does not override, keeping the file's comments and adding
        the template's missing ones.

        :param config_path: the path of project.yml
        :param cur_dict: the current configuration as a dictionary
        """
        config_with_comments, _ = self._load_yaml_dict(config_path, self.YAML_COMMENT_NORMALISATION)
        for key, value in cur_dict.items():
            if key not in self._local_override_keys:
                config_with_comments[key] = value

        # transfer missing comments from the template file
        template_config, _ = self._load_yaml_dict(PROJECT_TEMPLATE_FILE, self.YAML_COMMENT_NORMALISATION)
        transfer_yaml_comments(template_config, config_with_comments, self.YAML_COMMENT_NORMALISATION, force_update_all=True)
        save_yaml(config_path, config_with_comments)

    def _write_project_local_yml(self, project_local_yml_path: str, cur_dict: dict[str, Any]) -> None:
        """
        Updates the keys project.local.yml overrides, if it exists and overrides any.

        :param project_local_yml_path: the path of project.local.yml
        :param cur_dict: the current configuration as a dictionary
        """
        if not (self._local_override_keys and os.path.exists(project_local_yml_path)):
            return
        log.info("Saving updated local project configuration to %s", project_local_yml_path)
        local_config_with_comments, _ = self._load_yaml_dict(
            project_local_yml_path, comment_normalisation=YamlCommentNormalisation.NONE, apply_defaults=False
        )
        for key in self._local_override_keys:
            if key in cur_dict:
                local_config_with_comments[key] = cur_dict[key]
        save_yaml(project_local_yml_path, local_config_with_comments)


def _project_yml_state(project_yml_path: str) -> tuple:
    """
    :param project_yml_path: the path of a project.yml
    :return: the inode, size and modification time of it and of its project.local.yml, None for a file that does not exist;
        a state equal to no other while either file was modified within the timestamp granularity, since a change made
        meanwhile may leave its inode, size and modification time as they are
    """
    states: list[object] = []
    now = time.time_ns()
    for path in (project_yml_path, ProjectConfig._project_local_yml_path(project_yml_path)):
        try:
            stat = os.stat(path)
        except OSError:
            states.append(None)
        else:
            states.append((stat.st_ino, stat.st_size, stat.st_mtime_ns))
            # modified within the granularity before now; a time ahead of the clock (a clock behind the volume's) is settled,
            # since a change made by this clock leaves a time unlike it
            if 0 <= now - stat.st_mtime_ns <= FILE_TIMESTAMP_GRANULARITY_NS:
                states.append(object())
    return tuple(states)


class UnelectedRegistrationError(RuntimeError):
    """
    The failure of changing the instance slot of a project that no registry has elected at its root.
    """


class ProjectGoneError(RuntimeError):
    """
    The failure of changing the instance slot of a project whose registration has ended.
    """


class _ProjectInstanceSlot:
    """
    The place of the project instance built from one configuration of a registered project.
    The instance is built once, by the caller of :meth:`get` that claims the build; every other caller waits for it.
    """

    def __init__(
        self, project_config: "ProjectConfig", replaced: Optional["Project"] = None, instance: Optional["Project"] = None
    ) -> None:
        """
        :param project_config: the configuration the instance is built from
        :param replaced: the instance that the instance built here replaces
        :param instance: the instance already built from the configuration, if any
        """
        self.project_config = project_config
        self.replaced = replaced
        self._instance = instance
        self._error: BaseException | None = None
        self._claims = itertools.count(1 if instance is not None else 0)
        """
        the claims of the build, numbered in the order they are made; the claim numbered 0 claims it
        """
        self._claimed = instance is not None
        self._settled = threading.Event()
        if instance is not None:
            self._settled.set()

    @property
    def instance(self) -> Optional["Project"]:
        """
        the instance built here, None while none has been built
        """
        return self._instance if self._settled.is_set() else None

    def get(self, build: Callable[["ProjectConfig", Optional["Project"]], "Project"]) -> Optional["Project"]:
        """
        :param build: the factory of the instance from the configuration and the instance it replaces
        :return: the instance, built by this call if no other call claimed the build; None if the slot was replaced before
            anything was built from it
        """
        if not self._settled.is_set() and self._claim():
            try:
                self._instance = build(self.project_config, self.replaced)
            except BaseException as e:
                self._error = e
                raise
            finally:
                self._settled.set()
        self._settled.wait()
        if self._error is not None:
            raise self._error
        return self._instance

    def await_settled(self) -> None:
        """
        Waits for a build that has been claimed to end.
        """
        if self._claimed:
            self._settled.wait()

    def claim_for_replacement(self) -> bool:
        """
        Claims the build of a slot nothing was built from, so that nothing ever is.

        :return: whether the slot may be replaced: False if a build from it is under way
        """
        return self._settled.is_set() or self._claim()

    def settle_superseded(self) -> None:
        """
        Lets every caller that waits on this slot go on, once its replacement is in effect.
        """
        self._settled.set()

    def _claim(self) -> bool:
        """
        :return: whether this call claims the build; of concurrent calls exactly one does, elected by the single
            atomic step of numbering its claim
        """
        if next(self._claims) != 0:
            return False
        self._claimed = True
        return True


class ProjectHolds:
    """
    The holds on the instances of one registration, counted per instance (decision://serena/lock_removal/e_registration_owns_per_instance_holds):
    an instance nothing holds is released though another instance of the registration is held. Changed on the
    registration's owner alone, but for :attr:`unregistered`, set on its root's owner.
    """

    def __init__(self) -> None:
        self._counts: dict[int, int] = {}
        self.removed = False
        """whether the registration was removed: it takes no new hold, and its owner ends once nothing holds it"""
        self.unregistered = False
        """whether a removal of the registration from its last registry was applied, which the removal sets on its root's
        owner before its caller is answered and before it marks the registration :attr:`removed` on its owner: a
        registration of the project after it takes a fresh owner and fresh holds
        (decision://serena/lock_removal/reregistration_fresh_owner_and_holds)"""
        self.closed = False
        """whether the registry holding the registration was closed: it takes no new hold, and its owner ends once nothing
        holds it (see :meth:`ProjectRegistry.close`)"""
        self.uncounted: set[tuple[object, int]] = set()
        """the holders whose hold a removal or close refused as it was to be counted, each by its key and the identity of
        the instance it took, so that its release counts nothing"""

    def is_ending(self) -> bool:
        """
        :return: whether the registration's owner ends once nothing holds the registration: it was removed, or its
            registry was closed
        """
        return self.removed or self.closed

    def refusal(self) -> RuntimeError | None:
        """
        :return: the failure of a new hold, if the registration was removed or its registry closed; None if it takes holds
        """
        if self.removed:
            return RuntimeError("The project was removed from Serena's configuration; activate it again to register it anew")
        if self.closed:
            return RuntimeError("The Serena configuration holding the project was closed")
        return None

    def hold(self, instance: object) -> None:
        """
        :param instance: an instance of the registration one more holder took
        :raises RuntimeError: if the registration was removed, or its registry closed (see :meth:`refusal`)
        """
        refusal = self.refusal()
        if refusal is not None:
            raise refusal
        self._counts[id(instance)] = self._counts.get(id(instance), 0) + 1

    def extend(self, instance: object) -> bool:
        """
        Counts one more holder of an instance something holds already, which a removed or closed registration takes too:
        the instance stays in use until its last holder leaves.

        :param instance: an instance of the registration one more holder took
        :return: whether the instance was held, so that the holder was counted
        """
        if id(instance) not in self._counts:
            return False
        self._counts[id(instance)] += 1
        return True

    def unhold(self, instance: object) -> bool:
        """
        :param instance: an instance of the registration a holder left
        :return: whether anything still holds the instance
        """
        remaining = self._counts.get(id(instance), 0) - 1
        if remaining > 0:
            self._counts[id(instance)] = remaining
            return True
        self._counts.pop(id(instance), None)
        return False

    def holds(self, instance: object) -> bool:
        """
        :param instance: an instance of the registration
        :return: whether anything holds the instance
        """
        return id(instance) in self._counts

    def is_empty(self) -> bool:
        """
        :return: whether nothing holds any instance of the registration
        """
        return not self._counts


@dataclass(frozen=True)
class RegistrationOwnership:
    """
    The owner of one registration of a project together with the holds on its instances, set together and never changed
    (decision://serena/lock_removal/reregistration_fresh_owner_and_holds): a registration anew after a removal has a new
    pair, while each holder of the removed one keeps the pair it took and releases on it, so the removed pair's owner
    ends at its last release.
    """

    owner: SerialExecutor
    """the owner thread of the registration, on which its holds change"""
    holds: ProjectHolds
    """the holds on the instances of the registration"""


class RegisteredProject(ToStringMixin):
    def __init__(
        self,
        project_root: str,
        project_config: "ProjectConfig",
        project_instance: Optional["Project"] = None,
    ) -> None:
        """
        :param project_root: the root directory of the project
        :param project_config: the configuration of the project
        :param project_instance: an existing project instance (if already loaded)
        """
        self.project_root = Path(project_root).resolve()
        # the configuration in effect with the instance built from it, replaced as a whole by this registration's owner
        self._slot = _ProjectInstanceSlot(project_config, instance=project_instance)
        # the state of project.yml (and its local override) the configuration in effect was read from: set when registered from
        # a root or an instance and as a configuration read from disk is put in effect (see reload_if_changed); None before any
        self._compared_project_yml_state: tuple | None = None
        # the registries holding this project, which index it by name
        self._registries: list["ProjectRegistry"] = []
        # the owner with the holds, set at the election at the root, replaced whole by a registration anew after a removal
        self._ownership: RegistrationOwnership | None = None
        if project_instance is not None:
            # an instance built before its registration belongs to it from now on
            project_instance.attach_registration(self)

    def _tostring_exclude_private(self) -> bool:
        return True

    @property
    def owner(self) -> SerialExecutor | None:
        """
        :return: the owner thread of this registration, which applies the changes of its root's registration one at a time,
            so that no root waits on another's; None for a project never registered
        """
        ownership = self._ownership
        return ownership.owner if ownership is not None else None

    @property
    def ownership(self) -> RegistrationOwnership | None:
        """
        :return: the owner of this registration together with the holds on its instances, which a holder takes and releases
            on; None for a project never registered
        """
        return self._ownership

    @property
    def holds(self) -> ProjectHolds | None:
        """
        :return: the holds on the instances of this registration, changed on its owner; None for a project never registered
        """
        ownership = self._ownership
        return ownership.holds if ownership is not None else None

    class _OwnerElection:
        """
        The owner and holds a registration has for its publication by a registry, with the pair it had before.
        """

        def __init__(self, project: "RegisteredProject", ownership: RegistrationOwnership, previous: RegistrationOwnership | None):
            """
            :param project: the registration
            :param ownership: its owner and holds
            :param previous: the owner and holds it had before, None for a project never registered
            """
            self._project = project
            self._ownership = ownership
            self._previous = previous

        @property
        def owner(self) -> SerialExecutor:
            """
            :return: the registration's owner
            """
            return self._ownership.owner

        @property
        def is_stale(self) -> bool:
            """
            :return: whether the elected pair was removed since the election, by a removal of the root applied before the
                publication, so that the registration is to be elected anew
            """
            return self._ownership.holds.unregistered

        def withdraw(self) -> None:
            """
            Gives the registration back the pair it had before, as its publication lost to another's; an owner made for the
            publication, which has run no work, never starts.
            """
            if self._ownership is not self._previous:
                self._project._ownership = self._previous
                self._ownership.owner.retire()

    def _elect_owner(self) -> "RegisteredProject._OwnerElection":
        """
        Gives this registration an owner and holds, unless it has them, whose thread starts with its first work. Called by a
        registry before it publishes the project.

        :return: the election, to be withdrawn if the publication loses to another's
        """
        previous = self._ownership
        ownership = previous
        if previous is None or previous.holds.unregistered:
            # registered for the first time, or anew after a removal, held or not: a fresh owner with fresh holds, while the
            # holders of the removed pair keep it (ruling A of decision://serena/lock_removal/owner_lifecycle_and_config_rulings_premises,
            # decision://serena/lock_removal/reregistration_fresh_owner_and_holds)
            if previous is not None:
                self._leave_held_instances(previous)
            ownership = RegistrationOwnership(
                SerialExecutor(f"Registration[{self.project_name}]", starts_on_first_work=True), ProjectHolds()
            )
            self._ownership = ownership
        return RegisteredProject._OwnerElection(self, ownership, previous)

    def _leave_held_instances(self, removed: RegistrationOwnership) -> None:
        """
        Leaves the instances that holders of this registration's removed pair still hold to that pair, and puts in effect a
        slot of the same configuration whose instance, built on demand, replaces them, so that no instance is held under two
        pairs and the new instance starts its language servers only after the held one has stopped its own
        (decision://serena/lock_removal/reregistration_held_replaces_slot). Applied on the removed pair's owner, so that its
        last release either comes first, leaving nothing held, or finds its instances kept under the pair it releases on.

        :param removed: the removed pair
        """
        while True:
            # the slot is replaced once a build from it has ended, its instance becoming the replaced one
            slot = self._slot
            slot.await_settled()
            try:
                # a named run exception (decision://serena/lock_removal/registry_posts_ba934_user_ruled, Q2-b): the slot is
                # left before the new pair hands out an instance, and only a project removed while held reaches it
                left = removed.owner.run(lambda slot=slot: self._leave_slot(removed, slot))
            except SerialExecutor.Ended:
                # the removed pair's last release ended its owner: nothing holds an instance under it
                return
            if left is not False:
                return

    def _leave_slot(self, removed: RegistrationOwnership, slot: _ProjectInstanceSlot) -> bool | None:
        """
        Leaves the instances of a settled slot to the removed pair and puts a slot of the same configuration in its place,
        whose instance replaces them. Runs on the removed pair's owner.

        :param removed: the removed pair
        :param slot: the slot in effect when it was read
        :return: True if the slot was left, None if nothing holds an instance under the removed pair, False if the slot is
            no longer in effect or a replacement of it is under way
        """
        if removed.holds.is_empty():
            return None
        if self._slot is not slot or not slot.claim_for_replacement():
            return False
        try:
            held = slot.instance if slot.instance is not None else slot.replaced
            for instance in (slot.instance, slot.replaced):
                if instance is not None:
                    instance.keep_ownership(removed)
            self._slot = _ProjectInstanceSlot(slot.project_config, replaced=held)
        finally:
            slot.settle_superseded()
        return True

    @property
    def project_config(self) -> "ProjectConfig":
        return self._slot.project_config

    @property
    def _project_instance(self) -> Optional["Project"]:
        return self._slot.instance

    @property
    def project_name(self) -> str:
        return self.project_config.project_name

    @classmethod
    def from_project_instance(cls, project_instance: "Project") -> "RegisteredProject":
        registered_project = RegisteredProject(
            project_root=project_instance.project_root,
            project_config=project_instance.project_config,
            project_instance=project_instance,
        )
        # the instance's configuration may have been given in memory rather than read from project.yml
        registered_project._compared_project_yml_state = _project_yml_state(project_instance.path_to_project_yml())
        return registered_project

    @classmethod
    def from_project_root(
        cls,
        project_root: str | Path,
        serena_config: "SerenaConfig",
        autogen: ProjectConfigAutoGenerationMode = ProjectConfigAutoGenerationMode.NONE,
    ) -> "RegisteredProject":
        """
        Creates a RegisteredProject instance from a project root path, which must exist on disk, recording the state of the
        project.yml its configuration is read from (see :meth:`reload_if_changed`).

        :param project_root: path to an existing directory
        :param serena_config: the Serena configuration
        :param autogen: the auto-generation mode to use for the project configuration if it does not yet exist
        :return: the RegisteredProject instance
        """
        # the state taken before the read, so that a change made during the read differs from it
        project_yml_state = _project_yml_state(serena_config.get_project_yml_location(project_root))
        project_config = ProjectConfig.load(project_root, serena_config=serena_config, autogen=autogen)
        registered_project = RegisteredProject(project_root=str(project_root), project_config=project_config)
        registered_project._compared_project_yml_state = project_yml_state
        return registered_project

    def matches_root_path(self, path: str | Path) -> bool:
        """
        Check if the given path matches the project root path.

        :param path: the path to check
        :return: True if the path matches the project root, False otherwise (including the case
            where this project's root directory no longer exists, e.g. a removed git worktree)
        """
        try:
            return self.project_root.samefile(Path(path).resolve())
        except OSError:
            # a registered root that no longer exists on disk (e.g. the project directory was moved
            # or deleted after registration) cannot match any path; report no-match rather than
            # letting the FileNotFoundError abort resolution of unrelated registered projects
            return False

    def get_project_instance(self, serena_config: "SerenaConfig") -> "Project":
        """
        Returns the project instance for this registered project, loading it if necessary.
        Concurrent callers receive the same instance.
        An instance loaded after :meth:`reload_if_changed` dropped one is handed the dropped instance as the one it replaces.
        """
        build = functools.partial(self._build_instance, serena_config)
        while True:
            slot = self._slot
            try:
                instance = slot.get(build)
            except BaseException:
                # a failed build leaves the configuration in effect for the next call to build from
                self._replace_slot(slot, _ProjectInstanceSlot(slot.project_config, replaced=slot.replaced))
                raise
            if instance is not None:
                return instance
            # the slot was replaced before anything was built from it; its replacement is in effect

    def _build_instance(self, serena_config: "SerenaConfig", project_config: ProjectConfig, replaced: Optional["Project"]) -> "Project":
        """
        :param serena_config: the global Serena configuration
        :param project_config: the configuration to build the instance from
        :param replaced: the instance the new one replaces, if any
        :return: a new instance of this registration
        """
        from ..project import Project

        serena_config.place_data_folder_outside_project(self.project_root)
        with LogTime(f"Loading project instance for {self}", logger=log):
            return Project(
                project_root=str(self.project_root),
                project_config=project_config,
                serena_config=serena_config,
                replaced_project=replaced,
                registration=self,
            )

    def reload_if_changed(self, serena_config: "SerenaConfig") -> bool:
        """
        Replaces the cached project configuration with the one on disk if they differ (see
        :meth:`_changed_project_config`), dropping any memoized project instance so that the next
        :meth:`get_project_instance` call builds a fresh :class:`Project`, handed the dropped instance as the one it
        replaces.

        :param serena_config: the global Serena configuration (used to resolve the project.yml path)
        :return: whether the on-disk configuration differed from the cached one and the cache was updated
        """
        slot = self._slot
        changed = self._changed_project_config(serena_config, slot)
        if changed is None:
            return False

        # the configuration in effect is replaced once a build from it has ended, its instance becoming the replaced one
        slot.await_settled()
        replaced = slot.instance if slot.instance is not None else slot.replaced
        if not self._put_read_config_in_effect(slot, changed, replaced):
            # another change came first: compare with the configuration it put in effect
            return self.reload_if_changed(serena_config)
        log.info("Detected on-disk change to project configuration for %s; dropping cached project instance.", self.project_root)
        return True

    def _put_read_config_in_effect(self, slot: "_ProjectInstanceSlot", read: "tuple[ProjectConfig, tuple]", replaced: "Project | None") -> bool:
        """
        Replaces the expected slot with one holding a configuration read from project.yml, and records the state of the
        files it was read from once it is in effect.

        :param slot: the slot expected in effect
        :param read: the configuration read and the state of the files it was read from
        :param replaced: the instance the new slot's instance replaces
        :return: whether the expected slot was in effect and was replaced (see :meth:`_replace_slot`)
        """
        new_config, state = read
        if not self._replace_slot(slot, _ProjectInstanceSlot(new_config, replaced=replaced)):
            return False
        self._compared_project_yml_state = state
        return True

    def _changed_project_config(self, serena_config: "SerenaConfig", slot: "_ProjectInstanceSlot") -> "tuple[ProjectConfig, tuple] | None":
        """
        :param serena_config: the global Serena configuration (used to resolve the project.yml path)
        :param slot: the slot in effect
        :return: the configuration on disk (``project.yml``, including the ``project.local.yml`` override) with the state of
            the files it was read from, if it differs from the slot's; None if it does not, if the files are unchanged since
            the configuration in effect was read from them, or if it could not be loaded (e.g., project.yml no longer exists or is malformed), in which case the
            cached configuration is kept
        """
        # the configuration read from project.yml stays in effect until project.yml changes
        state = _project_yml_state(serena_config.get_project_yml_location(self.project_root))
        if state == self._compared_project_yml_state:
            return None
        try:
            new_config = ProjectConfig.load(self.project_root, serena_config=serena_config)
        except Exception as e:
            log.warning("Could not reload project configuration for %s from disk: %s. Keeping cached configuration.", self.project_root, e)
            self._compared_project_yml_state = state
            return None
        if new_config == slot.project_config:
            self._compared_project_yml_state = state
            return None
        return new_config, state

    def _replace_slot(self, expected: _ProjectInstanceSlot, replacement: _ProjectInstanceSlot) -> bool:
        """
        Replaces the expected slot (see :meth:`_swap_slot`) on the registration's owner, so that the replacements of one
        project are ordered and wait for no other project's, and waits for it, since the caller builds from the slot then in
        effect (a named run exception, decision://serena/lock_removal/registry_posts_ba934_user_ruled, Q3-a).

        :return: whether the expected slot was in effect, with no build from it under way, and was replaced
        :raises UnelectedRegistrationError: if no registry has elected this registration
        :raises ProjectGoneError: if the registration was removed and not registered anew meanwhile, or its registry closed
        """
        replace = functools.partial(self._swap_slot, expected, replacement)
        owner = self.owner
        if owner is None:
            raise UnelectedRegistrationError(f"The project {self.project_root} is registered in no Serena configuration")
        try:
            return owner.run(replace)
        except SerialExecutor.Ended as ended:
            fresh_owner = self.owner
            if fresh_owner is None or fresh_owner is owner:
                raise self._gone() from ended
        try:
            return fresh_owner.run(replace)
        except SerialExecutor.Ended as ended:
            raise self._gone() from ended

    def _swap_slot(self, expected: _ProjectInstanceSlot, replacement: _ProjectInstanceSlot) -> bool:
        """
        Puts the replacement in effect, reindexing the project's name if it changes, if the expected slot is in effect with
        no build from it under way. Runs on the registration's owner.

        :return: whether the expected slot was replaced
        """
        if self._slot is not expected or not expected.claim_for_replacement():
            return False
        try:
            self._slot = replacement
            if replacement.project_config.project_name != expected.project_config.project_name:
                for registry in list(self._registries):
                    registry._reindex_name(self)
        finally:
            expected.settle_superseded()
        return True

    def _gone(self) -> ProjectGoneError:
        """
        :return: the failure of a change of this registration once its owner has ended
        """
        return ProjectGoneError(f"The project {self.project_root} was removed from Serena's configuration, or that configuration was closed")


class _RegistrationClaim:
    """
    The claim of one caller to register the project of a root, on which every other caller registering that root
    at the same time waits for the outcome.
    """

    def __init__(self) -> None:
        self._settled = threading.Event()
        self._project: RegisteredProject | None = None
        self._error: BaseException | None = None

    def resolve(self, project: RegisteredProject) -> None:
        """
        :param project: the project registered at the root
        """
        self._project = project
        self._settled.set()

    def fail(self, error: BaseException) -> None:
        """
        :param error: the error the registration failed with
        """
        self._error = error
        self._settled.set()

    def await_project(self) -> RegisteredProject:
        """
        :return: the project registered at the root, once the claimant has registered it
        :raises BaseException: the error the claimant's registration failed with
        """
        self._settled.wait()
        if self._error is not None:
            raise self._error
        assert self._project is not None
        return self._project


class ProjectRegistry(Collection[RegisteredProject]):
    """
    The projects registered in a Serena configuration, indexed by the identity of their root directory and by name: the
    initial projects in the order given, then the others in the order of their registration. A lookup reads an index directly; every change of the
    indexes is applied on the owner of the root it changes, which every registry shares (see :meth:`_root_owner`).
    """

    def __init__(self, projects: Iterable[RegisteredProject] = ()) -> None:
        """
        :param projects: the projects to register initially
        :raises Exception: what the election or registration of an initial project raised, once every other initial
            registration has ended and the registry is closed
        """
        # the slot of each root directory, by the identity of the directory (see _root_key), in the order of their making
        self._by_root: dict[tuple[int, int] | str, ElectedSlot[RegisteredProject]] = {}
        # the key under which each resolved root was registered
        self._root_keys: dict[str, tuple[int, int] | str] = {}
        self._by_name: dict[str, dict[str, RegisteredProject]] = {}
        # the name under which each resolved root is indexed in _by_name
        self._names: dict[str, str] = {}
        # the registrations under way, by the key of their root
        self._claims: dict[tuple[int, int] | str, _RegistrationClaim] = {}
        self._register_initial([(project, self._root_key(project.project_root)) for project in projects])

    def _register_initial(self, initial: "list[tuple[RegisteredProject, tuple[int, int] | str]]") -> None:
        """
        Registers the initial projects, each under the key of its root taken once, and closes the registry if one fails.

        :param initial: the initial projects, in the order given, each with the key of its root
        :raises Exception: what the election or registration of an initial project raised
        """
        # each root's slot made in the given order before any registration is submitted, while no other thread can reach
        # this registry, so that the registrations, applied on different roots' owners, keep that order
        for _, key in initial:
            self._by_root.setdefault(key, ElectedSlot())

        failed, failure = self._await_initial({self._submit_initial(project, key): (project, key) for project, key in initial})
        if failure is not None:
            self._release_reservations(failed)
            self.close_and_await()
            raise failure

    def _await_initial(
        self, under_way: "dict[Future[RegisteredProject | None], tuple[RegisteredProject, tuple[int, int] | str]]"
    ) -> "tuple[list[tuple[RegisteredProject, tuple[int, int] | str]], BaseException | None]":
        """
        Awaits the initial registrations under way, each as it completes, electing anew and resubmitting a project whose
        election went stale (see :meth:`register`) as soon as its own registration returns.

        :param under_way: the projects whose registrations are under way, each with the key of its root, by registration
        :return: the projects whose election or registration failed, and the first error raised, None if none failed
        """
        failed: list[tuple[RegisteredProject, tuple[int, int] | str]] = []
        failure: BaseException | None = None
        while under_way:
            done, _ = futures.wait(under_way, return_when=futures.FIRST_COMPLETED)
            for registered in done:
                project, key = under_way.pop(registered)
                error = registered.exception()
                if error is not None:
                    failed.append((project, key))
                    failure = failure or error
                elif registered.result() is None:
                    under_way[self._submit_initial(project, key)] = (project, key)
        return failed, failure

    def _submit_initial(self, project: RegisteredProject, key: tuple[int, int] | str) -> "Future[RegisteredProject | None]":
        """
        Elects an initial project and submits its registration, under the given key of its root, to the owner of its root.

        :return: the registration's outcome: the project registered at the root, None if the election is stale (see
            :meth:`register`), or what the election or the registration raised
        """
        try:
            election = project._elect_owner()
        except Exception as e:
            failed: Future[RegisteredProject | None] = Future()
            failed.set_exception(e)
            return failed
        return self._root_owner(project).submit(functools.partial(self._register_on_root, project, election, None, key))

    def _release_reservations(self, failed: "list[tuple[RegisteredProject, tuple[int, int] | str]]") -> None:
        """
        Removes the slot under the root key of each given initial project unless another initial project fills it. Runs on
        the constructing thread once every initial registration has ended, when no slot can be filled any longer; a key that
        several failed projects share, as two spellings of one directory do, is removed by the first of them.

        :param failed: the initial projects whose registrations failed, each with the key of its root
        """
        for _, key in failed:
            slot = self._by_root.get(key)
            if slot is not None and slot.held() is None:
                del self._by_root[key]

    def get_or_register(self, root: Path, register: Callable[[], RegisteredProject]) -> RegisteredProject:
        """
        Returns the project registered at the directory the given path names, registering one there first if there is none.
        Of the callers that find none at the same time, exactly one registers it, and every other one waits for it and
        receives the same project; if that registration fails, they receive its error, and a later call registers anew.

        :param root: the resolved project root
        :param register: the registration of the project, which registers it in this registry and returns the project
            registered at the root
        :return: the project registered at the root
        """
        key = self._root_key(root)
        registered = self._project_at(key)
        if registered is not None:
            return registered

        # the first caller to claim the root registers the project; every other caller awaits the claimant's outcome
        claim = _RegistrationClaim()
        claimed = self._claims.setdefault(key, claim)
        if claimed is not claim:
            return claimed.await_project()
        return self._register_as_claimant(key, claim, register)

    def _register_as_claimant(
        self, key: tuple[int, int] | str, claim: "_RegistrationClaim", register: Callable[[], RegisteredProject]
    ) -> RegisteredProject:
        """
        Registers the project at a root the caller claimed, unless one was registered there meanwhile, hands the outcome to
        the callers awaiting the claim and withdraws it.

        :return: the project registered at the root
        """
        try:
            # a registration may have ended between the lookup and the claim
            registered = self._project_at(key)
            if registered is None:
                registered = register()
        except BaseException as e:
            claim.fail(e)
            raise
        else:
            claim.resolve(registered)
            return registered
        finally:
            del self._claims[key]

    def register(self, project: RegisteredProject, persist: Callable[[], None] | None = None) -> RegisteredProject:
        """
        Elects the project at its root, indexes it and persists its registration on the owner of its root, after every
        change of that root made before.

        :param project: the project to register
        :param persist: the persistence of the registration, applied if the project is elected
        :return: the project registered at the project's root: the given one, unless another was registered there before
        """
        while True:
            # the election waits on a removed pair's owner (see RegisteredProject._leave_held_instances), so it is made
            # before the root's owner is reached, which then never waits on a registration's owner
            election = project._elect_owner()
            registered = self._run_on_root(project, functools.partial(self._register_on_root, project, election, persist))
            # a stale election was overtaken by a removal of the root, applied on its owner after the election: each removal
            # completed meanwhile makes one more election, which sees the pair removed and takes a fresh one
            if registered is not None:
                return registered

    def _run_on_root(self, project: RegisteredProject, change: Callable[[], T]) -> T:
        """
        Runs a change on the owner of the project's root, after every change of that root made before in any registry, and
        waits for it.

        :param project: the project whose root the change changes
        :param change: the change; runs on the root's owner
        :return: the change's result
        """
        return self._root_owner(project).run(change)

    def _register_on_root(
        self,
        project: RegisteredProject,
        election: "RegisteredProject._OwnerElection",
        persist: Callable[[], None] | None,
        key: tuple[int, int] | str | None = None,
    ) -> RegisteredProject | None:
        """
        Elects the project for the slot under its root's key (taken here if not given), indexes it and persists its
        registration, or withdraws the election if another project fills the slot; runs on the owner of its root.
        :return: the project registered at the root; None if the election is stale (see :meth:`register`)
        """
        if election.is_stale:
            return None
        key = self._root_key(project.project_root) if key is None else key
        registered = self._by_root.setdefault(key, ElectedSlot()).claim(project)
        if registered is not project:
            election.withdraw()
            return registered
        self._index(project, key)
        if persist is not None:
            persist()
        return project

    def unregister(self, project: RegisteredProject, persist: Callable[[], None] | None = None) -> bool:
        """
        Takes an indexed project out of the registry and persists its removal on the owner of its root, after every change
        of that root made before, marking its registration removed there if it left its last registry, and posts the end
        of its holds to its registration's owner.

        :param project: the project to unregister
        :param persist: the persistence of the removal, applied if the project was registered
        :return: whether the project was registered, and is unregistered by this call
        """
        return self._run_on_root(project, functools.partial(self._unregister_on_root, project, persist))

    def _unregister_on_root(self, project: RegisteredProject, persist: Callable[[], None] | None) -> bool:
        """
        Unregisters the project if it is indexed here; runs on the owner of its root.
        """
        ownership = project.ownership
        key = self._root_keys.get(str(project.project_root))
        if ownership is None or key is None or self._project_at(key) is not project:
            return False
        del self._by_root[key]
        self._unindex(project)
        if persist is not None:
            persist()
        if project._registries:
            return True
        # marked here, before the caller is answered, so that a registration of the root after this removal is elected
        # with a fresh owner and fresh holds (decision://serena/lock_removal/reregistration_fresh_owner_and_holds)
        ownership.holds.unregistered = True
        end = functools.partial(self._end_removed_holds, ownership)
        # an owner that has ended was ended by the close of a registry: nothing else changes the holds any longer
        ownership.owner.post(end, on_ended=lambda _: end())
        return True

    @staticmethod
    def _root_owner(project: RegisteredProject) -> IdleEndingExecutor:
        """
        :return: the owner of the changes of the project's root, one per root path shared by every registry
            (decision://serena/lock_removal/registry_per_root_owner_ordering_user_ruled, see :class:`_ProjectRootOwners`)
        """
        return _ProjectRootOwners.of(str(project.project_root))

    @staticmethod
    def _end_removed_holds(ownership: RegistrationOwnership) -> None:
        """
        Marks a registration that left its last registry removed and ends its owner if nothing holds it; runs on the
        registration's owner, after every change of its holds made before the removal.
        """
        # with holders, the last unhold releases the project and ends the owner (see SerenaAgent._unhold)
        ownership.holds.removed = True
        if ownership.holds.is_empty():
            ownership.owner.retire()

    def close(self) -> "Future[None]":
        """
        Ends the registry, for an owner that discards it: posts the end of each registration (see
        :meth:`_end_registration`) to its owner, without waiting for it.

        :return: the close, completed once every registration's owner has taken its end
        """
        published = list(self)
        closed: Future[None] = Future()
        arrivals = itertools.count(1)

        def arrive(_: object = None) -> None:
            if next(arrivals) == len(published) + 1:
                closed.set_result(None)

        for project in published:
            # a project is published only once it has been given an owner
            ownership = project.ownership
            assert ownership is not None
            # an owner that has ended needs no end: a removal, or an earlier close of a registry of the project, ended it
            ownership.owner.post(functools.partial(self._end_registration, ownership, arrive), on_ended=arrive)
        arrive()
        return closed

    def close_and_await(self, timeout: float = 5.0) -> None:
        """
        Closes the registry (see :meth:`close`) and waits for every registration's owner to take its end, at most the given
        time, after which it says so and returns, so that a registration's busy owner cannot hold up a shutdown.

        :param timeout: the seconds to wait
        """
        try:
            self.close().result(timeout=timeout)
        except TimeoutError:
            log.warning(f"The registrations of the closed Serena configuration did not all end within {timeout} s")

    @staticmethod
    def _end_registration(ownership: RegistrationOwnership, arrive: Callable[[], None]) -> None:
        """
        Closes a registration not removed, ending its owner if nothing holds it, then arrives at the registry's close.
        Runs on the registration's owner.
        """
        holds = ownership.holds
        if not holds.removed:
            holds.closed = True
            if holds.is_empty():
                ownership.owner.retire()
        arrive()

    def find_by_root(self, root: str | Path) -> RegisteredProject | None:
        """
        :param root: a path to a project root
        :return: the project registered at the directory the path names, None if there is none
        """
        return self._project_at(self._root_key(Path(root).resolve()))

    def find_by_name(self, name: str) -> list[RegisteredProject]:
        """
        :param name: a project name
        :return: the registered projects of the name
        """
        return list(self._by_name.get(name, {}).values())

    def append(self, project: RegisteredProject) -> None:
        self.register(project)

    def remove(self, project: RegisteredProject) -> None:
        if not self.unregister(project):
            raise ValueError(f"{project} is not registered")

    def __contains__(self, project: object) -> bool:
        return isinstance(project, RegisteredProject) and self._project_at(self._root_key(project.project_root)) is project

    def __iter__(self) -> Iterator[RegisteredProject]:
        return iter([project for slot in list(self._by_root.values()) if (project := slot.held()) is not None])

    def __len__(self) -> int:
        return sum(1 for _ in self)

    def _project_at(self, key: tuple[int, int] | str) -> RegisteredProject | None:
        """
        :return: the project filling the slot under the given root key, None if there is none or it is unfilled
        """
        slot = self._by_root.get(key)
        return None if slot is None else slot.held()

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Sequence | ProjectRegistry):
            return NotImplemented
        return list(self) == list(other)

    __hash__ = None  # type: ignore[assignment]

    def __repr__(self) -> str:
        return repr(list(self))

    @staticmethod
    def _root_key(resolved_root: Path) -> tuple[int, int] | str:
        """
        :param resolved_root: a resolved path
        :return: the identity of the directory the path names, which :func:`os.path.samefile` compares (device and inode),
            or, for a path that names nothing on disk, the path itself
        """
        try:
            stat_result = os.stat(resolved_root)
        except OSError:
            return str(resolved_root)
        return stat_result.st_dev, stat_result.st_ino

    def _index(self, project: RegisteredProject, key: tuple[int, int] | str) -> None:
        """
        Indexes an elected project by root and name; runs on the owner of its root.
        """
        root = str(project.project_root)
        self._root_keys[root] = key
        self._names[root] = project.project_name
        self._by_name.setdefault(project.project_name, {})[root] = project
        project._registries.append(self)

    def _unindex(self, project: RegisteredProject) -> None:
        """
        Unindexes a project taken out of the root index; runs on the owner of its root.
        """
        del self._root_keys[str(project.project_root)]
        self._unindex_name(project)
        project._registries.remove(self)

    def _unindex_name(self, project: RegisteredProject) -> None:
        """
        Takes an indexed project out of the name index; runs on the owner of its root.
        """
        root = str(project.project_root)
        name = self._names.pop(root)
        # the name's entry stays when it empties: another root's owner may be adding a namesake to it meanwhile
        self._by_name.get(name, {}).pop(root, None)

    def _reindex_name(self, project: RegisteredProject) -> None:
        """
        Posts the index of the given project under its current name, in place of the one it was indexed under, to the owner
        of its root, without waiting for it (decision://serena/lock_removal/reindex_posted_to_root_owner_coordinator_ruled);
        it applies if the project is still indexed here once that owner reaches it.
        """
        self._root_owner(project).post(functools.partial(self._reindex_name_on_root, project))

    def _reindex_name_on_root(self, project: RegisteredProject) -> None:
        """
        Reindexes the project's name if it is still indexed here; runs on the owner of its root.
        """
        root = str(project.project_root)
        name = self._names.get(root)
        if name is None or self._by_name.get(name, {}).get(root) is not project:
            return
        self._unindex_name(project)
        self._names[root] = project.project_name
        self._by_name.setdefault(project.project_name, {})[root] = project


@dataclass(kw_only=True)
class SerenaConfig(SharedConfig, ModeSelectionDefinitionWithBaseModes):
    """
    Holds the Serena agent configuration, which is typically loaded from a YAML configuration file, written by the user,
    and from the files Serena saves beside it (see :class:`ProjectRegistrations` and :class:`SavedSettings`)
    when instantiated via :method:`from_config_file`.
    For testing purposes, it can also be instantiated directly with the desired parameters.
    """

    # *** fields that are mapped directly to/from the configuration file (DO NOT RENAME) ***

    projects: ProjectRegistry = field(default_factory=ProjectRegistry)
    """
    the registered projects; a sequence of projects assigned here is registered in a new registry
    """
    auth_secret: str = field(default_factory=lambda: str(uuid4()), repr=False)
    """
    shared secret for authenticating communication between Serena components and services.
    A random UUID is generated and persisted when the configuration setting is missing or empty.
    """
    gui_log_window: bool = False
    log_level: int = logging.INFO
    trace_lsp_communication: bool = False
    web_dashboard: bool = True
    web_dashboard_open_on_launch: bool | None = None
    web_dashboard_interface: str | None = None
    web_dashboard_listen_address: str = "127.0.0.1"
    web_dashboard_trusted_hosts: list[str] = field(default_factory=lambda: ["127.0.0.1", "localhost"])
    jetbrains_plugin_server_address: str = "127.0.0.1"
    jetbrains_launch_command: str | None = None
    """
    JetBrains IDE launch command, which can be used to auto-start an IDE instance on demand.
    """
    tool_timeout: float = DEFAULT_TOOL_TIMEOUT
    """
    timeout for tool calls in seconds; if a tool takes longer than this, it is aborted and an error is returned.
    """
    language_server_idle_timeout: float = 1800.0
    """
    seconds without a tool call on a project after which its language servers are stopped; they restart on the next call
    that needs them. A value of 0 or less stops no language server for idleness.
    """

    token_count_estimator: str = RegisteredTokenCountEstimator.CHAR_COUNT.name
    """Only relevant if `record_tool_usage` is True; the name of the token count estimator to use for tool usage statistics.
    See the `RegisteredTokenCountEstimator` enum for available options.
    
    Note: some token estimators (like tiktoken) may require downloading data files
    on the first run, which can take some time and require internet access. Others, like the Anthropic ones, may require an API key
    and rate limits may apply.
    """
    default_max_tool_answer_chars: int = 150_000
    """Used as default for tools where the apply method has a default maximal answer length.
    Even though the value of the max_answer_chars can be changed when calling the tool, it may make sense to adjust this default 
    through the global configuration.
    """

    ignored_paths: list[str] = field(default_factory=list)
    """List of paths to ignore across all projects. Same syntax as gitignore, so you can use * and **.
    These patterns are merged additively with each project's own ignored_paths."""

    project_serena_folder_location: str = DEFAULT_PROJECT_SERENA_FOLDER_LOCATION
    """
    Template for the location of the per-project .serena data folder (memories, caches, etc.).
    Supports the following placeholders:
      - $projectDir: the absolute path to the project root directory
      - $projectFolderName: the name of the project folder
    Examples:
      - "$projectDir/.serena" (default, stores data inside the project)
      - "/projects-metadata/$projectFolderName/.serena" (stores data in a central location)
    """

    trusted_project_path_patterns: list[str] = field(default_factory=lambda: ["**"])
    """
    list of glob patterns for project root directories that are considered trusted.
    The default "**" considers all project roots as trusted, which is necessary for backward compatibility.
    The default will apply if a user does not yet have the setting, while new users will get the value
    defined in the configuration template file. 
    """

    # settings with overridden defaults

    agent_interface: AgentInterface = AgentInterface.TOOLS
    """
    the agent interface to use (unless overridden by the active project's configuration).
    Defaults to TOOLS for backward compatibility (as users without this settings will get this default).
    The default for new users is defined in the template file.
    """
    language_backend: LanguageBackend = field(default_factory=lambda: BuiltinLanguageBackend.LSP.get_instance())
    """
    the language backend to use for code understanding features
    """
    line_ending: LineEnding = LineEnding.NATIVE
    symbol_info_budget: float = 10.0
    """
    Time budget (seconds) for requests when tools request include_info (currently
    only supported for LSP-based tools).

    If the budget is exceeded, Serena stops issuing further requests and returns partial info results.
    0 disables the budget (no early stopping). Negative values are invalid.
    """

    # *** fields that are NOT mapped to/from the configuration file ***

    _project_registrations: ProjectRegistrations | None = field(default=None, compare=False, repr=False)
    """the registrations the configuration was loaded from, which index the spellings of its listed entries"""

    _config_file_path: str | None = None
    """
    the path to the configuration file, beside which Serena saves what it changes of the configuration;
    if None, the configuration is not saved to disk
    """

    on_languages_detected: Callable[[str], None] | None = field(default=None, init=False, compare=False, repr=False)
    """
    called with a project's resolved root once a detection of its languages has written them into its project.yml;
    if None, nothing is called
    """

    # *** static members ***

    CONFIG_FILE = "serena_config.yml"
    CONFIG_FIELDS_WITH_TYPE_CONVERSION = {"projects", "language_backend", "agent_interface", "line_ending"}

    # *** methods ***
    def __setattr__(self, name: str, value: Any) -> None:
        if name == "projects" and not isinstance(value, ProjectRegistry):
            value = ProjectRegistry(value)
        super().__setattr__(name, value)

    @classmethod
    def get_config_file_creation_date(cls) -> datetime | None:
        """
        :return: the creation date of the configuration file, or None if the configuration file does not exist
        """
        config_file_path = cls._determine_config_file_path()
        if not os.path.exists(config_file_path):
            return None

        # for unix systems st_ctime is the inode change time (change of metadata),
        # which is good enough for our purposes
        creation_timestamp = os.stat(config_file_path).st_ctime
        return datetime.fromtimestamp(creation_timestamp, UTC)

    @property
    def config_file_path(self) -> str | None:
        return self._config_file_path

    def _iter_config_file_mapped_fields_without_type_conversion(self) -> Iterator[str]:
        for field_info in dataclasses.fields(self):
            field_name = field_info.name
            if field_name.startswith("_") or not field_info.init:
                continue
            if field_name in self.CONFIG_FIELDS_WITH_TYPE_CONVERSION:
                continue
            yield field_name

    def _tostring_includes(self) -> list[str]:
        return ["config_file_path"]

    @classmethod
    def _generate_config_file(cls, config_file_path: str) -> None:
        """
        Generates a Serena configuration file at the specified path from the template file.

        :param config_file_path: the path where the configuration file should be generated
        """
        log.info(f"Auto-generating Serena configuration file in {config_file_path}")
        loaded_commented_yaml = load_yaml(SERENA_CONFIG_TEMPLATE_FILE)
        save_yaml(config_file_path, loaded_commented_yaml)

    @classmethod
    def _determine_config_file_path(cls) -> str:
        """
        :return: the location where the Serena configuration file is stored/should be stored
        """
        config_path = os.path.join(SerenaPaths().serena_user_home_dir, cls.CONFIG_FILE)

        # if the config file does not exist, check if we can migrate it from the old location
        if not os.path.exists(config_path):
            old_config_path = os.path.join(REPO_ROOT, cls.CONFIG_FILE)
            if os.path.exists(old_config_path):
                log.info(f"Moving Serena configuration file from {old_config_path} to {config_path}")
                os.makedirs(os.path.dirname(config_path), exist_ok=True)
                shutil.move(old_config_path, config_path)

        return config_path

    @classmethod
    def from_config_file(cls, generate_if_missing: bool = True) -> "SerenaConfig":
        """
        Static constructor to create SerenaConfig from the configuration file
        """
        config_file_path = cls._determine_config_file_path()
        cls._ensure_config_file(config_file_path, generate_if_missing)
        cls._restrict_config_file_permissions(config_file_path)
        loaded_commented_yaml = cls._load_config_file(config_file_path)

        # create the configuration instance
        instance = cls(_config_file_path=config_file_path)
        home = Path(config_file_path).parent
        settings = cls._settings_of(config_file_path, loaded_commented_yaml, SavedSettings(home))
        instance._apply_untyped_settings(settings)
        instance._read_projects(loaded_commented_yaml, home)
        instance._apply_typed_settings(settings)
        return instance

    @classmethod
    def _ensure_config_file(cls, config_file_path: str, generate_if_missing: bool) -> None:
        """
        Creates the configuration file from the template if it does not exist.

        :raises FileNotFoundError: if the file does not exist and generate_if_missing is False
        """
        if not os.path.exists(config_file_path):
            if not generate_if_missing:
                raise FileNotFoundError(f"Serena configuration file not found: {config_file_path}")
            log.info(f"Serena configuration file not found at {config_file_path}, autogenerating...")
            cls._generate_config_file(config_file_path)

    @staticmethod
    def _restrict_config_file_permissions(config_file_path: str) -> None:
        """
        Restricts access to the configuration file to its owner's reading and writing, as the file contains secrets.
        """
        if os.name != "posix":
            return
        current_mode = stat.S_IMODE(os.stat(config_file_path).st_mode)
        if current_mode == 0o600:
            return
        try:
            os.chmod(config_file_path, 0o600)
        except Exception as e:
            log.error("Failed to restrict permissions of Serena configuration %s to 0600: %s", config_file_path, e)
        else:
            log.info("Changed permissions of Serena configuration %s from %04o to 0600", config_file_path, current_mode)

    @staticmethod
    def _load_config_file(config_file_path: str) -> CommentedMap:
        """
        :return: the contents of the configuration file
        :raises ValueError: if the file cannot be read
        """
        log.info(f"Loading Serena configuration from {config_file_path}")
        try:
            return load_yaml(config_file_path)
        except Exception as e:
            raise ValueError(f"Error loading Serena configuration from {config_file_path}: {e}") from e

    @classmethod
    def _settings_of(cls, config_file_path: str, loaded_commented_yaml: CommentedMap, saved: SavedSettings) -> dict[str, Any]:
        """
        :return: the configuration file's settings merged with the saved settings, with the settings its legacy keys stand
            for saved, and a persistent authentication secret generated if the setting is explicitly unset
        """
        settings = saved.merged_into(loaded_commented_yaml)
        cls._migrate_legacy_settings(config_file_path, loaded_commented_yaml, settings, saved)
        if not settings.get(SavedSetting.AUTH_SECRET.value):
            settings[SavedSetting.AUTH_SECRET.value] = saved.save_if_unsaved(SavedSetting.AUTH_SECRET, str(uuid4()))
        return settings

    def _apply_untyped_settings(self, settings: dict[str, Any]) -> None:
        """
        Transfers the settings of the fields that require no type conversion, each field's default if it is unset.
        """
        for field_name in self._iter_config_file_mapped_fields_without_type_conversion():
            assert hasattr(self, field_name)
            setattr(self, field_name, settings.get(field_name, get_dataclass_default(SerenaConfig, field_name)))

    def _read_projects(self, loaded_commented_yaml: CommentedMap, home: Path) -> None:
        """
        Reads the projects the configuration file lists and the registrations in the given home hold.

        :raises SerenaConfigError: if the configuration file has no projects key
        """
        if "projects" not in loaded_commented_yaml:
            raise SerenaConfigError("`projects` key not found in Serena configuration. Please update your `serena_config.yml` file.")
        registrations = ProjectRegistrations(home)
        self._project_registrations = registrations
        # the file's projects are registered together once read, so that registrations at different roots run concurrently
        self.projects = self._load_registered_projects(registrations, loaded_commented_yaml["projects"] or [])

    def _apply_typed_settings(self, settings: dict[str, Any]) -> None:
        """
        Transfers the settings of the language backend, the agent interface and the line ending, each its default if unset.
        """
        language_backend = get_dataclass_default(SerenaConfig, "language_backend")
        if SavedSetting.LANGUAGE_BACKEND.value in settings:
            language_backend = LanguageBackendRegistry.get_instance().resolve(settings[SavedSetting.LANGUAGE_BACKEND.value])
        self.language_backend = language_backend

        agent_interface: AgentInterface | None = get_dataclass_default(SerenaConfig, "agent_interface")
        if SavedSetting.AGENT_INTERFACE.value in settings:
            agent_interface = AgentInterface.from_str(settings[SavedSetting.AGENT_INTERFACE.value])
        self.agent_interface = agent_interface

        line_ending_value = settings.get("line_ending")
        self.line_ending = (
            LineEnding.from_str(line_ending_value) if line_ending_value else get_dataclass_default(SerenaConfig, "line_ending")
        )

    @classmethod
    def _migrate_legacy_settings(cls, path: str, configured: CommentedMap, settings: dict[str, Any], saved: SavedSettings) -> None:
        """
        Saves the settings the configuration file's legacy keys stand for, each once, a setting that has a saved value
        keeping it; then removes the legacy keys that no longer stand for a setting from the file.

        :param path: the path of the configuration file
        :param configured: the settings of the configuration file
        :param settings: the settings in effect, which receive the migrated ones
        :param saved: the saved settings
        """
        # the Boolean field "jetbrains"
        if "jetbrains" in configured and SavedSetting.LANGUAGE_BACKEND.value not in settings:
            builtin = BuiltinLanguageBackend.JETBRAINS if configured["jetbrains"] else BuiltinLanguageBackend.LSP
            settings[SavedSetting.LANGUAGE_BACKEND.value] = saved.save_if_unsaved(SavedSetting.LANGUAGE_BACKEND, builtin.get_instance().get_key())

        # the field "gui_log_level"
        if "gui_log_level" in configured and SavedSetting.LOG_LEVEL.value not in settings:
            settings[SavedSetting.LOG_LEVEL.value] = saved.save_if_unsaved(SavedSetting.LOG_LEVEL, configured["gui_log_level"])
        # the field "edit_global_memories", false for read-only global memories
        if "edit_global_memories" in configured and not configured["edit_global_memories"]:
            patterns = [*(configured.get(SavedSetting.READ_ONLY_MEMORY_PATTERNS.value) or []), "global/.*"]
            settings[SavedSetting.READ_ONLY_MEMORY_PATTERNS.value] = saved.save_if_unsaved(SavedSetting.READ_ONLY_MEMORY_PATTERNS, patterns)
        cls._remove_legacy_keys(path, configured)

    @staticmethod
    def _remove_legacy_keys(config_file_path: str, configured: CommentedMap) -> None:
        """
        Removes the keys "gui_log_level", "edit_global_memories" and "ls_priorities" from the configuration file once their
        settings are saved, re-saving the file only when it holds one of them, so that a clean file is left as it is.

        :param config_file_path: the path of the configuration file
        :param configured: the settings of the configuration file, from which the keys are removed
        """
        legacy_keys = [key for key in ("gui_log_level", "edit_global_memories", "ls_priorities") if key in configured]
        if not legacy_keys:
            return
        for key in legacy_keys:
            del configured[key]
        log.info("Removing the legacy keys %s from the Serena configuration %s", legacy_keys, config_file_path)
        save_yaml(config_file_path, configured)

    def _load_registered_projects(self, registrations: ProjectRegistrations, listed: list[str]) -> list[RegisteredProject]:
        """
        Loads the projects the configuration file lists and the registrations hold, skipping those that cannot be loaded.

        :param registrations: the registrations of this configuration
        :param listed: the roots the configuration file lists
        :return: the loaded projects, in the order :meth:`ProjectRegistrations.load` gives their roots
        """
        loaded = [self._load_registered_project(path, registrations) for path in registrations.load(listed)]
        return [project for project in loaded if project is not None]

    def _load_registered_project(self, path: Path, registrations: ProjectRegistrations) -> RegisteredProject | None:
        """
        :param path: a registered root or legacy project configuration file
        :param registrations: the registrations a legacy project's root is added to on its first save
        :return: the project the path names; None if it names none or its configuration cannot be read
        """
        if not self._names_project(path):
            return None
        if path.is_file():
            legacy = self._read_legacy_project_config_file(path, registrations)
            return None if legacy is None else RegisteredProject(project_root=str(legacy[0]), project_config=legacy[1])
        try:
            return RegisteredProject.from_project_root(path, serena_config=self)
        except Exception as e:
            log.error(
                "Failed to load project configuration for %s: %s. This project will be skipped. Fix or delete its "
                ".serena/project.yml (or remove the project from Serena's configuration) to re-enable it.",
                path,
                e,
            )
            return None

    def _names_project(self, path: Path) -> bool:
        """
        :param path: a registered root or legacy project configuration file
        :return: whether the path is accessible and is a legacy project configuration file or a directory holding a project
            configuration; if not, the reason is logged
        """
        try:
            path_exists = path.exists()
        except OSError as e:
            log.warning(f"Project path {path} is not accessible ({e}), skipping.")
            return False
        if not path_exists or (path.is_dir() and not os.path.isfile(self.get_project_yml_location(str(path)))):
            log.warning(f"Project path {path} does not exist or no associated project configuration file found, skipping.")
            return False
        return True

    @classmethod
    def _read_legacy_project_config_file(cls, path: Path, registrations: ProjectRegistrations) -> "tuple[Path, ProjectConfig] | None":
        """
        Reads a legacy project configuration file (a YAML file naming the project root) where it is, writing nothing. The
        configuration read moves the file to the project's configuration file and registers the root on its first save.

        :param path: the path to the legacy project configuration file
        :param registrations: the registrations the root is added to on the first save
        :return: the resolved project root and its configuration, or None if the file cannot be read
        """
        log.info(f"Found legacy project configuration file {path}; its first save moves it to the in-project configuration.")
        try:
            data, _ = ProjectConfig._load_yaml_dict(str(path))
            if "project_name" not in data:
                data["project_name"] = path.stem
            project_root = Path(data["project_root"]).resolve()
            project_config = ProjectConfig._from_dict(data, local_override_keys=[])
        except Exception as e:
            log.error(f"Error reading legacy project configuration file {path}: {e}")
            return None
        project_config._legacy_migration = functools.partial(cls._move_legacy_project_config_file, path, project_root, registrations)
        return project_root, project_config

    @staticmethod
    def _move_legacy_project_config_file(path: Path, project_root: Path, registrations: ProjectRegistrations, project_yml_path: str) -> None:
        """
        Registers the root of a legacy project configuration file, then moves the file to the project's configuration file.
        Registered before the move: a migration ended between the two still finds the legacy file next time, while the
        registered root has no configuration file yet and is skipped.

        :param path: the legacy project configuration file
        :param project_root: the resolved root it names
        :param registrations: the registrations the root is added to
        :param project_yml_path: the project's configuration file
        """
        registrations.register(project_root)
        os.makedirs(os.path.dirname(project_yml_path), exist_ok=True)
        shutil.move(str(path), project_yml_path)

    def set_builtin_language_backend(self, backend: BuiltinLanguageBackend) -> None:
        """
        Sets the built-in language backend to use for code understanding features.

        :param backend: the language backend to set
        """
        self.language_backend = backend.get_instance()

    @classmethod
    def init(cls, builtin_language_backend: BuiltinLanguageBackend) -> "SerenaConfig":
        """
        Supports the config initialisation CLI command, allowing the user to configure fundamental settings before
        the first launch.

        :param builtin_language_backend: the language backend to use
        :return: the created SerenaConfig instance
        """
        config = cls.from_config_file()
        config.language_backend = builtin_language_backend.get_instance()
        if config.config_file_path is not None:
            SavedSettings(Path(config.config_file_path).parent).save(SavedSetting.LANGUAGE_BACKEND, config.language_backend.get_key())
        return config

    def with_headless_mode_overrides(self) -> "SerenaConfig":
        """
        Modifies this instance to apply overrides for headless mode, where any GUI/user interaction-based features are disabled.
        This is intended to be applied for cases where a `SerenaConfig` instance is needed to instantiate a `SerenaAgent` instance
        while the user is not expected to interact with the system (e.g. a CLI command or a test).

        :return: the instance with overrides applied for headless mode
        """
        self.gui_log_window = False
        self.web_dashboard = False
        self.jetbrains_launch_command = None
        return self

    @property
    def project_paths(self) -> list[str]:
        return sorted(str(project.project_root) for project in self.projects)

    @property
    def project_names(self) -> list[str]:
        return sorted(project.project_config.project_name for project in self.projects)

    def get_registered_project(self, project_root_or_name: str, autoregister: bool = False) -> Optional[RegisteredProject]:
        """
        :param project_root_or_name: path to the project root or the name of the project
        :param autoregister: whether to auto-register projects that are not yet registered in Serena's global configuration
            but have an existing project configuration file. Project configuration files are never auto-generated.
        :return: the registered project, or None if not found
        """
        project = self._find_registered_by_name(project_root_or_name)
        if project is None and os.path.isdir(project_root_or_name):
            project = self.projects.find_by_root(project_root_or_name)
        if project is None and autoregister:
            project = self._autoregister(project_root_or_name)
        return project

    def _find_registered_by_name(self, name: str) -> Optional[RegisteredProject]:
        """
        :param name: a name that may be a project's
        :return: the one registered project of that name, or None if no registered project has it
        :raises ValueError: if several registered projects have the name
        """
        candidates = self.projects.find_by_name(name)
        if len(candidates) > 1:
            raise ValueError(
                f"Multiple projects found with name '{name}'. Please reference it by location instead. "
                f"Locations: {[p.project_root for p in candidates]}"
            )
        return candidates[0] if candidates else None

    def _autoregister(self, project_root: str) -> Optional[RegisteredProject]:
        """
        :param project_root: the root of a project that is not registered
        :return: the project registered from the project configuration file it has, or None if it has none; no project
            configuration file is generated
        """
        if not os.path.isfile(self.get_project_yml_location(project_root)):
            return None
        return self.add_registered_project(RegisteredProject.from_project_root(project_root, serena_config=self))

    def get_project(self, project_root_or_name: str) -> Optional["Project"]:
        registered_project = self.get_registered_project(project_root_or_name)
        if registered_project is None:
            return None
        else:
            return registered_project.get_project_instance(serena_config=self)

    def add_registered_project(self, registered_project: RegisteredProject) -> RegisteredProject:
        """
        Adds a registered project, persisting its registration, and then starts the detection of its languages that its
        configuration's first write left pending, so that the detection finds the project registered.

        :param registered_project: the project to add
        :return: the project registered at the project's root: the given one, unless another was registered there before,
            in which case nothing is added
        """

        registrations = self._registrations()
        persist = None if registrations is None else lambda: registrations.register(registered_project.project_root)
        registered_project = self.projects.register(registered_project, persist)
        ProjectConfig._resume_pending_detection(
            registered_project.project_root, self.get_project_yml_location(registered_project.project_root), self
        )
        return registered_project

    def remove_registered_project(self, registered_project: RegisteredProject) -> None:
        """
        Removes the given registered project, persisting its removal.
        Only the registry entry is removed; the project's own files, including its project
        configuration file, are left untouched.

        Unlike :meth:`remove_project`, which resolves the project by name, this removes the
        given entry itself and is therefore unambiguous when several registered projects
        share a name.

        :param registered_project: the project to remove, which must be an element of :attr:`projects`
        """

        registrations = self._registrations()

        def persist() -> None:
            if registrations is not None:
                registrations.unregister(registered_project.project_root)

        if not self.projects.unregister(registered_project, persist):
            raise ValueError(f"{registered_project} is not registered")

    def add_project_from_path(self, project_root: Path | str) -> "Project":
        """
        Adds a new project to the Serena configuration from a given path, auto-generating the project
        with defaults if it does not exist.
        Will raise a FileExistsError if a project already exists at the path.

        :param project_root: the path to the project to add
        :return: the project that was added
        """
        project_root = self._existing_directory(project_root)
        already_registered_project = self.projects.find_by_root(project_root)
        if already_registered_project is not None:
            raise self._already_added(project_root, already_registered_project)

        new_project = self._create_project(project_root)
        new_registered_project = RegisteredProject.from_project_instance(new_project)
        registered_project = self.add_registered_project(new_registered_project)
        if registered_project is not new_registered_project:
            raise self._already_added(project_root, registered_project)
        return new_project

    @staticmethod
    def _already_added(project_root: Path, registered_project: RegisteredProject) -> FileExistsError:
        """
        :return: the refusal to add a project at a root where the given project is registered
        """
        return FileExistsError(f"Project with path {project_root} was already added with name '{registered_project.project_name}'.")

    def get_or_register_project_from_path(self, project_root: Path | str) -> RegisteredProject:
        """
        Returns the project registered at the given path, adding one there first as :meth:`add_project_from_path` does if
        there is none. Callers registering the same new path at the same time all receive the one project added.

        :param project_root: the path to the project
        :return: the project registered at the path
        """
        project_root = self._existing_directory(project_root)
        return self.projects.get_or_register(
            project_root,
            lambda: self.add_registered_project(RegisteredProject.from_project_instance(self._create_project(project_root))),
        )

    @staticmethod
    def _existing_directory(path: Path | str) -> Path:
        """
        :param path: a path that must name an existing directory
        :return: the resolved path
        """
        resolved = Path(path).resolve()
        if not resolved.exists():
            raise FileNotFoundError(f"Error: Path does not exist: {resolved}")
        if not resolved.is_dir():
            raise FileNotFoundError(f"Error: Path is not a directory: {resolved}")
        return resolved

    def _create_project(self, project_root: Path) -> "Project":
        """
        :param project_root: the resolved root of the project
        :return: a newly created project at the root, whose configuration is auto-generated if it does not exist
        """
        from ..project import Project

        self.place_data_folder_outside_project(project_root)

        project_config = ProjectConfig.load(project_root, serena_config=self, autogen=ProjectConfigAutoGenerationMode.SYNCHRONOUS)

        return Project(
            project_root=str(project_root),
            project_config=project_config,
            is_newly_created=True,
            serena_config=self,
        )

    def remove_project(self, project_name: str) -> None:
        # remove the first project registered with the desired name
        candidates = self.projects.find_by_name(project_name)
        if not candidates:
            raise ValueError(f"Project '{project_name}' not found in Serena configuration; valid project names: {self.project_names}")
        self.remove_registered_project(candidates[0])

    def is_dashboard_opened_on_launch(self) -> bool:
        """
        Returns whether the web dashboard is to be opened on launch
        """
        if self.web_dashboard_open_on_launch is None:  # not yet configured, so show on first launch
            return True
        return self.web_dashboard_open_on_launch

    def save_web_dashboard_open_on_launch(self, value: bool) -> None:
        """Save the dashboard launch preference without persisting transient configuration overrides."""
        # persist the preference alone, in its own file
        if self.config_file_path is not None:
            SavedSettings(Path(self.config_file_path).parent).save(SavedSetting.WEB_DASHBOARD_OPEN_ON_LAUNCH, value)

        # update the running configuration only after persistence succeeds
        self.web_dashboard_open_on_launch = value

    def _registrations(self) -> ProjectRegistrations | None:
        """
        :return: the registration files beside the configuration file, None for a configuration without a file
        """
        if self.config_file_path is None:
            return None
        if self._project_registrations is None:
            self._project_registrations = ProjectRegistrations(Path(self.config_file_path).parent)
        return self._project_registrations

    @staticmethod
    def _resolve_serena_folder_location(template: str, placeholders: dict[str, str]) -> str:
        """
        Resolves a folder location template by replacing known ``$placeholder`` tokens
        and raising on any unrecognised ones.

        :param template: the template string (e.g. ``"$projectDir/.serena"``)
        :param placeholders: mapping from placeholder name (without ``$``) to replacement value
        :return: the resolved absolute path
        :raises SerenaConfigError: if the template contains an unknown ``$placeholder``
        """

        def _replace(match: re.Match[str]) -> str:
            name = match.group(1)
            if name not in placeholders:
                raise SerenaConfigError(
                    f"Unknown placeholder '${name}' in project_serena_folder_location. "
                    f"Supported placeholders: {', '.join('$' + k for k in placeholders)}"
                )
            return placeholders[name]

        result = re.sub(r"\$([A-Za-z_]\w*)", _replace, template)
        return os.path.abspath(result)

    def get_configured_project_serena_folder(self, project_root: str | Path) -> str:
        """
        Returns the resolved absolute path to the .serena data folder for a project,
        applying placeholder substitution to ``project_serena_folder_location``
        without any fallback logic.

        :param project_root: the absolute path to the project root directory
        :return: the resolved absolute path to the project's .serena folder
        :raises SerenaConfigError: if the template contains an unknown placeholder
        """
        project_folder_name = Path(project_root).name
        placeholders = {
            "projectDir": str(project_root),
            "projectFolderName": project_folder_name,
        }
        return self._resolve_serena_folder_location(self.project_serena_folder_location, placeholders)

    def get_project_serena_folder(self, project_root: str | Path) -> str:
        """
        Resolves the location of the project's .serena data folder using fallback logic:

        1. If the folder at the configured path (``project_serena_folder_location``) holds a project.yml, use it.
        2. Otherwise, if the folder at the default location inside the project root holds one, use that.
        3. Otherwise, if a folder exists in the serena home directory (:meth:`get_home_project_serena_folder`), use that.
        4. Otherwise, use the folder that exists at the configured path, then the one at the default location.
        5. If none exists, return the configured path (for creation).

        :param project_root: the absolute path to the project root directory
        :return: the resolved absolute path to the .serena data folder
        :raises SerenaConfigError: if the configured template contains an unknown placeholder
        """
        configured_path = self.get_configured_project_serena_folder(project_root)
        default_path = os.path.join(str(project_root), SERENA_MANAGED_DIR_NAME)
        for folder in (configured_path, default_path):
            if self._holds_project_yml(folder):
                return folder
        home_path = self.get_home_project_serena_folder(project_root)
        if os.path.isdir(home_path):
            return home_path
        if os.path.isdir(configured_path):
            return configured_path
        if configured_path != default_path and os.path.isdir(default_path):
            return default_path
        return configured_path

    @classmethod
    def _holds_project_yml(cls, folder: str) -> bool:
        """
        :param folder: the path of a project's data folder
        :return: whether the folder holds a project.yml
        """
        return os.path.isfile(os.path.join(folder, ProjectConfig.SERENA_PROJECT_FILE))

    def place_data_folder_outside_project(self, project_root: str | Path) -> None:
        """
        Creates the data folder of a project outside its directory when the directory holds no project.yml, so that
        activating the directory writes nothing inside it. A configured location outside the project directory is
        created where it is configured, so that it is resolved ahead of a data folder inside the project that holds no
        project.yml; for any other location, the folder is created in the serena home directory.

        :param project_root: the absolute path to the project root directory
        """
        configured_path = self.get_configured_project_serena_folder(project_root)
        default_path = os.path.join(str(project_root), SERENA_MANAGED_DIR_NAME)
        if self._holds_project_yml(configured_path) or self._holds_project_yml(default_path):
            return
        if not Path(configured_path).resolve().is_relative_to(Path(project_root).resolve()):
            os.makedirs(configured_path, exist_ok=True)
            return
        os.makedirs(self.get_home_project_serena_folder(project_root), exist_ok=True)

    @staticmethod
    def get_home_project_serena_folder(project_root: str | Path) -> str:
        """
        Returns the location in the serena home directory of the data folder of a project whose directory holds
        none of its own. The folder is named after the project directory and a digest of its absolute path, so that
        two directories of the same name never share one.

        :param project_root: the absolute path to the project root directory
        :return: the absolute path of the project's data folder in the serena home directory
        """
        resolved_root = str(Path(project_root).resolve())
        digest = hashlib.sha256(resolved_root.encode("utf-8")).hexdigest()[:16]
        return os.path.join(SerenaPaths().serena_user_home_dir, "projects", f"{Path(resolved_root).name}-{digest}")

    def get_project_yml_location(self, project_root: str | Path) -> str:
        """
        Returns the resolved absolute path to the project.yml configuration file,
        based on the resolved .serena data folder (with fallback logic).

        :param project_root: the absolute path to the project root directory
        :return: the resolved absolute path to the project's project.yml file
        """
        serena_folder = self.get_project_serena_folder(project_root)
        return os.path.join(serena_folder, ProjectConfig.SERENA_PROJECT_FILE)

    def propagate_settings(self) -> None:
        """
        Propagate settings from this configuration to individual components that are statically configured
        """
        from serena.jetbrains.jetbrains_plugin_client import JetBrainsPluginClient

        JetBrainsPluginClient.set_server_address(self.jetbrains_plugin_server_address)

    def is_trusted_project_path(self, project_root: str | Path) -> bool:
        """
        Checks if the given project root path matches any of the trusted project root patterns.

        :param project_root: the path to the project root directory
        :return: True if the project root is trusted, False otherwise
        """
        project_root_str = str(project_root)
        for pattern in self.trusted_project_path_patterns:
            if GlobMatcher(pattern).matches(project_root_str):
                return True
        return False

    def determine_agent_interface(self, project_config: "ProjectConfig | None" = None, log_choice: bool = False) -> AgentInterface:
        """
        Determines the effective agent interface: the project configuration takes precedence over the global configuration;
        if neither configures an interface, the tool interface is used.

        :param project_config: the configuration of the project to be activated, if any
        :param log_choice: whether to log the choice
        :return: the effective agent interface
        """
        if project_config is not None and project_config.agent_interface is not None:
            agent_interface, source = project_config.agent_interface, "project configuration"
        elif self.agent_interface is not None:
            agent_interface, source = self.agent_interface, "global configuration"
        else:
            agent_interface, source = AgentInterface.TOOLS, "default"
        if log_choice:
            log.info(f"Using agent interface '{agent_interface.value}' ({source})")
        return agent_interface

    def determine_language_backend(self, project_config: ProjectConfig | None = None, log_choice: bool = False) -> LanguageBackend:
        language_backend = self.language_backend
        if project_config and project_config.language_backend is not None:
            language_backend = project_config.language_backend
            if log_choice:
                log.info(f"Using language backend as configured in project: {language_backend.name}")
        else:
            if log_choice:
                log.info(f"Using language backend from global configuration: {language_backend.name}")
        return language_backend

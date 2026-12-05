# SPDX-License-Identifier: GPL-3.0-or-later

import itertools
import logging
import os
import re
import shutil
import sys
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Literal

from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer
from watchdog.observers.api import BaseObserver, ObservedWatch

from serena.config.serena_config import (
    SerenaPaths,
)
from serena.constants import SERENA_FILE_ENCODING
from serena.util.file_system import walk_dir_entries, write_file_atomic
from serena.util.text_utils import ContentReplacer
from solidlsp.util.elected_slot import ElectedSlot

from .memory_reference_analysis import (
    MEMORY_REF_PREFIX,
    AutofixReport,
    MemoryReferenceAnalyzer,
    ReferentialIntegrityReport,
)

log = logging.getLogger(__name__)


class _MemoryVersion(FileSystemEventHandler):
    """
    The version of a memory directory's content: a number that a change to the directory advances, whether serena makes
    it or the kernel's file-system events report it. Each advance stores a number no earlier advance stored, so a version
    read before a change differs from every version read after it.
    """

    _ENDED = object()
    """the claim of :attr:`watched` that ends the watching, after which no claimant schedules a watch"""

    def __init__(self) -> None:
        self._numbers = itertools.count(1)
        self.value = 0
        self.watched = ElectedSlot[object]()
        """elects the one claimant that schedules the directory's watch, or the end of the watching; held once claimed"""
        self.is_watched = False
        self._ended = False
        self._watch: ObservedWatch | None = None
        """the watch scheduled, once its claimant has it"""
        self._unwatched = ElectedSlot[object]()
        """elects the one party, the claimant or the end, that takes this version's handler off the watch"""
        self._callbacks: list[Callable[[], None]] = []

    def advance(self) -> None:
        self.value = next(self._numbers)
        for callback in self._callbacks:
            callback()

    def on_change(self, callback: Callable[[], None]) -> None:
        self._callbacks.append(callback)

    def on_any_event(self, event: FileSystemEvent) -> None:
        self.advance()

    def watch(self, directory: Path) -> bool:
        """
        Watches the directory once, unless the watching has ended (see :meth:`end`): the claimant elected schedules the
        watch.

        :param directory: the memory directory
        :return: whether the directory is watched, so that a version read now reflects every later change
        """
        if not self.is_watched and not self._ended:
            candidate = object()
            if self.watched.claim(candidate) is candidate:
                try:
                    self._watch = _memory_observer().schedule(self, str(directory), recursive=True)
                    self.is_watched = True
                except OSError as e:
                    # an absent directory is watched once it exists: the next claimant tries again
                    log.debug("Could not watch the memory directory %s, so its memories are read anew: %s", directory, e)
                    self.watched.vacate()
                # an end that came before the watch was in place leaves taking the handler off to this claimant
                if self._ended:
                    self._unwatch()
        return self.is_watched and not self._ended

    def end(self) -> None:
        """
        Ends the watching of the directory: no change reported by the kernel advances the version any more, no watch is
        scheduled anew, and the version reads as not watched from now on.
        """
        self._ended = True
        if self.watched.claim(self._ENDED) is not self._ENDED:
            self._unwatch()

    def _unwatch(self) -> None:
        """
        Takes this version's handler off its watch, once, if the watch was scheduled. The watch itself stays: another
        version of the same directory shares it.
        """
        watch, claimant = self._watch, object()
        if watch is not None and self._unwatched.claim(claimant) is claimant:
            _memory_observer().remove_handler_for_watch(self, watch)


_OBSERVER = ElectedSlot[BaseObserver]()
_GLOBAL_MEMORY_VERSION = _MemoryVersion()


def _memory_observer() -> BaseObserver:
    """
    :return: the one observer of the memory directories' file-system events (FSEvents on macOS, without coalescing
        latency), started by the claimant elected to create it
    """
    observer = _OBSERVER.held()
    if observer is None:
        if sys.platform == "darwin":
            from watchdog.observers.fsevents import FSEventsObserver

            candidate: BaseObserver = FSEventsObserver(latency=0.0)
        else:
            candidate = Observer()
        candidate.daemon = True
        observer = _OBSERVER.claim(candidate)
        if observer is candidate:
            observer.start()
    return observer


class MemoryManager:
    GLOBAL_TOPIC = "global"
    _global_memory_dir = SerenaPaths().global_memories_path
    _MEMORY_REF_PREFIX = MEMORY_REF_PREFIX

    def __init__(
        self,
        serena_data_folder: str | Path | None,
        read_only_memory_patterns: Sequence[str] = (),
        ignored_memory_patterns: Sequence[str] = (),
    ):
        """
        :param serena_data_folder: the absolute path to the project's .serena data folder
        :param read_only_memory_patterns: whether to allow writing global memories in tool execution contexts
        :param ignored_memory_patterns: regex patterns for memories to completely exclude from listing, reading, and writing.
            Matching memories will not appear in list_memories or activate_project output and cannot be accessed
            via read_memory or write_memory. Use read_file on the raw path to access ignored memory files.
        """
        self._project_memory_dir: Path | None = None
        if serena_data_folder is not None:
            self._project_memory_dir = Path(serena_data_folder) / "memories"
            self._project_memory_dir.mkdir(parents=True, exist_ok=True)
        self._encoding = SERENA_FILE_ENCODING
        self._read_only_memory_patterns = [re.compile(pattern) for pattern in set(read_only_memory_patterns)]
        self._ignored_memory_patterns = [re.compile(pattern) for pattern in set(ignored_memory_patterns)]
        self._project_version = _MemoryVersion()

    def _is_read_only_memory(self, name: str) -> bool:
        for pattern in self._read_only_memory_patterns:
            if pattern.fullmatch(name):
                return True
        return False

    def _is_ignored_memory(self, name: str) -> bool:
        for pattern in self._ignored_memory_patterns:
            if pattern.fullmatch(name):
                return True
        return False

    def _check_not_ignored(self, name: str) -> None:
        if self._is_ignored_memory(name):
            raise ValueError(
                f"Memory '{name}' matches an ignored_memory_patterns pattern and cannot be accessed. "
                f"Use the read_file tool on the raw file path instead."
            )

    def _is_global(self, name: str) -> bool:
        return name == self.GLOBAL_TOPIC or name.startswith(self.GLOBAL_TOPIC + "/")

    @classmethod
    def _sanitize_name(cls, name: str) -> str:
        """Corrects the name for common mistakes made by LLMs (``mem:`` prefix, ``.md`` suffix, OS-specific separators)."""
        name = name.removeprefix(cls._MEMORY_REF_PREFIX)
        if name.endswith(".md"):
            name = name[:-3]
        return name.replace(os.sep, "/")

    @classmethod
    def _add_reference_prefix(cls, name: str) -> str:
        name = cls._sanitize_name(name)
        return cls._MEMORY_REF_PREFIX + name

    MEMORY_MAINTENANCE_NAME: str = "memory_maintenance"
    _MEMORY_MAINTENANCE_TEMPLATE_PATH: Path = SerenaPaths().get_resource_path("memory_maintenance.md")

    def ensure_memory_maintenance_memory(self) -> str:
        """
        Ensures a memory describing how memories should be maintained exists for this project,
        and returns the name to reference it by.

        Precedence:

        1. If a global copy exists at ``global/memory_maintenance``, return that name; no
           project copy is created (the global version takes precedence).
        2. Else if a project copy already exists, return its name unchanged.
        3. Else seed a project copy from the package-shipped template and return that name.

        Existing memory files are never overwritten; users may have customized them. To
        refresh from the shipped template, delete the existing memory first.

        :return: the bare name to reference the maintenance memory by (without the ``mem:``
            prefix); either ``"global/memory_maintenance"`` or ``"memory_maintenance"``.
        :raises FileNotFoundError: if the shipped template is missing on disk.
        :raises AssertionError: if this manager has no associated project directory.
        """
        global_name = f"{self.GLOBAL_TOPIC}/{self.MEMORY_MAINTENANCE_NAME}"
        if self.get_memory_file_path(global_name).exists():
            return global_name
        if self.get_memory_file_path(self.MEMORY_MAINTENANCE_NAME).exists():
            return self.MEMORY_MAINTENANCE_NAME

        # seed a project copy from the shipped template
        template_path = self._MEMORY_MAINTENANCE_TEMPLATE_PATH
        if not template_path.exists():
            raise FileNotFoundError(f"Memory maintenance template not found at {template_path}")
        content = template_path.read_text(encoding=self._encoding)
        self.save_memory(self.MEMORY_MAINTENANCE_NAME, content, is_tool_context=False)
        return self.MEMORY_MAINTENANCE_NAME

    def rename_references_to_memory(self, content: str, old_name: str, new_name: str) -> tuple[str, int]:
        r"""
        Replaces all occurrences of a memory reference (e.g. ``mem:foo``) in ``content`` with
        the reference to ``new_name``.

        Matches only references whose name is exactly ``old_name``: the match must not be
        embedded in a longer memory name. A memory name consists of the character class
        ``[A-Za-z0-9_\\-/]`` (alphanumerics, underscore, hyphen, slash for topic separation),
        which determines the boundary of the match. The surrounding delimiters (backticks,
        quotes, parentheses, whitespace, etc.) are intentionally unconstrained.

        :param content: the text to search through
        :param old_name: the memory name being renamed away from (without the ``mem:`` prefix)
        :param new_name: the memory name being renamed to (without the ``mem:`` prefix)
        :return: a tuple of (updated content, number of replacements made)
        """
        # define the character class that constitutes a memory name; matches inside such a run are not real references
        name_char = r"[A-Za-z0-9_\-/]"
        ref_old = self._add_reference_prefix(old_name)
        ref_new = self._add_reference_prefix(new_name)

        # build a pattern that anchors the reference on both sides so it cannot be embedded inside a longer name
        pattern = rf"(?<!{name_char}){re.escape(ref_old)}(?!{name_char})"

        # use a callable replacement to avoid backreference interpretation of characters in ref_new
        return re.subn(pattern, lambda _m: ref_new, content)

    def _resolve_memory_path(self, base_dir: Path, parts: Sequence[str]) -> Path:
        """
        Builds the ``*.md`` path for ``parts`` under ``base_dir``, and guarantees the result stays inside
        ``base_dir``.

        The containment check is a defense-in-depth backstop for :meth:`get_memory_file_path`'s
        up-front segment validation: even if a crafted name slipped through, the built path must
        never escape the memories sandbox (which would let an agent read/write/delete arbitrary
        files). It is deliberately *lexical* (``normpath``, no symlink
        resolution): directory symlinks placed inside the memories folder are a supported way to
        share memories (e.g. a monorepo symlinking each submodule's memory dir), and those must
        keep resolving to their targets at I/O time.
        """
        filename = f"{parts[-1]}.md"
        subdir = base_dir if len(parts) == 1 else base_dir.joinpath(*parts[:-1])
        candidate = subdir / filename
        base_norm = Path(os.path.normpath(base_dir))
        if not Path(os.path.normpath(candidate)).is_relative_to(base_norm):
            raise ValueError(f"Memory name resolves outside the memories directory. Got: {'/'.join(parts)}")
        return candidate

    def get_memory_file_path(self, name: str) -> Path:
        name = self._sanitize_name(name)
        parts = name.split("/")

        if ".." in parts or "." in parts:
            raise ValueError(f"Memory name cannot contain '.' or '..' segments, a forbidden path segment. Got: {name}")

        # Reject absolute names and empty path segments: pathlib discards the base directory when
        # joined with an absolute path (e.g. "/etc/cron.d/backdoor" would reset to "/etc/cron.d"),
        # letting a memory name escape the sandbox. A leading "/" produces an empty first segment.
        if os.path.isabs(name) or "" in parts:
            raise ValueError(f"Memory name cannot be absolute or contain empty path segments, each a forbidden path segment. Got: {name}")

        if self._is_global(name):
            if name == self.GLOBAL_TOPIC:
                raise ValueError(
                    f'Bare "{self.GLOBAL_TOPIC}" is not a valid memory name. Use "{self.GLOBAL_TOPIC}/<name>" to address a global memory.'
                )
            # Strip "global/" prefix and resolve against global dir
            sub_name = name[len(self.GLOBAL_TOPIC) + 1 :]
            return self._resolve_memory_path(self._global_memory_dir, sub_name.split("/"))

        # Project-local memory
        assert self._project_memory_dir is not None, "Project dir was not passed at initialization"
        return self._resolve_memory_path(self._project_memory_dir, parts)

    def _check_write_access(self, name: str, is_tool_context: bool) -> None:
        # in tool context, memories can be read-only
        if is_tool_context and self._is_read_only_memory(name):
            raise PermissionError(f"Attempted to write to read_only memory: '{name}')")

    def load_memory(self, name: str) -> str:
        name = self._sanitize_name(name)
        self._check_not_ignored(name)
        memory_file_path = self.get_memory_file_path(name)
        if not memory_file_path.exists():
            raise FileNotFoundError(f"Memory named '{name}' not found")
        with open(memory_file_path, encoding=self._encoding) as f:
            return f.read()

    def version(self) -> tuple[int, int] | None:
        """
        :return: the version of the memories, which every later change to them, made by serena or outside it, changes;
            None while a memory directory is not watched, so that a reader then reads the memories anew
        """
        project_watched = self._project_memory_dir is None or self._project_version.watch(self._project_memory_dir)
        global_watched = _GLOBAL_MEMORY_VERSION.watch(self._global_memory_dir)
        if not (project_watched and global_watched):
            return None
        return self._project_version.value, _GLOBAL_MEMORY_VERSION.value

    def on_version_change(self, callback: Callable[[], None]) -> None:
        """
        :param callback: called after each change of the version of the project's memories
        """
        self._project_version.on_change(callback)

    def close(self) -> None:
        """
        Ends the watch of the project's memory directory, so that the memories' version is no longer followed: from now on
        :meth:`version` returns None.
        """
        self._project_version.end()

    def _change(self, names: Sequence[str], operation: Callable[..., object], *args: object, **kwargs: object) -> None:
        """
        Runs an operation changing the files of the named memories, then advances the version of the memories each
        belongs to.
        """
        operation(*args, **kwargs)
        for name in names:
            (_GLOBAL_MEMORY_VERSION if self._is_global(name) else self._project_version).advance()

    def save_memory(self, name: str, content: str, is_tool_context: bool) -> str:
        name = self._sanitize_name(name)
        self._check_not_ignored(name)
        self._check_write_access(name, is_tool_context)
        memory_file_path = self.get_memory_file_path(name)
        memory_file_path.parent.mkdir(parents=True, exist_ok=True)
        self._change([name], write_file_atomic, str(memory_file_path), content, encoding=self._encoding)
        return f"Memory {name} written."

    class MemoriesList:
        def __init__(self) -> None:
            self.memories: list[str] = []
            self.read_only_memories: list[str] = []

        def __len__(self) -> int:
            return len(self.memories) + len(self.read_only_memories)

        def add(self, memory_name: str, is_read_only: bool) -> None:
            if is_read_only:
                self.read_only_memories.append(memory_name)
            else:
                self.memories.append(memory_name)

        def extend(self, other: "MemoryManager.MemoriesList") -> None:
            self.memories.extend(other.memories)
            self.read_only_memories.extend(other.read_only_memories)

        def to_dict(self) -> dict[str, list[str]]:
            result = {}
            if self.memories:
                result["memories"] = sorted(self.memories)
            if self.read_only_memories:
                result["read_only_memories"] = sorted(self.read_only_memories)
            return result

        def get_full_list(self) -> list[str]:
            return sorted(self.memories + self.read_only_memories)

    @staticmethod
    def _iter_memory_files(search_dir: Path) -> Iterator[Path]:
        """Yields every ``*.md`` file under ``search_dir``, descending into symlinked directories.

        Directory symlinks must be followed so that memories shared via symlink are discovered
        (e.g. a monorepo whose ``.serena/memories`` folder symlinks each submodule's memory
        directory, making them addressable as ``<submodule>/<name>``). The walk enters each real
        directory at most once, so a link back into the memories folder lists no memory twice.
        """
        for root, _dirs, files in walk_dir_entries(str(search_dir), followlinks=True):
            for file in files:
                if file.name.endswith(".md"):
                    yield Path(root) / file.name

    def _list_memories(self, search_dir: Path, base_dir: Path, prefix: str = "") -> MemoriesList:
        result = self.MemoriesList()
        if not search_dir.exists():
            return result
        for md_file in self._iter_memory_files(search_dir):
            rel = str(md_file.relative_to(base_dir).with_suffix("")).replace(os.sep, "/")
            memory_name = prefix + rel
            if self._is_ignored_memory(memory_name):
                continue
            result.add(memory_name, is_read_only=self._is_read_only_memory(memory_name))
        return result

    def list_global_memories(self, subtopic: str = "") -> MemoriesList:
        dir_path = self._global_memory_dir
        if subtopic:
            dir_path = dir_path / subtopic.replace("/", os.sep)
        return self._list_memories(dir_path, self._global_memory_dir, self.GLOBAL_TOPIC + "/")

    def list_project_memories(self, topic: str = "") -> MemoriesList:
        assert self._project_memory_dir is not None, "Project dir was not passed at initialization"
        dir_path = self._project_memory_dir
        if topic:
            dir_path = dir_path / topic.replace("/", os.sep)
        return self._list_memories(dir_path, self._project_memory_dir)

    def list_memories(self, topic: str = "") -> MemoriesList:
        """
        Lists all memories, optionally filtered by topic.
        If the topic is omitted, both global and project-specific memories are returned.
        """
        memories: MemoryManager.MemoriesList

        if topic:
            if self._is_global(topic):
                topic_parts = topic.split("/")
                subtopic = "/".join(topic_parts[1:])
                memories = self.list_global_memories(subtopic=subtopic)
            else:
                memories = self.list_project_memories(topic=topic)
        else:
            memories = self.list_project_memories()
            memories.extend(self.list_global_memories())

        return memories

    def delete_memory(self, name: str, is_tool_context: bool) -> str:
        name = self._sanitize_name(name)
        self._check_not_ignored(name)
        self._check_write_access(name, is_tool_context)
        memory_file_path = self.get_memory_file_path(name)
        if not memory_file_path.exists():
            return f"Memory {name} not found."
        self._change([name], memory_file_path.unlink)
        return f"Memory {name} deleted."

    def move_memory(self, old_name: str, new_name: str, is_tool_context: bool) -> str:
        """
        Rename or move a memory file.
        Moving between global and project scope (e.g. "global/foo" -> "bar") is supported.
        """
        old_name = self._sanitize_name(old_name)
        new_name = self._sanitize_name(new_name)
        self._check_not_ignored(old_name)
        self._check_not_ignored(new_name)
        self._check_write_access(old_name, is_tool_context)
        self._check_write_access(new_name, is_tool_context)

        old_path = self.get_memory_file_path(old_name)
        new_path = self.get_memory_file_path(new_name)

        if not old_path.exists():
            raise FileNotFoundError(f"Memory {old_name} not found.")
        if new_path.exists():
            raise FileExistsError(f"Memory {new_name} already exists.")

        new_path.parent.mkdir(parents=True, exist_ok=True)
        self._change([old_name, new_name], shutil.move, old_path, new_path)

        return f"Memory renamed from {old_name} to {new_name}."

    def rename_memory_and_propagate_references(self, old_name: str, new_name: str, is_tool_context: bool) -> tuple[str, int]:
        """
        Renames a memory and updates every ``mem:OLD_NAME`` reference in the memories which
        accept writes in the given context.

        Memories whose content does not contain a reference to ``old_name`` are left
        untouched (no spurious mtime changes); those that do are rewritten via
        :meth:`save_memory`. References in a memory which does not accept writes (a read-only
        memory in a tool context) are not affected and remain reported as stale by
        :meth:`validate_referential_integrity`.

        :param old_name: the current memory name (the source of the rename)
        :param new_name: the target memory name
        :param is_tool_context: forwarded to :meth:`save_memory` for read-only enforcement
        :return: a tuple of (rename message returned by :meth:`move_memory`, total number of
            ``mem:`` reference occurrences rewritten in those memories).
        """
        renaming_message = self.move_memory(old_name, new_name, is_tool_context=is_tool_context)

        # propagate the reference, enumerating after the move such that the renamed memory
        # itself is covered; the read-only memories are excluded in a tool context because
        # writing to one would raise after the move was already applied, leaving the memory
        # graph half-updated
        memories_list = self.list_memories()
        target_names = sorted(memories_list.memories) if is_tool_context else memories_list.get_full_list()

        total_updates = 0
        for memory_name in target_names:
            content = self.load_memory(memory_name)
            updated_content, n_replacements = self.rename_references_to_memory(content, old_name, new_name)
            if n_replacements > 0:
                self.save_memory(memory_name, updated_content, is_tool_context=is_tool_context)
                total_updates += n_replacements
        return renaming_message, total_updates

    def edit_memory(
        self,
        name: str,
        needle: str,
        repl: str,
        mode: Literal["literal", "regex"],
        allow_multiple_occurrences: bool,
        is_tool_context: bool,
        regex_multiline: bool = True,
    ) -> str:
        """
        Edit a memory by replacing content matching a pattern.

        :param name: the memory name
        :param needle: the string or regex to search for
        :param repl: the replacement string
        :param mode: "literal" or "regex"
        :param allow_multiple_occurrences:
        :param is_tool_context: whether the call originates from a tool invocation (affects write-access checks)
        :param regex_multiline: whether to apply multi-line regex matching, enabling the flags re.DOTALL and re.MULTILINE
        """
        name = self._sanitize_name(name)
        self._check_not_ignored(name)
        self._check_write_access(name, is_tool_context)
        memory_file_path = self.get_memory_file_path(name)
        if not memory_file_path.exists():
            raise FileNotFoundError(f"Memory {name} not found.")
        with open(memory_file_path, encoding=self._encoding) as f:
            original_content = f.read()
        replacer = ContentReplacer(mode=mode, allow_multiple_occurrences=allow_multiple_occurrences, regex_multiline=regex_multiline)
        updated_content = replacer.replace(original_content, needle, repl)
        self._change([name], write_file_atomic, str(memory_file_path), updated_content, encoding=self._encoding)
        return f"Memory {name} edited successfully."

    def validate_referential_integrity(
        self, include_unmarked: bool = True, include_fuzzy_matching: bool = True
    ) -> ReferentialIntegrityReport:
        """
        Validates referential integrity across this manager's memories.

        Thin wrapper around :meth:`MemoryReferenceAnalyzer.validate_referential_integrity`;
        see that method for the full description of behavior and parameters.
        """
        return MemoryReferenceAnalyzer(self).validate_referential_integrity(
            include_unmarked=include_unmarked,
            include_fuzzy_matching=include_fuzzy_matching,
        )

    def auto_prefix_bare_references(
        self,
        include_flat_names: bool = False,
        include_read_only: bool = False,
        include_global: bool = False,
        dry_run: bool = False,
    ) -> AutofixReport:
        """
        Rewrites bare occurrences of existing memory names to include the ``mem:`` prefix.

        Thin wrapper around :meth:`MemoryReferenceAnalyzer.auto_prefix_bare_references`;
        see that method for the full description of behavior and parameters.
        """
        return MemoryReferenceAnalyzer(self).auto_prefix_bare_references(
            include_flat_names=include_flat_names,
            include_read_only=include_read_only,
            include_global=include_global,
            dry_run=dry_run,
        )

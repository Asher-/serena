"""
What Serena itself saves of its configuration: one file per registered project and one per saved setting, so that each
save is one atomic operation on a file of its own and none reads, then rewrites, what another process may be saving.
"""
# SPDX-License-Identifier: MIT

import hashlib
import os
import re
import secrets
from collections.abc import Iterable
from enum import Enum
from pathlib import Path
from typing import Any

import yaml

from serena.constants import SERENA_FILE_ENCODING


class RecordFile:
    """
    A file only ever published whole, from a private candidate beside it, and readable by its owner alone.
    """

    def __init__(self, path: Path) -> None:
        """
        :param path: the file's path
        """
        self._path = path

    def read(self) -> str | None:
        """
        :return: the file's contents, or None if there is no such file
        """
        try:
            return self._path.read_text(encoding=SERENA_FILE_ENCODING)
        except FileNotFoundError:
            return None

    def create(self, text: str) -> None:
        """
        Creates the file with the given contents, unless a file of its name exists, which stays as it is.

        :param text: the contents
        """
        candidate = self._candidate()
        try:
            self._write(candidate, text)
            os.link(candidate, self._path)
        except FileExistsError:
            pass
        finally:
            candidate.unlink(missing_ok=True)

    def replace(self, text: str) -> None:
        """
        Puts the given contents in place of the file's.

        :param text: the contents
        """
        candidate = self._candidate()
        try:
            self._write(candidate, text)
            os.replace(candidate, self._path)
        finally:
            candidate.unlink(missing_ok=True)

    def exists(self) -> bool:
        return self._path.exists()

    def remove(self) -> None:
        self._path.unlink(missing_ok=True)

    def _candidate(self) -> Path:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        return self._path.with_name(f".{self._path.name}.{secrets.token_hex(8)}.candidate")

    @staticmethod
    def _write(candidate: Path, text: str) -> None:
        with os.fdopen(os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding=SERENA_FILE_ENCODING) as file:
            file.write(text)


class ProjectRegistrations:
    """
    The projects registered in one Serena home, each by a file in ``projects/`` named by the SHA-256 of its resolved root
    and holding that root. A removal is recorded by the file of that name with the suffix ``.removed``, which also removes
    a root that the ``projects`` list of the configuration file names. A removal also records, for each spelling under
    which the list named the removed root when the configuration was loaded, the file named by the SHA-256 of that
    spelling with the suffix ``.literal.removed``, which removes the list's entries of that spelling whatever they resolve
    to, and no registration. The directory is read only as a configuration is loaded.
    """

    _REMOVED_SUFFIX = ".removed"
    _LITERAL_REMOVED_SUFFIX = ".literal.removed"
    _NAME = re.compile(r"[0-9a-f]{64}")

    def __init__(self, home: Path) -> None:
        """
        :param home: the Serena home directory
        """
        self._directory = home / "projects"
        self._spellings: dict[tuple[int, int], set[str]] = {}
        """the spellings of the listed entries read by :meth:`load`, by the (st_dev, st_ino) of the directory each names"""

    def register(self, root: Path) -> None:
        """
        :param root: the resolved root of the project to register
        """
        name = self._name(root)
        self._file(name).create(str(root))
        self._removal(name).remove()

    def unregister(self, root: Path) -> None:
        """
        :param root: the resolved root of the project to unregister
        """
        name = self._name(root)
        self._removal(name).create(str(root))
        identity = self._identity(str(root))
        for spelling in self._spellings.get(identity, set()) if identity is not None else set():
            self._literal_removal(spelling).create(spelling)

    def load(self, listed: Iterable[str]) -> list[Path]:
        """
        Reads the registered projects, writing nothing, and indexes the spelling of each listed entry under the identity
        of the directory it names; an entry naming nothing has no identity and is not indexed.

        :param listed: the roots the configuration file lists
        :return: the resolved roots registered or listed, less those removed: the listed ones first, in their order
        """
        names = sorted(os.listdir(self._directory)) if self._directory.is_dir() else []
        removed_spellings = {
            name.removesuffix(self._LITERAL_REMOVED_SUFFIX) for name in names if name.endswith(self._LITERAL_REMOVED_SUFFIX)
        }

        # the candidates, by name: the listed ones, then the registered ones
        roots = self._listed_candidates(listed, removed_spellings)
        for name in names:
            if name not in roots and self._NAME.fullmatch(name):
                text = self._file(name).read()
                if text:
                    roots[name] = Path(text)

        # the removals, each looked for once its candidate is read, so that a removal recorded meanwhile is seen
        return [root for name, root in roots.items() if not self._removal(name).exists()]

    def _listed_candidates(self, listed: Iterable[str], removed_spellings: set[str]) -> dict[str, Path]:
        """
        Indexes the spelling of each listed entry under the identity of the directory it names.

        :param listed: the roots the configuration file lists
        :param removed_spellings: the names of the spellings whose entries a literal removal removes
        :return: the resolved roots of the listed entries that no literal removal removes, by name, in their order
        """
        roots: dict[str, Path] = {}
        for listed_root in listed:
            identity = self._identity(listed_root)
            if identity is not None:
                self._spellings.setdefault(identity, set()).add(listed_root)
            if self._spelling_name(listed_root) in removed_spellings:
                continue
            resolved = Path(listed_root).resolve()
            roots.setdefault(self._name(resolved), resolved)
        return roots

    @staticmethod
    def _identity(path: str) -> tuple[int, int] | None:
        """
        :param path: a path as written
        :return: the (st_dev, st_ino) of what it names, or None where it names nothing
        """
        try:
            status = os.stat(path)
        except OSError:
            return None
        return status.st_dev, status.st_ino

    @staticmethod
    def _name(root: Path) -> str:
        return hashlib.sha256(str(root).encode("utf-8")).hexdigest()

    @staticmethod
    def _spelling_name(spelling: str) -> str:
        return hashlib.sha256(spelling.encode("utf-8")).hexdigest()

    def _literal_removal(self, spelling: str) -> RecordFile:
        return RecordFile(self._directory / f"{self._spelling_name(spelling)}{self._LITERAL_REMOVED_SUFFIX}")

    def _file(self, name: str) -> RecordFile:
        return RecordFile(self._directory / name)

    def _removal(self, name: str) -> RecordFile:
        return RecordFile(self._directory / f"{name}{self._REMOVED_SUFFIX}")


class SavedSetting(Enum):
    """
    A setting Serena saves. The value is its key; every other setting is written by the user alone.
    """

    WEB_DASHBOARD_OPEN_ON_LAUNCH = "web_dashboard_open_on_launch"
    LANGUAGE_BACKEND = "language_backend"
    AGENT_INTERFACE = "agent_interface"
    LOG_LEVEL = "log_level"
    READ_ONLY_MEMORY_PATTERNS = "read_only_memory_patterns"
    AUTH_SECRET = "auth_secret"

    @property
    def yields_to_configuration_file(self) -> bool:
        """Whether a non-empty value in the configuration file takes precedence over the saved one."""
        return self is SavedSetting.AUTH_SECRET


class SavedSettings:
    """
    The settings Serena saved in one Serena home, each in a file ``settings/<key>.yml`` of its own.
    """

    def __init__(self, home: Path) -> None:
        """
        :param home: the Serena home directory
        """
        self._directory = home / "settings"

    def merged_into(self, configured: dict[str, Any]) -> dict[str, Any]:
        """
        :param configured: the settings of the configuration file
        :return: the settings in effect: those of the configuration file, each replaced by the saved one where there is
            one, except where that yields to the configuration file's (see :class:`SavedSetting`)
        """
        in_effect = dict(configured)
        for setting in SavedSetting:
            if setting.yields_to_configuration_file and configured.get(setting.value):
                continue
            text = self._file(setting).read()
            if text is not None:
                in_effect[setting.value] = yaml.safe_load(text)[setting.value]
        return in_effect

    def save_if_unsaved(self, setting: SavedSetting, value: Any) -> Any:
        """
        Saves a value for a setting that has no saved one.

        :param setting: the setting
        :param value: the value
        :return: the saved value: the given one, unless one was saved before
        """
        file = self._file(setting)
        file.create(self._format(setting, value))
        text = file.read()
        return value if text is None else yaml.safe_load(text)[setting.value]

    def save(self, setting: SavedSetting, value: Any) -> None:
        """
        :param setting: the setting
        :param value: its value from now on
        """
        self._file(setting).replace(self._format(setting, value))

    def _file(self, setting: SavedSetting) -> RecordFile:
        return RecordFile(self._directory / f"{setting.value}.yml")

    @staticmethod
    def _format(setting: SavedSetting, value: Any) -> str:
        return yaml.safe_dump({setting.value: list(value) if isinstance(value, list) else value})

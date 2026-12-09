"""
Durable record of the project root each MCP session explicitly activated.

:class:`SerenaAgent._explicit_project_roots_by_session` holds this mapping in
process memory, which is enough to survive an evicted per-session slot but not
a daemon restart. Because that map is the ONLY evidence that a session ever
chose a project, losing it makes a session that explicitly activated a worktree
indistinguishable from one that never activated anything -- and the self-heal in
:meth:`Tool.apply_ex` then has nothing to restore. This store backs the map with
a directory of small JSON files, one per record, so the evidence outlives the
process and the session's own root is restored after a restart instead of the
session being stranded.

Only ``str`` session keys are persisted. Tier-3 keys are ``id(mcp_ctx.session)``
ints whose meaning ends with the process, so writing them would let an unrelated
future session inherit a root at a recycled address.

A record is keyed so that every call of one conversation reads it. A client's
``X-Forwarded-Mcp-Session-Id`` changes when its connection ends and a new one
initializes, and a tier-2 session key begins with that id, so the record of a
call carrying a session identifier is keyed on the session key from ``session/``
on. The record of any other call is keyed on its session key.

Every operation is best-effort: a store that cannot be read or written degrades
the cross-restart restore, and must never prevent an activation from succeeding
or a tool call from running. Failures are logged at warning level rather than
raised.
"""

import contextlib
import hashlib
import json
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any, Final

from sensai.util import logging

from serena.config.config_records import RecordFile
from serena.util.claude_session_processes import ClaudeProcess

log = logging.getLogger(__name__)

_SESSION_IDENTIFIER_KEY: Final[re.Pattern[str]] = re.compile(r"[^/]+/(session/.+)", re.DOTALL)
"""
the session key of a call carrying a session identifier, which is the forwarded
session id followed directly by ``session/``. The segment must follow that id: a
pipe session's key is a project root, and a root or an agent identifier may hold
``/session/`` without the key being a session identifier's.
"""


_SESSION_OWNER: Final[re.Pattern[str]] = re.compile(r"(session/[^/]+)(?:/agent/.+)?", re.DOTALL)
"""
a record key whose owner is a Claude Code session: ``session/<S>`` or ``session/<S>/agent/<A>``, owned by ``session/<S>``
"""

_FORWARDED_OWNER: Final[re.Pattern[str]] = re.compile(r"([^/]+)(?:/agent/.+)?", re.DOTALL)
"""
a record key whose owner is a forwarded session: a forwarded session id ``<F>`` holding no ``/``, or ``<F>/agent/<A>``,
owned by ``<F>``
"""


class ExplicitProjectRootStore:
    """
    A crash-safe, process-shared record of each session's explicitly activated project root, by record key (:meth:`_record_key`).

    Each record is a file of its own in the directory of its owner (:meth:`owner`) within the store's directory, named by
    the SHA-256 of its key, holding its key, its root and the time it was written, and only ever replaced whole (see
    :class:`~serena.config.config_records.RecordFile`). A write replaces one record and reads no other, so no write can
    lose another's record and writes need no ordering; a read reads the record's file each time, so it sees every write
    that ended before it, in this process or another sharing ``SERENA_HOME``. A record ends by an event that ends its
    session: a discard removes the record of one key, and :meth:`discard_owner` the records of an owner. A record whose
    root directory no longer exists is read as it is.

    Bound (convention://global/code/storage/bounded): the records of Claude Code sessions are at most those of the
    sessions a running Claude Code process records in the Claude Code sessions directory, one ``<pid>.json`` per process.
    Each write first drops the records of every other Claude Code session, also of one whose end never reached serena,
    and nothing while that directory cannot be listed. The records of forwarded and pipe sessions end by their
    sessions' end events alone, a gap tracked at chore://serena/explicit/activation/store/bound/forwarded. Only a write
    lists the store's directory; a read or a discard searches no record.
    """

    def __init__(self, directory: str | Path, claude_sessions: Path | None = None) -> None:
        """
        Takes over the records of a store of the old format beside the directory.

        :param directory: the directory holding the records; created on first write. A store of the old format, which
            holds every record in one JSON object, is the file of the directory's name with the suffix ``.json``.
        :param claude_sessions: the directory in which Claude Code records each session a process of it runs; by default
            ``sessions`` in ``$CLAUDE_CONFIG_DIR``, or else in ``~/.claude``
        """
        self._directory = Path(directory)
        self._claude_sessions = claude_sessions or Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "sessions"
        self._migrate(self._directory.with_name(f"{self._directory.name}.json"))

    def get(self, session_key: str | int) -> str | None:
        """
        :param session_key: the per-session key :meth:`Tool.apply_ex` derived.
        :return: the project root this session explicitly activated, or None if
            the key is non-durable, unknown or discarded. The record under the
            session's record key is read first, and one under the session key
            itself second.
        """
        if not isinstance(session_key, str):
            return None
        for key in (self._record_key(session_key), session_key):
            entry = self._read(self._file_path(key)) or self._adopt(key)
            if entry is not None and entry["key"] == key:
                return entry["root"]
        return None

    def set(self, session_key: str | int, project_root: str) -> None:
        """
        Record ``project_root`` as the root ``session_key`` explicitly activated,
        under the session's record key.

        :param session_key: the per-session key; non-``str`` keys are ignored.
        :param project_root: the absolute project root that was activated.
        """
        if isinstance(session_key, str):
            self._drop_ended_sessions()
            self._replace(self._record_key(session_key), project_root)

    def _drop_ended_sessions(self) -> None:
        """
        Holds the store to its bound: drops the records of each Claude Code session no running Claude Code process records,
        in its owner's directory and in the flat layout; drops nothing while the Claude Code sessions cannot be listed. A
        record of the flat layout that cannot be removed is dropped by a later write.
        """
        live = self._live_claude_owners()
        if live is None:
            return
        try:
            names = os.listdir(self._directory)
        except OSError:
            return
        for name in names:
            path = self._directory / name
            key = None if name.removesuffix(".json") in live else self._key_in(path)
            match = None if key is None else _SESSION_OWNER.fullmatch(key)
            if match is None or self._hashed(match.group(1)) in live:
                continue
            if path.is_dir():
                self.discard_owner(match.group(1))
            else:
                with contextlib.suppress(OSError):
                    RecordFile(path).remove()

    def _key_in(self, path: Path) -> str | None:
        """:return: the key of a record in the owner's directory or flat-layout file at ``path``; None if it holds none"""
        files = sorted(path.glob("*.json")) if path.is_dir() else [path]
        return next((entry["key"] for entry in map(self._read, files) if entry is not None), None)

    def _live_claude_owners(self) -> frozenset[str] | None:
        """
        :return: the hashed owner ``session/<S>`` of each session that a running Claude Code process records in the Claude
            Code sessions directory; None when that directory cannot be listed
        """
        try:
            names = os.listdir(self._claude_sessions)
        except OSError as e:
            log.debug(f"Could not list the Claude Code sessions in {str(self._claude_sessions)!r}: {e}; no session is dropped")
            return None
        owners: set[str] = set()
        for name in names:
            process = self._claude_process(self._claude_sessions / name) if name.endswith(".json") else None
            if process is not None and process.runs():
                owners.add(self._hashed(f"session/{process.claude_session_id}"))
        return frozenset(owners)

    @staticmethod
    def _claude_process(path: Path) -> ClaudeProcess | None:
        """:return: the process and session Claude Code records in the file; None if it is unreadable or names none"""
        try:
            fields = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(fields, dict):
            return None
        return ClaudeProcess.of_fields(
            {"claude_session_id": fields.get("sessionId"), "pid": fields.get("pid"), "process_start": fields.get("procStart")}
        )

    def discard(self, session_key: str | int) -> None:
        """
        Drop ``session_key``'s record under the session's record key and under
        the session key itself, removing their files, and each owner's directory
        the removal leaves empty. Idempotent; unknown keys are a no-op.

        :param session_key: the per-session key being evicted.
        """
        if not isinstance(session_key, str):
            return
        for key in dict.fromkeys((self._record_key(session_key), session_key)):
            try:
                RecordFile(self._file_path(key)).remove()
                RecordFile(self._flat_path(key)).remove()
            except OSError as e:
                log.warning(f"Could not remove the explicit-activation record of {key!r} in {str(self._directory)!r}: {e}")
            # an owner directory that still holds a record, or is already gone, is left as it is
            with contextlib.suppress(OSError):
                self._file_path(key).parent.rmdir()

    def discard_owner(self, owner: str) -> None:
        """
        Drop every record of ``owner``, removing the owner's directory and every file in it. Idempotent; an owner with no
        record is a no-op.

        :param owner: the owner of the records being ended, as :meth:`owner` gives it
        """
        try:
            RecordFile(self._flat_path(owner)).remove()
            shutil.rmtree(self._owner_directory(owner))
        except FileNotFoundError:
            pass
        except OSError as e:
            log.warning(f"Could not remove the explicit-activation records of {owner!r} in {str(self._directory)!r}: {e}")

    @staticmethod
    def owner(key: str) -> str:
        """
        :param key: a record key
        :return: the owner of the record: ``session/<S>`` for ``session/<S>`` and ``session/<S>/agent/<A>``; ``<F>`` for a
            forwarded session id ``<F>`` holding no ``/`` and for ``<F>/agent/<A>``; the key itself otherwise, as for a
            pipe session's absolute project root
        """
        for pattern in (_SESSION_OWNER, _FORWARDED_OWNER):
            match = pattern.fullmatch(key)
            if match is not None:
                return match.group(1)
        return key

    @staticmethod
    def _record_key(session_key: str) -> str:
        """
        :param session_key: the per-session key :meth:`Tool.apply_ex` derived.
        :return: the key of the session's record: the text of ``session_key``
            from ``session/`` on when that segment directly follows the forwarded
            session id, and ``session_key`` itself otherwise.
        """
        match = _SESSION_IDENTIFIER_KEY.fullmatch(session_key)
        return match.group(1) if match is not None else session_key

    @staticmethod
    def _hashed(text: str) -> str:
        """:return: the SHA-256 of the text, in hexadecimal"""
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def _owner_directory(self, owner: str) -> Path:
        """
        :param owner: the owner of records
        :return: the directory holding the owner's records
        """
        return self._directory / self._hashed(owner)

    def _file_path(self, key: str) -> Path:
        """
        :param key: a record key
        :return: the path of the record's file, in its owner's directory
        """
        return self._owner_directory(self.owner(key)) / f"{self._hashed(key)}.json"

    def _flat_path(self, key: str) -> Path:
        """
        :param key: a record key
        :return: the path a store of the flat layout gave the record's file, in the store's directory itself
        """
        return self._directory / f"{self._hashed(key)}.json"

    def _adopt(self, key: str) -> dict[str, Any] | None:
        """
        Moves the key's flat record into its owner's directory, unless one is there or another read or an end took it first.

        :param key: a record key
        :return: the record of the key in its owner's directory once moved or taken; None when the flat layout holds none
        """
        flat, target = self._flat_path(key), self._file_path(key)
        entry = self._read(flat)
        if entry is None or entry["key"] != key:
            return None
        # a file where the owner's directory belongs fails the link below, not this creation
        with contextlib.suppress(FileExistsError):
            target.parent.mkdir(parents=True)
        try:
            os.link(flat, target)
        except (FileExistsError, FileNotFoundError):
            entry = self._read(target)
        except OSError as e:
            log.warning(f"Could not move the explicit-activation record of {key!r} into its owner's directory: {e}")
            return entry
        with contextlib.suppress(OSError):
            flat.unlink()
        return entry

    @staticmethod
    def _format(key: str, root: str, updated_at: float) -> str:
        return json.dumps({"key": key, "root": root, "updated_at": updated_at})

    def _replace(self, key: str, root: str) -> None:
        """
        Replaces the record of the given key by one written now, and ends the record of the key a store of the flat
        layout wrote, which would otherwise outlive the discard of its owner. A discard that removes the owner's directory
        while the record is being written is ordered before the write, which is made once more in a directory created anew;
        a second such discard, during that write, ends the record with its owner.

        :param key: the record key
        :param root: the root the record holds
        """
        for _ in range(2):
            try:
                RecordFile(self._file_path(key)).replace(self._format(key, root, time.time()))
                RecordFile(self._flat_path(key)).remove()
                return
            except FileNotFoundError:
                continue
            except OSError as e:
                log.warning(
                    f"Could not write the explicit-activation store at {str(self._directory)!r}: {e}. "
                    f"This session's project binding will not survive a daemon restart."
                )
                return
        log.info(f"The explicit-activation record of {key!r} ended with its owner, discarded twice while it was written")

    def _read(self, path: Path) -> dict[str, Any] | None:
        """
        :param path: the path of a record's file
        :return: the record, if the file holds a well-formed one; None if the file is absent, unreadable or corrupt. A
            corrupt record is not an error the caller can act on -- the worst case is the same stranded session we had
            before the store existed -- so it degrades rather than propagating.
        """
        try:
            text = RecordFile(path).read()
        except OSError as e:
            log.warning(f"Could not read the explicit-activation record at {str(path)!r}: {e}. Treating it as absent.")
            return None
        try:
            raw = json.loads(text) if text is not None else None
        except ValueError:
            return None
        if not isinstance(raw, dict) or not isinstance(raw.get("key"), str):
            return None
        return self._entry(raw["key"], raw)

    def _entry(self, key: str, raw: Any) -> dict[str, Any] | None:
        """
        :param key: the key of the record
        :param raw: the record as read, which holds its root and the time it was written
        :return: the record, if it is well-formed, else None
        """
        if not isinstance(raw, dict):
            return None
        root, updated_at = raw.get("root"), raw.get("updated_at")
        if not isinstance(root, str) or not isinstance(updated_at, int | float) or isinstance(updated_at, bool):
            return None
        return {"key": key, "root": root, "updated_at": float(updated_at)}

    def _migrate(self, legacy_path: Path) -> None:
        """
        Takes over the well-formed records of a store of the old format, each created in its owner's directory only where
        no record of its key exists, so that no newer record is replaced; then removes the old store.

        :param legacy_path: the JSON file of the old store
        """
        raw = self._read_legacy(legacy_path)
        if raw is None:
            return
        try:
            for key, raw_entry in raw.items():
                entry = self._entry(key, raw_entry) if isinstance(key, str) else None
                if entry is not None:
                    RecordFile(self._file_path(key)).create(self._format(key, entry["root"], entry["updated_at"]))
            legacy_path.unlink(missing_ok=True)
        except OSError as e:
            log.warning(f"Could not migrate the explicit-activation store at {str(legacy_path)!r}: {e}. It is migrated on a later start.")

    @staticmethod
    def _read_legacy(legacy_path: Path) -> dict[Any, Any] | None:
        """
        :param legacy_path: the JSON file of a store of the old format
        :return: the old store's object of records; None if there is no old store, or if it cannot be read, in which case
            it is ignored and left in place, with a logged notice
        """
        try:
            raw = json.loads(legacy_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as e:
            raw = e
        if not isinstance(raw, dict):
            log.warning(f"Ignoring the explicit-activation store of the old format at {str(legacy_path)!r}, which cannot be read: {raw!r}")
            return None
        return raw

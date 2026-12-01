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

import hashlib
import json
import os
import re
import secrets
import time
from pathlib import Path
from typing import Any, Final

from sensai.util import logging

from serena.config.config_records import RecordFile

log = logging.getLogger(__name__)

DEFAULT_MAX_AGE_SECONDS: Final[float] = 30 * 24 * 60 * 60
"""
age after which a record reads as absent; the read that finds it removes its file
(decision://serena/lock_removal/audit_e8b83ad6_a_g_h_rulings (A))
"""

_SESSION_IDENTIFIER_KEY: Final[re.Pattern[str]] = re.compile(r"[^/]+/(session/.+)", re.DOTALL)
"""
the session key of a call carrying a session identifier, which is the forwarded
session id followed directly by ``session/``. The segment must follow that id: a
pipe session's key is a project root, and a root or an agent identifier may hold
``/session/`` without the key being a session identifier's.
"""


class ExplicitProjectRootStore:
    """
    A crash-safe, process-shared record of each session's explicitly activated project root, by record key (:meth:`_record_key`).

    Each record is a file of its own in the store's directory, named by the SHA-256 of its key, holding its key, its root
    and the time it was written, and only ever replaced whole (see :class:`~serena.config.config_records.RecordFile`). A
    write replaces one record and reads no other, so no write can lose another's record and writes need no ordering; a
    read reads the record's file each time, so it sees every write that ended before it, in this process or another
    sharing ``SERENA_HOME``. A discard, which the end of the record's session makes, removes the record's file. A record older than the store's
    maximum age, or whose root directory no longer exists, reads as absent, and the read that finds it removes its file
    (:meth:`_retire`); no operation lists or scans the store.
    """

    def __init__(self, directory: str | Path, max_age_seconds: float = DEFAULT_MAX_AGE_SECONDS) -> None:
        """
        Takes over the records of a store of the old format beside the directory.

        :param directory: the directory holding the records; created on first write. A store of the old format, which
            holds every record in one JSON object, is the file of the directory's name with the suffix ``.json``.
        :param max_age_seconds: records written longer ago than this read as absent.
        """
        self._directory = Path(directory)
        self._max_age_seconds = max_age_seconds
        self._migrate(self._directory.with_name(f"{self._directory.name}.json"))

    def get(self, session_key: str | int) -> str | None:
        """
        :param session_key: the per-session key :meth:`Tool.apply_ex` derived.
        :return: the project root this session explicitly activated, or None if
            the key is non-durable, unknown, discarded or expired, or the root no longer exists. The record
            under the session's record key is read first, and one under the
            session key itself second.
        """
        if not isinstance(session_key, str):
            return None
        for key in (self._record_key(session_key), session_key):
            path = self._file_path(key)
            entry = self._read(path)
            if entry is not None and self._ended(entry):
                self._retire(path)
            elif entry is not None and entry["key"] == key:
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
            self._replace(self._record_key(session_key), project_root)

    def discard(self, session_key: str | int) -> None:
        """
        Drop ``session_key``'s record under the session's record key and under
        the session key itself, removing their files. Idempotent; unknown keys
        are a no-op.

        :param session_key: the per-session key being evicted.
        """
        if not isinstance(session_key, str):
            return
        for key in dict.fromkeys((self._record_key(session_key), session_key)):
            try:
                RecordFile(self._file_path(key)).remove()
            except OSError as e:
                log.warning(f"Could not remove the explicit-activation record of {key!r} in {str(self._directory)!r}: {e}")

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

    def _file_path(self, key: str) -> Path:
        """
        :param key: a record key
        :return: the path of the record's file
        """
        return self._directory / f"{hashlib.sha256(key.encode('utf-8')).hexdigest()}.json"

    @staticmethod
    def _format(key: str, root: str, updated_at: float) -> str:
        return json.dumps({"key": key, "root": root, "updated_at": updated_at})

    def _replace(self, key: str, root: str) -> None:
        """
        Replaces the record of the given key by one written now.

        :param key: the record key
        :param root: the root the record holds
        """
        try:
            RecordFile(self._file_path(key)).replace(self._format(key, root, time.time()))
        except OSError as e:
            log.warning(
                f"Could not write the explicit-activation store at {str(self._directory)!r}: {e}. "
                f"This session's project binding will not survive a daemon restart."
            )

    def _read(self, path: Path) -> dict[str, Any] | None:
        """
        :param path: the path of a record's file
        :return: the record, if the file holds a well-formed one, ended or not; None if the file is absent, unreadable or
            corrupt. A corrupt record is not an error the caller can act on -- the worst case is the same stranded
            session we had before the store existed -- so it degrades rather than propagating.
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

    def _expired(self, entry: dict[str, Any]) -> bool:
        """
        :param entry: a well-formed record
        :return: whether it was written longer ago than the store's maximum age
        """
        return entry["updated_at"] < time.time() - self._max_age_seconds

    def _ended(self, entry: dict[str, Any]) -> bool:
        """
        :param entry: a well-formed record
        :return: whether the record is expired; a record whose root directory is gone is not ended, as ruling (A) orders
            the age alone
        """
        return self._expired(entry)

    def _migrate(self, legacy_path: Path) -> None:
        """
        Takes over the well-formed, unexpired records of a store of the old format, each created only where no record of
        its key exists, so that no newer record is replaced; then removes the old store.

        :param legacy_path: the JSON file of the old store
        """
        raw = self._read_legacy(legacy_path)
        if raw is None:
            return
        try:
            for key, raw_entry in raw.items():
                entry = self._entry(key, raw_entry) if isinstance(key, str) else None
                if entry is not None and not self._expired(entry):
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

    def _retire(self, path: Path) -> None:
        """
        Removes the file of a record a read found ended. The record is first taken aside by a rename, which is atomic,
        and judged again as taken: one that a write replaced after the read is put back, unless a later write has made a
        record of its name meanwhile, which then stands.

        :param path: the path of the record's file
        """
        taken = path.with_name(f".{path.name}.{secrets.token_hex(8)}.ended")
        try:
            os.rename(path, taken)
        except OSError:
            return
        try:
            entry = self._read(taken)
            if entry is not None and not self._ended(entry):
                os.link(taken, path)
        except OSError:
            pass
        finally:
            taken.unlink(missing_ok=True)

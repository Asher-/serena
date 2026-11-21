"""
Exclusive cross-process claims held through files naming their owning process.
"""
# SPDX-License-Identifier: MIT

import os
import secrets
from dataclasses import dataclass
from pathlib import Path

import psutil


class ClaimFile:
    """
    An exclusive claim, shared by all processes, on the resource a file path stands for.

    The claim is held by the process the claim file names. A claim whose owner has ended is stale and is taken over by the
    first claimer to create ``<name>.<pid>-<start time>.next`` for that owner, which then names itself in the claim file;
    a taker that ended before naming itself is taken over from the same way. Each file is created whole under its final
    name by a hard link, which fails when the name exists, so of several concurrent claimers exactly one succeeds. Within
    one process the claim is held by the process as a whole: a second claim made while it is held fails.
    """

    @dataclass(frozen=True)
    class _Owner:
        """
        The process holding a claim, identified by its pid and start time so that a reused pid is not mistaken for it.
        """

        pid: int
        """the process id"""
        start_time: float
        """the process's creation time, as psutil reports it"""

        _START_TIME_TOLERANCE = 1.0
        """the seconds by which two reports of the same process's creation time may differ"""

        @classmethod
        def current(cls) -> "ClaimFile._Owner":
            """
            :return: the owner identity of the calling process
            """
            return cls(pid=os.getpid(), start_time=psutil.Process().create_time())

        @classmethod
        def parse(cls, text: str) -> "ClaimFile._Owner | None":
            """
            :param text: a claim file's contents
            :return: the owner the contents name, or None if they name none
            """
            try:
                pid, start_time = text.split()
                return cls(pid=int(pid), start_time=float(start_time))
            except ValueError:
                return None

        def format(self) -> str:
            """
            :return: the claim file contents naming this owner
            """
            return f"{self.pid} {self.start_time!r}"

        def is_alive(self) -> bool:
            """
            :return: whether the process is still running
            """
            if self.pid <= 0:
                return False
            try:
                return abs(psutil.Process(self.pid).create_time() - self.start_time) <= self._START_TIME_TOLERANCE
            except psutil.NoSuchProcess:
                return False
            except psutil.AccessDenied:
                return True

    def __init__(self, path: str | os.PathLike[str]) -> None:
        """
        :param path: the claim file's path; its directory must exist
        """
        self._path = Path(path)

    def try_claim(self) -> bool:
        """
        Claims the resource unless a running process holds it, taking over a stale claim.

        :return: whether the calling process now holds the claim
        """
        # the contents, written aside first so that no file of the claim is ever seen incomplete
        candidate = self._unique_sibling("candidate")
        with open(candidate, "x", encoding="utf-8") as f:
            f.write(self._Owner.current().format())

        # each attempt that decides nothing was overtaken by another claimer's change to the claim, which the next one reads
        try:
            while (claimed := self._claimed(candidate)) is None:
                continue
            return claimed
        finally:
            candidate.unlink(missing_ok=True)

    def release(self) -> None:
        """
        Releases the claim if the calling process holds it.
        """
        holder = self._read_owner(self._path)
        if holder is not None and holder.pid == os.getpid():
            try:
                self._path.unlink()
            except FileNotFoundError:
                pass

    def _claimed(self, candidate: Path) -> bool | None:
        """
        :param candidate: a file naming the calling process.
        :return: whether the calling process now holds the claim; None when another claimer changed the claim meanwhile.
        """
        # the resource, claimed by none, claimed by naming the calling process its holder
        try:
            os.link(candidate, self._path)
            return True
        except FileExistsError:
            pass

        # the holder, and the takers that took over from it and ended before naming themselves its holder
        holder = self._read_owner(self._path)
        if holder is None:
            return None
        chain: list[Path] = []
        current = holder
        while True:
            if current.is_alive():
                return False
            successor = self._path.with_name(f"{self._path.name}.{current.pid}-{current.start_time!r}.next")
            chain.append(successor)
            try:
                os.link(candidate, successor)
                break
            except FileExistsError:
                following = self._read_owner(successor)
            if following is None:
                return None
            current = following

        # the takeover, made only while the holder read is still the one named, so that no later holder is displaced
        if self._read_owner(self._path) != holder:
            chain[-1].unlink(missing_ok=True)
            return None
        os.replace(candidate, self._path)
        for successor in chain:
            successor.unlink(missing_ok=True)
        return True

    def _unique_sibling(self, purpose: str) -> Path:
        """
        :param purpose: what the file is for
        :return: a path in the claim file's directory that no other caller uses
        """
        return self._path.with_name(f"{self._path.name}.{purpose}-{secrets.token_hex(8)}")

    def _read_owner(self, path: Path) -> "ClaimFile._Owner | None":
        """
        :param path: a claim file's path
        :return: the owner the file names, one that is not alive when the file names none, or None if the file is missing
        """
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        return self._Owner.parse(text) or self._Owner(pid=0, start_time=0.0)

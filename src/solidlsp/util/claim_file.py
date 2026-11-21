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
    next claimer; the takeover renames the stale file to a unique name, so that of several concurrent takers exactly one
    succeeds. Within one process the claim is held by the process as a whole: a second claim made while it is held fails.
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
        # create the claim file
        if self._create():
            return True

        # take over a stale claim
        holder = self._read_owner(self._path)
        if holder is not None and holder.is_alive():
            return False
        return self._take_over() and self._create()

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

    def _create(self) -> bool:
        """
        Creates the claim file, complete with its contents, unless it exists.

        :return: whether the file was created
        """
        # the contents, written aside first so that the claim file is never seen incomplete
        candidate = self._unique_sibling("candidate")
        with open(candidate, "x", encoding="utf-8") as f:
            f.write(self._Owner.current().format())

        # link the candidate in place, which fails if the claim file exists
        try:
            os.link(candidate, self._path)
            return True
        except FileExistsError:
            return False
        finally:
            candidate.unlink()

    def _take_over(self) -> bool:
        """
        Removes a stale claim file by renaming it to a unique name, so that only one of several concurrent takers removes it.

        :return: whether this caller removed a stale claim file
        """
        # move the claim file aside
        moved = self._unique_sibling("stale")
        try:
            os.rename(self._path, moved)
        except FileNotFoundError:
            return False

        # restore a claim that became live between its reading and its moving
        holder = self._read_owner(moved)
        if holder is not None and holder.is_alive():
            try:
                os.link(moved, self._path)
            except FileExistsError:
                pass
            moved.unlink()
            return False
        moved.unlink()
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
        :return: the owner the file names, or None if the file is missing or names none
        """
        try:
            return self._Owner.parse(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None

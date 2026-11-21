"""
Exclusive cross-process claims held through files naming their owning process.
"""
# SPDX-License-Identifier: MIT

import os
from dataclasses import dataclass
from pathlib import Path

import psutil

from solidlsp.util.file_takeover import FileTakeover


class ClaimFile:
    """
    An exclusive claim, shared by all processes, on the resource a file path stands for.

    The claim is held by the process the claim file names, and taken over from a process that ended or released it (see
    :class:`FileTakeover`), so that of several concurrent claimers exactly one succeeds. Within one process the claim is
    held by the process as a whole: a second claim made while it is held fails.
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
        def parse(cls, text: str) -> "ClaimFile._Owner":
            """
            :param text: the text naming an owner in a claim file
            :return: the owner the text names, or one that is not alive if it names none
            """
            try:
                pid, start_time = text.split()
                return cls(pid=int(pid), start_time=float(start_time))
            except ValueError:
                return cls(pid=0, start_time=0.0)

        @property
        def tag(self) -> str:
            """The owner's name in a file name."""
            return f"{self.pid}-{self.start_time!r}"

        def format(self) -> str:
            """
            :return: the text naming this owner in a claim file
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

    def _takeover(self) -> FileTakeover["ClaimFile._Owner"]:
        """
        :return: the takeover of the claim by the calling process
        """
        return FileTakeover(self._path, self._Owner.current(), self._Owner.parse)

    @dataclass(frozen=True)
    class Outcome:
        """
        How a claim ended.
        """

        took: bool
        """whether the calling process now holds the claim"""
        holder_tag: str | None
        """the tag of the running process that holds the claim or is taking it over, when the calling process did not
        take it: its pid and start time, free of path separators"""

    def claim(self) -> "ClaimFile.Outcome":
        """
        Claims the resource unless a running process holds it, taking over a stale claim.

        :return: how the claim ended, naming the process holding it when the calling process did not take it
        """
        outcome = self._takeover().take()
        return self.Outcome(outcome.took, outcome.holder.tag if outcome.holder is not None else None)

    def try_claim(self) -> bool:
        """
        Claims the resource unless a running process holds it, taking over a stale claim.

        :return: whether the calling process now holds the claim
        """
        return self.claim().took

    def release(self) -> None:
        """
        Releases the claim if the calling process holds it.
        """
        self._takeover().release()

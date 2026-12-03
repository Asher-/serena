"""
Exclusive cross-process claims held through files naming their owning process.
"""
# SPDX-License-Identifier: MIT

import os
import select
from dataclasses import dataclass, field, replace
from pathlib import Path

import psutil

from solidlsp.util.file_takeover import FileTakeover
from solidlsp.util.file_takeover import Outcome as TakeoverOutcome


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
        signal: Path | None = field(default=None, compare=False)
        """the path of the signal the process holds open while it claims and holds the claim, if the claim is signalled"""

        _START_TIME_TOLERANCE = 1.0
        """the seconds by which two reports of the same process's creation time may differ"""

        def _signal_closed(self) -> bool:
            """
            :return: whether the process's signal is there and no process holds it open for writing
            """
            if self.signal is None:
                return False
            try:
                descriptor = os.open(self.signal, os.O_RDONLY | os.O_NONBLOCK)
            except FileNotFoundError:
                return False
            try:
                return os.read(descriptor, 1) == b""
            except BlockingIOError:
                return False
            finally:
                os.close(descriptor)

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
            :return: whether the process is still running; one whose signal no process holds open any more has ended,
                although it may, unreaped, still be reported as running
            """
            if self.pid <= 0 or self._signal_closed():
                return False
            try:
                return abs(psutil.Process(self.pid).create_time() - self.start_time) <= self._START_TIME_TOLERANCE
            except psutil.NoSuchProcess:
                return False
            except psutil.AccessDenied:
                return True

    def __init__(self, path: str | os.PathLike[str], signalled: bool = False) -> None:
        """
        :param path: the claim file's path; its directory must exist
        :param signalled: whether each claimer holds a signal that :meth:`await_holder` waits on; every claimer of one
            claim file must agree on it
        """
        self._path = Path(path)
        self._signalled = signalled

    def _takeover(self) -> FileTakeover["ClaimFile._Owner"]:
        """
        :return: the takeover of the claim by the calling process
        """
        return FileTakeover(self._path, self._Owner.current(), self._parse_owner)

    def _parse_owner(self, text: str) -> "ClaimFile._Owner":
        """
        :param text: the text naming an owner in the claim file
        :return: the owner the text names, with its signal if the claim is signalled
        """
        owner = self._Owner.parse(text)
        return replace(owner, signal=self._signal(owner.tag)) if self._signalled else owner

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
        holder_generation: int | None = None
        """the generation of the claim file at which that process holds the claim or is taking it over, when the claim
        file names it"""
        taking_over: bool = False
        """whether that process is taking the claim over, so that another one may yet take it instead"""
        ended_tags: tuple[str, ...] = ()
        """the tags of the processes the claim was taken over from that ended while they held it or were taking it over"""

        @classmethod
        def of(cls, outcome: TakeoverOutcome["ClaimFile._Owner"]) -> "ClaimFile.Outcome":
            """
            :param outcome: how a takeover of the claim ended
            :return: how the claim ended
            """
            return cls(
                took=outcome.took,
                holder_tag=outcome.holder.tag if outcome.holder is not None else None,
                holder_generation=outcome.generation,
                taking_over=outcome.taking_over,
                ended_tags=tuple(owner.tag for owner in outcome.ended),
            )

    _signals: dict[Path, object] = {}
    """
    the claims the calling process holds or is making, by claim file path: a held claim maps to the descriptor by which
    the process holds its signal open, a claim being made to the call making it, elected by one setdefault
    """

    def claim(self) -> "ClaimFile.Outcome":
        """
        Claims the resource unless a running process holds it, taking over a stale claim. A claimer holds its signal (see
        :meth:`await_holder`) open from before it takes the claim until it releases it, or ends.

        :return: how the claim ended, naming the process holding it when the calling process did not take it
        """
        if not self._signalled:
            return self.Outcome.of(self._takeover().take())

        # one call of this process makes the claim at a time; the others find the process claiming or holding it
        call = object()
        if self._signals.setdefault(self._path, call) is not call:
            return self.Outcome(False, self._Owner.current().tag)

        try:
            signal, descriptor = self._open_signal()
        except BaseException:
            del self._signals[self._path]
            raise
        return self._take_holding_signal(signal, descriptor)

    def _open_signal(self) -> tuple[Path, int]:
        """
        Opens the calling process's signal for writing, made anew, before the claim is taken, so that it is open while the
        claim names this process.

        :return: the signal's path and the descriptor holding it open
        """
        signal = self._signal(self._Owner.current().tag)
        signal.unlink(missing_ok=True)
        os.mkfifo(signal)
        return signal, os.open(signal, os.O_RDWR | os.O_NONBLOCK)

    def _take_holding_signal(self, signal: Path, descriptor: int) -> "ClaimFile.Outcome":
        """
        Takes the claim while holding the calling process's signal open, keeping it open if the claim was taken and
        removing the signals of the claimers this takeover displaced; closing and removing it otherwise.

        :param signal: the signal's path
        :param descriptor: the descriptor holding it open
        :return: how the claim ended
        """
        takeover = self._takeover()
        previous = takeover.holder()
        outcome = takeover.take()
        if outcome.took:
            self._signals[self._path] = descriptor
            self._remove_displaced_signals(previous, outcome.ended)
        else:
            signal.unlink(missing_ok=True)
            os.close(descriptor)
            del self._signals[self._path]
        return self.Outcome.of(outcome)

    def _remove_displaced_signals(self, previous: "ClaimFile._Owner | None", ended: tuple["ClaimFile._Owner", ...]) -> None:
        """
        Removes the signals of the claimers a takeover by the calling process displaced, which ended without releasing the
        claim.

        :param previous: the holder the claim file named before the takeover, if any
        :param ended: the claimers the takeover found ended, among them one that created the claim file after ``previous``
            was read
        """
        own_tag = self._Owner.current().tag
        for owner in ([previous] if previous is not None else []) + list(ended):
            if owner.tag != own_tag:
                self._signal(owner.tag).unlink(missing_ok=True)

    def await_holder(self, outcome: "ClaimFile.Outcome") -> None:
        """
        Waits, on a kernel event, until the process that held the claim when :meth:`claim` returned the given outcome has
        released it or ended. Where that process was taking the claim over and another one took it at that takeover, so
        that the awaited one never held it, waits for that one likewise. A holder whose signal is not there has already
        released the claim or ended.

        :param outcome: an outcome of :meth:`claim` that did not take the claim
        :raises ValueError: when the claim is not signalled
        """
        if not self._signalled:
            raise ValueError(f"the claim {self._path} is not signalled, so its holder cannot be awaited")
        if outcome.took or outcome.holder_tag is None:
            return
        self._await_signal(outcome.holder_tag)
        overtaker_tag = self._overtaker_tag(outcome)
        if overtaker_tag is not None:
            self._await_signal(overtaker_tag)

    def _overtaker_tag(self, outcome: "ClaimFile.Outcome") -> str | None:
        """
        :param outcome: an outcome of :meth:`claim` naming a process that was taking the claim over
        :return: the tag of the process that took the claim at that takeover instead of the one named, which then never held
            it; None if there is none. A claim held at any later generation may follow a holding of the one named.
        """
        if not (outcome.taking_over and outcome.holder_generation is not None):
            return None
        holding = self._takeover().holding()
        if (
            holding is not None
            and not holding.released
            and holding.generation == outcome.holder_generation + 1
            and holding.owner.tag != outcome.holder_tag
        ):
            return holding.owner.tag
        return None

    def _await_signal(self, tag: str) -> None:
        """
        :param tag: the tag of a claimer whose signal is awaited: its end, or the claimer's closing it
        """
        try:
            descriptor = os.open(self._signal(tag), os.O_RDONLY | os.O_NONBLOCK)
        except FileNotFoundError:
            return

        # a read finds the end of a holder that has already closed its signal; otherwise the close or the end of the
        # holder's process makes the signal readable
        try:
            try:
                os.read(descriptor, 1)
            except BlockingIOError:
                select.select([descriptor], [], [])
        finally:
            os.close(descriptor)

    def _signal(self, tag: str) -> Path:
        """
        :param tag: a claimer's tag
        :return: the path of the claimer's signal: a FIFO it holds open for writing while it claims and holds the claim
        """
        return self._path.with_name(f"{self._path.name}.{tag}.held")

    def try_claim(self) -> bool:
        """
        Claims the resource unless a running process holds it, taking over a stale claim.

        :return: whether the calling process now holds the claim
        """
        return self.claim().took

    def release(self) -> None:
        """
        Releases the claim if the calling process holds it, ending the wait of every process awaiting it.
        """
        self._takeover().release()
        descriptor = self._signals.get(self._path)
        if isinstance(descriptor, int):
            del self._signals[self._path]
            self._signal(self._Owner.current().tag).unlink(missing_ok=True)
            os.close(descriptor)

    @classmethod
    def own_tag(cls) -> str:
        """
        :return: the tag by which an outcome of a claim names the calling process
        """
        return cls._Owner.current().tag

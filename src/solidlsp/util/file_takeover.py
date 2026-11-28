"""
One holder at a time, shared by all processes, of the resource a file stands for, with takeover from a holder that ended.
"""
# SPDX-License-Identifier: MIT

import os
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Generic, Protocol, TypeVar


class TakeoverOwner(Protocol):
    """
    A process that may hold the resource, as the holder file names it.
    """

    @property
    def tag(self) -> str:
        """The owner's name in a file name: free of path separators, and unique to the process for its lifetime."""
        ...

    def is_alive(self) -> bool:
        """
        :return: whether the process is still running
        """
        ...

    def format(self) -> str:
        """
        :return: the text that names this owner in a holder file
        """
        ...


O = TypeVar("O", bound=TakeoverOwner)


@dataclass(frozen=True)
class Holding(Generic[O]):
    """
    What the holder file says: the owner it names, whether that owner has released the resource, and the generation of
    the file, which every write of it raises by one.
    """

    owner: O
    generation: int
    released: bool


@dataclass(frozen=True)
class Change:
    """
    A write of the holder file that another claimer completed while an attempt ran, which overtook that attempt.
    """

    before: int
    """the generation the attempt started from"""
    after: int
    """the generation the attempt observed instead, from which the next attempt starts"""


@dataclass(frozen=True)
class Outcome(Generic[O]):
    """
    How a take ended.
    """

    took: bool
    """whether the taking owner now holds the resource"""
    holder: O | None
    """the live owner that holds the resource or is taking it over, when the taking owner did not take it"""
    generation: int | None
    """the generation at which the holder holds the resource or is taking it over, when the taking owner did not take it"""
    changes: tuple[Change, ...]
    """the changes that overtook the attempts before the last one, in the order they were observed"""
    taking_over: bool = False
    """whether the holder is taking the resource over, so that another owner may yet take it instead"""
    ended: tuple[O, ...] = ()
    """the owners the resource was taken over from that ended without releasing it: the one that held it, if it did not
    release it, and those that ended while taking it over"""


class TakeoverError(RuntimeError):
    """
    An attempt was overtaken without observing a write of the holder file it did not know already, which the protocol
    rules out; another party changed the files outside it.
    """


class TakeoverFiles:
    """
    The file operations of a takeover, each of which another claimer may come between.
    """

    def create(self, path: Path, text: str) -> None:
        """
        :param path: a path no file has
        :param text: the contents of the file created there
        """
        with open(path, "x", encoding="utf-8") as f:
            f.write(text)

    def link(self, source: Path, target: Path) -> None:
        """
        :param source: an existing file
        :param target: the name to give it as well
        :raises FileExistsError: when a file has that name already
        """
        os.link(source, target)

    def read(self, path: Path) -> str | None:
        """
        :param path: a file
        :return: its contents, or None if there is no such file
        """
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None

    def replace(self, source: Path, target: Path) -> None:
        """
        :param source: an existing file
        :param target: the name it takes in place of any file of that name
        """
        os.replace(source, target)

    def unlink(self, path: Path) -> None:
        """
        :param path: a file, removed if it exists
        """
        path.unlink(missing_ok=True)


class FileTakeover(Generic[O]):
    """
    The holding of a resource by one owner at a time, through a holder file that names the owner, the generation of the
    file and whether the owner released the resource. The file, once created, is replaced whole and never removed, so
    each write of it raises its generation by one and no reader sees it incomplete.

    An owner takes a resource no file names by creating the file. It takes over at generation ``g`` from an owner that
    ended or released the resource by being the first to create the token ``<name>.<g>.next`` naming it, and then writing
    the file at ``g + 1``; a token whose owner ended before writing the file is taken over from the same way, through
    ``<name>.<g>.<tag of that owner>.next``. Each file is created whole under its final name by a hard link, which fails
    when the name exists, so of several owners taking at once exactly one takes the resource.

    An attempt that another claimer overtakes observes the write that overtook it, one at a generation beyond the one it
    started from, and the next attempt starts from that write instead of reading the file again. Every attempt after the
    first thus follows a write another claimer completed, so the attempts of a take number at most one more than the
    writes the other claimers complete meanwhile, and none of them waits on anything.
    """

    _NO_FILE = -1
    """the generation of a holder file that does not exist yet"""

    def __init__(self, holder: Path, me: O, parse: Callable[[str], O], files: TakeoverFiles | None = None) -> None:
        """
        :param holder: the holder file's path; its directory must exist
        :param me: the owner taking and releasing the resource
        :param parse: the owner named by an owner's text, or one that is not alive when the text names none
        :param files: the file operations
        """
        self._holder = holder
        self._me = me
        self._parse = parse
        self._files = files or TakeoverFiles()

    def take(self) -> Outcome[O]:
        """
        Takes the resource unless a live owner holds it or is taking it over.

        :return: how the take ended
        :raises TakeoverError: when an attempt was overtaken by no write it did not know already
        """
        changes: list[Change] = []
        seen = self._read(self._holder)
        outcome = self._attempt(seen)
        while isinstance(outcome, Holding):
            before = seen.generation if seen is not None else self._NO_FILE
            if outcome.generation <= before:
                raise TakeoverError(f"an attempt to take {self._holder} at generation {before} observed generation {outcome.generation}")
            changes.append(Change(before, outcome.generation))
            seen = outcome
            outcome = self._attempt(seen)
        took, holder, ended = outcome
        generation, taking_over = None, False
        if holder is not None and seen is not None:
            generation, taking_over = seen.generation, holder is not seen.owner
        return Outcome(took, holder, generation, tuple(changes), taking_over, ended)

    def holding(self) -> Holding[O] | None:
        """
        :return: what the holder file says, whose owner may have ended; None if there is no file
        """
        return self._read(self._holder)

    def holder(self) -> O | None:
        """
        :return: the owner the holder file names, which may have ended or released the resource; None if there is no file
        """
        holding = self.holding()
        return None if holding is None else holding.owner

    def release(self) -> None:
        """
        Releases the resource if the taking owner holds it.
        """
        holding = self._read(self._holder)
        if holding is None or holding.released or holding.owner != self._me:
            return
        candidate = self._candidate(holding.generation + 1, released=True)
        try:
            self._files.replace(candidate, self._holder)
        finally:
            self._files.unlink(candidate)

    def _attempt(self, seen: Holding[O] | None) -> tuple[bool, O | None, tuple[O, ...]] | Holding[O]:
        """
        :param seen: what the holder file said when last read, or None if there was no file
        :return: whether the taking owner took the resource, the live owner holding it or taking it over if not, and the
            ended owners it was taken over from; or, when another claimer's write of the holder file overtook the attempt,
            what the file says after that write
        """
        if seen is None:
            return self._create()
        if not seen.released and seen.owner.is_alive():
            return False, seen.owner, ()

        ended = [] if seen.released else [seen.owner]
        candidate = self._candidate(seen.generation + 1, released=False)
        try:
            tokens = self._take_token(seen, candidate, ended)
            if not isinstance(tokens, list):
                return tokens
            return self._write_takeover(seen, candidate, tokens, ended)
        finally:
            self._files.unlink(candidate)

    def _write_takeover(
        self, seen: Holding[O], candidate: Path, tokens: list[Path], ended: list[O]
    ) -> tuple[bool, O | None, tuple[O, ...]] | Holding[O]:
        """
        Writes the takeover, only while the holder file is still at the generation seen, so that no later write is undone;
        then removes the tokens. Withdraws the token taken, the last of ``tokens``, if a write overtook the attempt.

        :return: as :meth:`_attempt`
        """
        current = self._read(self._holder)
        if current is None or current.generation != seen.generation:
            self._files.unlink(tokens[-1])
            return self._overtaken(current)
        self._files.replace(candidate, self._holder)
        for token in tokens:
            self._files.unlink(token)
        return True, None, tuple(ended)

    def _take_token(self, seen: Holding[O], candidate: Path, ended: list[O]) -> list[Path] | tuple[bool, O | None, tuple[O, ...]] | Holding[O]:
        """
        Takes the token of the takeover at the generation ``seen`` names, linking the ``candidate`` to it, and takes it over
        from each taker that ended before writing, adding each to ``ended``.

        :return: the tokens from the first on, the last of which is taken; or, as :meth:`_attempt`, the refusal by a live
            taker or what the holder file says after the write that overtook the attempt
        """
        tokens = [self._holder.with_name(f"{self._holder.name}.{seen.generation}.next")]
        while True:
            try:
                self._files.link(candidate, tokens[-1])
                return tokens
            except FileExistsError:
                text = self._files.read(tokens[-1])
            if text is None:
                # the token's taker wrote the holder file, or withdrew because another had written it
                return self._overtaken()
            taker = self._decode(text).owner
            if taker.is_alive():
                return False, taker, ()
            ended.append(taker)
            tokens.append(self._holder.with_name(f"{self._holder.name}.{seen.generation}.{taker.tag}.next"))

    def _create(self) -> tuple[bool, O | None, tuple[O, ...]] | Holding[O]:
        """
        Takes the resource no holder file names by creating the file.

        :return: as :meth:`_attempt`
        """
        candidate = self._candidate(0, released=False)
        try:
            self._files.link(candidate, self._holder)
            return True, None, ()
        except FileExistsError:
            return self._overtaken()
        finally:
            self._files.unlink(candidate)

    def _overtaken(self, current: Holding[O] | None = None) -> Holding[O]:
        """
        :param current: what the holder file says after the write that overtook the attempt, if already read
        :return: what the holder file says after that write
        :raises TakeoverError: when there is no holder file, which no write of the protocol removes
        """
        current = current or self._read(self._holder)
        if current is None:
            raise TakeoverError(f"{self._holder} was removed while it was taken")
        return current

    def _candidate(self, generation: int, released: bool) -> Path:
        """
        :param generation: the generation of the holder file the candidate is to become
        :param released: whether the candidate says the taking owner released the resource
        :return: a new file in the holder file's directory saying so of the taking owner, which no other caller uses
        """
        path = self._holder.with_name(f"{self._holder.name}.candidate-{secrets.token_hex(8)}")
        state = "released" if released else "held"
        self._files.create(path, f"{generation} {state}\n{self._me.format()}")
        return path

    def _read(self, path: Path) -> Holding[O] | None:
        """
        :param path: a holder file or a token
        :return: what the file says, or None if there is no such file
        """
        text = self._files.read(path)
        return None if text is None else self._decode(text)

    def _decode(self, text: str) -> Holding[O]:
        """
        :param text: a holder file's or a token's contents
        :return: what they say; contents without a generation line, as written before generations were, say that the
            owner they name holds the resource at generation 0
        """
        header, _, rest = text.partition("\n")
        match header.split():
            case [generation, ("held" | "released") as state] if generation.isdigit():
                return Holding(self._parse(rest), int(generation), state == "released")
        return Holding(self._parse(text), 0, False)

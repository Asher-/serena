"""
A slot that holds at most one value, which concurrent claimants elect without a lock.
"""

from typing import Generic, TypeVar

T = TypeVar("T")


class ElectedSlot(Generic[T]):
    """
    A slot that holds at most one value: the value of whichever claim found it empty. Of claimants racing for the empty
    slot exactly one takes it, and each learns the value that holds it, so the slot elects one of them without a lock.

    A claim is one ``dict.setdefault`` and a vacating one ``dict.pop`` on a dictionary private to the slot, under one fixed
    key; each is a single atomic step of the interpreter (under the GIL, and under the free-threaded build's per-object
    locking of a dictionary), which is what makes the election safe.
    """

    __slots__ = ("_holder",)

    def __init__(self) -> None:
        self._holder: dict[None, T] = {}

    def claim(self, value: T) -> T:
        """
        :param value: the value to put in the slot if it is empty
        :return: the value that holds the slot: ``value`` if this claim found the slot empty, else the value of the claim
            that did
        """
        return self._holder.setdefault(None, value)

    def held(self) -> T | None:
        """
        :return: the value that holds the slot, or None while it is empty
        """
        return self._holder.get(None)

    def vacate(self) -> None:
        """
        Empties the slot, so that the next claim takes it.
        """
        self._holder.pop(None, None)

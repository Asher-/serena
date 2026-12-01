"""
The routes of ElectedSlot: a claim of the empty slot takes it, and a claim of a held slot gets the value holding it;
held tells the value or None; a vacated slot is taken by the next claim. Claimants racing on threads elect one value.
"""

import threading

from solidlsp.util.elected_slot import ElectedSlot

_BOUND = 5.0
"""the seconds within which every thread of these tests ends"""


def test_a_claim_of_the_empty_slot_takes_it() -> None:
    slot: ElectedSlot[str] = ElectedSlot()

    assert slot.claim("first") == "first"
    assert slot.held() == "first"


def test_a_claim_of_a_held_slot_gets_the_value_holding_it() -> None:
    slot: ElectedSlot[str] = ElectedSlot()
    slot.claim("first")

    assert slot.claim("second") == "first"
    assert slot.held() == "first"


def test_an_empty_slot_holds_nothing() -> None:
    assert ElectedSlot().held() is None


def test_a_vacated_slot_is_taken_by_the_next_claim() -> None:
    slot: ElectedSlot[str] = ElectedSlot()
    slot.claim("first")

    slot.vacate()

    assert slot.held() is None
    assert slot.claim("second") == "second"


def test_vacating_an_empty_slot_leaves_it_empty() -> None:
    slot: ElectedSlot[str] = ElectedSlot()

    slot.vacate()

    assert slot.held() is None


def test_claimants_racing_on_threads_all_get_the_one_value_elected() -> None:
    slot: ElectedSlot[object] = ElectedSlot()
    claimants = 32
    ready = threading.Barrier(claimants)
    tokens = [object() for _ in range(claimants)]
    elected: list[object] = []

    def claim(token: object) -> None:
        ready.wait(_BOUND)
        elected.append(slot.claim(token))

    threads = [threading.Thread(target=claim, args=(token,)) for token in tokens]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(_BOUND)

    assert len(elected) == claimants
    assert len({id(value) for value in elected}) == 1
    assert elected[0] in tokens and slot.held() is elected[0]

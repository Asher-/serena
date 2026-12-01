"""
A clear of a LogBuffer stops reporting every message emitted before it, whatever other clear runs alongside it.
"""

from serena.util.logging import LogBuffer


def test_a_clear_overtaken_by_a_later_clear_does_not_bring_back_what_the_later_one_cleared() -> None:
    buffer = LogBuffer()
    take = buffer.number_emission
    raced: list[bool] = []

    def number_then_let_a_message_and_a_later_clear_run() -> int:
        number = take()
        if not raced:
            raced.append(True)
            buffer.append(take(), "emitted between the two clears")
            buffer.clear()
        return number

    buffer.number_emission = number_then_let_a_message_and_a_later_clear_run  # type: ignore[method-assign]
    buffer.clear()

    assert buffer.get_log_messages().messages == []

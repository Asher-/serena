"""
Routes of serena.config.config_records that no other test tells apart.
"""

from serena.config.config_records import SavedSetting, SavedSettings


class _Patterns(list):
    """A list of a type of its own, which yaml's safe dumper has no representer for."""


def test_a_list_value_is_formatted_as_a_plain_sequence() -> None:
    text = SavedSettings._format(SavedSetting.READ_ONLY_MEMORY_PATTERNS, _Patterns(["a", "b"]))

    assert text == "read_only_memory_patterns:\n- a\n- b\n"


def test_a_value_that_is_no_list_is_formatted_as_it_is() -> None:
    text = SavedSettings._format(SavedSetting.LOG_LEVEL, 10)

    assert text == "log_level: 10\n"

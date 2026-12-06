import pytest

from interprompt.jinja_template import JinjaTemplate
from serena.config.context_mode import SerenaAgentContext

GROK_EXCLUDED_TOOLS = {
    "create_text_file",
    "read_file",
    "execute_shell_command",
    "find_file",
    "list_dir",
    "search_for_pattern",
}

BUILTIN_RUNTIME_CONTEXT_NAMES = [
    name for name in SerenaAgentContext.list_registered_context_names(include_user_contexts=False) if name != "context.template"
]


def _render_context_prompt(context: SerenaAgentContext) -> str:
    """Render with the same template variables SerenaAgent._format_prompt provides.

    Note: context YAMLs (e.g. grok.yml) are currently static (no Jinja), but the variables
    match exactly what _format_prompt supplies. The outer system prompt template uses them.
    """
    # Provide non-empty values so any future Jinja in a context prompt would still be exercised.
    return JinjaTemplate(context.prompt).render(
        available_tools=["find_symbol", "get_symbols_overview", "replace_content"],
        available_markers=["ToolMarkerSymbolicRead"],
        tool_names={"find_symbol": "find_symbol", "get_symbols_overview": "get_symbols_overview"},
    )


def test_grok_context_loads():
    context = SerenaAgentContext.from_name("grok")

    assert context.name == "grok"
    assert context.single_project is True
    assert context.structured_tool_output is None
    assert set(context.excluded_tools) == GROK_EXCLUDED_TOOLS


def test_grok_context_prompt_renders():
    context = SerenaAgentContext.from_name("grok")

    rendered_prompt = _render_context_prompt(context)

    assert rendered_prompt.strip()
    assert "Serena's code intelligence tools" in rendered_prompt


@pytest.mark.parametrize("context_name", BUILTIN_RUNTIME_CONTEXT_NAMES)
def test_builtin_contexts_load_and_prompt_templates_render(context_name: str):
    context = SerenaAgentContext.from_name(context_name)

    rendered_prompt = _render_context_prompt(context)

    assert context.name == context_name
    assert isinstance(context.excluded_tools, list)
    assert rendered_prompt == "" or rendered_prompt.strip()


def test_the_custom_mode_names_follow_the_mode_files_added_and_removed(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from serena.config.context_mode import SerenaAgentMode
    from serena.config.serena_paths import SerenaPaths

    monkeypatch.setattr(SerenaPaths(), "user_modes_dir", str(tmp_path))
    (tmp_path / "first.yml").write_text("name: first\n")
    assert SerenaAgentMode.list_custom_mode_names() == ["first"]

    (tmp_path / "second.yml").write_text("name: second\n")
    assert sorted(SerenaAgentMode.list_custom_mode_names()) == ["first", "second"]

    (tmp_path / "first.yml").unlink()
    assert SerenaAgentMode.list_custom_mode_names() == ["second"]
    assert "second" in SerenaAgentMode.list_registered_mode_names()
    _rescanned(tmp_path)


def test_a_mode_file_added_within_the_directorys_timestamp_granularity_is_listed(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    from serena.config.context_mode import SerenaAgentMode
    from serena.config.serena_paths import SerenaPaths

    monkeypatch.setattr(SerenaPaths(), "user_modes_dir", str(tmp_path))
    (tmp_path / "first.yml").write_text("name: first\n")
    listed_at = os.stat(tmp_path).st_mtime_ns
    assert SerenaAgentMode.list_custom_mode_names() == ["first"]

    # as on a volume whose timestamps have a granularity of a second: the addition leaves the directory's mtime as it was
    (tmp_path / "second.yml").write_text("name: second\n")
    os.utime(tmp_path, ns=(listed_at, listed_at))

    # the call answers from the last reading and posts the directory's rescan, which lists the addition
    assert SerenaAgentMode.list_custom_mode_names() == ["first"]
    _rescanned(tmp_path)
    assert sorted(SerenaAgentMode.list_custom_mode_names()) == ["first", "second"]
    _rescanned(tmp_path)


def _rescanned(directory) -> None:
    """
    Returns once the rescans posted for the directory have run: their owner is reached directly, a private hook, since no
    public operation ends with a posted rescan.
    """
    from serena.config.context_mode import _YamlFileStems

    _YamlFileStems._of_directory[str(directory)]._rescans.run(lambda: None)


def test_a_call_within_the_timestamp_granularity_reads_no_directory(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    import threading
    from pathlib import Path

    from serena.config.context_mode import SerenaAgentMode
    from serena.config.serena_paths import SerenaPaths

    monkeypatch.setattr(SerenaPaths(), "user_modes_dir", str(tmp_path))
    (tmp_path / "first.yml").write_text("name: first\n")
    assert SerenaAgentMode.list_custom_mode_names() == ["first"]
    reading_threads: list[threading.Thread] = []
    glob = Path.glob
    monkeypatch.setattr(Path, "glob", lambda self, pattern: reading_threads.append(threading.current_thread()) or glob(self, pattern))

    for _ in range(3):
        assert SerenaAgentMode.list_custom_mode_names() == ["first"]
    _rescanned(tmp_path)

    # the rescans posted read the directory, none on the calling thread
    assert reading_threads
    assert threading.current_thread() not in reading_threads


def test_a_directory_modified_ahead_of_the_clock_is_read_once(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    import os
    import threading
    import time
    from pathlib import Path

    from serena.config.context_mode import SerenaAgentMode
    from serena.config.serena_paths import SerenaPaths

    monkeypatch.setattr(SerenaPaths(), "user_modes_dir", str(tmp_path))
    (tmp_path / "first.yml").write_text("name: first\n")
    # as on a network volume whose clock runs ahead of this one
    ahead = time.time_ns() + 60 * 1_000_000_000
    os.utime(tmp_path, ns=(ahead, ahead))
    assert SerenaAgentMode.list_custom_mode_names() == ["first"]
    reading_threads: list[threading.Thread] = []
    glob = Path.glob
    monkeypatch.setattr(Path, "glob", lambda self, pattern: reading_threads.append(threading.current_thread()) or glob(self, pattern))

    for _ in range(3):
        assert SerenaAgentMode.list_custom_mode_names() == ["first"]
    _rescanned(tmp_path)

    assert reading_threads == []


def test_the_registered_mode_names_leave_out_the_custom_modes_when_asked_to(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from serena.config.context_mode import SerenaAgentMode
    from serena.config.serena_paths import SerenaPaths

    monkeypatch.setattr(SerenaPaths(), "user_modes_dir", str(tmp_path))
    (tmp_path / "custom_only.yml").write_text("name: custom_only\n")

    own = SerenaAgentMode.list_registered_mode_names(include_user_modes=False)

    assert "custom_only" not in own
    assert "mode.template" not in own
    assert own and own == sorted(set(own))
    assert "custom_only" in SerenaAgentMode.list_registered_mode_names()


def test_the_registered_context_names_leave_out_the_custom_contexts_when_asked_to(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from serena.config.serena_paths import SerenaPaths

    monkeypatch.setattr(SerenaPaths(), "user_contexts_dir", str(tmp_path))
    (tmp_path / "custom_only.yml").write_text("name: custom_only\n")

    own = SerenaAgentContext.list_registered_context_names(include_user_contexts=False)

    assert "custom_only" not in own
    assert own and own == sorted(set(own))
    assert "custom_only" in SerenaAgentContext.list_registered_context_names()


def _held_rescans(directory):
    """
    Holds the directory's rescans until the returned event is set: their owner is reached directly, a private hook, since
    no public operation ends between a rescan's posting and its run.

    :return: the event that releases them
    """
    import threading

    from serena.config.context_mode import _YamlFileStems

    holding, release = threading.Event(), threading.Event()

    def hold() -> None:
        holding.set()
        release.wait(5)

    _YamlFileStems._of_directory[str(directory)]._rescans.post(hold)
    assert holding.wait(1)
    return release


def test_a_rescan_overtaken_by_a_reading_of_a_changed_directory_reads_nothing(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    import os
    import threading
    from pathlib import Path

    from serena.config.context_mode import SerenaAgentMode
    from serena.config.serena_paths import SerenaPaths

    monkeypatch.setattr(SerenaPaths(), "user_modes_dir", str(tmp_path))
    (tmp_path / "first.yml").write_text("name: first\n")
    assert SerenaAgentMode.list_custom_mode_names() == ["first"]
    release = _held_rescans(tmp_path)
    assert SerenaAgentMode.list_custom_mode_names() == ["first"]
    (tmp_path / "second.yml").write_text("name: second\n")
    changed = os.stat(tmp_path).st_mtime_ns + 1_000_000_000
    os.utime(tmp_path, ns=(changed, changed))
    assert sorted(SerenaAgentMode.list_custom_mode_names()) == ["first", "second"]
    reading_threads: list[threading.Thread] = []
    glob = Path.glob
    monkeypatch.setattr(Path, "glob", lambda self, pattern: reading_threads.append(threading.current_thread()) or glob(self, pattern))

    release.set()
    _rescanned(tmp_path)

    assert reading_threads == []


def test_a_rescan_of_a_directory_removed_meanwhile_reads_nothing(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    import shutil

    from serena.config.context_mode import SerenaAgentMode
    from serena.config.serena_paths import SerenaPaths

    modes = tmp_path / "modes"
    modes.mkdir()
    monkeypatch.setattr(SerenaPaths(), "user_modes_dir", str(modes))
    (modes / "first.yml").write_text("name: first\n")
    assert SerenaAgentMode.list_custom_mode_names() == ["first"]
    release = _held_rescans(modes)
    assert SerenaAgentMode.list_custom_mode_names() == ["first"]
    shutil.rmtree(modes)

    release.set()
    _rescanned(modes)

    assert SerenaAgentMode.list_custom_mode_names() == []


def _fork_a_listing_child() -> int:
    """
    Forks a child that lists the custom mode names and exits 0 only if they are first and second.

    :return: the child's pid
    """
    import os
    import warnings

    from serena.config.context_mode import SerenaAgentMode

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        pid = os.fork()
    if pid == 0:
        listed = False
        try:
            listed = sorted(SerenaAgentMode.list_custom_mode_names()) == ["first", "second"]
        finally:
            os._exit(0 if listed else 1)
    return pid


@pytest.mark.skipif(not hasattr(__import__("os"), "fork"), reason="needs os.fork")
def test_a_forked_child_lists_the_mode_files_of_a_directory_whose_rescan_the_parent_has_under_way(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    from serena.config.context_mode import SerenaAgentMode
    from serena.config.serena_paths import SerenaPaths
    from test.serena.config.test_routes_g2_serena_config import FORKED_SAVE_HANG_THRESHOLD, _exit_code_within

    monkeypatch.setattr(SerenaPaths(), "user_modes_dir", str(tmp_path))
    (tmp_path / "first.yml").write_text("name: first\n")
    listed_at = os.stat(tmp_path).st_mtime_ns
    assert SerenaAgentMode.list_custom_mode_names() == ["first"]
    release = _held_rescans(tmp_path)
    try:
        # as on a volume whose timestamps have a granularity of a second: the addition leaves the directory's mtime as it was
        (tmp_path / "second.yml").write_text("name: second\n")
        os.utime(tmp_path, ns=(listed_at, listed_at))

        assert _exit_code_within(_fork_a_listing_child(), FORKED_SAVE_HANG_THRESHOLD) == 0
    finally:
        release.set()
        _rescanned(tmp_path)

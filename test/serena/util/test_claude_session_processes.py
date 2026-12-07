"""Tests for :class:`ClaudeSessionProcesses` at the start of a daemon (plan://serena/explicit_activation_record_events)."""

from pathlib import Path

from serena.util.claude_session_processes import ClaudeSessionProcesses


class TestRearm:
    def test_a_daemon_starting_with_no_registration_ends_no_session(self, tmp_path: Path) -> None:
        ended: list[str] = []
        processes = ClaudeSessionProcesses(tmp_path / "processes", ended.append)
        try:
            processes.rearm()
        finally:
            processes.close()

        assert ended == []

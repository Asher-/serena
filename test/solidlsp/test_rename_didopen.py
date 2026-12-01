from pathlib import Path
from unittest.mock import MagicMock

from solidlsp.ls import SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
from solidlsp.ls_process import LanguageServerInterface
from solidlsp.settings import SolidLSPSettings


class DummyLanguageServer(SolidLanguageServer):
    def __init__(self, repository_root_path: Path, server: MagicMock) -> None:
        self._server = server
        settings = SolidLSPSettings(solidlsp_dir=str(repository_root_path / ".solidlsp"), project_data_path=str(repository_root_path))
        super().__init__(LanguageServerConfig(LanguageServerId.TYPESCRIPT), str(repository_root_path), None, "typescript", settings)
        self.server_started = True

    def _create_language_server_interface(self, logging_fn: object) -> LanguageServerInterface:
        return self._server

    def _start_server(self) -> None:
        raise AssertionError("Not used in this test")

    def _create_base_initialize_params(self) -> dict:
        return {}


def test_request_rename_symbol_edit_opens_file_before_rename(tmp_path) -> None:
    (tmp_path / "index.ts").write_text("export const x = 1;\n", encoding="utf-8")

    events: list[str] = []

    notify = MagicMock()
    notify.did_open_text_document.side_effect = lambda *_args, **_kwargs: events.append("didOpen")
    notify.did_close_text_document.side_effect = lambda *_args, **_kwargs: events.append("didClose")

    send = MagicMock()
    send.rename.side_effect = lambda *_args, **_kwargs: events.append("rename")

    server = MagicMock()
    server.notify = notify
    server.send = send

    language_server = DummyLanguageServer(tmp_path, server)

    try:
        result = language_server.request_rename_symbol_edit(relative_file_path="index.ts", line=0, column=0, new_name="y")
    finally:
        # the registry of open files the constructor gave the language server ends with the test
        language_server._open_files.retire()
    assert result is None
    assert events == ["didOpen", "rename", "didClose"]

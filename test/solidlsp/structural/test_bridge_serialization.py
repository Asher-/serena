"""
Concurrent callers of one bridge each get the answer to their own request: a bridge's frames never interleave. The bridge
here starts its stand-in on pipes in place of a supervised process, so no supervisor is needed.
"""

import subprocess
import sys
import textwrap
import threading
from pathlib import Path
from secrets import token_hex
from typing import Any

import pytest

from solidlsp.structural.bridge_process import StructuralBridge
from solidlsp.util import supervise

_CALLERS = 4

_STAND_IN = textwrap.dedent(
    """
    import json, os, struct
    while True:
        prefix = os.read(0, 4)
        if len(prefix) < 4:
            break
        (length,) = struct.unpack("<I", prefix)
        body = b""
        while len(body) < length:
            body += os.read(0, length - len(body))
        encoded = json.dumps({"value": json.loads(body).get("value"), "pid": os.getpid()}).encode()
        for byte in struct.pack("<I", len(encoded)) + encoded:
            os.write(1, bytes([byte]))
    """
)
"""A bridge that answers each request a byte at a time, so an interleaved read would tear an answer."""


class _PipedProcess:
    """A process on pipes, standing where a supervised process stands."""

    def __init__(self, args: list[str], records: Path, **_options: Any) -> None:
        self._process = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
        self.stdin = self._process.stdin
        self.stdout = self._process.stdout
        self.stderr = self._process.stderr
        self.record = records / f"{token_hex(6)}.json"

    def poll(self) -> int | None:
        return self._process.poll()

    def terminate(self) -> None:
        self._process.terminate()

    def kill(self) -> None:
        self._process.kill()

    def wait(self, timeout: float | None = None) -> int:
        return self._process.wait(timeout)

    def close_streams(self) -> None:
        for stream in (self.stdin, self.stdout, self.stderr):
            if stream is not None:
                stream.close()

    def release(self) -> None:
        pass

    def reclaim_stdout(self, consumed: int) -> None:
        pass


def test_concurrent_callers_each_get_their_own_answer_from_the_one_bridge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(supervise.ROOT_ENV, str(tmp_path))
    monkeypatch.setattr(supervise, "Popen", lambda args, **options: _PipedProcess(args, tmp_path, **options))
    bridge = StructuralBridge([sys.executable, "-c", _STAND_IN], "stand-in")
    start = threading.Barrier(_CALLERS)
    answers: dict[int, dict] = {}

    def ask(index: int) -> None:
        start.wait()
        answers[index] = bridge.call("echo", value=index)

    callers = [threading.Thread(target=ask, args=(index,)) for index in range(_CALLERS)]
    for caller in callers:
        caller.start()
    for caller in callers:
        caller.join(5)
    bridge.close()

    assert {index: answer["value"] for index, answer in answers.items()} == {index: index for index in range(_CALLERS)}
    assert len({answer["pid"] for answer in answers.values()}) == 1

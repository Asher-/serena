"""
The one process per launch command that runs the launches of a JetBrains IDE for every Serena process of the user.
"""
# SPDX-License-Identifier: GPL-3.0-or-later

import hashlib
import json
import logging
import os
import secrets
import selectors
import socket
import stat
import struct
import sys
import tempfile
import threading
from abc import ABC, abstractmethod
from concurrent.futures import Future, InvalidStateError
from pathlib import Path
from typing import ClassVar

from overrides import override

from solidlsp.util.claim_file import ClaimFile
from solidlsp.util.elected_slot import ElectedSlot
from solidlsp.util.serial_executor import SerialExecutor

log = logging.getLogger(__name__)


class LaunchError(RuntimeError):
    """
    A launch whose outcome is not known, because its launcher ended before answering, or which its launcher refused.
    """


class LauncherEndedError(LaunchError):
    """
    A launch no launcher took up, because the launcher it was asked of has ended.
    """


class LaunchCommand(ABC):
    """
    A command launching an IDE for a project.
    """

    @property
    @abstractmethod
    def identity(self) -> str:
        """The text two launch commands share exactly when they are the same."""

    @abstractmethod
    def run(self, project_root: str) -> None:
        """
        Runs the command for a project, returning once it has exited.

        :param project_root: the root directory of the project
        """


class _Endpoint(ABC):
    """
    The place at which a launcher listens, which other processes of the user derive from the launcher's claim.
    """

    def __init__(self, path: Path) -> None:
        """
        :param path: the file by which the launcher is found
        """
        self._path = path

    @staticmethod
    def of(directory: Path, identity: str, tag: str) -> "_Endpoint":
        """
        :param directory: the directory of the user's launchers
        :param identity: the launch command's identity
        :param tag: the tag of the launcher's process
        :return: the endpoint of that process's launcher of that command
        """
        name = hashlib.sha256(f"{identity}\n{tag}".encode()).hexdigest()[:16]
        if os.name == "posix":
            return _UnixEndpoint(directory / f"{name}.sock")
        return _LoopbackEndpoint(directory / f"{name}.json")

    @property
    def token(self) -> str:
        """The secret a request to the launcher carries."""
        return ""

    @abstractmethod
    def listen(self) -> socket.socket:
        """
        :return: the socket the launcher accepts connections on
        """

    @abstractmethod
    def connect(self) -> socket.socket:
        """
        :return: a connection to the launcher
        :raises OSError: when no launcher listens here
        """

    @abstractmethod
    def admits(self, connection: socket.socket, token: str) -> bool:
        """
        :param connection: an accepted connection
        :param token: the secret the connection's request carries
        :return: whether the connection is the user's own
        """

    def close(self) -> None:
        """
        Removes the file by which the launcher is found.
        """
        self._path.unlink(missing_ok=True)


class _UnixEndpoint(_Endpoint):
    """
    A Unix-domain socket in a directory only the user can enter.
    """

    _PEER_UID_OPTIONS: ClassVar[dict[str, tuple[int, int, str, int]]] = {
        "linux": (socket.SOL_SOCKET, 17, "=iii", 1),
        "darwin": (0, 1, "=II", 1),
    }
    """by platform, the level and the name of the socket option reporting a peer's credentials, their leading fields and the
    position of the user id among these: SO_PEERCRED (struct ucred) and LOCAL_PEERCRED (struct xucred)"""

    def __init__(self, path: Path, platform: str = sys.platform) -> None:
        """
        :param path: the socket by which the launcher is found
        :param platform: the platform, as sys.platform names it, whose socket option reports a peer's credentials
        """
        super().__init__(path)
        self._platform = platform

    @override
    def listen(self) -> socket.socket:
        self._path.unlink(missing_ok=True)
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            listener.bind(str(self._path))
            listener.listen(128)
        except BaseException:
            listener.close()
            raise
        return listener

    @override
    def connect(self) -> socket.socket:
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            connection.connect(str(self._path))
        except BaseException:
            connection.close()
            raise
        return connection

    @override
    def admits(self, connection: socket.socket, token: str) -> bool:
        option = self._PEER_UID_OPTIONS.get(self._platform)
        if option is None:
            # the directory alone keeps other users out
            return True
        level, name, fields, uid_position = option
        credentials = connection.getsockopt(level, name, 128)
        return struct.unpack_from(fields, credentials)[uid_position] == os.getuid()


class _LoopbackEndpoint(_Endpoint):
    """
    A TCP port of the loopback interface, named with a secret in a file only the user can read.
    """

    _token = ""

    @property
    @override
    def token(self) -> str:
        return self._token

    @override
    def listen(self) -> socket.socket:
        self._token = secrets.token_hex(32)
        listener = socket.create_server(("127.0.0.1", 0), backlog=128)
        try:
            self._path.unlink(missing_ok=True)
            with os.fdopen(os.open(self._path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as f:
                json.dump({"port": listener.getsockname()[1], "token": self._token}, f)
        except BaseException:
            listener.close()
            raise
        return listener

    @override
    def connect(self) -> socket.socket:
        named = json.loads(self._path.read_text())
        self._token = named["token"]
        return socket.create_connection(("127.0.0.1", named["port"]))

    @override
    def admits(self, connection: socket.socket, token: str) -> bool:
        return secrets.compare_digest(token, self._token)


class _Launcher(ABC):
    """
    Runs the launches of one launch command, in this process or in another.
    """

    @property
    @abstractmethod
    def ended(self) -> bool:
        """Whether the launcher is known to have ended."""

    @abstractmethod
    def launch(self, project_root: str) -> None:
        """
        Launches the IDE for a project, returning once the launch command has exited.

        :param project_root: the root directory of the project
        :raises LauncherEndedError: when the launcher has ended, so that it took the launch up at no time
        :raises LaunchError: when the launcher ended before answering, or refused the launch
        """

    @abstractmethod
    def close(self) -> None:
        """
        Ends the launcher if it runs in this process.
        """


class _RemoteLauncher(_Launcher):
    """
    The launcher of another process.
    """

    def __init__(self, endpoint: _Endpoint) -> None:
        """
        :param endpoint: the place at which the launcher listens
        """
        self._endpoint = endpoint

    @property
    @override
    def ended(self) -> bool:
        return False

    @override
    def launch(self, project_root: str) -> None:
        try:
            connection = self._endpoint.connect()
        except (OSError, ValueError) as e:
            raise LauncherEndedError(f"The process launching the IDE has ended; the next activation launches it: {e}") from e
        with connection:
            answer = b""
            try:
                connection.sendall(json.dumps({"token": self._endpoint.token, "project_root": project_root}).encode() + b"\n")
                while not answer.endswith(b"\n"):
                    part = connection.recv(4096)
                    if not part:
                        break
                    answer += part
            except OSError as e:
                log.info("The connection to the process launching the IDE ended: %s", e)
                answer = b""
        if not answer.endswith(b"\n"):
            raise LaunchError(_LocalLauncher.ENDED_BEFORE_ANSWERING)
        error = json.loads(answer)["error"]
        if error is not None:
            raise LaunchError(error)

    @override
    def close(self) -> None:
        pass


class _LocalLauncher(_Launcher):
    """
    The launcher run by this process, which holds the claim of its launch command until it is closed.

    One thread accepts the connections and reads their requests, each a project's root; another, the owner of the
    launches, runs them one after another, in the order in which they came. Requests for one root under way share its
    launch. The IDE starts with the environment of this process, whichever process asked for it.
    """

    ENDED_BEFORE_ANSWERING: ClassVar[str] = (
        "The process launching the IDE ended before answering; whether the IDE was opened is not known. The next activation launches it."
    )

    _REQUEST_LIMIT = 65536
    """the bytes a request may hold"""

    def __init__(self, command: LaunchCommand, endpoint: _Endpoint) -> None:
        """
        Opens the listener, so that a process that finds this one's claim can connect at once.

        :param command: the launch command
        :param endpoint: the place to listen at
        """
        self._command = command
        self._endpoint = endpoint
        self._listener = endpoint.listen()
        self._wake_read, self._wake_write = socket.socketpair()
        self._server = threading.Thread(target=self._serve, name="JetBrainsLauncherConnections", daemon=True)
        self._owner = SerialExecutor("JetBrainsLauncher", starts_on_first_work=True)
        self._launches: dict[str, Future[None]] = {}
        """the launches under way by project root; each is removed as it ends"""
        self._claim: ClaimFile | None = None
        self._closing: ElectedSlot[object] = ElectedSlot()
        """the token of the call elected to close the launcher"""
        self._ending = False
        self._ended = False

    @property
    @override
    def ended(self) -> bool:
        return self._ended

    def serve(self, claim: ClaimFile) -> None:
        """
        Starts to accept requests.

        :param claim: the claim of the launch command, which this process holds; released as the launcher closes
        """
        self._claim = claim
        self._server.start()

    @override
    def launch(self, project_root: str) -> None:
        self._submit(project_root).result()

    @override
    def close(self) -> None:
        """
        Stops accepting requests, answers those under way with the launcher's end and releases the claim. A launch command
        already started is not ended.
        """
        token = object()
        if self._closing.claim(token) is not token:
            return
        self._ending = True
        self._stop_accepting()

        # the launches under way are answered, and those not yet begun are not run
        self._owner.retire()
        for launch in list(self._launches.values()):
            self._complete(launch, LaunchError(self.ENDED_BEFORE_ANSWERING))

        if self._claim is not None:
            self._claim.release()
        self._ended = True

    def _stop_accepting(self) -> None:
        """
        Ends the thread accepting connections, if it was started, then closes the listener and its endpoint, so that no
        connection is accepted from now on.
        """
        if self._claim is not None:
            self._wake_write.send(b"x")
            self._server.join()
        for opened in (self._listener, self._wake_read, self._wake_write):
            opened.close()
        self._endpoint.close()

    def _submit(self, project_root: str) -> "Future[None]":
        """
        :param project_root: the root directory of a project
        :return: the launch for the project, of those under way or a new one
        """
        launch: Future[None] = Future()
        elected = self._launches.setdefault(project_root, launch)
        if elected is launch:

            def run() -> None:
                error: LaunchError | None = None
                if self._ending:
                    error = LaunchError(self.ENDED_BEFORE_ANSWERING)
                else:
                    try:
                        self._command.run(project_root)
                    except Exception as e:
                        log.error("Failed to launch the IDE for %s", project_root, exc_info=e)
                        error = LaunchError(f"Failed to launch the IDE for {project_root}: {e}")
                del self._launches[project_root]
                self._complete(launch, error)

            self._owner.post(run, on_ended=lambda _: self._complete(launch, LaunchError(self.ENDED_BEFORE_ANSWERING)))
        return elected

    @staticmethod
    def _complete(launch: "Future[None]", error: LaunchError | None) -> None:
        """
        Ends a launch unless it was ended already, by its own end or by the launcher's.

        :param launch: the launch
        :param error: how it failed, or None
        """
        try:
            if error is None:
                launch.set_result(None)
            else:
                launch.set_exception(error)
        except InvalidStateError:
            pass

    def _serve(self) -> None:
        """
        Accepts connections and reads their requests until the launcher closes.
        """
        with selectors.DefaultSelector() as selector:
            selector.register(self._listener, selectors.EVENT_READ)
            selector.register(self._wake_read, selectors.EVENT_READ)
            while True:
                for key, _ in selector.select():
                    if key.fileobj is self._wake_read:
                        # the connections whose requests have not been read end unanswered
                        for other in list(selector.get_map().values()):
                            if isinstance(other.data, bytearray):
                                other.fileobj.close()  # type: ignore[union-attr]
                        return
                    if key.fileobj is self._listener:
                        self._accept(selector)
                    else:
                        self._read(selector, key.fileobj, key.data)  # type: ignore[arg-type]

    def _accept(self, selector: selectors.BaseSelector) -> None:
        """
        :param selector: the selector to register the accepted connection with
        """
        try:
            connection, _ = self._listener.accept()
        except OSError as e:
            log.info("A connection to the launcher ended before it was accepted: %s", e)
            return
        connection.setblocking(False)
        selector.register(connection, selectors.EVENT_READ, bytearray())

    def _read(self, selector: selectors.BaseSelector, connection: socket.socket, request: bytearray) -> None:
        """
        Reads what there is of a connection's request, and takes the request up once it is complete.

        :param selector: the selector the connection is registered with
        :param connection: the connection
        :param request: what was read of the request before
        """
        try:
            part = connection.recv(4096)
        except OSError:
            part = b""
        request += part
        complete = request.endswith(b"\n")
        if part and not complete and len(request) <= self._REQUEST_LIMIT:
            return
        selector.unregister(connection)
        if not complete:
            connection.close()
            return
        self._take_up(connection, bytes(request))

    def _take_up(self, connection: socket.socket, request: bytes) -> None:
        """
        Answers a complete request with its refusal, or with the outcome of the launch it asks for once that has ended.

        :param connection: the connection of the request, no longer registered with the selector
        :param request: the request
        """
        connection.setblocking(True)
        refusal, project_root = self._examine(connection, request)
        if refusal is not None:
            self._answer(connection, refusal)
            return
        self._submit(project_root).add_done_callback(
            lambda launch: self._answer(connection, None if launch.exception() is None else str(launch.exception()))
        )

    def _examine(self, connection: socket.socket, request: bytes) -> tuple[str | None, str]:
        """
        :param connection: the connection of a request
        :param request: the request
        :return: why the request is refused, or None, and the project root it names
        """
        try:
            parsed = json.loads(request)
            token, project_root = str(parsed["token"]), str(parsed["project_root"])
        except (ValueError, KeyError, TypeError):
            return "The request to launch the IDE is malformed.", ""
        if not self._endpoint.admits(connection, token):
            return "The request to launch the IDE comes from another user.", ""
        if not (os.path.isabs(project_root) and os.path.isdir(project_root)):
            return f"The IDE is not launched for {project_root}, which is not an absolute path of a directory.", ""
        return None, project_root

    @staticmethod
    def _answer(connection: socket.socket, error: str | None) -> None:
        """
        :param connection: the connection of a request
        :param error: why the request failed, or None
        """
        with connection:
            try:
                connection.sendall(json.dumps({"error": error}).encode() + b"\n")
            except OSError as e:
                log.info("The process that asked for a launch of the IDE has gone: %s", e)


class _Election:
    """
    The finding of the launcher of one launch command by one caller of this process, which the others share.
    """

    def __init__(self) -> None:
        self._found: Future[_Launcher] = Future()
        self._finder: ElectedSlot[object] = ElectedSlot()
        """the token of the caller elected to find the launcher"""
        self._successor: ElectedSlot[_Election] = ElectedSlot()
        """the election that follows this one"""

    @property
    def decided(self) -> bool:
        """Whether the launcher has been found, or could not be."""
        return self._found.done()

    @property
    def over(self) -> bool:
        """Whether a later caller has to find a launcher anew: none could be found, or the one found is known to have ended."""
        return self._found.done() and (self._found.exception() is not None or self._found.result().ended)

    def successor(self) -> "_Election":
        """
        :return: the election that follows this one, the same for every caller
        """
        return self._successor.claim(_Election())

    def launcher(self, command: LaunchCommand) -> _Launcher:
        """
        :param command: the launch command
        :return: the launcher, found by this caller if it is the first
        :raises LaunchError: when the launcher could not be found
        """
        token = object()
        if self._finder.claim(token) is token:
            try:
                self._found.set_result(self._find(command))
            except LaunchError as e:
                self._found.set_exception(e)
            except Exception as e:
                self._found.set_exception(LaunchError(f"No launcher of the IDE could be found: {e}"))
        return self._found.result()

    def end(self) -> None:
        """
        Ends the launcher found, if it runs in this process.
        """
        if self._found.done() and self._found.exception() is None:
            self._found.result().close()

    @staticmethod
    def _find(command: LaunchCommand) -> _Launcher:
        """
        Claims the launch command once, its listener open already, and runs its launcher in this process if it took the
        claim; the process that holds the claim is the launcher otherwise.

        :param command: the launch command
        :return: the launcher
        :raises LaunchError: when the claim names no other process
        """
        directory = _directory()
        key = hashlib.sha256(command.identity.encode()).hexdigest()[:16]
        own_tag = ClaimFile.own_tag()
        claim = ClaimFile(directory / f"{key}.claim")
        launcher = _LocalLauncher(command, _Endpoint.of(directory, command.identity, own_tag))
        try:
            outcome = claim.claim()
        except BaseException:
            launcher.close()
            raise
        if outcome.took:
            return _Election._serve_taken(launcher, claim, outcome, directory, command)
        launcher.close()
        return _Election._holders_launcher(outcome, own_tag, directory, command)

    @staticmethod
    def _serve_taken(
        launcher: _LocalLauncher, claim: ClaimFile, outcome: ClaimFile.Outcome, directory: Path, command: LaunchCommand
    ) -> _Launcher:
        """
        Closes the places of the launchers whose processes ended without closing them, then serves the claim taken.

        :return: the launcher, now serving
        """
        for ended_tag in outcome.ended_tags:
            _Endpoint.of(directory, command.identity, ended_tag).close()
        launcher.serve(claim)
        return launcher

    @staticmethod
    def _holders_launcher(outcome: ClaimFile.Outcome, own_tag: str, directory: Path, command: LaunchCommand) -> _Launcher:
        """
        :return: the launcher of the process holding the claim, which this process did not take
        :raises LaunchError: when the claim names no other process
        """
        if outcome.holder_tag is None or outcome.holder_tag == own_tag:
            raise LaunchError("The launcher of the IDE is ending; the next activation launches the IDE.")
        return _RemoteLauncher(_Endpoint.of(directory, command.identity, outcome.holder_tag))


def _directory() -> Path:
    """
    :return: the directory of the user's launchers, which only the user can enter
    :raises LaunchError: when the directory is another user's or others can enter it
    """
    if os.name != "posix":
        directory = Path(tempfile.gettempdir()) / "serena-launch"
        directory.mkdir(exist_ok=True)
        return directory
    directory = Path(tempfile.gettempdir()) / f"serena-launch-{os.getuid()}"
    directory.mkdir(mode=0o700, exist_ok=True)
    found = directory.lstat()
    if not stat.S_ISDIR(found.st_mode) or found.st_uid != os.getuid() or found.st_mode & 0o077:
        raise LaunchError(f"{directory} is not a directory that only this user can enter")
    return directory


class PluginServerLaunchers:
    """
    The launchers of this process's launch commands, each run by whichever process of the user claimed it first.

    No caller waits to claim: a caller claims at most once, before it waits for anything, and then waits for the outcome of
    its own launch alone. A caller whose launcher ends fails, and the next call finds a launcher anew.
    """

    _elections: ClassVar[dict[str, _Election]] = {}
    """the latest known election by launch command"""

    @classmethod
    def launch(cls, command: LaunchCommand, project_root: str) -> None:
        """
        Launches the IDE for a project by the launcher of the command, returning once the launch command has exited.

        :param command: the launch command
        :param project_root: the root directory of the project
        :raises LaunchError: when the launch failed or its outcome is not known
        """
        election = cls._elections.setdefault(command.identity, _Election())
        while election.over:
            election = cls._advance(command, election)

        # a launcher found before this call may have ended since, which shows at the connection; it took nothing up then
        remembered = election.decided
        try:
            election.launcher(command).launch(project_root)
        except LauncherEndedError:
            if not remembered:
                raise
            cls._advance(command, election).launcher(command).launch(project_root)

    @classmethod
    def _advance(cls, command: LaunchCommand, election: _Election) -> _Election:
        """
        :param command: the launch command
        :param election: an election whose launcher has ended
        :return: the one that follows it
        """
        successor = election.successor()
        cls._elections[command.identity] = successor
        return successor

    @classmethod
    def end(cls) -> None:
        """
        Ends the launchers this process runs. A call made meanwhile fails, and a later one finds a launcher anew.
        """
        for election in list(cls._elections.values()):
            election.end()

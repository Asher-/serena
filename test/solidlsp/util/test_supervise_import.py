import subprocess
import sys
import textwrap

import pytest

_IMPORTERS = ("solidlsp.util.supervise", "serena.dashboard.dashboard_tray_manager", "serena.util.descriptor_limit")
"""The supervise package, the importer of it that runs on Windows, and the importer of resource that a daemon's start runs."""

_LOAD_AS_ON_WINDOWS = textwrap.dedent(
    """
    import importlib
    import os
    import re
    import select
    import signal
    import sys

    importers = sys.argv[1:]
    for importer in importers:
        importlib.import_module(importer)

    # every first-party module loads afresh, while the third-party and standard modules it loaded stay as loaded, as
    # they would be on Windows, so only first-party bodies meet the names Windows lacks
    for name in [name for name in sys.modules if name.split(".")[0] in ("solidlsp", "serena")]:
        del sys.modules[name]

    # the modules Python has only on Unix
    for module in ("fcntl", "resource", "pwd", "grp", "termios", "tty", "pty", "posix", "syslog", "crypt"):
        sys.modules[module] = None

    # the signals Windows has (signal's documentation, "On Windows, signal() can only be called with ..."); every
    # other signal constant goes, with the calls Windows lacks
    windows_signals = {"SIGABRT", "SIGFPE", "SIGILL", "SIGINT", "SIGSEGV", "SIGTERM", "SIGBREAK"}
    unix_calls = ("alarm", "pause", "setitimer", "getitimer", "siginterrupt", "pthread_kill", "pthread_sigmask",
                  "sigpending", "sigwait", "sigwaitinfo", "sigtimedwait", "pidfd_send_signal")
    for name in [name for name in vars(signal) if re.fullmatch("SIG[A-Z0-9]+", name) and name not in windows_signals]:
        delattr(signal, name)
    for name in unix_calls:
        if hasattr(signal, name):
            delattr(signal, name)

    # the os calls and flags os's documentation marks Unix-only
    unix_os = ("fork", "forkpty", "register_at_fork", "killpg", "getpgid", "setpgid", "getpgrp", "setpgrp", "setsid",
               "getsid", "getuid", "geteuid", "getgid", "getegid", "setuid", "setgid", "getgroups", "getloadavg",
               "wait3", "wait4", "waitid", "WNOHANG", "WUNTRACED", "WCONTINUED", "mkfifo", "mknod", "pidfd_open",
               "fstatvfs", "statvfs", "sysconf", "pathconf", "fpathconf", "sched_getaffinity", "nice", "openpty",
               "ttyname", "ctermid", "chown", "fchown", "lchown", "chroot", "sync", "O_NONBLOCK", "O_CLOEXEC",
               "O_NOFOLLOW", "O_SYNC", "O_DSYNC", "O_NOCTTY")
    for name in unix_os:
        if hasattr(os, name):
            delattr(os, name)

    # the event queues select has only on Unix
    for name in [name for name in vars(select) if name in ("kqueue", "kevent", "epoll", "poll", "devpoll")
                 or name.startswith(("KQ_", "EPOLL", "POLL"))]:
        delattr(select, name)

    for importer in importers:
        importlib.import_module(importer)
    """
)
"""A program that imports each module its arguments name, then imports each afresh where Python, as on Windows, has
none of the modules, signals, os calls and select event queues Python has only on Unix."""


@pytest.mark.skipif(sys.platform == "win32", reason="Windows itself lacks the names the program takes away")
def test_supervise_and_its_windows_importer_load_where_python_has_only_what_windows_has() -> None:
    completed = subprocess.run(
        [sys.executable, "-c", _LOAD_AS_ON_WINDOWS, *_IMPORTERS], check=False, capture_output=True, text=True, timeout=120
    )

    assert completed.returncode == 0, completed.stderr


@pytest.mark.skipif(sys.platform != "win32", reason="the importers load on Windows itself only there")
def test_supervise_and_its_windows_importer_load_on_windows() -> None:
    completed = subprocess.run(
        [sys.executable, "-c", "import importlib, sys\nfor name in sys.argv[1:]: importlib.import_module(name)", *_IMPORTERS],
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert completed.returncode == 0, completed.stderr

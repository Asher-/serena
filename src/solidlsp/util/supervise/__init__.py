"""
Every process serena starts, started through the brain-supervise program.

A supervised process leads a process group of its own under a supervisor that leads a session of
its own, writes its streams to files and FIFOs rather than to pipes serena holds, and has its outcome
recorded whether or not serena is running, so a language server or bridge outlives a SIGKILL of
serena's process group or a SIGTERM of serena
(pg://brain/daemon/restart/survival). :class:`Popen` and :func:`run` stand where ``subprocess.Popen``
and ``subprocess.run`` stood; ``subprocess.PIPE``, ``subprocess.DEVNULL``, ``subprocess.STDOUT`` and its
exceptions keep their meanings. This package is the one place serena calls ``subprocess`` to start
anything, and what it starts is the supervisor; the one start elsewhere is the command-line editor of
serena/cli.py, exempted by decision://brain/daemon_restart_survival/serena/cli/editor.

Its modules, each re-exported here: :mod:`.processes` (the program, outcomes, start times and the exits a record's
first read registers), :mod:`.wakeup` (the kernel's event queue), :mod:`.record` (process records), :mod:`.fifo`
(the streams), :mod:`.popen` (:class:`Popen`, :func:`run`, :func:`check_output`) and :mod:`.adoption` (startup
adoption and continuations).
"""

from solidlsp.util.supervise.adoption import CONTINUATIONS, Adoption, Calls, Continuation, Continuations
from solidlsp.util.supervise.fifo import _FifoOpen, _FifoWriter, _Follow
from solidlsp.util.supervise.popen import (
    Popen,
    PopenOptions,
    Seams,
    _argv,
    _descriptor,
    _give_spec,
    _is_pipe_or_socket,
    _not_runnable,
    check_output,
    run,
)
from solidlsp.util.supervise.processes import (
    _F_PUNCHHOLE,
    _F_SETNOSIGPIPE,
    _FALLOC_PUNCH_HOLE,
    _READ_ONLY_STDIN,
    _SIGNALS,
    _STOP_SECONDS,
    CALL_ID,
    EVENT_QUEUES,
    INLINE_KIND,
    PROCESSES,
    RECLAIM_BYTES,
    ROOT_ENV,
    WITHHOLDS_SIGPIPE,
    Outcome,
    Processes,
    _CheckedStarts,
    _fields,
    _FirstReadExits,
    _LibcLoader,
    _load_libc,
    _names_a_process,
    _Opener,
    _pidfd_open,
    _PidfdOpener,
    _read_fields,
    _recorded_end,
    alive,
    await_exit,
    own_start_time,
    read_outcome,
    restart_root,
    start_time,
)
from solidlsp.util.supervise.record import (
    Record,
    Waiting,
    _discard,
    _FirstRead,
    _Gate,
    _punch_hole,
    _signal,
    name_holder,
    name_holder_where_watched,
    reclaim,
    records,
)
from solidlsp.util.supervise.service import PROGRAM_ENV, NotHeld, program
from solidlsp.util.supervise.wakeup import Wakeup, _await_on, _EpollWakeup, _Inotify, _KqueueWakeup, _refusing_writer, _Watching, await_end

OWNER = "serena"
"""
The server whose records these are: they live under ``<root>/serena/process``. Serena sets it when it starts, so the
modules read it here when they run.
"""


__all__ = [
    "CALL_ID",
    "CONTINUATIONS",
    "EVENT_QUEUES",
    "INLINE_KIND",
    "PROCESSES",
    "PROGRAM_ENV",
    "RECLAIM_BYTES",
    "ROOT_ENV",
    "WITHHOLDS_SIGPIPE",
    "_FALLOC_PUNCH_HOLE",
    "_F_PUNCHHOLE",
    "_F_SETNOSIGPIPE",
    "_READ_ONLY_STDIN",
    "_SIGNALS",
    "_STOP_SECONDS",
    "Adoption",
    "Calls",
    "Continuation",
    "Continuations",
    "NotHeld",
    "Outcome",
    "Popen",
    "PopenOptions",
    "Processes",
    "Record",
    "Seams",
    "Waiting",
    "Wakeup",
    "_CheckedStarts",
    "_EpollWakeup",
    "_FifoOpen",
    "_FifoWriter",
    "_FirstRead",
    "_FirstReadExits",
    "_Follow",
    "_Gate",
    "_Inotify",
    "_KqueueWakeup",
    "_LibcLoader",
    "_Opener",
    "_PidfdOpener",
    "_Watching",
    "_argv",
    "_await_on",
    "_descriptor",
    "_discard",
    "_fields",
    "_give_spec",
    "_is_pipe_or_socket",
    "_load_libc",
    "_names_a_process",
    "_not_runnable",
    "_pidfd_open",
    "_punch_hole",
    "_read_fields",
    "_recorded_end",
    "_refusing_writer",
    "_signal",
    "alive",
    "await_end",
    "await_exit",
    "check_output",
    "name_holder",
    "name_holder_where_watched",
    "own_start_time",
    "program",
    "read_outcome",
    "reclaim",
    "records",
    "restart_root",
    "run",
    "start_time",
]

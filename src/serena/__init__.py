# SPDX-License-Identifier: GPL-3.0-or-later

__version__ = "2.1.1.dev0"

import functools
import logging

log = logging.getLogger(__name__)


@functools.cache
def serena_version() -> str:
    """
    :return: the version of the package, including git status if available. It is determined once per process, since the
        git status takes several subprocesses to read and the code a process runs does not change.
    """
    from serena.util.git import get_git_status

    version = __version__
    try:
        git_status = get_git_status()
        if git_status is not None:
            version += f"-{git_status.commit[:8]}"
            if not git_status.is_clean:
                version += "-dirty"
    except:
        pass
    return version


def _init_log_configuration() -> None:
    from sensai.util import logging

    def _configure() -> None:
        logging.getLogger("PIL").setLevel(logging.WARNING)

    logging.set_configure_callback(_configure)


_init_log_configuration()

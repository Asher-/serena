"""
The daemon's limit on open file descriptors.
"""

import importlib
import logging
from types import ModuleType

log = logging.getLogger(__name__)


_RESOURCE: ModuleType | None
"""The resource module, or None where Python has none, as on Windows."""
try:
    _RESOURCE = importlib.import_module("resource")
except ModuleNotFoundError:
    _RESOURCE = None


class DescriptorLimit:
    """
    The soft limit on the daemon's open file descriptors, sized for a daemon that holds the pipes of many language servers
    at once.
    """

    _TARGET = 10240
    """the soft limit the daemon runs with, unless the hard limit is lower."""

    @classmethod
    def raise_soft_limit(cls) -> None:
        """
        Raises the soft limit on open file descriptors to its target, or to the hard limit where that is lower, and logs
        the soft and hard limits in effect. A soft limit already at least that high is left as it is. Where Python has no
        ``resource`` module, nothing is changed.
        """
        if _RESOURCE is None:
            log.info("Python has no resource module here, so the limit on open file descriptors is left as it is")
            return

        soft, hard = _RESOURCE.getrlimit(_RESOURCE.RLIMIT_NOFILE)
        target = cls._TARGET if hard == _RESOURCE.RLIM_INFINITY else min(cls._TARGET, hard)
        if soft != _RESOURCE.RLIM_INFINITY and soft < target:
            _RESOURCE.setrlimit(_RESOURCE.RLIMIT_NOFILE, (target, hard))

        # the limits in effect
        shown = ["unlimited" if limit == _RESOURCE.RLIM_INFINITY else limit for limit in _RESOURCE.getrlimit(_RESOURCE.RLIMIT_NOFILE)]
        log.info("Open file descriptor limits in effect: soft %s, hard %s", *shown)

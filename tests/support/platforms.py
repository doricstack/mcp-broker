"""Platform conditions the test tiers share."""

from __future__ import annotations

import os
import sys

import pytest

HARNESS_POSIX_ONLY = (
    "the real-daemon harness is POSIX only: it hands the lifeline over with "
    "pass_fds, freezes the daemon with SIGSTOP, talks over AF_UNIX, and the "
    "daemon takes its lock with fcntl"
)


def skip_module_without_posix_harness(platform: str = sys.platform) -> None:
    """Skip the calling test module on Windows, before it imports the harness.

    Called at module level ahead of the harness imports, because importing
    ``mcp_broker.daemon`` already fails there (``fcntl``), so a ``skipif``
    mark would never be reached. ``platform`` is ``sys.platform``; a test
    passes its own to reach the Windows branch from POSIX.
    """
    if platform == "win32":
        pytest.skip(HARNESS_POSIX_ONLY, allow_module_level=True)


def only_on_linux(reason: str, platform: str = sys.platform) -> pytest.MarkDecorator:
    """A mark that skips a test everywhere but Linux, saying why.

    For an assertion only Linux can make, such as one that turns on how its
    kernel wakes a blocked ``accept``. ``platform`` is ``sys.platform``; a
    test passes its own to reach either branch from any host.
    """
    return pytest.mark.skipif(platform != "linux", reason=reason)


def skip_when_root(reason: str, euid: int | None = None) -> None:
    """Skip a test whose condition a root process cannot be denied.

    A mode change denies nothing to root, so a test that relies on ``chmod``
    failing would assert something root makes false. The Linux mutation
    container runs as root. ``euid`` is ``os.geteuid()``; a test passes its
    own to reach either branch from any account.
    """
    effective = os.geteuid() if euid is None else euid
    if effective == 0:
        pytest.skip(reason)

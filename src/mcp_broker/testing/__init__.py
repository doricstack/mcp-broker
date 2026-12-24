"""Real processes and real sockets for tests, never patched modules.

``upstream_script`` is a scriptable MCP server the broker spawns over stdio; its
tools make a 100k body, a hang, a crash and a malformed line producible on
demand. ``real_daemon`` runs the real broker daemon as a process on a temporary
socket, with that script as its one upstream, so a client is driven against the
framing, handshake, timeouts and error answers the broker actually produces.
"""

from __future__ import annotations

import sys


def posix_harness_supported(platform: str | None = None) -> bool:
    """Whether the POSIX-only real-daemon test harness can run on ``platform``."""
    target = sys.platform if platform is None else platform
    return target != "win32"

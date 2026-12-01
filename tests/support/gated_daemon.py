"""A real daemon whose one per-session upstream is the gated MCP server."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
import sys
import threading
import time

from mcp_broker.config import (
    BrokerConfig,
    BrokerSettings,
    ResourcePolicy,
    RuntimeConfig,
    UpstreamConfig,
)
from mcp_broker.daemon import BrokerDaemon
from mcp_broker.daemon_helpers import stdio_record_name
from tests.support import gated_mcp_server

KEY = ("ps", "s1")
# Further ahead than any idle limit.
LATER = 1_000_000.0


def gated_daemon(directory: Path, *held: str) -> BrokerDaemon:
    """A daemon whose upstream holds the moments named by the server's options."""
    upstream = UpstreamConfig(
        name="ps",
        command=sys.executable,
        args=[gated_mcp_server.__file__, str(directory), *held],
        mode="per_session",
        tool_prefix="ps",
        resources=ResourcePolicy(idle_timeout_seconds=60),
    )
    runtime = RuntimeConfig(
        root=directory / "runtime",
        socket_path=directory / "broker.sock",
        log_dir=directory / "runtime" / "logs",
        state_dir=directory / "runtime" / "state",
        secrets_dir=directory / "runtime" / "secrets",
    )
    config = BrokerConfig(
        runtime=runtime, broker=BrokerSettings(), profiles={}, upstreams={"ps": upstream}
    )
    return BrokerDaemon(
        runtime_root=runtime.root, socket_path=runtime.socket_path, broker_config=config
    )


def record_of(daemon: BrokerDaemon, key: tuple[str, str] = KEY) -> Path:
    """Where the daemon records the process of one session's client."""
    return daemon._paths.upstream_pid_dir / f"{stdio_record_name(key)}.json"


def block_record_removal(daemon: BrokerDaemon, key: tuple[str, str] = KEY) -> None:
    """Put a directory where the record is, so removing it fails for real."""
    record = record_of(daemon, key)
    record.unlink()
    record.mkdir()


def sweep(daemon: BrokerDaemon) -> list[object]:
    """One janitor pass, made as if every idle limit had passed."""
    reaped = daemon._reap_idle_upstreams(now=time.monotonic() + LATER)
    return [client for _, client, _ in reaped]


def wait_until_reached(directory: Path, name: str, *, servers: int = 1) -> None:
    marker = gated_mcp_server.reached(directory, name)

    def arrived() -> int:
        return len(marker.read_text(encoding="utf-8").split()) if marker.exists() else 0

    deadline = time.monotonic() + 5
    while arrived() < servers and time.monotonic() < deadline:
        time.sleep(0.01)
    assert arrived() >= servers, f"the upstream never reached its held {name}"


def let_go(directory: Path, name: str) -> None:
    gated_mcp_server.release(directory, name).touch()


def started(target: Callable[[], object]) -> tuple[threading.Thread, list[object]]:
    """Run the target on a thread, keeping what it returned or raised."""
    outcome: list[object] = []

    def run() -> None:
        try:
            outcome.append(target())
        except Exception as exc:
            outcome.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, outcome

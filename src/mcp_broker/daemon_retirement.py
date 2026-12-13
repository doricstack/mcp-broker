"""Stop and evict the upstream clients the broker daemon holds."""

from __future__ import annotations

from functools import partial
import os
import threading
import time
from typing import TYPE_CHECKING, Callable, Sequence

from mcp_broker.daemon_helpers import stdio_client_name as _stdio_client_name
from mcp_broker.error_text import bounded_error_text
from mcp_broker.upstream_process import run_all

if TYPE_CHECKING:
    from mcp_broker.upstream_protocols import (
        HttpUpstreamClientProtocol,
        StdioUpstreamClientProtocol,
    )


# Fixed cadence for the idle-upstream janitor sweep. Deliberately NOT derived
# from per-upstream idle_timeout_seconds - a small configured timeout would turn
# a derived cadence into a hot loop. Each client is compared against its own
# idle_timeout_seconds; the worst case is an upstream living one interval past
# its timeout, which is irrelevant against the FD leak this reaper closes.
JANITOR_SWEEP_INTERVAL_SECONDS = 30


def _close_together(
    clients: Sequence[StdioUpstreamClientProtocol],
    start_thread: Callable[[threading.Thread], None],
) -> list[tuple[int, ...] | BaseException]:
    """Close every client at once. Each gets its leftover processes or its failure.

    A service manager gives a stop only so long, which one close after another can
    use up.
    """
    outcomes: dict[int, tuple[int, ...] | BaseException] = {}

    def close(index: int) -> None:
        try:
            outcomes[index] = clients[index].close()
        except BaseException as exc:  # carried to the thread that asked for the stop
            outcomes[index] = exc

    closers: list[threading.Thread] = []
    for index in range(len(clients)):
        closer = threading.Thread(target=close, args=(index,), name="mcp-broker-close")
        try:
            start_thread(closer)
        except RuntimeError:
            close(index)
        else:
            closers.append(closer)
    for closer in closers:
        closer.join()
    return [outcomes[index] for index in range(len(clients))]


def _stop_clients(
    clients: Sequence[tuple[str, StdioUpstreamClientProtocol]],
    on_failure: Callable[[str, Exception], None],
    start_thread: Callable[[threading.Thread], None],
) -> dict[str, object]:
    """Close every named client, report each failure, then raise the first."""
    stopped_upstreams: list[str] = []
    remaining_broker_processes: list[int] = []

    def report(name: str, outcome: tuple[int, ...] | BaseException) -> None:
        if isinstance(outcome, BaseException):
            if isinstance(outcome, Exception):
                on_failure(name, outcome)
            raise outcome
        remaining_broker_processes.extend(outcome)
        stopped_upstreams.append(name)

    outcomes = _close_together([client for _name, client in clients], start_thread)
    run_all(partial(report, name, outcome) for (name, _), outcome in zip(clients, outcomes))
    return {
        "stopped_upstreams": stopped_upstreams,
        "remaining_broker_processes": sorted(set(remaining_broker_processes)),
    }


class BrokerDaemonRetirementMixin:
    # How long the janitor waits between sweeps. A daemon may be given a shorter
    # one before it starts.
    janitor_sweep_interval_seconds: float = JANITOR_SWEEP_INTERVAL_SECONDS

    # Host members provided by the concrete BrokerDaemon; declared for the type
    # checker only (never executed at runtime).
    if TYPE_CHECKING:
        _stdio_upstreams: dict[str | tuple[str, str], StdioUpstreamClientProtocol]
        _active_per_call_upstreams: dict[
            str, tuple[str, StdioUpstreamClientProtocol]
        ]
        _retiring_upstreams: dict[str | tuple[str, str], threading.Event]
        _upstreams_shutdown: bool
        _stdio_upstreams_lock: threading.Lock
        _http_upstreams: dict[str, HttpUpstreamClientProtocol]
        _http_upstreams_lock: threading.Lock
        _janitor_stop: threading.Event

        def _write_log(
            self, event: str, *, level: str | None = ..., **fields: object
        ) -> None: ...

        def _start_thread(self, thread: threading.Thread) -> None: ...

    def _shutdown_upstreams(self) -> dict[str, object]:
        with self._stdio_upstreams_lock:
            self._upstreams_shutdown = True
            clients = sorted(self._stdio_upstreams.items(), key=lambda item: str(item[0]))
            self._stdio_upstreams.clear()
            active_per_call_clients = sorted(self._active_per_call_upstreams.items())
            self._active_per_call_upstreams.clear()
        with self._http_upstreams_lock:
            self._http_upstreams.clear()
        named_clients = [(_stdio_client_name(key), client) for key, client in clients]
        for call_id, (upstream_name, client) in active_per_call_clients:
            named_clients.append((f"{upstream_name}:call:{call_id}", client))
        return _stop_clients(named_clients, self._log_stop_failure, self._start_thread)

    def _log_stop_failure(self, upstream_name: str, error: Exception) -> None:
        self._write_log(
            "upstream.stop_error", upstream=upstream_name, error=bounded_error_text(error)
        )

    def _shutdown_session_upstreams(self, session_id: str) -> dict[str, object]:
        with self._stdio_upstreams_lock:
            # One session's keys differ only by upstream name, which orders them.
            keys = sorted(
                key
                for key in self._stdio_upstreams
                if isinstance(key, tuple) and key[1] == session_id
            )
            clients = [(key, self._stdio_upstreams[key]) for key in keys]
            # Marked as retiring so that a caller asking for one of these keys
            # waits: the old client owns the process record until it is closed.
            # A key the janitor is already retiring stays the janitor's to free.
            owned: list[
                tuple[tuple[str, str], StdioUpstreamClientProtocol, threading.Event]
            ] = []
            for key, client in clients:
                if key not in self._retiring_upstreams:
                    retired = threading.Event()
                    self._retiring_upstreams[key] = retired
                    owned.append((key, client, retired))
        try:
            return _stop_clients(
                [(_stdio_client_name(key), client) for key, client in clients],
                self._log_stop_failure,
                self._start_thread,
            )
        finally:
            for key, client, retired in owned:
                self._finish_retirement(key, client, retired)

    def _idle_janitor_loop(self) -> None:
        while not self._janitor_stop.wait(self.janitor_sweep_interval_seconds):
            try:
                self._reap_idle_upstreams()
            except Exception as exc:  # never let the janitor thread die
                self._write_log("upstream.reap_error", error=bounded_error_text(exc))

    def _shared_idle_timeout_seconds(self) -> float:
        """Configured idle eviction window for shared stdio upstreams (0 disables)."""
        cfg = getattr(self, "broker_config", None)
        configured = int(getattr(getattr(cfg, "broker", None), "shared_idle_timeout_seconds", 0) or 0)
        if configured > 0:
            return float(configured)
        raw_env = os.environ.get("MCP_BROKER_SHARED_IDLE_TIMEOUT_SECONDS", "").strip()
        if raw_env:
            try:
                parsed = int(raw_env)
                if parsed > 0:
                    return float(parsed)
            except ValueError:
                pass
        return 0.0

    def _reap_idle_upstreams(
        self,
        *,
        now: float | None = None,
    ) -> list[tuple[str | tuple[str, str], StdioUpstreamClientProtocol, tuple[int, ...]]]:
        """Close and evict dead stdio clients, idle per-session clients, or idle
        shared stdio clients when shared_idle_timeout_seconds > 0.

        Shared upstreams remain long-lived by default (shared_idle_timeout_seconds=0),
        but when configured (or MCP_BROKER_SHARED_IDLE_TIMEOUT_SECONDS > 0) idle shared
        processes are retired to reclaim memory and respawned transparently on next call.
        """
        current = time.monotonic() if now is None else now
        shared_idle_limit = self._shared_idle_timeout_seconds()
        with self._stdio_upstreams_lock:
            snapshot = list(self._stdio_upstreams.items())
        reaped: list[
            tuple[str | tuple[str, str], StdioUpstreamClientProtocol, tuple[int, ...]]
        ] = []
        reaped_events: list[tuple[str | tuple[str, str], tuple[int, ...], str]] = []
        for key, client in snapshot:
            exited = client.status == "exited"
            idle_limit: float | None = None
            if not exited:
                if isinstance(key, tuple):
                    idle_limit = client.upstream.resources.idle_timeout_seconds
                else:
                    idle_limit = shared_idle_limit
                if idle_limit <= 0:
                    continue
            retired = self._retire_upstream(key, client, idle_limit, current)
            if retired is None:
                continue
            try:
                remaining = client.close()
            except Exception as exc:
                # One upstream that will not stop must not strand the others. It is
                # closed for good, so it leaves the registry; its record stays.
                self._finish_retirement(key, client, retired)
                self._write_log(
                    "upstream.reap_error",
                    upstream=_stdio_client_name(key),
                    error=bounded_error_text(exc),
                )
                continue
            if self._finish_retirement(key, client, retired):
                reaped.append((key, client, remaining))
                event = "upstream.reaped_exited" if exited else "upstream.reaped_idle"
                reaped_events.append((key, remaining, event))
        for key, remaining, event in reaped_events:
            self._write_log(
                event,
                upstream=_stdio_client_name(key),
                remaining_broker_processes=sorted(set(remaining)),
            )
        return reaped

    def _retire_upstream(
        self,
        key: str | tuple[str, str],
        client: StdioUpstreamClientProtocol,
        idle_limit: float | None,
        now: float,
    ) -> threading.Event | None:
        """Mark the client for closing, or None when it is replaced or in use."""
        with self._stdio_upstreams_lock:
            if self._stdio_upstreams.get(key) is not client:
                return None
            if key in self._retiring_upstreams:
                return None
            if not client.retire_if_idle(idle_limit, now=now):
                return None
            retired = threading.Event()
            self._retiring_upstreams[key] = retired
            return retired

    def _finish_retirement(
        self,
        key: str | tuple[str, str],
        client: StdioUpstreamClientProtocol,
        retired: threading.Event,
    ) -> bool:
        """Free the key and wake its callers. True when this call evicted the client."""
        with self._stdio_upstreams_lock:
            evicted = self._stdio_upstreams.get(key) is client
            if evicted:
                del self._stdio_upstreams[key]
            del self._retiring_upstreams[key]
        retired.set()
        return evicted

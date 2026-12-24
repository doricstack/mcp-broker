"""Upstream health and auth repair state for the broker daemon."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

from mcp_broker.daemon_helpers import (
    configured_upstream_health as _configured_upstream_health,
    merge_passive_auth_probe as _merge_passive_auth_probe,
    passive_auth_probe as _passive_auth_probe,
    per_call_health_snapshot as _per_call_health_snapshot,
    per_session_health_snapshot as _per_session_health_snapshot,
)
from mcp_broker.error_text import bounded_error_text
from mcp_broker.process_table import batch_process_table
from mcp_broker.upstream_stdio import StdioUpstreamError
from mcp_broker.watchdog import skip_resource_sampling

if TYPE_CHECKING:
    from pathlib import Path
    import threading

    from mcp_broker.config import BrokerConfig
    from mcp_broker.upstream_protocols import (
        HttpUpstreamClientProtocol,
        StdioUpstreamClientProtocol,
    )


class BrokerDaemonHealthMixin:
    # Host members provided by the concrete BrokerDaemon; declared for the type
    # checker only (never executed at runtime).
    if TYPE_CHECKING:
        broker_config: BrokerConfig | None
        socket_path: Path
        _stdio_upstreams: dict[str | tuple[str, str], StdioUpstreamClientProtocol]
        _active_per_call_upstreams: dict[
            str, tuple[str, StdioUpstreamClientProtocol]
        ]
        _stdio_upstreams_lock: threading.Lock
        _http_upstreams: dict[str, HttpUpstreamClientProtocol]
        _http_upstreams_lock: threading.Lock
        _auth_repair_stats: dict[str, dict[str, int | str]]

        def _effective_profile_name(self, request: dict[str, object]) -> str: ...

        def _write_upstream_event(
            self, event: str, upstream_name: str, fields: dict[str, object]
        ) -> None: ...

    def _health_result(self, request: dict[str, object]) -> dict[str, object]:
        upstreams = self._upstream_health()
        return {
            "pid": os.getpid(),
            "socket_path": str(self.socket_path),
            "status": self._health_status(upstreams),
            "profile": self._effective_profile_name(request),
            "upstreams": upstreams,
        }

    def _health_status(self, upstreams: dict[str, dict[str, object]]) -> str:
        for snapshot in upstreams.values():
            state = snapshot.get("state")
            if state in {"exited", "failed", "backoff"} or snapshot.get("last_error"):
                return "degraded"
        return "ok"

    def _upstream_health_for_status(
        self,
        visible_upstreams: set[str] | None,
    ) -> dict[str, dict[str, object]]:
        with skip_resource_sampling():
            return self._upstream_health(restart_upstreams=visible_upstreams)

    def _upstream_health(
        self,
        *,
        restart_upstreams: set[str] | None = None,
    ) -> dict[str, dict[str, object]]:
        if self.broker_config is None:
            return {}
        with self._stdio_upstreams_lock:
            stdio_snapshot = dict(self._stdio_upstreams)
            per_call_snapshot = tuple(self._active_per_call_upstreams.values())
        with self._http_upstreams_lock:
            http_snapshot = dict(self._http_upstreams)
        snapshots: dict[str, dict[str, object]] = {}
        with batch_process_table():
            for name, upstream in sorted(self.broker_config.upstreams.items()):
                client = stdio_snapshot.get(name)
                if client is not None:
                    snapshots[name] = self._upstream_health_with_auth(
                        name,
                        self._shared_stdio_health_snapshot(
                            name,
                            client,
                            restart_allowed=restart_upstreams is None or name in restart_upstreams,
                        ),
                    )
                elif upstream.mode == "per_call":
                    snapshot = _per_call_health_snapshot(upstream, per_call_snapshot)
                    snapshots[name] = self._upstream_health_with_auth(name, snapshot)
                elif upstream.mode == "per_session":
                    session_clients = [
                        active_client
                        for key, active_client in stdio_snapshot.items()
                        if isinstance(key, tuple) and key[0] == name
                    ]
                    snapshot = (
                        _per_session_health_snapshot(session_clients)
                        if session_clients
                        else _configured_upstream_health(upstream)
                    )
                    snapshots[name] = self._upstream_health_with_auth(name, snapshot)
                elif name in http_snapshot:
                    snapshots[name] = self._upstream_health_with_auth(
                        name,
                        http_snapshot[name].health_snapshot(),
                    )
                else:
                    snapshots[name] = self._upstream_health_with_auth(
                        name,
                        _configured_upstream_health(upstream),
                    )
        return snapshots

    def _shared_stdio_health_snapshot(
        self,
        upstream_name: str,
        client: StdioUpstreamClientProtocol,
        *,
        restart_allowed: bool,
    ) -> dict[str, object]:
        snapshot = client.health_snapshot()
        if snapshot.get("state") != "exited" or not restart_allowed:
            return snapshot
        try:
            client.ensure_running()
        except StdioUpstreamError as exc:
            self._write_upstream_event(
                "upstream.backoff",
                upstream_name,
                {"state": "backoff", "error": bounded_error_text(exc)},
            )
            return snapshot | {"state": "backoff", "last_error": bounded_error_text(exc)}
        return client.health_snapshot()

    def _record_auth_repair_attempt(self, upstream_name: str) -> None:
        stats = self._auth_repair_stats_for(upstream_name)
        stats["auth_repair_attempts"] = int(stats["auth_repair_attempts"]) + 1
        stats["auth_state"] = "unauthenticated"

    def _record_auth_repair_success(self, upstream_name: str) -> None:
        stats = self._auth_repair_stats_for(upstream_name)
        stats["auth_repair_successes"] = int(stats["auth_repair_successes"]) + 1
        stats["auth_state"] = "authenticated"

    def _record_auth_repair_failure(self, upstream_name: str) -> None:
        stats = self._auth_repair_stats_for(upstream_name)
        stats["auth_repair_failures"] = int(stats["auth_repair_failures"]) + 1
        stats["auth_state"] = "unauthenticated"

    def _auth_repair_stats_for(self, upstream_name: str) -> dict[str, int | str]:
        # Counters only: each recorder sets the auth state it has just learned.
        return self._auth_repair_stats.setdefault(
            upstream_name,
            {
                "auth_repair_attempts": 0,
                "auth_repair_successes": 0,
                "auth_repair_failures": 0,
            },
        )

    def _upstream_health_with_auth(
        self,
        upstream_name: str,
        snapshot: dict[str, object],
    ) -> dict[str, object]:
        if self.broker_config is not None and upstream_name in self.broker_config.upstreams:
            probe = _passive_auth_probe(
                self.broker_config.upstreams[upstream_name],
                environ=os.environ,
            )
            snapshot = _merge_passive_auth_probe(snapshot, probe)
            if self.broker_config.upstreams[upstream_name].call_guard is not None:
                snapshot = snapshot | {"call_guard": True}
        stats = self._auth_repair_stats.get(upstream_name)
        if stats is None:
            return snapshot
        return snapshot | stats

"""Status snapshots and structured logging for the broker daemon."""

from __future__ import annotations

import json
import os
from pathlib import Path
import threading
from typing import TYPE_CHECKING, Any

from mcp_broker.config_identity import default_identity_status_payload
from mcp_broker.break_glass import BreakGlassStore
from mcp_broker.error_text import bounded_error_text
from mcp_broker.daemon_helpers import (
    redact_log_field as _redact_log_field,
    utc_timestamp as _utc_timestamp,
)

if TYPE_CHECKING:
    from mcp_broker.config import BrokerConfig
    from mcp_broker.runtime_reaper import RuntimePaths


_DEFAULT_LOG_LEVEL = "info"


class BrokerDaemonStatusMixin:
    # Host members provided by the concrete BrokerDaemon; declared for the type
    # checker only (never executed at runtime).
    if TYPE_CHECKING:
        broker_config: BrokerConfig | None
        socket_path: Path
        _paths: RuntimePaths
        _log_lock: threading.Lock
        _status_snapshot_lock: threading.Lock
        _started_at: str | None
        _requests_total: int
        _request_errors_total: int
        _last_request_method: str | None
        _last_request_status: str | None

        def _upstream_health(
            self, *, restart_upstreams: set[str] | None = ...
        ) -> dict[str, dict[str, object]]: ...

    @property
    def log_path(self) -> Path:
        return self._paths.root / "logs" / "broker.jsonl"

    @property
    def status_snapshot_path(self) -> Path:
        if self.broker_config is None:
            return self._paths.root / "state" / "broker-status.json"
        return self.broker_config.runtime.state_dir / "broker-status.json"

    def _write_request_log(
        self,
        request_id: object,
        method: object,
        response: dict[str, object] | None,
    ) -> None:
        status = "notification" if response is None else "error" if "error" in response else "ok"
        method_name = method if isinstance(method, str) else None
        with self._status_snapshot_lock:
            self._requests_total += 1
            if status == "error":
                self._request_errors_total += 1
            self._last_request_method = method_name
            self._last_request_status = status
        self._write_log(
            "request.handled",
            method=method_name,
            request_id=request_id if isinstance(request_id, str | int | float | bool) else None,
            status=status,
        )
        self._write_status_snapshot("running")

    def _write_request_log_safely(
        self,
        request_id: object,
        method: object,
        response: dict[str, object] | None,
    ) -> None:
        try:
            self._write_request_log(request_id, method, response)
        except Exception as exc:
            self._write_log("request.log_failed", level="error", error=bounded_error_text(exc))

    def _write_log(self, event: str, *, level: str | None = None, **fields: object) -> None:
        record = {
            "event": event,
            "level": level if level is not None else _DEFAULT_LOG_LEVEL,
            "pid": os.getpid(),
            "ts": _utc_timestamp(),
        } | {key: _redact_log_field(key, value) for key, value in fields.items()}
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with self._log_lock:
            with self.log_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n")

    def _write_upstream_event(
        self,
        event: str,
        upstream_name: str,
        fields: dict[str, Any],
    ) -> None:
        self._write_log(event, upstream=upstream_name, **fields)

    def _write_status_snapshot(self, status: str) -> None:
        if self.broker_config is None:
            identity = default_identity_status_payload()
        else:
            identity = self.broker_config.identity_status_payload(active_profile=None)
        break_glass_status = BreakGlassStore(self.status_snapshot_path.parent).status()
        effective_status = "degraded" if break_glass_status["degraded"] else status
        snapshot = {
            "break_glass": break_glass_status,
            "identity": identity,
            "pid": os.getpid(),
            "socket_path": str(self.socket_path),
            "started_at": self._started_at,
            "status": effective_status,
            "updated_at": _utc_timestamp(),
            "upstreams": self._upstream_health(restart_upstreams=set()),
        }
        path = self.status_snapshot_path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._status_snapshot_lock:
            # Read here, not above: looking at the upstreams takes time, and a request that
            # started first may get here last. Its file must still hold the newest counts.
            snapshot |= {
                "last_request_method": self._last_request_method,
                "last_request_status": self._last_request_status,
                "request_errors_total": self._request_errors_total,
                "requests_total": self._requests_total,
            }
            tmp_path = path.with_name(f"{path.name}.{threading.get_ident()}.tmp")
            tmp_path.write_text(json.dumps(snapshot, sort_keys=True), encoding="utf-8")
            tmp_path.replace(path)

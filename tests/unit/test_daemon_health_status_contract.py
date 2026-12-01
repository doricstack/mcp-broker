"""What the daemon's health status says about the upstream snapshots under it."""

from __future__ import annotations

import os
from pathlib import Path
from typing import cast

import pytest

from mcp_broker.config import BrokerConfig, BrokerSettings, RuntimeConfig, UpstreamConfig
from mcp_broker.daemon import BrokerDaemon

pytestmark = pytest.mark.unit

# Named by an upstream as its credential source, and set nowhere.
UNSET_VARIABLE = "MCP_BROKER_TEST_UNSET_PER_CALL_TOKEN"


def _daemon(tmp_path: Path, *upstreams: UpstreamConfig) -> BrokerDaemon:
    root = tmp_path / "runtime"
    config = BrokerConfig(
        runtime=RuntimeConfig(
            root, tmp_path / "broker.sock", root / "logs", root / "state", root / "secrets"
        ),
        broker=BrokerSettings(),
        profiles={},
        upstreams={upstream.name: upstream for upstream in upstreams},
    )
    return BrokerDaemon(
        runtime_root=root, socket_path=config.runtime.socket_path, broker_config=config
    )


def _snapshot(state: str, last_error: str | None = None) -> dict[str, object]:
    return {
        "state": state,
        "pid": None,
        "cpu_percent": None,
        "memory_mb": None,
        "restarts": 0,
        "last_error": last_error,
    }


@pytest.mark.parametrize("state", ["exited", "failed", "backoff"])
def test_an_upstream_in_a_broken_state_degrades_health_with_no_error_recorded(
    tmp_path: Path, state: str
) -> None:
    daemon = _daemon(tmp_path)

    status = daemon._health_status({"idle": _snapshot("configured"), "store": _snapshot(state)})

    assert status == "degraded"


@pytest.mark.parametrize("state", ["configured", "running", "disabled"])
def test_an_upstream_in_a_working_state_with_no_error_leaves_health_ok(
    tmp_path: Path, state: str
) -> None:
    daemon = _daemon(tmp_path)

    assert daemon._health_status({"store": _snapshot(state)}) == "ok"


def test_an_error_recorded_on_a_running_upstream_degrades_health(tmp_path: Path) -> None:
    daemon = _daemon(tmp_path)

    status = daemon._health_status({"store": _snapshot("running", "upstream stdout closed")})

    assert status == "degraded"


def test_a_per_call_upstream_missing_its_credentials_degrades_broker_health(
    tmp_path: Path,
) -> None:
    assert UNSET_VARIABLE not in os.environ
    upstream = UpstreamConfig(
        name="task",
        command="task",
        mode="per_call",
        tool_prefix="task",
        env={"API_TOKEN": UNSET_VARIABLE},
    )
    daemon = _daemon(tmp_path, upstream)

    response = daemon._handle_request({"method": "broker/health", "id": "health"})
    assert response is not None
    result = cast(dict[str, object], response["result"])

    error = f"missing auth source for upstream task: env:{UNSET_VARIABLE}"
    assert result["upstreams"] == {
        "task": _snapshot("configured", error)
        | {
            "active_call_count": 0,
            "auth_probe": "credentials_missing",
            "auth_state": "unauthenticated",
        }
    }
    # The upstream is idle, so only its missing credentials degrade the broker.
    assert result["status"] == "degraded"

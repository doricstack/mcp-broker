"""What the daemon tells a call guard, read from what the guard program received."""

import dataclasses
from pathlib import Path
from typing import Any

import pytest

from mcp_broker.config import BrokerConfig, BrokerSettings, RuntimeConfig, UpstreamConfig
from mcp_broker.daemon import BrokerDaemon
from mcp_broker.jsonrpc import JsonRpcRequest
from mcp_broker.profiles import ToolExposureProfile
from mcp_broker.schema import AuthRepairPolicy, CallGuardPolicy
from tests.support.call_guard_program import guard_command, recorded_requests
from tests.unit.test_daemon_tool_call_mutation_contract import ExternalUpstream

pytestmark = pytest.mark.unit


class SignedOutOnce(ExternalUpstream):
    """An upstream whose first answer is an authentication error."""

    def call_tool(
        self, tool_name: str, arguments: dict[str, object], *, timeout_seconds: int
    ) -> dict[str, object]:
        first = not self.call_calls
        result = super().call_tool(tool_name, arguments, timeout_seconds=timeout_seconds)
        if first:
            return {"content": [{"type": "text", "text": "Error: signed out"}], "isError": True}
        return result


def _daemon(tmp_path: Path, client: ExternalUpstream, **upstream: Any) -> BrokerDaemon:
    guard_dir = tmp_path / "guard"
    guard_dir.mkdir()
    runtime = tmp_path / "runtime"
    config = BrokerConfig(
        runtime=RuntimeConfig(
            root=runtime,
            socket_path=tmp_path / "broker.sock",
            log_dir=runtime / "logs",
            state_dir=runtime / "state",
            secrets_dir=runtime / "secrets",
        ),
        broker=dataclasses.replace(BrokerSettings(), tool_namespace_separator="__"),
        upstreams={
            "records": UpstreamConfig(
                name="records",
                command="records",
                tool_prefix="records",
                profiles=["reader"],
                call_guard=CallGuardPolicy(command=tuple(guard_command(guard_dir))),
                **upstream,
            )
        },
        profiles={
            "reader": ToolExposureProfile(
                name="reader", max_tools=10, allow_mutating_upstreams=("records",)
            )
        },
    )
    daemon = BrokerDaemon(
        runtime_root=runtime, socket_path=config.runtime.socket_path, broker_config=config
    )
    daemon._stdio_upstreams["records"] = client
    return daemon


def _told(tool: str, arguments: dict[str, object], profile: str | None) -> dict[str, object]:
    return {
        "upstream": "records",
        "tool": tool,
        "qualified_name": f"records__{tool}",
        "arguments": arguments,
        "profile": profile,
    }


def test_the_guard_is_told_the_call_and_the_calling_profile(tmp_path: Path) -> None:
    client = ExternalUpstream()
    daemon = _daemon(tmp_path, client)
    params = {"name": "records__search", "arguments": {"query": "a"}, "profile": "reader"}

    response = daemon._handle_tools_call(
        JsonRpcRequest(method="tools/call", id="guarded", params=params, has_id=True)
    )

    assert response.error is None
    assert client.call_calls == [("search", {"query": "a"}, 60)]
    # One check: the dispatch point is asked about exactly the call already checked.
    assert recorded_requests(tmp_path / "guard") == [_told("search", {"query": "a"}, "reader")]


def test_the_guard_is_told_the_repair_call_and_the_retry(tmp_path: Path) -> None:
    client = SignedOutOnce()
    repair = AuthRepairPolicy(tool="login", arguments={"as": "me"}, trigger_errors=("signed out",))
    daemon = _daemon(tmp_path, client, auth_repair=repair)

    daemon._call_upstream("records", "search", {"query": "a"}, 60)

    assert [call[0] for call in client.call_calls] == ["search", "login", "search"]
    assert recorded_requests(tmp_path / "guard") == [
        _told("search", {"query": "a"}, None),
        _told("login", {"as": "me"}, None),
        _told("search", {"query": "a"}, None),
    ]

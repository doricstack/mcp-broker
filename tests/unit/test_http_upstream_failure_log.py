"""What the broker log keeps when a remote upstream fails or is retried.

A real daemon, its real log writer and a real loopback HTTP upstream: the
records are read back from the log file the daemon wrote.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from mcp_broker.broker import BrokerToolError
from mcp_broker.config import BrokerConfig
from mcp_broker.daemon import BrokerDaemon
from mcp_broker.upstream_http import HttpUpstreamError
from tests.unit.test_upstream_http_contract_part01 import FakeMcpHttpServer

pytestmark = pytest.mark.unit



def _sent(server: FakeMcpHttpServer, method: str) -> int:
    return [record["method"] for record in server.records].count(method)


def _daemon(
    tmp_path: Path, url: str, *, mutating: bool, stateless: bool = False
) -> BrokerDaemon:
    data: dict[str, Any] = {
        "schema_version": 1,
        "runtime": {"root": str(tmp_path / "runtime")},
        "profiles": {"p": {"max_tools": 20, "allow_mutating_upstreams": ["remote"]}},
        "upstreams": {
            "remote": {
                "enabled": True,
                "mode": "shared",
                "transport": "http",
                "mutating": mutating,
                "tags": ["stateless"] if stateless else [],
                "command": url,
                "args": [],
                "state_dir": "upstreams/remote",
                "profiles": ["p"],
                "health": {"http_retry_attempts": 2, "http_retry_backoff_seconds": 0},
            }
        },
    }
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(data))
    config = BrokerConfig.from_file(path)
    return BrokerDaemon(
        runtime_root=config.runtime.root,
        socket_path=config.runtime.socket_path,
        broker_config=config,
    )


def _records(daemon: BrokerDaemon, event: str) -> list[dict[str, Any]]:
    lines = daemon.log_path.read_text(encoding="utf-8").splitlines()
    return [record for record in map(json.loads, lines) if record["event"] == event]


def test_a_write_the_upstream_refused_and_resent_leaves_a_retry_record(tmp_path: Path) -> None:
    with FakeMcpHttpServer(method_statuses={"tools/call": [429, 200]}) as server:
        daemon = _daemon(tmp_path, server.url, mutating=True)
        try:
            result = daemon._call_http_upstream("remote", "write", {}, 10)
        finally:
            daemon.stop()

    assert result["content"] == [{"type": "text", "text": "repo result"}]
    retries = _records(daemon, "upstream.retry")
    assert [(r["upstream"], r["method"], r["status"], r["attempt"]) for r in retries] == [
        ("remote", "tools/call", 429, 1)
    ]
    assert _records(daemon, "upstream.error") == []


def test_a_failed_call_is_logged_without_the_upstream_s_own_words(tmp_path: Path) -> None:
    with FakeMcpHttpServer(
        call_error_message="token rejected by https://idp.example/realm?token=abc",
    ) as server:
        daemon = _daemon(tmp_path, server.url, mutating=True)
        try:
            with pytest.raises(BrokerToolError, match="token=abc"):
                daemon._call_http_upstream("remote", "write", {}, 10)
        finally:
            daemon.stop()

    errors = _records(daemon, "upstream.error")
    assert len(errors) == 1
    assert errors[0]["upstream"] == "remote"
    assert errors[0]["tool_name"] == "write"
    # The upstream's own words, which can echo a token or an argument, stay
    # with the caller; the log keeps the part the broker wrote.
    assert errors[0]["error"] == "upstream returned error: remote"
    assert "idp.example" not in daemon.log_path.read_text(encoding="utf-8")


def test_a_bad_gateway_on_a_write_is_logged_once_and_not_resent(tmp_path: Path) -> None:
    with FakeMcpHttpServer(method_statuses={"tools/call": [502, 200]}) as server:
        daemon = _daemon(tmp_path, server.url, mutating=True)
        try:
            with pytest.raises(BrokerToolError, match="status 502"):
                daemon._call_http_upstream("remote", "write", {}, 10)
        finally:
            daemon.stop()
        sent = [record["method"] for record in server.records].count("tools/call")

    assert sent == 1
    assert _records(daemon, "upstream.retry") == []
    assert [r["error"] for r in _records(daemon, "upstream.error")] == [
        "upstream HTTP request failed: remote: status 502"
    ]


def test_a_reopen_that_runs_out_of_time_tells_the_caller_why(tmp_path: Path) -> None:
    with FakeMcpHttpServer(method_statuses={"tools/call": [200, 404, 200]}) as server:
        daemon = _daemon(tmp_path, server.url, mutating=False, stateless=True)
        try:
            daemon._call_http_upstream("remote", "search", {}, 10)
            client = daemon._http_client("remote")
            # The time is gone once the upstream has turned the session away.
            client._clock = lambda: 1_000.0 if _sent(server, "tools/call") >= 2 else 0.0
            with pytest.raises(BrokerToolError, match="after status 404") as raised:
                daemon._call_http_upstream("remote", "search", {}, 10)
        finally:
            daemon.stop()

    assert raised.value.code == "upstream_timeout"
    assert raised.value.message == "upstream timed out: remote after status 404 (session expired)"


class _FailureLogBroken(BrokerDaemon):
    """A daemon whose log refuses every failure record, as a full disk would."""

    def _write_upstream_event(self, event: str, upstream_name: str, fields: dict[str, Any]) -> None:
        if event in {"upstream.error", "upstream.timeout"}:
            raise OSError("log disk full")
        super()._write_upstream_event(event, upstream_name, fields)


def test_a_failure_whose_log_cannot_be_written_still_reaches_the_caller(tmp_path: Path) -> None:
    # A read is sent again after a 502, so every send of it fails.
    with FakeMcpHttpServer(
        method_statuses={"tools/call": [502], "tools/list": [502, 502, 502]}
    ) as server:
        daemon = _daemon(tmp_path, server.url, mutating=True)
        broken = _FailureLogBroken(
            runtime_root=daemon.runtime_root,
            socket_path=daemon.socket_path,
            broker_config=daemon.broker_config,
        )
        try:
            with pytest.raises(BrokerToolError, match="status 502"):
                broken._call_http_upstream("remote", "write", {}, 10)
            with pytest.raises(HttpUpstreamError, match="status 502"):
                broken._list_upstream("remote", 10)
        finally:
            broken.stop()
            daemon.stop()


def test_a_timeout_whose_log_cannot_be_written_still_reaches_the_caller(
    tmp_path: Path,
) -> None:
    with FakeMcpHttpServer(method_statuses={"tools/call": [200, 404, 200]}) as server:
        daemon = _daemon(tmp_path, server.url, mutating=False, stateless=True)
        broken = _FailureLogBroken(
            runtime_root=daemon.runtime_root,
            socket_path=daemon.socket_path,
            broker_config=daemon.broker_config,
        )
        try:
            broken._call_http_upstream("remote", "search", {}, 10)
            client = broken._http_client("remote")
            # The time is gone once the upstream has turned the session away.
            client._clock = lambda: 1_000.0 if _sent(server, "tools/call") >= 2 else 0.0
            with pytest.raises(BrokerToolError) as raised:
                broken._call_http_upstream("remote", "search", {}, 10)
        finally:
            broken.stop()
            daemon.stop()

    assert raised.value.code == "upstream_timeout"
    assert raised.value.message == "upstream timed out: remote after status 404 (session expired)"
    assert _records(broken, "upstream.timeout") == []


def test_a_refused_redirect_keeps_its_target_out_of_the_log(tmp_path: Path) -> None:
    # The Location is the upstream's word, and it can echo a token.
    target = "http://127.0.0.1:9/next?token=abc"
    with FakeMcpHttpServer(redirect_to=target) as server:
        daemon = _daemon(tmp_path, server.url, mutating=True)
        try:
            with pytest.raises(BrokerToolError) as raised:
                daemon._call_http_upstream("remote", "write", {}, 10)
            snapshot = daemon._upstream_health()["remote"]
        finally:
            daemon.stop()

    assert "token=abc" in raised.value.message
    errors = _records(daemon, "upstream.error")
    assert [record["error"] for record in errors] == [
        "upstream HTTP request failed: remote: redirect refused"
    ]
    assert "token=abc" not in json.dumps(snapshot)


@pytest.mark.parametrize("target", ["http://[SECRET-TOKEN/next", "http://[::1]SECRET-TOKEN/x"])
def test_a_redirect_urllib_cannot_parse_is_refused_in_the_broker_words(
    tmp_path: Path, target: str
) -> None:
    # urllib cannot parse these; the refusal comes before it tries.
    with FakeMcpHttpServer(redirect_to=target) as server:
        daemon = _daemon(tmp_path, server.url, mutating=True)
        try:
            with pytest.raises(BrokerToolError):
                daemon._call_http_upstream("remote", "write", {}, 10)
            snapshot = daemon._upstream_health()["remote"]
        finally:
            daemon.stop()

    errors = _records(daemon, "upstream.error")
    assert [record["error"] for record in errors] == [
        "upstream HTTP request failed: remote: redirect refused"
    ]
    assert snapshot["last_error"] == "upstream HTTP request failed: remote: redirect refused"
    assert "SECRET" not in json.dumps(snapshot)

"""Every route a tool call can take to an upstream passes the call guard.

Most cases run the real daemon, a real stdio or loopback HTTP upstream and a
real guard process. The upstream's own request record says what reached it, so
"refused" always means "the upstream never saw it".
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
import signal
import threading
import time
from typing import Any

import pytest
import yaml

from tests.support.platforms import skip_module_without_posix_harness

skip_module_without_posix_harness()

import mcp_broker
from mcp_broker.config import BrokerConfig
from mcp_broker.daemon import BrokerDaemon
from mcp_broker.shared_worker import SharedWorkerRuntime, SharedWorkerTool
from mcp_broker.testing.real_daemon import PROFILE, UPSTREAM, DaemonProcess
from tests.support.call_guard_program import (
    guard_command,
    recorded_requests,
    write_rules,
)
from tests.support.http_upstream_server import HttpUpstreamServer

pytestmark = pytest.mark.journey

DIRECT = f"{UPSTREAM}.echo"
SIGNED_OUT = "Error: signed out"
REFUSAL = f"call guard refused {UPSTREAM}.echo (exit code 1): not yours"


class Guarded:
    """A daemon process whose scripted upstream has a guard, and the guard's files."""

    def __init__(self, directory: Path) -> None:
        self.guard_dir = directory / "guard"
        self.guard_dir.mkdir()
        self.daemon = DaemonProcess(directory)

    def configure(self, *, guard: bool = True, **upstream: Any) -> None:
        document = yaml.safe_load(self.daemon.config_path.read_text(encoding="utf-8"))
        entry = document["upstreams"][UPSTREAM]
        entry.pop("call_guard", None)
        if guard:
            entry["call_guard"] = {"command": guard_command(self.guard_dir)}
        entry.update(upstream)
        self.daemon.config_path.write_text(yaml.safe_dump(document), encoding="utf-8")

    def start(self) -> None:
        self.daemon.start()
        self.daemon.call("initialize", {"protocolVersion": "2025-11-25"})

    def call(self, name: str, arguments: dict[str, Any], **params: Any) -> dict[str, Any]:
        return self.daemon.call("tools/call", {"name": name, "arguments": arguments} | params)

    def refuse(self, tool: str = "echo") -> None:
        write_rules(self.guard_dir, {tool: {"exit": 1, "stderr": "not yours"}})

    @property
    def checked(self) -> list[str]:
        return [request["tool"] for request in recorded_requests(self.guard_dir)]

    @property
    def received(self) -> list[dict[str, Any]]:
        """The tools/call params the upstream process recorded."""
        root = self.daemon.runtime_root / "state"
        records = [
            json.loads(line)
            for log in root.rglob("requests.jsonl")
            for line in log.read_text(encoding="utf-8").splitlines()
        ]
        return [record["params"] for record in records if record["method"] == "tools/call"]


@pytest.fixture
def guarded(tmp_path: Path) -> Iterator[Guarded]:
    harness = Guarded(tmp_path)
    try:
        yield harness
    finally:
        harness.daemon.close()


@pytest.mark.parametrize("mode", ["shared", "per_session", "per_call"])
@pytest.mark.parametrize("managed", [False, True], ids=["direct", "managed"])
def test_stdio_calls_pass_the_guard(guarded: Guarded, mode: str, managed: bool) -> None:
    guarded.configure(mode=mode)
    guarded.start()
    name, arguments = DIRECT, {"message": "hello"}
    if managed:
        name, arguments = "broker.call_tool", {"name": DIRECT, "arguments": arguments}

    allowed = guarded.call(name, arguments, broker_session_id="one")
    guarded.refuse()
    refused = guarded.call(name, arguments, broker_session_id="one")

    assert allowed["result"]["content"][0]["text"] == "hello"
    assert refused["error"] == {"code": -32000, "message": REFUSAL}
    assert [call["arguments"] for call in guarded.received] == [{"message": "hello"}]
    # One check per call: the dispatch point reuses the check made before the lock.
    assert guarded.checked == ["echo", "echo"]
    assert recorded_requests(guarded.guard_dir)[0]["profile"] == PROFILE


def test_http_calls_pass_the_guard(guarded: Guarded) -> None:
    server = HttpUpstreamServer()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address[:2]
        guarded.configure(command=f"http://{host}:{port}/mcp", transport="http", args=[])
        guarded.start()

        allowed = guarded.call(DIRECT, {"message": "hello"})
        guarded.refuse()
        refused = guarded.call(DIRECT, {"message": "hello"})
        methods = [record["method"] for record in server.records]
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()

    assert allowed["result"]["content"][0]["text"] == "repo result"
    assert refused["error"]["message"] == REFUSAL
    assert methods.count("tools/call") == 1


def test_the_injected_project_is_what_the_guard_sees_and_the_upstream_gets(
    guarded: Guarded, tmp_path: Path
) -> None:
    guarded.configure(inject_cwd_project=True)
    guarded.start()

    guarded.call(DIRECT, {"message": "hello"}, broker_client_cwd=str(tmp_path))

    [seen] = recorded_requests(guarded.guard_dir)
    assert set(seen["arguments"]) == {"message", "project"}
    assert [call["arguments"] for call in guarded.received] == [seen["arguments"]]


@pytest.mark.parametrize(
    ("rules", "received"),
    [
        ({}, ["echo", "big", "echo"]),
        ({"big": {"exit": 1}}, ["echo"]),
        ({"echo": {"refuse_after": 1}}, ["echo", "big"]),
    ],
    ids=["all-allowed", "repair-refused", "retry-refused"],
)
def test_the_repair_call_and_the_retry_each_pass_the_guard(
    guarded: Guarded, rules: dict[str, Any], received: list[str]
) -> None:
    guarded.configure(
        auth_repair={
            "tool": "big",
            "arguments": {"bytes": 4},
            "trigger_errors": ["signed out"],
        }
    )
    write_rules(guarded.guard_dir, rules)
    guarded.start()

    answer = guarded.call(DIRECT, {"message": SIGNED_OUT})

    assert ("error" in answer) is bool(rules)
    assert [call["name"] for call in guarded.received] == received


def test_discovery_and_health_run_without_the_guard(guarded: Guarded) -> None:
    guarded.configure()
    guarded.refuse()
    guarded.start()

    listed = guarded.daemon.call("tools/list", {})
    found = guarded.call("broker.search_tools", {"query": "echo"})
    health = guarded.daemon.call("broker/health")
    status = guarded.call("broker.status", {})

    assert DIRECT in [tool["name"] for tool in listed["result"]["tools"]]
    assert found["result"]["structuredContent"]["matches"]
    assert guarded.checked == []
    # Only that a guard is set: neither its program nor its limits.
    upstreams = status["result"]["structuredContent"]["upstreams"]
    assert upstreams[UPSTREAM]["call_guard"] is True
    assert health["result"]["upstreams"][UPSTREAM]["call_guard"] is True
    assert "call_guard_program" not in json.dumps([status, health])


def test_without_the_key_nothing_mentions_a_guard(guarded: Guarded) -> None:
    guarded.configure(guard=False)
    guarded.start()

    answer = guarded.call(DIRECT, {"message": "hello"})
    status = guarded.call("broker.status", {})
    health = guarded.daemon.call("broker/health")

    assert answer["result"]["content"][0]["text"] == "hello"
    assert guarded.checked == []
    assert "call_guard" not in json.dumps([status, health])


def test_no_log_or_state_file_holds_the_arguments_or_the_reason(guarded: Guarded) -> None:
    guarded.configure()
    write_rules(guarded.guard_dir, {"echo": {"exit": 1, "stderr": "reason-marker"}})
    guarded.start()

    refused = guarded.call(DIRECT, {"message": "argument-marker"})
    # Stopped first: a running daemon replaces its state files as they are read.
    guarded.daemon.stop()

    assert "reason-marker" in refused["error"]["message"]
    files = [path for path in guarded.daemon.runtime_root.rglob("*") if path.is_file()]
    texts = [path.read_text(encoding="utf-8", errors="replace") for path in files]
    texts.append(guarded.daemon.log_path.read_text(encoding="utf-8"))
    assert files
    assert not [text for text in texts if "argument-marker" in text or "reason-marker" in text]


def test_a_slow_guard_holds_no_lock_and_calls_run_side_by_side(guarded: Guarded) -> None:
    guarded.configure(serialize_calls=True)
    write_rules(guarded.guard_dir, {"echo": {"wait_for": "go"}})
    guarded.start()

    with ThreadPoolExecutor(max_workers=6) as pool:
        waiting = [
            pool.submit(guarded.call, DIRECT, {"message": f"call-{index}"}) for index in range(5)
        ]
        try:
            deadline = time.monotonic() + 8
            while len(guarded.checked) < 5 and time.monotonic() < deadline:
                time.sleep(0.02)
            # Five guards are running at once, and another tool of the same
            # serialized upstream still answers.
            assert guarded.checked == ["echo"] * 5
            other = pool.submit(guarded.call, f"{UPSTREAM}.big", {"bytes": 3}).result(timeout=8)
            assert "result" in other
            assert not any(future.done() for future in waiting)
        finally:
            (guarded.guard_dir / "go").touch()
        texts = [future.result()["result"]["content"][0]["text"] for future in waiting]

    assert texts == [f"call-{index}" for index in range(5)]
    assert len(guarded.received) == 6


def test_a_guard_added_to_the_config_applies_from_the_next_start(guarded: Guarded) -> None:
    guarded.configure(guard=False)
    guarded.refuse()
    guarded.start()
    before = guarded.call(DIRECT, {"message": "hello"})
    guarded.daemon.stop()

    guarded.configure()
    guarded.start()
    after = guarded.call(DIRECT, {"message": "hello"})

    assert "result" in before
    assert after["error"]["message"] == REFUSAL


def test_a_daemon_started_with_child_signals_ignored_still_reads_the_answer(
    guarded: Guarded,
) -> None:
    guarded.configure()
    # A daemon inherits this from whatever launched it.
    previous = signal.signal(signal.SIGCHLD, signal.SIG_IGN)
    try:
        guarded.start()
    finally:
        signal.signal(signal.SIGCHLD, previous)

    allowed = guarded.call(DIRECT, {"message": "hello"})
    guarded.refuse()
    refused = guarded.call(DIRECT, {"message": "hello"})

    assert allowed["result"]["content"][0]["text"] == "hello"
    assert refused["error"]["message"] == REFUSAL


def _daemon_in_process(guarded: Guarded, **upstream: Any) -> BrokerDaemon:
    guarded.configure(**upstream)
    config = BrokerConfig.from_file(guarded.daemon.config_path)
    return BrokerDaemon(
        runtime_root=config.runtime.root,
        socket_path=config.runtime.socket_path,
        broker_config=config,
    )


def _request(**params: Any) -> dict[str, Any]:
    call = {"name": DIRECT, "arguments": {"message": "hello"}} | params
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}


def test_a_config_swapped_on_a_live_daemon_guards_the_next_call(guarded: Guarded) -> None:
    daemon = _daemon_in_process(guarded, guard=False)
    guarded.refuse()
    try:
        before = daemon._handle_request(_request())
        guarded.configure()
        daemon.broker_config = BrokerConfig.from_file(guarded.daemon.config_path)
        after = daemon._handle_request(_request())
    finally:
        daemon._shutdown_upstreams()

    assert before is not None and "result" in before
    assert after is not None and after["error"] == {"code": -32000, "message": REFUSAL}


def test_a_profile_that_cannot_see_the_upstream_is_denied_before_the_guard(
    guarded: Guarded,
) -> None:
    daemon = _daemon_in_process(guarded)
    document = yaml.safe_load(guarded.daemon.config_path.read_text(encoding="utf-8"))
    document["profiles"]["outsider"] = {"max_tools": 5}
    guarded.daemon.config_path.write_text(yaml.safe_dump(document), encoding="utf-8")
    daemon.broker_config = BrokerConfig.from_file(guarded.daemon.config_path)

    denied = daemon._handle_request(_request(profile="outsider"))

    assert denied is not None
    assert denied["error"]["message"] == f"tool prefix denied for profile outsider: {UPSTREAM}"
    assert guarded.checked == []
    assert daemon._stdio_upstreams == {}


def test_the_shared_worker_route_passes_the_guard(guarded: Guarded) -> None:
    daemon = _daemon_in_process(guarded, tags=["stateless", "shared-worker"])
    # The daemon registers no worker tools today, so the test registers one.
    daemon._shared_worker_runtime = SharedWorkerRuntime(
        tools=[SharedWorkerTool(upstream_id=UPSTREAM, name=DIRECT, behavior="echo")]
    )
    tenant = {"tenant_id": "tenant-a", "workspace_id": "workspace-a", "user_id": "user-a"}
    limit = {"limit": 100, "used": 0}
    routed = _request(
        tenant_context=tenant,
        team_id="team-a",
        quota_snapshot={
            "kill_switches": {
                "global": False,
                "teams": [],
                "users": [],
                "upstreams": [],
                "tools": [],
            },
            "limits": {
                "global": limit,
                "teams": {"team-a": limit},
                "users": {tenant["user_id"]: limit},
                "upstreams": {UPSTREAM: limit},
                "tools": {DIRECT: limit},
            },
        },
    )

    allowed = daemon._handle_request(routed)
    guarded.refuse()
    refused = daemon._handle_request(routed)

    assert allowed is not None and refused is not None
    assert guarded.checked == ["echo", "echo"]
    assert recorded_requests(guarded.guard_dir)[0]["arguments"] == {"message": "hello"}
    # Answered by the worker: no upstream process was ever started.
    assert daemon._stdio_upstreams == {}
    assert "error" not in allowed
    assert refused["error"]["message"] == REFUSAL


def test_upstream_clients_are_called_only_where_the_guard_is_confirmed() -> None:
    """A new way to reach a client's ``call_tool`` has to be added here on purpose."""
    source = Path(mcp_broker.__file__).with_name("daemon_upstreams.py")
    functions = {
        node.name: [
            call.func.attr
            for call in ast.walk(node)
            if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
        ]
        for node in ast.walk(ast.parse(source.read_text(encoding="utf-8")))
        if isinstance(node, ast.FunctionDef)
    }
    # A mutation run rewrites the file: the real body moves to `x...__mutmut_orig`, beside
    # the mutants, and the plain name only picks one of them.
    for name in [name for name in functions if "__mutmut_" in name]:
        calls = functions.pop(name)
        if moved := re.fullmatch(r"x(?:_|ǁ\w+?ǁ)(\w+)__mutmut_orig", name):
            functions[moved[1]] = calls

    def callers(name: str) -> set[str]:
        return {function for function, calls in functions.items() if name in calls}

    assert callers("call_tool") == {"_call_stdio_client_or_repair", "_call_http_upstream"}
    assert callers("_call_stdio_client_or_repair") == {"_call_stdio_upstream_or_repair"}
    assert callers("_call_stdio_upstream_or_repair") == {"_call_stdio_upstream"}
    assert callers("_call_stdio_upstream") == callers("_call_http_upstream") == {"_call_upstream"}
    assert functions["_call_upstream"].index("_confirm_call") < min(
        functions["_call_upstream"].index("_call_stdio_upstream"),
        functions["_call_upstream"].index("_call_http_upstream"),
    )

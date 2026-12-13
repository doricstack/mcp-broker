"""End-to-end tests for the zero-dependency Rust mcp-broker-client binary."""

from __future__ import annotations

import json
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
import time
from uuid import uuid4

import pytest
import yaml

from mcp_broker.config import BrokerConfig
from mcp_broker.daemon import BrokerDaemon


pytestmark = pytest.mark.e2e

ROOT = Path(__file__).resolve().parents[2]
RUST_SOURCE = ROOT / "tools" / "mcp-broker-client" / "src" / "main.rs"
BUILT_BINARY = ROOT / "bin" / "mcp-broker-client"
SAMPLE_MCP_SERVER = ROOT / "tests" / "support" / "sample_mcp_server.py"

CTX_ECHO_WORKER = """import json, os, sys
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    method = request.get("method")
    if method == "initialize":
        result = {"capabilities": {}, "protocolVersion": "2025-11-25"}
    elif method == "tools/list":
        result = {"tools": [{"name": "ctx", "inputSchema": {"type": "object"}}]}
    else:
        info = {
            "cwd": os.environ.get("MCP_BROKER_CLIENT_CWD", ""),
            "pid": os.getpid(),
            "args": request.get("params", {}).get("arguments", {}),
        }
        result = {"content": [{"type": "text", "text": json.dumps(info)}]}
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
"""

ELICITATION_WORKER = """import json, sys
capabilities = {}
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    method = request.get("method")
    if method == "initialize":
        capabilities = request["params"]["capabilities"]
        result = {"capabilities": {}, "protocolVersion": "2025-11-25"}
    elif method == "tools/list":
        result = {"tools": [{"name": "approve", "inputSchema": {"type": "object"}}]}
    elif "elicitation" not in capabilities:
        result = {"isError": True, "content": [{"type": "text", "text": "missing elicitation capability"}]}
    else:
        args = request["params"]["arguments"]
        prompt = {
            "jsonrpc": "2.0",
            "id": "upstream-elicit-1",
            "method": "elicitation/create",
            "params": {
                "message": args.get("label", "approve"),
                "requestedSchema": {"type": "object"},
            },
        }
        print(json.dumps(prompt), flush=True)
        reply = json.loads(sys.stdin.readline())
        assert reply["id"] == prompt["id"]
        outcome = reply.get("result", reply.get("error"))
        result = {"content": [{"type": "text", "text": json.dumps(outcome)}]}
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
"""


@pytest.fixture(scope="module")
def rust_client_bin(tmp_path_factory: pytest.TempPathFactory) -> Path:
    assert RUST_SOURCE.is_file(), f"missing Rust client source: {RUST_SOURCE}"
    if (
        BUILT_BINARY.is_file()
        and os.access(BUILT_BINARY, os.X_OK)
        and BUILT_BINARY.stat().st_mtime >= RUST_SOURCE.stat().st_mtime
    ):
        return BUILT_BINARY
    rustc = shutil.which("rustc")
    if rustc is None:
        pytest.skip("rustc not installed and bin/mcp-broker-client not prebuilt")
    out_dir = tmp_path_factory.mktemp("rust-client")
    target = out_dir / "mcp-broker-client"
    subprocess.run(
        [rustc, "--edition=2021", "-O", "-o", str(target), str(RUST_SOURCE)],
        check=True,
    )
    return target


def _short_socket_path(prefix: str) -> Path:
    return Path("/tmp") / f"{prefix}-{uuid4().hex[:12]}.sock"


def _start_sample_daemon(tmp_path: Path) -> tuple[BrokerDaemon, Path]:
    runtime_root = tmp_path / "runtime"
    socket_path = _short_socket_path("mb-rust-e2e")
    config_path = tmp_path / "broker.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "runtime": {
                    "root": str(runtime_root),
                    "socket_path": str(socket_path),
                    "state_dir": str(runtime_root / "state"),
                },
                "broker": {"tool_namespace_separator": "."},
                "profiles": {
                    "manual-test": {
                        "max_tools": 200,
                        "compact_tools_enabled": False,
                    }
                },
                "upstreams": {
                    "sample": {
                        "command": sys.executable,
                        "args": [str(SAMPLE_MCP_SERVER)],
                        "mode": "shared",
                        "transport": "stdio",
                        "tool_prefix": "sample",
                        "state_dir": "upstreams/sample",
                        "profiles": ["manual-test"],
                    }
                },
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    config = BrokerConfig.from_file(config_path)
    daemon = BrokerDaemon(
        runtime_root=config.runtime.root,
        socket_path=socket_path,
        broker_config=config,
    )
    daemon.start()
    return daemon, socket_path


def test_rust_client_cli_help_missing_args_and_missing_socket(
    rust_client_bin: Path,
    tmp_path: Path,
) -> None:
    help_run = subprocess.run(
        [str(rust_client_bin), "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert help_run.returncode == 0
    assert "--socket-path" in help_run.stdout

    missing_flag = subprocess.run(
        [str(rust_client_bin)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert missing_flag.returncode == 2
    assert "--socket-path" in missing_flag.stderr

    missing_sock = tmp_path / "does-not-exist.sock"
    unavailable = subprocess.run(
        [str(rust_client_bin), "--socket-path", str(missing_sock)],
        input=b'{"jsonrpc":"2.0","id":1,"method":"initialize"}\n',
        capture_output=True,
        check=False,
    )
    assert unavailable.returncode == 1
    assert unavailable.stderr.decode("utf-8") == f"broker socket unavailable: {missing_sock}\n"


def test_rust_client_expands_socket_path_and_injects_profile_session_cwd(
    rust_client_bin: Path,
    tmp_path: Path,
) -> None:
    worker = tmp_path / "ctx_worker.py"
    worker.write_text(CTX_ECHO_WORKER, encoding="utf-8")
    work_dir = tmp_path / "client-cwd"
    work_dir.mkdir()
    socket_path = _short_socket_path("mb-rust-meta")
    config_path = tmp_path / "broker.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "runtime": {
                    "root": str(tmp_path / "runtime"),
                    "socket_path": str(socket_path),
                },
                "broker": {"tool_namespace_separator": "."},
                "profiles": {
                    "dev-profile": {
                        "max_tools": 20,
                        "compact_tools_enabled": False,
                    },
                    "other-profile": {
                        "max_tools": 20,
                        "compact_tools_enabled": False,
                    },
                },
                "upstreams": {
                    "ctx": {
                        "command": sys.executable,
                        "args": [str(worker)],
                        "mode": "per_session",
                        "transport": "stdio",
                        "tool_prefix": "ctx",
                        "profiles": ["dev-profile"],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    config = BrokerConfig.from_file(config_path)
    daemon = BrokerDaemon(
        runtime_root=config.runtime.root,
        socket_path=socket_path,
        broker_config=config,
    )
    daemon.start()
    try:
        payloads = (
            b'{"jsonrpc":"2.0","id":0,"method":"initialize","params":{"protocolVersion":"2025-11-25"}}\n'
            b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}\n'
            b'{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"ctx.ctx","arguments":{"step":1}}}\n'
            b'{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"ctx.ctx","arguments":{"step":2},"broker_session_id":"explicit-session","broker_client_cwd":"/explicit/cwd"}}\n'
            b'{"jsonrpc":"2.0","id":4,"method":"tools/list","params":{"profile":"other-profile"}}\n'
            b'{"jsonrpc":"2.0","id":5,"method":"tools/call","params":[]}\n'
            b'{"not-valid-json"\n'
        )
        env = {
            **os.environ,
            "HOME": str(socket_path.parent),
            "TEST_SOCK_NAME": socket_path.name,
        }
        result = subprocess.run(
            [
                str(rust_client_bin),
                "--socket-path",
                "~/${TEST_SOCK_NAME}",
                "--profile",
                "dev-profile",
                "--session-id",
                "fixed-session",
            ],
            cwd=work_dir,
            env=env,
            input=payloads,
            capture_output=True,
            check=True,
            timeout=15,
        )
    finally:
        daemon.stop()

    assert result.stderr == b""
    responses = [json.loads(line) for line in result.stdout.decode("utf-8").splitlines()]
    assert len(responses) == 7

    # 1. tools/list got injected profile=dev-profile so ctx.ctx is visible.
    assert "result" in responses[1], responses[1]
    assert [tool["name"] for tool in responses[1]["result"]["tools"]] == ["ctx.ctx"]

    # 2. tools/call got injected cwd and fixed-session.
    info_default = json.loads(responses[2]["result"]["content"][0]["text"])
    assert info_default["cwd"] == str(work_dir.resolve())

    # 3. Caller-supplied session id & cwd are preserved (spawns distinct per_session pid).
    info_explicit = json.loads(responses[3]["result"]["content"][0]["text"])
    assert info_explicit["cwd"] == "/explicit/cwd"
    assert info_explicit["pid"] != info_default["pid"]

    # 4. Caller-supplied profile=other-profile is preserved (ctx is not in other-profile).
    assert responses[4]["result"]["tools"] == []

    # 5 & 6. Non-object params and malformed JSON pass through to daemon cleanly.
    assert "error" in responses[5]
    assert "error" in responses[6]


def test_rust_client_end_to_end_with_real_broker_daemon(
    rust_client_bin: Path,
    tmp_path: Path,
) -> None:
    daemon, socket_path = _start_sample_daemon(tmp_path)
    try:
        requests = (
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": "init",
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-11-25"},
                }
            )
            + "\n"
            + json.dumps(
                {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}
            )
            + "\n"
            + json.dumps({"jsonrpc": "2.0", "id": "list", "method": "tools/list"})
            + "\n"
            + json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": "call",
                    "method": "tools/call",
                    "params": {"name": "sample.echo", "arguments": {"message": "hello-rust"}},
                }
            )
            + "\n"
        ).encode("utf-8")

        result = subprocess.run(
            [
                str(rust_client_bin),
                "--socket-path",
                str(socket_path),
                "--profile",
                "manual-test",
            ],
            cwd=tmp_path,
            input=requests,
            capture_output=True,
            check=True,
            timeout=15,
        )
    finally:
        daemon.stop()

    assert result.stderr == b""
    lines = [json.loads(line) for line in result.stdout.decode("utf-8").splitlines()]
    # Notification produced NO stdout line -> exactly 3 responses.
    assert [msg["id"] for msg in lines] == ["init", "list", "call"]
    assert lines[0]["result"]["serverInfo"]["name"] == "mcp-broker"
    tool_names = {tool["name"] for tool in lines[1]["result"]["tools"]}
    assert "sample.echo" in tool_names
    call_text = lines[2]["result"]["content"][0]["text"]
    assert "hello-rust" in call_text


def test_rust_client_bidirectional_elicitation_and_eof_cleanup(
    rust_client_bin: Path,
    tmp_path: Path,
) -> None:
    worker = tmp_path / "approval_server.py"
    worker.write_text(ELICITATION_WORKER, encoding="utf-8")
    socket_path = _short_socket_path("mb-rust-elicit")
    config_path = tmp_path / "broker.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "runtime": {
                    "root": str(tmp_path / "runtime"),
                    "socket_path": str(socket_path),
                },
                "profiles": {
                    "test": {"max_tools": 20, "compact_tools_enabled": False}
                },
                "upstreams": {
                    "sample": {
                        "command": sys.executable,
                        "args": [str(worker)],
                        "mode": "per_session",
                        "profiles": ["test"],
                        "strict_initialization": True,
                        "health": {"call_timeout_seconds": 5},
                        "relay_elicitation": True,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    config = BrokerConfig.from_file(config_path)
    daemon = BrokerDaemon(
        runtime_root=config.runtime.root,
        socket_path=socket_path,
        broker_config=config,
    )
    daemon.start()
    proc: subprocess.Popen[bytes] | None = None
    try:
        proc = subprocess.Popen(
            [
                str(rust_client_bin),
                "--socket-path",
                str(socket_path),
                "--profile",
                "test",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        assert proc.stdin is not None and proc.stdout is not None
        buf = bytearray()

        def send(obj: dict[str, object]) -> None:
            assert proc is not None and proc.stdin is not None
            proc.stdin.write(json.dumps(obj).encode("utf-8") + b"\n")
            proc.stdin.flush()

        def read(timeout: float = 5.0) -> dict[str, object]:
            assert proc is not None and proc.stdout is not None
            while b"\n" not in buf:
                readable, _, _ = select.select([proc.stdout], [], [], timeout)
                assert readable, "Rust client did not emit expected response"
                chunk = os.read(proc.stdout.fileno(), 65536)
                assert chunk, "Rust client closed stdout early"
                buf.extend(chunk)
            raw, rest = buf.split(b"\n", 1)
            buf[:] = rest
            return json.loads(raw)

        send(
            {
                "jsonrpc": "2.0",
                "id": "init",
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {"elicitation": {"form": {}}},
                },
            }
        )
        assert read()["id"] == "init"

        send({"jsonrpc": "2.0", "id": "list", "method": "tools/list"})
        assert read()["id"] == "list"

        # Round-trip approval: call -> elicitation/create -> reply -> tool result.
        send(
            {
                "jsonrpc": "2.0",
                "id": "call-1",
                "method": "tools/call",
                "params": {"name": "sample.approve", "arguments": {"label": "confirm-1"}},
            }
        )
        prompt = read()
        assert prompt.get("method") == "elicitation/create", prompt
        send(
            {
                "jsonrpc": "2.0",
                "id": prompt["id"],
                "result": {"action": "accept"},
            }
        )
        final_resp = read()
        assert final_resp["id"] == "call-1"
        content = final_resp["result"]["content"]
        assert json.loads(content[0]["text"]) == {"action": "accept"}

        # EOF during pending elicitation cancels pending prompt and exits cleanly.
        send(
            {
                "jsonrpc": "2.0",
                "id": "call-eof",
                "method": "tools/call",
                "params": {"name": "sample.approve", "arguments": {"label": "confirm-eof"}},
            }
        )
        eof_prompt = read()
        assert eof_prompt.get("method") == "elicitation/create", eof_prompt
        proc.stdin.close()

        eof_final = read()
        assert eof_final["id"] == "call-eof"
        assert "Host input closed during elicitation" in eof_final["result"]["content"][0]["text"]
        assert proc.wait(timeout=5) == 0
    finally:
        if proc is not None:
            if proc.poll() is None:
                proc.terminate()
                proc.communicate(timeout=5)
            else:
                if proc.stdin is not None:
                    proc.stdin.close()
                if proc.stdout is not None:
                    proc.stdout.close()
                if proc.stderr is not None:
                    proc.stderr.close()
        daemon.stop()


def test_rust_client_cold_start_faster_than_python_client(
    rust_client_bin: Path,
    tmp_path: Path,
) -> None:
    daemon, socket_path = _start_sample_daemon(tmp_path)
    payload = (
        b'{"jsonrpc":"2.0","id":"bench","method":"initialize",'
        b'"params":{"protocolVersion":"2025-11-25"}}\n'
    )
    iterations = 5
    try:
        # Warm up daemon once.
        subprocess.run(
            [str(rust_client_bin), "--socket-path", str(socket_path)],
            input=payload,
            capture_output=True,
            check=True,
        )

        rust_times: list[float] = []
        for _ in range(iterations):
            t0 = time.perf_counter()
            res = subprocess.run(
                [str(rust_client_bin), "--socket-path", str(socket_path)],
                input=payload,
                capture_output=True,
                check=True,
            )
            rust_times.append((time.perf_counter() - t0) * 1000.0)
            assert json.loads(res.stdout)["id"] == "bench"

        py_times: list[float] = []
        py_env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
        for _ in range(iterations):
            t0 = time.perf_counter()
            res = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "mcp_broker.client",
                    "--socket-path",
                    str(socket_path),
                ],
                env=py_env,
                input=payload,
                capture_output=True,
                check=True,
            )
            py_times.append((time.perf_counter() - t0) * 1000.0)
            assert json.loads(res.stdout)["id"] == "bench"
    finally:
        daemon.stop()

    rust_median_ms = sorted(rust_times)[iterations // 2]
    py_median_ms = sorted(py_times)[iterations // 2]
    assert rust_median_ms < py_median_ms, (
        f"Expected Rust client ({rust_median_ms:.2f}ms) faster than Python ({py_median_ms:.2f}ms)"
    )

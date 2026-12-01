"""JSON-RPC over stdio for broker-owned upstream subprocesses."""

from __future__ import annotations

from mcp_broker.request_metadata import outbound_request_metadata
from mcp_broker.elicitation import client_capabilities, relay_request, ElicitationRelayError

from functools import partial
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import threading
import time
from typing import IO, Any, Callable, cast

from mcp_broker import __version__
from mcp_broker.config import UpstreamConfig
from mcp_broker.process_marker import MARKER_VARIABLE, new_marker
from mcp_broker.process_table import (
    child_exited,
    collect_exited_child,
    signal_child_group,
    stop_running_child,
    wait_for_empty_group,
    wait_for_exit,
)
from mcp_broker.protocol import SUPPORTED_PROTOCOL_VERSIONS
from mcp_broker.runtime_reaper import RuntimePaths, write_process_metadata
from mcp_broker.stdio_pipes import close_streams, send_bytes, start_stderr_drainer
from mcp_broker.stdio_responses import (
    format_response_error,
    is_jsonrpc_notification,
    response_identity,
    response_is_not_initialized,
)
from mcp_broker.upstream_process import (
    KILL_WAIT_SECONDS,
    PROCESS_GROUP_VERIFY_SECONDS,
    STOP_TIMEOUT_SECONDS,
)
from mcp_broker.watchdog import sample_process_group


class StdioUpstreamError(Exception):
    """Raised when a stdio upstream cannot complete a JSON-RPC call."""


class StdioUpstreamTimeout(StdioUpstreamError):
    """Raised when a stdio upstream does not respond before the deadline."""


UpstreamEventLogger = Callable[[str, str, dict[str, object]], None]
ProcessGroupSampler = Callable[[int], tuple[float, float | None]]


def _kill_leader(process: subprocess.Popen[bytes]) -> None:
    process.kill()


class StdioUpstreamProcess:
    def __init__(
        self,
        upstream: UpstreamConfig,
        *,
        runtime_state_dir: Path,
        session_context: dict[str, str] | None = None,
        event_logger: UpstreamEventLogger | None = None,
        runtime_paths: RuntimePaths | None = None,
        process_metadata_name: str | None = None,
        direct_kill: Callable[[subprocess.Popen[bytes]], None] = _kill_leader,
    ) -> None:
        self.upstream = upstream
        self._direct_kill = direct_kill
        self.runtime_state_dir = runtime_state_dir
        self.session_context = {} if session_context is None else session_context
        self._event_logger = event_logger
        self._runtime_paths = runtime_paths
        self._process_metadata_name = process_metadata_name or upstream.name
        self._process: subprocess.Popen[bytes] | None = None
        self._process_metadata_path: Path | None = None
        # The mark of the current start, which its descendants inherit.
        self._process_marker: str | None = None
        self._stderr_drainer: threading.Thread | None = None
        self._lock = threading.Lock()
        # One teardown at a time: stop() also runs outside the call lock.
        self._teardown_lock = threading.RLock()
        # Dedicated tiny lock for the activity timestamp. NEVER the call lock
        # (self._lock) - that one is held for a full upstream round-trip, and the
        # idle janitor must read the timestamp without stalling behind a slow call.
        self._activity_lock = threading.Lock()
        self._last_activity_monotonic = time.monotonic()
        self._next_id = 0
        self._restart_count = 0
        self._last_error: str | None = None
        self._initialized = False
        self._client_capabilities: dict[str, Any] = {}
        self._stdout_buffer = b""
        # Held for each use of stdin or stdout that returns at once, and to close
        # them, so a closed descriptor number is never used again by mistake.
        self._pipe_lock = threading.Lock()
        self._abandoned_drainers: list[threading.Thread] = []

    def __del__(self) -> None:
        try:
            self.stop()
        except Exception:
            return

    @property
    def state_dir(self) -> Path:
        configured = self.upstream.state_dir or f"upstreams/{self.upstream.name}"
        path = Path(configured)
        if path.is_absolute():
            return path
        return self.runtime_state_dir / path

    def record_activity(self, *, monotonic_seconds: float | None = None) -> None:
        """Stamp client-driven activity (call/list). Read by the idle janitor."""
        stamp = time.monotonic() if monotonic_seconds is None else monotonic_seconds
        with self._activity_lock:
            self._last_activity_monotonic = stamp

    def idle_seconds(self, *, now: float | None = None) -> float:
        """Seconds since the last client-driven activity."""
        current = time.monotonic() if now is None else now
        with self._activity_lock:
            return current - self._last_activity_monotonic

    def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        timeout_seconds: int,
    ) -> dict[str, Any]:
        with self._lock:
            self.record_activity()
            self._emit_event(
                "upstream.call",
                method="tools/call",
                tool_name=tool_name,
                timeout_seconds=timeout_seconds,
            )
            try:
                result = self._call_tool_locked(
                    tool_name,
                    arguments,
                    timeout_seconds=timeout_seconds,
                )
            except StdioUpstreamTimeout:
                self._last_error = f"upstream timed out: {self.upstream.name}"
                self._emit_event(
                    "upstream.timeout",
                    method="tools/call",
                    tool_name=tool_name,
                    timeout_seconds=timeout_seconds,
                )
                self._reset_after_timeout_locked()
                raise
            except Exception as exc:
                self._last_error = str(exc)
                raise
            self._last_error = None
            return result

    def list_tools(self, *, timeout_seconds: int) -> list[dict[str, Any]]:
        with self._lock:
            self.record_activity()
            self._emit_event(
                "upstream.call",
                method="tools/list",
                timeout_seconds=timeout_seconds,
            )
            try:
                result = self._jsonrpc_request_locked(
                    "tools/list",
                    None,
                    timeout_seconds=timeout_seconds,
                )
                tools = result.get("tools")
                if not isinstance(tools, list) or not all(
                    isinstance(tool, dict) for tool in tools
                ):
                    raise StdioUpstreamError(
                        f"upstream tools/list response invalid: {self.upstream.name}"
                    )
            except StdioUpstreamTimeout:
                self._last_error = f"upstream timed out: {self.upstream.name}"
                self._emit_event(
                    "upstream.timeout",
                    method="tools/list",
                    timeout_seconds=timeout_seconds,
                )
                self._reset_after_timeout_locked()
                raise
            except Exception as exc:
                self._last_error = str(exc)
                raise
            self._last_error = None
            return tools

    def health_snapshot(
        self, *, sampler: ProcessGroupSampler = sample_process_group
    ) -> dict[str, object]:
        pid = self.pid
        if pid is None:
            return self._inactive_health(self.status)
        cpu_percent, memory_mb = sampler(pid)
        if self.pid != pid:
            return self._inactive_health("exited")
        return {
            "state": "running",
            "pid": pid,
            "cpu_percent": cpu_percent,
            "memory_mb": memory_mb,
            "restarts": self._restart_count,
            "last_error": self._last_error,
        } | self._abandoned_health()

    @property
    def pid(self) -> int | None:
        process = self._process
        if process is None or child_exited(process):
            return None
        return process.pid

    @property
    def status(self) -> str:
        process = self._process
        if process is None:
            return "configured"
        return "exited" if child_exited(process) else "running"

    def ensure_running(self) -> None:
        with self._lock:
            try:
                self._start()
            except StdioUpstreamError as exc:
                self._last_error = str(exc)
                raise
            except Exception as exc:
                self._last_error = str(exc)
                raise StdioUpstreamError(
                    f"upstream failed to restart: {self.upstream.name}: {exc}"
                ) from exc
            self._last_error = None

    def stop(self, timeout_seconds: float = STOP_TIMEOUT_SECONDS) -> tuple[int, ...]:
        with self._teardown_lock:
            return self._stop_held(timeout_seconds)

    def _stop_held(self, timeout_seconds: float) -> tuple[int, ...]:
        process = self._process
        if process is None:
            return ()
        if not child_exited(process) and not stop_running_child(
            process,
            term_wait_seconds=timeout_seconds,
            kill_wait_seconds=max(timeout_seconds, KILL_WAIT_SECONDS),
            on_escalate=partial(
                self._emit_event, "upstream.kill", signal="SIGKILL", reason="stop_timeout"
            ),
        ):
            self._last_error = f"upstream did not exit after SIGKILL: {self.upstream.name}"
        self._emit_event("upstream.kill", signal="SIGKILL", reason="final_cleanup")
        owns_group = signal_child_group(process, signal.SIGKILL)
        # The last group signal has gone, so the leader can give up its number.
        if wait_for_exit(process, KILL_WAIT_SECONDS):
            # It has exited, so collecting it cannot block.
            process.wait()
        else:
            self._last_error = f"upstream did not exit after final SIGKILL: {self.upstream.name}"
            try:
                self._direct_kill(process)
                process.wait(timeout=KILL_WAIT_SECONDS)
            except (OSError, subprocess.TimeoutExpired):
                self._last_error = (
                    f"upstream did not exit after direct SIGKILL: {self.upstream.name}"
                )
        remaining_processes = _wait_for_process_group_stop(process.pid if owns_group else None)
        self._close_request_pipes(process)
        self._process = None
        if not remaining_processes:
            self._remove_process_metadata()
        self._release_stderr(process)
        self._emit_event("upstream.stop", state="stopped")
        return remaining_processes

    def _reset_after_timeout_locked(self) -> None:
        last_error = self._last_error
        self.stop()
        self._initialized = False
        self._stdout_buffer = b""
        self._restart_count += 1
        self._last_error = last_error
        self._emit_event(
            "upstream.restart",
            restart_count=self._restart_count,
            reason="timeout",
        )

    def _inactive_health(self, state: str) -> dict[str, object]:
        return {
            "state": state,
            "pid": None,
            "cpu_percent": None,
            "memory_mb": None,
            "restarts": self._restart_count,
            "last_error": self._last_error,
        } | self._abandoned_health()

    def _abandoned_health(self) -> dict[str, object]:
        """Count the stderr readers still held open, naming them only while any are.

        Health takes no lock, so this reads the list and leaves it alone.
        """
        held = sum(drainer.is_alive() for drainer in self._abandoned_drainers)
        return {"abandoned_stderr_drainers": held} if held else {}

    def _start(self) -> None:
        if self._process is not None and not child_exited(self._process):
            return
        if self._process is not None:
            self._discard_exited_process()
            self._restart_count += 1
            self._emit_event("upstream.restart", restart_count=self._restart_count)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        session_environment = self.upstream.resolve_session_environment(self.session_context)
        self._process_marker = new_marker()
        env = os.environ | self.upstream.resolve_environment(os.environ) | session_environment | {
            "MCP_BROKER_CLIENT_CWD": self.session_context.get("client_cwd", ""),
            "MCP_BROKER_UPSTREAM_STATE_DIR": str(self.state_dir),
            MARKER_VARIABLE: self._process_marker,
        }
        cwd = self.upstream.working_dir or self.state_dir
        self._emit_event("upstream.start", state="starting")
        try:
            self._process = subprocess.Popen(
                [self.upstream.command, *self.upstream.args],
                cwd=cwd,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as exc:
            self._emit_event("upstream.backoff", state="backoff")
            raise StdioUpstreamError(f"upstream failed to start: {self.upstream.name}: {exc}") from exc
        self._write_process_metadata()
        self._initialized = False
        self._stdout_buffer = b""
        stderr = self._process.stderr
        if stderr is None:
            raise StdioUpstreamError(f"upstream stderr closed: {self.upstream.name}")
        self._stderr_drainer = start_stderr_drainer(
            stderr,
            self.state_dir / "stderr.log",
        )
        self._emit_event("upstream.ready", state="running", pid=self.pid)

    def _discard_exited_process(self) -> None:
        """End what an exited leader left in its group, then collect it."""
        with self._teardown_lock:
            process = self._process
            if process is None:
                return
            collect_exited_child(process, KILL_WAIT_SECONDS)
            self._close_request_pipes(process)
            self._process = None
            self._remove_process_metadata()
            self._release_stderr(process)

    def _release_stderr(self, process: subprocess.Popen[bytes]) -> None:
        """Wait a while for the drainer, which owns the pipe and closes it at its end.

        A process outside the session can hold that end off. Closing the pipe from
        here would then wait for the drainer's blocked read, and never return.
        """
        drainer = self._stderr_drainer
        self._stderr_drainer = None
        if drainer is None:
            close_streams(process.stderr)
            return
        drainer.join(timeout=KILL_WAIT_SECONDS)
        if drainer.is_alive():
            # Only a teardown rewrites the list, and teardowns take turns.
            earlier = [held for held in self._abandoned_drainers if held.is_alive()]
            self._abandoned_drainers = [*earlier, drainer]
            self._emit_event("upstream.stderr_abandoned", **self._abandoned_health())

    def _close_request_pipes(self, process: subprocess.Popen[bytes]) -> None:
        with self._pipe_lock:
            close_streams(process.stdin, process.stdout)

    def _write_process_metadata(self) -> None:
        if self._runtime_paths is None or self._process is None:
            return
        pid = self._process.pid
        self._process_metadata_path = write_process_metadata(
            self._runtime_paths,
            name=self._process_metadata_name,
            pid=pid,
            process_group_id=pid,
            broker_pid=os.getpid(),
            marker=self._process_marker,
        )

    def _remove_process_metadata(self) -> None:
        metadata_path = self._process_metadata_path
        if metadata_path is None and self._runtime_paths is not None:
            metadata_path = (
                self._runtime_paths.upstream_pid_dir / f"{self._process_metadata_name}.json"
            )
        if metadata_path is not None:
            metadata_path.unlink(missing_ok=True)
        self._process_metadata_path = None

    def _call_tool_locked(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        timeout_seconds: int,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"name": tool_name, "arguments": arguments}
        request_meta = outbound_request_metadata(self.upstream.forward_request_meta)
        # Configured credentials take precedence over caller-supplied metadata.
        request_meta.update(self.upstream.resolve_request_meta(os.environ))
        if request_meta:
            params["_meta"] = request_meta
        return self._jsonrpc_request_locked(
            "tools/call",
            params,
            timeout_seconds=timeout_seconds,
        )

    def _jsonrpc_request_locked(
        self,
        method: str,
        params: dict[str, Any] | None,
        *,
        timeout_seconds: int,
    ) -> dict[str, Any]:
        capabilities = client_capabilities(enabled=self.upstream.relay_elicitation)
        if self._initialized and self._client_capabilities != capabilities:
            # A cached process must not retain a different host's capabilities.
            self.stop()
        self._start()
        process = self._process
        assert process is not None
        if not self._initialized and (
            method == "tools/list" or self.upstream.strict_initialization
        ):
            self._initialize_upstream(process, timeout_seconds=timeout_seconds)
        request_id, payload = self._jsonrpc_payload(method, params)
        response = self._roundtrip(
            process,
            payload,
            timeout_seconds=timeout_seconds,
            expected_id=request_id,
        )
        if response_is_not_initialized(response) and not self._initialized:
            self._initialize_upstream(process, timeout_seconds=timeout_seconds)
            request_id, payload = self._jsonrpc_payload(method, params)
            response = self._roundtrip(
                process,
                payload,
                timeout_seconds=timeout_seconds,
                expected_id=request_id,
            )
        return self._result_from_response(response, request_id)

    def _jsonrpc_payload(
        self,
        method: str,
        params: dict[str, Any] | None,
    ) -> tuple[int, dict[str, Any]]:
        request_id = self._next_id
        self._next_id += 1
        payload = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
        }
        if params is not None:
            payload["params"] = params
        return request_id, payload

    def _roundtrip(
        self,
        process: subprocess.Popen[bytes],
        payload: dict[str, Any],
        *,
        timeout_seconds: int,
        expected_id: str | int | None = None,
    ) -> dict[str, Any]:
        deadline = self._write_within(process, payload, timeout_seconds)
        return self._read_response(
            process,
            timeout_seconds=deadline - time.monotonic(),
            expected_id=expected_id,
        )

    def _initialize_upstream(
        self,
        process: subprocess.Popen[bytes],
        *,
        timeout_seconds: int,
    ) -> None:
        request_id, payload = self._jsonrpc_payload(
            "initialize",
            {
                "protocolVersion": SUPPORTED_PROTOCOL_VERSIONS[0],
                "capabilities": client_capabilities(enabled=self.upstream.relay_elicitation),
                "clientInfo": {"name": "mcp-broker", "version": __version__},
            },
        )
        response = self._roundtrip(
            process,
            payload,
            timeout_seconds=timeout_seconds,
            expected_id=request_id,
        )
        self._result_from_response(response, request_id)
        self._write_within(
            process,
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            timeout_seconds,
        )
        self._initialized = True
        self._client_capabilities = client_capabilities(enabled=self.upstream.relay_elicitation)

    def _result_from_response(
        self,
        response: dict[str, Any],
        request_id: str | int,
    ) -> dict[str, Any]:
        if response.get("id") != request_id:
            raise StdioUpstreamError(
                f"upstream response id mismatch: {self.upstream.name}: "
                f"expected {request_id}, received {response_identity(response)}"
            )
        error = response.get("error")
        if isinstance(error, dict):
            raise StdioUpstreamError(
                f"upstream error from {self.upstream.name}: {format_response_error(error)}"
            )
        result = response.get("result")
        if not isinstance(result, dict):
            raise StdioUpstreamError(f"upstream response missing result: {self.upstream.name}")
        return result

    def _write_within(
        self,
        process: subprocess.Popen[bytes],
        payload: dict[str, Any],
        timeout_seconds: int,
    ) -> float:
        """Write the payload, and return the deadline it was written under."""
        deadline = time.monotonic() + timeout_seconds
        self._write_request(process, payload, deadline=deadline)
        return deadline

    def _write_request(
        self,
        process: subprocess.Popen[bytes],
        payload: dict[str, Any],
        *,
        deadline: float,
    ) -> None:
        stdin = process.stdin
        if stdin is None:
            raise StdioUpstreamError(f"upstream stdin closed: {self.upstream.name}")
        line = json.dumps(payload, sort_keys=True).encode() + b"\n"
        try:
            send_bytes(stdin, line, deadline=deadline, lock=self._pipe_lock)
        except TimeoutError as exc:
            raise StdioUpstreamTimeout(f"upstream timed out: {self.upstream.name}") from exc
        except (OSError, ValueError) as exc:
            raise StdioUpstreamError(f"upstream stdin closed: {self.upstream.name}") from exc

    def _read_response(
        self,
        process: subprocess.Popen[bytes],
        *,
        timeout_seconds: float,
        expected_id: str | int | None = None,
    ) -> dict[str, Any]:
        stdout = process.stdout
        if stdout is None:
            raise self._stdout_closed()
        deadline = time.monotonic() + timeout_seconds
        while True:
            raw = self._read_stdout_line(stdout, deadline=deadline, process=process)
            loaded = json.loads(raw)
            if not isinstance(loaded, dict):
                raise StdioUpstreamError(
                    f"upstream response must be an object: {self.upstream.name}"
                )
            if expected_id is not None and is_jsonrpc_notification(loaded):
                continue
            if "method" in loaded and "id" in loaded:
                try:
                    reply = relay_request(loaded, deadline, enabled=self.upstream.relay_elicitation)
                except ElicitationRelayError as exc:
                    # The upstream is waiting for this reply. Reset it on failure.
                    raise StdioUpstreamTimeout(str(exc)) from exc
                self._write_request(process, reply, deadline=deadline)
                continue
            return loaded

    def _read_stdout_line(
        self,
        stdout: IO[bytes],
        *,
        deadline: float,
        process: subprocess.Popen[bytes] | None = None,
    ) -> bytes:
        while b"\n" not in self._stdout_buffer:
            remaining = max(0, deadline - time.monotonic())
            try:
                readable, _, _ = select.select([stdout], [], [], remaining)
            except (OSError, ValueError) as exc:
                raise self._stdout_closed() from exc
            if not readable:
                if process is not None and child_exited(process):
                    raise StdioUpstreamError(
                        f"upstream exited without response: {self.upstream.name}"
                    )
                raise StdioUpstreamTimeout(f"upstream timed out: {self.upstream.name}")
            with self._pipe_lock:
                try:
                    chunk = os.read(stdout.fileno(), 4096)
                except (OSError, ValueError) as exc:
                    raise self._stdout_closed() from exc
            if not chunk:
                raise StdioUpstreamError(f"upstream exited without response: {self.upstream.name}")
            self._stdout_buffer += chunk
        raw, self._stdout_buffer = self._stdout_buffer.split(b"\n", 1)
        return raw

    def _stdout_closed(self) -> StdioUpstreamError:
        return StdioUpstreamError(f"upstream stdout closed: {self.upstream.name}")

    def _emit_event(self, event: str, **fields: object) -> None:
        if self._event_logger is None:
            return
        self._event_logger(event, self.upstream.name, fields)


def _wait_for_process_group_stop(process_group_id: int | None) -> tuple[int, ...]:
    if process_group_id is None:
        return ()
    return wait_for_empty_group(process_group_id, PROCESS_GROUP_VERIFY_SECONDS)

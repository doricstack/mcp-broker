"""Local upstream MCP process lifecycle supervision."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from functools import partial
import json
import os
from pathlib import Path
import signal
import subprocess
import threading
import time
from typing import BinaryIO, cast

from mcp_broker.config import UpstreamConfig
from mcp_broker.process_table import (
    child_exited,
    collect_exited_child,
    signal_child_group,
    stop_running_child,
    wait_for_empty_group,
)
from mcp_broker.upstream_state import UpstreamState
from mcp_broker.watchdog import (
    sample_process_group_cpu_percent,
    sample_process_group_memory_mb,
)


STOP_TIMEOUT_SECONDS = 5.0
KILL_WAIT_SECONDS = 0.25
PROCESS_GROUP_VERIFY_SECONDS = 0.5
UpstreamEventLogger = Callable[[str, str, dict[str, object]], None]


def run_all(steps: Iterable[Callable[[], object]]) -> None:
    """Run every release step, then raise the first failure."""
    failure: Exception | None = None
    for step in steps:
        try:
            step()
        except Exception as exc:
            failure = failure or exc
    if failure is not None:
        raise failure


@dataclass
class UpstreamProcessSupervisor:
    upstream: UpstreamConfig
    runtime_state_dir: Path
    event_logger: UpstreamEventLogger | None = None
    restart_count: int = 0
    _process: subprocess.Popen[bytes] | None = field(default=None, init=False, repr=False)
    _state: UpstreamState = field(default=UpstreamState.CONFIGURED, init=False, repr=False)
    _state_history: list[UpstreamState] = field(default_factory=list, init=False, repr=False)
    _stdout_drainer: threading.Thread | None = field(default=None, init=False, repr=False)
    _stderr_drainer: threading.Thread | None = field(default=None, init=False, repr=False)
    _last_activity_monotonic: float = field(default=0.0, init=False, repr=False)
    _last_restart_monotonic: float | None = field(default=None, init=False, repr=False)
    _teardown_lock: threading.RLock = field(
        default_factory=threading.RLock, init=False, repr=False
    )

    def __post_init__(self) -> None:
        initial_state = (
            UpstreamState.DISABLED
            if not self.upstream.enabled or self.upstream.mode == "disabled"
            else UpstreamState.CONFIGURED
        )
        self._transition(initial_state)
        if initial_state == UpstreamState.DISABLED:
            self._emit_event("upstream.disabled", state=initial_state.value)

    @property
    def state_dir(self) -> Path:
        configured = self.upstream.state_dir or f"upstreams/{self.upstream.name}"
        path = Path(configured)
        if path.is_absolute():
            return path
        return self.runtime_state_dir / path

    @property
    def state_snapshot_path(self) -> Path:
        return self.state_dir / "supervisor-state.json"

    @property
    def state(self) -> UpstreamState:
        self._refresh_process_state()
        return self._state

    @property
    def state_history(self) -> tuple[UpstreamState, ...]:
        return tuple(self._state_history)

    @property
    def pid(self) -> int | None:
        process = self._process
        if process is None or child_exited(process):
            return None
        return process.pid

    @property
    def status(self) -> str:
        if self._process is None:
            return self._state.value if self._state == UpstreamState.DISABLED else "stopped"
        if not child_exited(self._process):
            return "running"
        self._transition(UpstreamState.FAILED)
        return "exited"

    def start(
        self,
        *,
        ready_check: Callable[[], bool] | None = None,
        poll_interval_seconds: float = 0.05,
    ) -> None:
        if not self.upstream.enabled or self.upstream.mode == "disabled":
            self._transition(UpstreamState.DISABLED)
            self._emit_event("upstream.disabled", state=UpstreamState.DISABLED.value)
            raise ValueError(f"upstream disabled: {self.upstream.name}")
        if self.status == "running":
            return
        self._discard_exited_process()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self._transition(UpstreamState.STARTING)
        self._emit_event("upstream.start", state=UpstreamState.STARTING.value)
        env = os.environ | self.upstream.resolve_environment(os.environ) | {
            "MCP_BROKER_UPSTREAM_STATE_DIR": str(self.state_dir)
        }
        try:
            self._process = subprocess.Popen(
                [self.upstream.command, *self.upstream.args],
                cwd=self.state_dir,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except OSError:
            self._transition(UpstreamState.FAILED)
            self._transition(UpstreamState.BACKOFF)
            self._emit_event("upstream.backoff", state=UpstreamState.BACKOFF.value)
            raise
        try:
            self._start_output_drainers()
            self.record_activity()
            self._transition(UpstreamState.RUNNING)
            if ready_check is not None:
                self._wait_until_ready(ready_check, poll_interval_seconds)
            self._emit_event("upstream.ready", state=UpstreamState.RUNNING.value, pid=self.pid)
        except BaseException as start_failure:
            # The caller gets no running upstream, so end the one just spawned.
            try:
                self.stop()
            except Exception as rollback_failure:
                raise start_failure from rollback_failure
            finally:
                self._transition(UpstreamState.FAILED)
                self._transition(UpstreamState.BACKOFF)
                self._emit_event("upstream.backoff", state=UpstreamState.BACKOFF.value)
            raise

    def stop(self, timeout_seconds: float = STOP_TIMEOUT_SECONDS) -> None:
        with self._teardown_lock:
            self._stop_held(timeout_seconds)

    def _stop_held(self, timeout_seconds: float) -> None:
        if self._process is None:
            if self._state != UpstreamState.DISABLED:
                self._transition(UpstreamState.STOPPED)
                self._emit_event("upstream.stop", state=UpstreamState.STOPPED.value)
            return
        process = self._process
        kill_wait_seconds = max(timeout_seconds, KILL_WAIT_SECONDS)
        try:
            if not child_exited(process):
                self._transition(UpstreamState.DRAINING)
                self._transition(UpstreamState.STOPPING)
                if not stop_running_child(
                    process,
                    term_wait_seconds=timeout_seconds,
                    kill_wait_seconds=kill_wait_seconds,
                    on_escalate=partial(
                        self._emit_event, "upstream.kill", signal="SIGKILL", reason="stop_timeout"
                    ),
                ):
                    self._transition(UpstreamState.FAILED)
                    raise subprocess.TimeoutExpired(self.upstream.command, kill_wait_seconds)
        finally:
            # Reached when a step above fails too: the group must not outlive this.
            owns_group = signal_child_group(process, signal.SIGKILL)
        # The last group signal has gone, so the leader can give up its number.
        process.wait(timeout=kill_wait_seconds)
        self._process = None
        self._join_output_drainers()
        if owns_group:
            self._verify_process_group_stopped(process.pid)
        self._transition(UpstreamState.STOPPED)
        self._emit_event("upstream.stop", state=UpstreamState.STOPPED.value)

    def restart(self) -> None:
        self._emit_event("upstream.restart", restart_count=self.restart_count + 1)
        self.stop()
        self.restart_count += 1
        self.start()

    def restart_after_failure(self, *, monotonic_seconds: float | None = None) -> bool:
        now = monotonic_seconds if monotonic_seconds is not None else time.monotonic()
        if self.restart_count >= self.upstream.restart.max_attempts:
            self._transition(UpstreamState.FAILED)
            raise RuntimeError(f"restart circuit open: {self.upstream.name}")
        if (
            self._last_restart_monotonic is not None
            and now - self._last_restart_monotonic < self.upstream.restart.backoff_seconds
        ):
            self._transition(UpstreamState.BACKOFF)
            self._emit_event("upstream.backoff", state=UpstreamState.BACKOFF.value)
            return False
        if self.status == "running":
            self.stop()
        self.restart_count += 1
        self._last_restart_monotonic = now
        self._emit_event("upstream.restart", restart_count=self.restart_count)
        self.start()
        return True

    def record_activity(self, *, monotonic_seconds: float | None = None) -> None:
        self._last_activity_monotonic = (
            monotonic_seconds if monotonic_seconds is not None else time.monotonic()
        )

    def reap_if_idle(self, *, monotonic_seconds: float | None = None) -> bool:
        if self.status != "running":
            return False
        now = monotonic_seconds if monotonic_seconds is not None else time.monotonic()
        idle_seconds = now - self._last_activity_monotonic
        if idle_seconds < self.upstream.resources.idle_timeout_seconds:
            return False
        self.stop()
        return True

    def kill_if_spinning(
        self,
        *,
        cpu_percent: float,
        sample_window_seconds: float,
        monotonic_seconds: float | None = None,
    ) -> bool:
        if self.status != "running":
            return False
        now = monotonic_seconds if monotonic_seconds is not None else time.monotonic()
        progress_age = now - self._last_activity_monotonic
        if cpu_percent < self.upstream.resources.cpu_watchdog_percent:
            return False
        if sample_window_seconds < self.upstream.resources.cpu_watchdog_seconds:
            return False
        if progress_age < self.upstream.resources.cpu_watchdog_seconds:
            return False
        self.stop()
        self._transition(UpstreamState.FAILED)
        return True

    def kill_if_process_group_spinning(
        self,
        *,
        sample_window_seconds: float,
        monotonic_seconds: float | None = None,
        cpu_sampler: Callable[[int], float] | None = None,
    ) -> bool:
        pid = self.pid
        if pid is None:
            return False
        sampler = cpu_sampler or sample_process_group_cpu_percent
        return self.kill_if_spinning(
            cpu_percent=sampler(pid),
            sample_window_seconds=sample_window_seconds,
            monotonic_seconds=monotonic_seconds,
        )

    def kill_if_memory_over_ceiling(self, *, memory_mb: float | None) -> bool:
        if self.status != "running":
            return False
        ceiling = self.upstream.resources.memory_ceiling_mb
        if ceiling is None or memory_mb is None:
            return False
        if memory_mb <= ceiling:
            return False
        self.stop()
        self._transition(UpstreamState.FAILED)
        return True

    def kill_if_process_group_over_memory(
        self,
        *,
        memory_sampler: Callable[[int], float | None] | None = None,
    ) -> bool:
        pid = self.pid
        if pid is None:
            return False
        sampler = memory_sampler or sample_process_group_memory_mb
        return self.kill_if_memory_over_ceiling(memory_mb=sampler(pid))

    def _refresh_process_state(self) -> None:
        if self._process is None:
            return
        if child_exited(self._process):
            self._transition(UpstreamState.FAILED)

    def _wait_until_ready(
        self,
        ready_check: Callable[[], bool],
        poll_interval_seconds: float,
    ) -> None:
        deadline = time.monotonic() + self.upstream.startup_timeout_seconds
        pause = threading.Event()
        while time.monotonic() < deadline:
            if ready_check():
                self.record_activity()
                return
            if self.status == "exited":
                raise RuntimeError(f"upstream exited during startup: {self.upstream.name}")
            pause.wait(timeout=poll_interval_seconds)
        raise TimeoutError(f"upstream startup timed out: {self.upstream.name}")

    def _start_output_drainers(self) -> None:
        process = self._process
        assert process is not None
        stdout = cast(BinaryIO, process.stdout)
        stderr = cast(BinaryIO, process.stderr)
        drained: list[BinaryIO] = []
        try:
            self._stdout_drainer = _start_drainer(
                stdout, self.state_dir / "stdout.log", self._start_thread
            )
            drained.append(stdout)
            self._stderr_drainer = _start_drainer(
                stderr, self.state_dir / "stderr.log", self._start_thread
            )
            drained.append(stderr)
        finally:
            # A drainer closes its pipe. A pipe that got none is closed here.
            for pipe in (stdout, stderr):
                if pipe not in drained:
                    pipe.close()

    def _start_thread(self, thread: threading.Thread) -> None:
        thread.start()

    def _join_output_drainers(self) -> None:
        for drainer in (self._stdout_drainer, self._stderr_drainer):
            if drainer is not None:
                drainer.join(timeout=KILL_WAIT_SECONDS)
        self._stdout_drainer = None
        self._stderr_drainer = None

    def _transition(self, state: UpstreamState) -> None:
        if self._state_history and self._state_history[-1] == state:
            self._state = state
            self._write_state_snapshot()
            return
        self._state = state
        self._state_history.append(state)
        self._write_state_snapshot()

    def _write_state_snapshot(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.state_snapshot_path.write_text(
            json.dumps(
                {
                    "upstream": self.upstream.name,
                    "state": self._state.value,
                    "pid": self.pid,
                    "restart_count": self.restart_count,
                },
                sort_keys=True,
            ),
            encoding="utf-8",
        )

    def _discard_exited_process(self) -> None:
        """End what an exited leader left in its group, then collect it."""
        with self._teardown_lock:
            process = self._process
            if process is None:
                return
            collect_exited_child(process, KILL_WAIT_SECONDS)
            self._process = None
            self._join_output_drainers()

    def _verify_process_group_stopped(
        self,
        process_group_id: int | None,
        *,
        verify_seconds: float = PROCESS_GROUP_VERIFY_SECONDS,
    ) -> None:
        if process_group_id is None:
            return
        members = wait_for_empty_group(process_group_id, verify_seconds)
        if members:
            self._transition(UpstreamState.FAILED)
            joined = ", ".join(str(pid) for pid in members)
            raise RuntimeError(
                f"process group still has members after stop: {process_group_id}: {joined}"
            )

    def _emit_event(self, event: str, **fields: object) -> None:
        if self.event_logger is None:
            return
        self.event_logger(event, self.upstream.name, fields)


def _validate_registry_upstream_mode(upstream: UpstreamConfig) -> None:
    if upstream.mode == "per_call":
        raise ValueError("per_call upstreams require broker call lifecycle")


@dataclass
class UpstreamProcessRegistry:
    runtime_state_dir: Path
    _supervisors: dict[tuple[str, str | None], UpstreamProcessSupervisor] = field(
        default_factory=dict,
        init=False,
        repr=False,
    )

    def get_or_start(
        self,
        upstream: UpstreamConfig,
        *,
        session_id: str | None,
    ) -> UpstreamProcessSupervisor:
        _validate_registry_upstream_mode(upstream)
        key = self._registry_key(upstream, session_id=session_id)
        supervisor = self._supervisors.get(key)
        if supervisor is None:
            supervisor = UpstreamProcessSupervisor(
                upstream=upstream,
                runtime_state_dir=self.runtime_state_dir,
            )
            self._supervisors[key] = supervisor
        supervisor.start()
        return supervisor

    def stop_all(self) -> None:
        run_all(supervisor.stop for supervisor in self._supervisors.values())

    @staticmethod
    def _registry_key(
        upstream: UpstreamConfig,
        *,
        session_id: str | None,
    ) -> tuple[str, str | None]:
        if upstream.mode == "per_session":
            if not session_id:
                raise ValueError("session_id is required for per_session upstream")
            return (upstream.name, session_id)
        return (upstream.name, None)


def _start_drainer(
    pipe: BinaryIO,
    log_path: Path,
    start_thread: Callable[[threading.Thread], None] = threading.Thread.start,
) -> threading.Thread:
    thread = threading.Thread(
        target=_drain_pipe,
        args=(pipe, log_path),
        daemon=True,
    )
    start_thread(thread)
    return thread


def _drain_pipe(pipe: BinaryIO, log_path: Path) -> None:
    with pipe:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("ab") as log_file:
            chunk = pipe.readline()
            while chunk != b"":
                log_file.write(chunk)
                log_file.flush()
                chunk = pipe.readline()

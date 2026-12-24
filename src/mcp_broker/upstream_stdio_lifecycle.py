"""Start, stop and release of the process behind one stdio upstream."""

from __future__ import annotations

from functools import partial
import os
import signal
import subprocess
import threading
import time
from typing import TYPE_CHECKING, Callable

from mcp_broker.process_marker import MARKER_VARIABLE, new_marker
from mcp_broker.process_table import (
    child_exited,
    collect_exited_child,
    signal_child_group,
    stop_running_child,
    wait_for_empty_group,
    wait_for_exit,
)
from mcp_broker.runtime_reaper import write_process_metadata
from mcp_broker.stdio_pipes import close_streams, start_stderr_drainer
from mcp_broker.upstream_process import (
    KILL_WAIT_SECONDS,
    PROCESS_GROUP_VERIFY_SECONDS,
    STOP_TIMEOUT_SECONDS,
    run_all,
)

if TYPE_CHECKING:
    from pathlib import Path

    from mcp_broker.config import UpstreamConfig
    from mcp_broker.runtime_reaper import RuntimePaths


class StdioUpstreamError(Exception):
    """Raised when a stdio upstream cannot complete a JSON-RPC call."""


class StdioUpstreamTimeout(StdioUpstreamError):
    """Raised when a stdio upstream does not respond before the deadline."""


class StdioUpstreamClosed(StdioUpstreamError):
    """Raised to a request on a client closed for good, before anything is sent."""


class StdioUpstreamExited(StdioUpstreamError):
    """Raised when the child is gone or the pipe it answers on is closed.

    A plain StdioUpstreamError can mean the upstream answered with its own
    error, which leaves a healthy child serving; this subclass is only for the
    transport failures where the next call has to start a fresh child.
    """


class StdioUpstreamLifecycleMixin:
    # Host members provided by the concrete StdioUpstreamProcess; declared for the
    # type checker only (never executed at runtime).
    if TYPE_CHECKING:
        upstream: UpstreamConfig
        session_context: dict[str, str]
        _direct_kill: Callable[[subprocess.Popen[bytes]], None]
        _runtime_paths: RuntimePaths | None
        _process_metadata_name: str
        _process: subprocess.Popen[bytes] | None
        _process_metadata_path: Path | None
        _process_marker: str | None
        _stderr_drainer: threading.Thread | None
        _teardown_lock: threading.RLock
        _pipe_lock: threading.Lock
        _abandoned_drainers: list[threading.Thread]
        _closed: bool
        _restart_count: int
        _last_error: str | None
        _initialized: bool
        _stdout_buffer: bytearray

        @property
        def state_dir(self) -> Path: ...

        @property
        def pid(self) -> int | None: ...

        def _abandoned_health(self) -> dict[str, object]: ...

        def _emit_event(self, event: str, **fields: object) -> None: ...

    def close(self) -> tuple[int, ...]:
        """Stop for good: a caller still holding this client cannot start it again."""
        # Set before the stop, and without the call lock: stopping is what ends a
        # call that holds it. A start in progress reads this after it spawns.
        self._closed = True
        return self.stop()

    def stop(self, timeout_seconds: float = STOP_TIMEOUT_SECONDS) -> tuple[int, ...]:
        with self._teardown_lock:
            return self._stop_held(timeout_seconds)

    def _stop_held(self, timeout_seconds: float) -> tuple[int, ...]:
        process = self._process
        if process is None:
            return ()
        try:
            remaining_processes = self._end_process_group(process, timeout_seconds)
        except BaseException:
            # With no answer about the group, its record stays for the next reaper.
            self._release_process(process)
            raise
        self._release_process(process, group_gone=not remaining_processes)
        self._emit_event("upstream.stop", state="stopped")
        return remaining_processes

    def _end_process_group(
        self,
        process: subprocess.Popen[bytes],
        timeout_seconds: float,
    ) -> tuple[int, ...]:
        """End the group the child leads, and return the members still listed."""
        try:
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
        finally:
            # Reached when a step above raises too: the group must not outlive the stop.
            owns_group = signal_child_group(process, signal.SIGKILL)
            self._collect_leader(process)
        return _wait_for_process_group_stop(process.pid if owns_group else None)

    def _collect_leader(self, process: subprocess.Popen[bytes]) -> None:
        """The last group signal has gone, so the leader can give up its number."""
        if wait_for_exit(process, KILL_WAIT_SECONDS):
            # It has exited, so collecting it cannot block.
            process.wait()
            return
        self._last_error = f"upstream did not exit after final SIGKILL: {self.upstream.name}"
        try:
            self._direct_kill(process)
            process.wait(timeout=KILL_WAIT_SECONDS)
        except (OSError, subprocess.TimeoutExpired):
            self._last_error = f"upstream did not exit after direct SIGKILL: {self.upstream.name}"

    def _release_process(
        self, process: subprocess.Popen[bytes], *, group_gone: bool = False
    ) -> None:
        """Close the pipes and drop the record. A step that raises does not stop the next."""
        # A start that ran while this teardown waited has released this process, and
        # owns the fields and the record now.
        if self._process is not process:
            return
        drainer, self._stderr_drainer = self._stderr_drainer, None
        self._process = None
        steps: list[Callable[[], object]] = [partial(self._close_request_pipes, process)]
        if group_gone:
            steps.append(self._remove_process_metadata)
        steps.append(partial(self._release_stderr, process, drainer))
        run_all(steps)

    def _refuse_when_closed(self) -> None:
        if self._closed:
            raise StdioUpstreamClosed(f"upstream is shut down: {self.upstream.name}")

    def _start(self) -> None:
        self._refuse_when_closed()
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
            process = subprocess.Popen(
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
        self._process = process
        try:
            self._write_process_metadata()
            self._initialized = False
            self._stdout_buffer = bytearray()
            # A close on another thread ends the pipes, so look before using them.
            self._refuse_when_closed()
            stderr = process.stderr
            if stderr is None:
                raise StdioUpstreamError(f"upstream stderr closed: {self.upstream.name}")
            self._stderr_drainer = start_stderr_drainer(stderr, self.state_dir / "stderr.log")
            self._refuse_when_closed()
        except BaseException as start_failure:
            # The caller gets no running upstream, so end the one just spawned.
            try:
                self.stop()
            except Exception as rollback_failure:
                # Report why the start failed, with the rollback failure as its cause.
                raise start_failure from rollback_failure
            raise
        self._emit_event("upstream.ready", state="running", pid=self.pid)

    def _discard_exited_process(self) -> None:
        """End what an exited leader left in its group, then collect it."""
        with self._teardown_lock:
            process = self._process
            if process is None:
                return
            collect_exited_child(process, KILL_WAIT_SECONDS)
            self._release_process(process, group_gone=True)

    def _release_stderr(
        self,
        process: subprocess.Popen[bytes],
        drainer: threading.Thread | None,
    ) -> None:
        """Wait a while for the drainer, which owns the pipe and closes it at its end.

        A process outside the session can hold that end off. Closing the pipe from
        here would then wait for the drainer's blocked read, and never return.
        """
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
        self._set_aside_record()
        self._process_metadata_path = write_process_metadata(
            self._runtime_paths,
            name=self._process_metadata_name,
            pid=pid,
            process_group_id=pid,
            broker_pid=os.getpid(),
            marker=self._process_marker,
        )

    def _set_aside_record(self) -> None:
        """A record still here names a process nothing confirmed gone: keep it."""
        assert self._runtime_paths is not None
        record = self._runtime_paths.upstream_pid_dir / f"{self._process_metadata_name}.json"
        if record.is_file():
            record.replace(record.with_name(f"{record.stem}.orphan.{time.time_ns()}.json"))

    def _remove_process_metadata(self) -> None:
        if self._process_metadata_path is not None:
            self._process_metadata_path.unlink(missing_ok=True)
        self._process_metadata_path = None


def _wait_for_process_group_stop(process_group_id: int | None) -> tuple[int, ...]:
    if process_group_id is None:
        return ()
    return wait_for_empty_group(process_group_id, PROCESS_GROUP_VERIFY_SECONDS)

"""Unix socket daemon for the local mcp-broker process."""

from __future__ import annotations

import contextlib
from dataclasses import asdict, dataclass
import fcntl
import json
import os
from pathlib import Path
import socket
import stat
import tempfile
import threading
import time
from typing import Callable, Sequence

from mcp_broker import __version__
from mcp_broker.broker import BrokerCore, BrokerToolError
from mcp_broker.catalog import profile_allows_upstream
from mcp_broker.config import BrokerConfig, UpstreamConfig
from mcp_broker.daemon_helpers import (
    _result_content_text,
    result_matches_auth_repair as _result_matches_auth_repair,
    utc_timestamp as _utc_timestamp,
)
from mcp_broker.daemon_errors import BrokerDaemonError, BrokerRequestTooLarge
from mcp_broker.error_text import bounded_error_text
from mcp_broker.daemon_health import BrokerDaemonHealthMixin
from mcp_broker.daemon_provenance import git_sha as _git_sha_impl
from mcp_broker.daemon_provenance import source_provenance as _source_provenance_impl
from mcp_broker.daemon_request_context import BrokerDaemonRequestContextMixin
from mcp_broker.daemon_retirement import BrokerDaemonRetirementMixin
from mcp_broker.daemon_status import BrokerDaemonStatusMixin
from mcp_broker.daemon_tool_calls import BrokerDaemonToolCallMixin
from mcp_broker.daemon_upstreams import BrokerDaemonUpstreamMixin
from mcp_broker.jsonrpc import JsonRpcRequest, JsonRpcResponse
from mcp_broker.protocol import McpProtocolHandler
from mcp_broker.runtime_reaper import RuntimePaths, RuntimeReaper, write_socket_metadata
from mcp_broker.shared_worker import SharedWorkerRuntime
from mcp_broker.upstream_process import run_all
from mcp_broker.schema import DEFAULT_SOCKET_MAX_REQUEST_BYTES, DEFAULT_SOCKET_READ_TIMEOUT_SECONDS
from mcp_broker.upstream_http import HttpUpstreamClient, HttpUpstreamError
from mcp_broker.upstream_protocols import (
    HttpUpstreamClientProtocol,
    StdioUpstreamClientProtocol,
)
from mcp_broker.upstream_stdio import (
    StdioUpstreamError,
    StdioUpstreamProcess,
    UpstreamEventLogger,
)
from mcp_broker.daemon_socket import handle_connection, read_request as read_socket_request, send_response


SOCKET_READ_CHUNK_BYTES = 65_536


def _git_sha(source_dir: Path) -> str | None:
    return _git_sha_impl(source_dir)


def _source_provenance() -> dict[str, str]:
    return _source_provenance_impl(
        Path(__file__).resolve().parent,
        __version__,
        git_sha_fn=_git_sha,
    )


def _lock_holder_pid(lock_path: Path) -> int | str:
    """Read the pid a lock file records, for the already-running message only.

    Best effort by design: the lock file is never the authority, so anything
    unreadable here degrades the message rather than the check.
    """
    try:
        # JSON bytes are UTF-8 by definition, so no encoding name is spelled here.
        return int(json.loads(lock_path.read_bytes())["pid"])
    except (OSError, ValueError, KeyError, TypeError):
        return "unknown"


@dataclass
class BrokerDaemon(
    BrokerDaemonStatusMixin,
    BrokerDaemonUpstreamMixin,
    BrokerDaemonRequestContextMixin,
    BrokerDaemonToolCallMixin,
    BrokerDaemonHealthMixin,
    BrokerDaemonRetirementMixin,
):
    runtime_root: Path
    socket_path: Path
    broker_config: BrokerConfig | None = None

    def __post_init__(self) -> None:
        self._paths = RuntimePaths.from_root(self.runtime_root)
        self._server: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._connection_threads: list[threading.Thread] = []
        self._connection_threads_lock = threading.Lock()
        self._stop_requested = threading.Event()
        self._protocol = McpProtocolHandler(server_name="mcp-broker", server_version=__version__)
        self._stdio_upstreams: dict[str | tuple[str, str], StdioUpstreamClientProtocol] = {}
        self._active_per_call_upstreams: dict[
            str, tuple[str, StdioUpstreamClientProtocol]
        ] = {}
        self._upstreams_shutdown = False
        # Keys whose client is being closed, each with the event its callers wait on.
        self._retiring_upstreams: dict[str | tuple[str, str], threading.Event] = {}
        # Guards every mutation/iteration of _stdio_upstreams (insert in
        # _stdio_client, pop in _shutdown_session_upstreams, clear in
        # _shutdown_upstreams, the health read, and the idle janitor sweep).
        self._stdio_upstreams_lock = threading.Lock()
        self._janitor_thread: threading.Thread | None = None
        self._janitor_stop = threading.Event()
        self._http_upstreams: dict[str, HttpUpstreamClientProtocol] = {}
        self._http_upstreams_lock = threading.Lock()
        self._upstream_call_locks: dict[str, threading.Lock] = {}
        self._cleanup_lock = threading.Lock()
        self._cleanup_done = False
        self._cleanup_error: Exception | None = None
        self._lock_handle: int | None = None
        self._log_lock = threading.Lock()
        self._status_snapshot_lock = threading.Lock()
        self._stop_logged = False
        self._started_at: str | None = None
        # The device and inode of the socket file this daemon bound. Cleanup
        # removes the path only while it still names this file: a listener or
        # a plain file that replaced it belongs to somebody else.
        self._socket_identity: tuple[int, int] | None = None
        broker_settings = self.broker_config.broker if self.broker_config is not None else None
        self._socket_read_timeout_seconds = (
            broker_settings.socket_read_timeout_seconds
            if broker_settings is not None
            else DEFAULT_SOCKET_READ_TIMEOUT_SECONDS
        )
        self._socket_max_request_bytes = (
            broker_settings.socket_max_request_bytes
            if broker_settings is not None
            else DEFAULT_SOCKET_MAX_REQUEST_BYTES
        )
        self._requests_total = 0
        self._request_errors_total = 0
        self._last_request_method: str | None = None
        self._last_request_status: str | None = None
        self._auth_repair_stats: dict[str, dict[str, int | str]] = {}
        self._shared_worker_runtime = SharedWorkerRuntime(tools=[])

    @property
    def lock_path(self) -> Path:
        return self._paths.run_dir / "broker.lock"

    @property
    def _socket_owner_file(self) -> Path:
        return self._paths.socket_owner_dir / f"{self.socket_path.name}.json"

    def start(self) -> None:
        self._paths.ensure()
        self._acquire_lock()
        # Nothing calls stop() on a start that raised, so release it all here.
        try:
            self._reset_run_state()
            self._reap_leftovers()
            self._listen_and_announce()
            self._start_threads()
        except BaseException as start_failure:
            try:
                self._abandon_start()
            except Exception as rollback_failure:
                raise start_failure from rollback_failure
            raise

    def _reset_run_state(self) -> None:
        """Forget the previous run, so a daemon started again can stop again."""
        self._stop_requested.clear()
        self._janitor_stop.clear()
        self._cleanup_done = False
        self._stop_logged = False
        self._socket_identity = None
        with self._stdio_upstreams_lock:
            self._upstreams_shutdown = False

    def _reap_leftovers(self) -> None:
        """End what an earlier daemon left behind. A failure never stops a start."""
        try:
            report = RuntimeReaper(self._paths).reap()
        except Exception as exc:
            self._write_log("daemon.reap_error", error=bounded_error_text(exc))
            return
        found = asdict(report)
        if any(found.values()):
            self._write_log("daemon.reaped", **found)

    def _start_threads(self) -> None:
        janitor = threading.Thread(
            target=self._idle_janitor_loop, name="mcp-broker-janitor", daemon=True
        )
        self._janitor_thread = janitor
        self._start_thread(janitor)
        # Last, so a failed start never leaves a thread accepting connections.
        thread = threading.Thread(target=self._serve_loop, name="mcp-broker-daemon")
        self._thread = thread
        self._start_thread(thread)

    def _start_thread(self, thread: threading.Thread) -> None:
        thread.start()

    def _listen_and_announce(self) -> None:
        self._started_at = _utc_timestamp()
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        self._remove_stale_socket_before_bind()
        self._server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._server.bind(str(self.socket_path))
        # Record the identity as soon as the file exists, so a listen() that
        # fails still gets the bound file removed by the rollback.
        bound = self._bound_socket()
        self._socket_identity = (bound.st_dev, bound.st_ino) if bound is not None else None
        self._server.listen()
        write_socket_metadata(
            self._paths,
            socket_name=self.socket_path.name,
            socket_path=self.socket_path,
            pid=os.getpid(),
            broker_pid=os.getpid(),
        )
        self._write_log(
            "daemon.started",
            runtime_root=str(self.runtime_root),
            socket_path=str(self.socket_path),
            **_source_provenance(),
        )
        self._write_status_snapshot("running")

    @property
    def stopping(self) -> bool:
        """True once a stop was asked for: cleanup is due or under way."""
        return self._stop_requested.is_set()

    def _abandon_start(self) -> None:
        """Undo a start() that did not finish, in the order the threads need.

        The serve thread must end before the listener closes: on Linux close()
        leaves a thread blocked in accept(), and that thread would outlive the
        rollback and act on a later listener. Each step is its own attempt,
        because one failure here must not strand the others or leave the lock
        held.
        """
        self._stop_requested.set()
        self._janitor_stop.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            if thread.is_alive():
                self._wake_server()
            # A thread whose start() the OS refused was never started, and
            # joining one raises; that must not stop the listener closing below.
            with contextlib.suppress(RuntimeError):
                thread.join(timeout=5)
        janitor, self._janitor_thread = self._janitor_thread, None
        if janitor is not None:
            with contextlib.suppress(RuntimeError):
                janitor.join(timeout=5)
        steps: list[Callable[[], object]] = []
        if self._server is not None:
            steps += [
                self._close_server,
                self._unlink_own_socket,
                self._remove_own_socket_metadata_if_file,
                self._mark_status_stopped_if_file,
            ]
        steps.append(self._release_lock)
        run_all(steps)

    def _remove_own_socket_metadata_if_file(self) -> None:
        # Anything but a file there is not ours, and may be why start failed.
        if self._socket_owner_file.is_file():
            self._remove_socket_metadata()

    def _mark_status_stopped_if_file(self) -> None:
        if self.status_snapshot_path.is_file():
            self._write_status_snapshot("stopped")

    def serve_forever(self) -> None:
        self.start()
        try:
            self._stop_requested.wait()
        finally:
            # An interrupt must still end the serve thread, which holds the process.
            self.stop()

    def stop(self) -> None:
        self._stop_requested.set()
        self._wake_server()
        self.join(timeout=5)

    def join(self, *, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        self._janitor_stop.set()
        try:
            janitor = self._janitor_thread
            if janitor is not None:
                janitor.join(timeout=max(0.0, deadline - time.monotonic()))
                self._janitor_thread = None
            thread = self._thread
            if thread is not None:
                thread.join(timeout=max(0.0, deadline - time.monotonic()))
            self._join_connection_threads(max(0.0, deadline - time.monotonic()))
        finally:
            self._cleanup()

    def _join_connection_threads(self, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        while True:
            with self._connection_threads_lock:
                threads = [thread for thread in self._connection_threads if thread.is_alive()]
                self._connection_threads = threads
            if not threads:
                return
            for thread in threads:
                remaining = max(0.0, deadline - time.monotonic())
                if remaining <= 0:
                    return
                thread.join(timeout=remaining)

    def _serve_loop(self) -> None:
        server = self._server
        if server is None:
            return
        try:
            while not self._stop_requested.is_set():
                try:
                    connection, _ = server.accept()
                except OSError:
                    break
                self._start_connection_thread(connection)
        finally:
            # However the loop ends, nothing accepts any more: stop the daemon.
            self._stop_requested.set()
            try:
                self._join_connection_threads(5)
            finally:
                self._cleanup(suppress_raise=True)

    def _start_connection_thread(self, connection: socket.socket) -> None:
        thread = threading.Thread(
            target=self._handle_connection_with_context,
            args=(connection,),
            name="mcp-broker-connection",
        )
        thread.daemon = True
        try:
            with self._connection_threads_lock:
                self._start_thread(thread)
                self._connection_threads = [
                    item for item in self._connection_threads if item.is_alive()
                ]
                self._connection_threads.append(thread)
        except RuntimeError as exc:
            # No thread will own this connection, so close it and keep serving.
            connection.close()
            self._write_log("connection.rejected", error=bounded_error_text(exc))

    def _handle_connection_with_context(self, connection: socket.socket) -> None:
        with connection:
            connection.settimeout(self._socket_read_timeout_seconds)
            self._handle_connection(connection)

    def _handle_connection(self, connection: socket.socket) -> None:
        handle_connection(self, connection)

    def _read_request(self, connection: socket.socket) -> bytes:
        return read_socket_request(connection, max_bytes=self._socket_max_request_bytes,
                                   chunk_bytes=SOCKET_READ_CHUNK_BYTES)

    def _send_response(self, connection: socket.socket, response: dict[str, object]) -> None:
        send_response(connection, response)

    def _handle_request(self, request: dict[str, object]) -> dict[str, object] | None:
        request_id = request.get("id")
        method = request.get("method")
        if method == "broker/health":
            return {
                "id": request_id,
                "result": self._health_result(request),
            }
        if method == "broker/stop":
            self._stop_requested.set()
            shutdown = self._shutdown_upstreams()
            return {
                "id": request_id,
                "result": {"stopping": True} | shutdown,
            }
        if method == "broker/session/stop":
            try:
                session_id = self._session_id_from_params(request.get("params"))
            except ValueError as exc:
                return {"id": request_id, "error": {"code": "invalid_params", "message": str(exc)}}
            if session_id is None:
                return {
                    "id": request_id,
                    "error": {
                        "code": "invalid_params",
                        "message": "broker_session_id is required",
                    },
                }
            return {
                "id": request_id,
                "result": self._shutdown_session_upstreams(session_id),
            }
        if request.get("jsonrpc") == "2.0":
            return self._handle_jsonrpc_request(request)
        return {"id": request_id, "error": {"code": "unknown_method"}}

    def _handle_jsonrpc_request(self, request: dict[str, object]) -> dict[str, object] | None:
        try:
            parsed = JsonRpcRequest.from_mapping(request)
        except ValueError as exc:
            return JsonRpcResponse.error(None, -32600, str(exc)).to_mapping()
        if parsed.method == "tools/list":
            if not self._protocol._initialize_seen:
                return JsonRpcResponse.error(parsed.id, -32002, "Server not initialized").to_mapping()
            return self._handle_tools_list(parsed).to_mapping()
        if parsed.method == "tools/call":
            return self._handle_tools_call(parsed).to_mapping()
        response = self._protocol.handle(parsed)
        if response is None:
            return None
        return response.to_mapping()

    def _handle_tools_list(self, request: JsonRpcRequest) -> JsonRpcResponse:
        if self.broker_config is None:
            return JsonRpcResponse.error(request.id, -32000, "broker config is not loaded")
        try:
            session_id = self._session_id_from_params(request.params)
            session_context = self._session_context_from_params(request.params)
            profile = self._effective_profile(request.params, session_context)
        except ValueError as exc:
            return JsonRpcResponse.error(request.id, -32602, str(exc))
        core = BrokerCore(
            settings=self.broker_config.broker,
            upstreams=self.broker_config.upstreams,
            profile=profile,
        )
        if profile is not None and profile.compact_tools_enabled:
            return JsonRpcResponse.result(request.id, core.compact_tools())
        try:
            upstream_tools = {}
            for name, upstream in self.broker_config.upstreams.items():
                if not upstream.enabled or upstream.mode == "disabled":
                    continue
                if not profile_allows_upstream(profile, upstream):
                    continue
                if (
                    profile is not None
                    and upstream.mutating
                    and not profile.allows_mutating_upstream(name)
                ):
                    raise ValueError(f"mutating upstream not allowed for profile: {name}")
                upstream_tools[name] = self._list_upstream(
                    name,
                    upstream.health.call_timeout_seconds,
                    session_id=session_id,
                    session_context=session_context,
                )
            result = core.list_tools(upstream_tools)
        except (BrokerToolError, HttpUpstreamError, StdioUpstreamError, ValueError) as exc:
            return JsonRpcResponse.error(request.id, -32000, str(exc))
        return JsonRpcResponse.result(request.id, result)

    def _create_stdio_upstream_process(
        self,
        upstream: UpstreamConfig,
        *,
        runtime_state_dir: Path,
        session_context: dict[str, str] | None = None,
        event_logger: UpstreamEventLogger | None = None,
        runtime_paths: RuntimePaths | None = None,
        process_metadata_name: str | None = None,
    ) -> StdioUpstreamClientProtocol:
        return StdioUpstreamProcess(
            upstream,
            runtime_state_dir=runtime_state_dir,
            session_context=session_context,
            event_logger=event_logger,
            runtime_paths=runtime_paths,
            process_metadata_name=process_metadata_name,
        )

    def _create_http_upstream_client(self, upstream: UpstreamConfig) -> HttpUpstreamClientProtocol:
        return HttpUpstreamClient(upstream, event_logger=self._write_upstream_event)

    def _wake_server(self) -> None:
        # Without a server of our own, whoever answers that path is another broker.
        if self._server is None:
            return
        bound = self._bound_socket()
        if bound is None or (
            self._socket_identity is not None
            and (bound.st_dev, bound.st_ino) != self._socket_identity
        ):
            self._abort_accept()
            return
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(0.2)
                client.connect(str(self.socket_path))
                client.sendall(b'{"method":"broker/wake"}\n')
                client.recv(4096)
        except (OSError, TimeoutError):
            pass
        finally:
            self._abort_accept()

    def _abort_accept(self) -> None:
        """End a blocked ``accept`` that connecting through the path cannot.

        Linux wakes the accepting thread on ``shutdown()``; macOS refuses
        ``shutdown()`` on a listening socket (``ENOTCONN``) and aborts the
        accept on ``close()`` instead, so both are called. Cleanup later finds
        the socket closed: its own ``shutdown()`` is suppressed and a second
        ``close()`` does nothing.
        """
        server = self._server
        if server is None:
            return
        with contextlib.suppress(OSError):
            server.shutdown(socket.SHUT_RDWR)
        server.close()

    def _write_lock_owner(self, handle: int) -> None:
        owner = json.dumps({"owner": "mcp-broker", "pid": os.getpid()}, sort_keys=True)
        os.ftruncate(handle, 0)
        os.write(handle, owner.encode("utf-8"))

    def _acquire_lock(self) -> None:
        """Take the daemon lock, holding an advisory lock for as long as we run.

        The pid recorded in the lock file is diagnostics, not ownership. The
        kernel recycles pids, so after a crash or a reboot the number in a
        stale lock can belong to an unrelated live process, and a guard that
        only asks "is that pid alive" then refuses to start forever. That is
        the failure this replaces: a reboot handed the recorded pid to a
        file-sync daemon, and every KeepAlive respawn died with "already
        running" until the lock was removed by hand. An flock is released by
        the kernel when its holder dies, so ownership cannot outlive the owner.
        """
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o644)
        # Not inheritable: an upstream spawned by this daemon that inherited the
        # descriptor would keep the lock after the daemon itself was gone.
        os.set_inheritable(handle, False)
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            holder = _lock_holder_pid(self.lock_path)
            os.close(handle)
            raise BrokerDaemonError(f"broker daemon already running: pid {holder}") from None
        self._lock_handle = handle
        try:
            self._write_lock_owner(handle)
        except BaseException:
            self._release_lock()
            raise

    def _release_lock(self) -> None:
        handle = self._lock_handle
        self._lock_handle = None
        if handle is not None:
            fcntl.flock(handle, fcntl.LOCK_UN)
            os.close(handle)
        # Keep the inode stable: unlinking after unlock lets another process
        # hold the old inode while a third process locks a replacement file.

    def _remove_stale_socket_before_bind(self) -> None:
        try:
            existing = os.lstat(self.socket_path)
        except FileNotFoundError:
            return
        if not stat.S_ISSOCK(existing.st_mode):
            if stat.S_ISDIR(existing.st_mode):
                self.socket_path.unlink()
            raise BrokerDaemonError(f"refusing to overwrite non-socket at {self.socket_path}")
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.settimeout(0.2)
                probe.connect(str(self.socket_path))
        except ConnectionRefusedError:
            self._socket_identity = (existing.st_dev, existing.st_ino)
            try:
                self._unlink_own_socket()
            finally:
                self._socket_identity = None
            return
        except FileNotFoundError:
            return
        except OSError as exc:
            raise BrokerDaemonError(f"broker socket unavailable: {self.socket_path}: {exc}") from exc
        raise BrokerDaemonError(f"broker socket already listening: {self.socket_path}")

    def _bound_socket(self) -> os.stat_result | None:
        """The socket file this daemon just bound, or None when it cannot be read.

        A directory that lost its permissions between the bind and this read is
        a real condition, and the daemon still serves. The identity is then
        unknown, so its cleanup will not unlink anything: leaving another
        process's file in place is the safe half of that trade.
        """
        try:
            result = os.lstat(self.socket_path)
        except OSError:
            return None
        return result if stat.S_ISSOCK(result.st_mode) else None

    def _unlink_own_socket(self) -> None:
        """Remove the socket file only while it is still the one bound here.

        A check followed by an unlink by name leaves a window: a replacement
        installed between the two would be the file deleted. The path is
        renamed to a name of this process's own first, and the file moved is
        then compared with the one bound.

        What remains possible: the identity is read, then the path is renamed,
        so a replacement installed in that window is moved to the quarantine.
        It is put back by a hard link that refuses an existing name, so neither
        a file that took the path meanwhile nor the displaced one is ever
        overwritten or deleted. During the window its clients see the path
        missing. If the filesystem refuses a hard link to a socket, the
        displaced file stays under the quarantine name. The window itself
        cannot be closed with portable POSIX calls: there is no
        compare-and-rename.
        """
        identity = self._socket_identity
        if identity is None:
            return
        quarantine = self._quarantine_socket()
        if quarantine is None:
            return
        self._settle_quarantine(quarantine, identity)

    def _quarantine_socket(
        self, *, rename: Callable[[Path, Path], None] = os.rename
    ) -> Path | None:
        """Move the socket path to a name this process made, or None.

        The file at the path is checked first, so a replacement that was
        already there is never moved. The quarantine name is created here with
        ``mkstemp``, so the rename can only replace a file this daemon made:
        an earlier run with a recycled pid cannot have left a name that
        collides with it.

        ``rename`` is the seam for the window between the check and the move,
        where another process can remove the path: the default is the real
        ``os.rename``.
        """
        try:
            current = os.lstat(self.socket_path)
        except OSError:
            return None
        if (current.st_dev, current.st_ino) != self._socket_identity:
            return None
        descriptor, name = tempfile.mkstemp(
            prefix=f"{self.socket_path.name}.stale-{os.getpid()}-",
            dir=self.socket_path.parent,
        )
        os.close(descriptor)
        quarantine = Path(name)
        try:
            rename(self.socket_path, quarantine)
        except FileNotFoundError:
            # Gone between the check and the rename. Nothing was taken.
            quarantine.unlink(missing_ok=True)
            return None
        except BaseException:
            quarantine.unlink(missing_ok=True)
            raise
        return quarantine

    def _settle_quarantine(
        self, quarantine: Path, identity: tuple[int, int]
    ) -> None:
        """Keep or remove the quarantined file, by the identity it was bound to."""
        try:
            held = os.lstat(quarantine)
        except FileNotFoundError:
            # Removed by a reaper or an operator: nothing is left to decide.
            return
        if (held.st_dev, held.st_ino) == identity:
            quarantine.unlink(missing_ok=True)
            return
        self._restore_quarantined(quarantine)

    def _restore_quarantined(self, quarantine: Path) -> None:
        """Put a displaced file back without replacing whoever holds the path.

        A rename back would overwrite a file created at the path after the
        quarantine. ``link`` refuses an existing name, so a path that was taken
        meanwhile keeps its new owner and the displaced file stays quarantined:
        neither file is lost. A filesystem that refuses a hard link to a socket
        leaves it quarantined too.
        """
        try:
            os.link(quarantine, self.socket_path)
        except OSError:
            return
        # Both names are the same file; the path is what matters. An unlink
        # that fails here can only be a concurrent change, and the link stands.
        with contextlib.suppress(OSError):
            quarantine.unlink()

    def _remove_socket_metadata(self) -> None:
        """Remove this daemon's socket metadata, never another process's."""
        path = self._socket_owner_file
        try:
            recorded = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return
        if isinstance(recorded, dict) and recorded.get("pid") == os.getpid():
            path.unlink(missing_ok=True)

    def _cleanup(self, *, suppress_raise: bool = False) -> None:
        with self._cleanup_lock:
            if self._cleanup_done:
                if not suppress_raise and self._cleanup_error is not None:
                    error, self._cleanup_error = self._cleanup_error, None
                    raise error
                return
            # Once per run, even when a step fails: after the lock is released, a
            # second pass could remove the next daemon's socket.
            self._cleanup_done = True
            steps: list[Callable[[], object]] = [
                self._close_server,
                self._stop_upstreams_for_cleanup,
            ]
            # Only the lock holder owns the socket, its record and the status.
            if self._lock_handle is not None:
                steps += [
                    self._unlink_own_socket,
                    self._remove_socket_metadata,
                    self._release_lock,
                    self._record_stopped,
                ]
            try:
                run_all(steps)
            except Exception as exc:
                if suppress_raise:
                    self._cleanup_error = exc
                    return
                raise

    def _close_server(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            # On Linux close() leaves a thread blocked in accept() asleep,
            # and that non-daemon serve thread then keeps the process
            # alive; shutdown() wakes it. macOS aborts the accept on close
            # and refuses shutdown on a listening socket, hence the suppress.
            with contextlib.suppress(OSError):
                server.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(OSError):
                server.close()

    def _stop_upstreams_for_cleanup(self) -> None:
        try:
            self._shutdown_upstreams()
        except Exception as exc:
            # The daemon is stopping either way, so the log is where this goes.
            self._write_log("daemon.cleanup_error", error=bounded_error_text(exc))

    def _record_stopped(self) -> None:
        if not self._stop_logged:
            self._write_log("daemon.stopped", thread=threading.current_thread().name)
            self._stop_logged = True
        self._write_status_snapshot("stopped")

def main(argv: Sequence[str] | None = None) -> int:
    from mcp_broker.daemon_cli import main as daemon_cli_main

    return daemon_cli_main(argv, daemon_cls=BrokerDaemon, request_fn=_client_request)


def _broker_config_for_serve(config_path: str | Path | None) -> BrokerConfig | None:
    from mcp_broker.daemon_cli import _broker_config_for_serve as broker_config_for_serve

    return broker_config_for_serve(config_path)


def _broker_method_for_command(command: str) -> str:
    from mcp_broker.daemon_cli import _broker_method_for_command as broker_method_for_command

    return broker_method_for_command(command)


def _client_request(socket_path: Path, method: str) -> dict[str, object]:
    from mcp_broker.daemon_cli import _client_request as client_request

    return client_request(socket_path, method)


if __name__ == "__main__":
    raise SystemExit(main())

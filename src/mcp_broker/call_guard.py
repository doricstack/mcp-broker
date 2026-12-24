"""Ask an operator's program whether one tool call may reach its upstream.

The daemon is the one place that sees the resolved tool and arguments for every
client, so the check runs here. It fails closed: only exit code 0 allows.

A call is checked twice in code and once in practice. ``check_call`` runs the
program before any upstream lock is taken, so a slow program holds up nobody
else, and the request's scope remembers exactly what was allowed.
``confirm_call`` runs at the dispatch point. It uses up a matching check, and
runs the program itself when there is none: a route that forgot the first step,
a changed argument, a changed policy, or a second send after an auth repair.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
import json
import os
import select
import selectors
import signal
import subprocess
import time
from typing import IO, Any

from mcp_broker.config import UpstreamConfig
from mcp_broker.schema import CallGuardPolicy

REASON_CHARS = 500
# A UTF-8 character is at most four bytes; the rest leaves room for whitespace
# that is stripped before the reason is cut.
_REASON_BYTES = REASON_CHARS * 4 + 1024
_CHUNK_BYTES = 65_536
# How often the loop looks for an exit no pipe reports: the program closed its
# pipes early, or something it started still holds its stderr open.
_POLL_SECONDS = 0.01
# How long a killed program may take to be collected before it is left behind.
_KILL_WAIT_SECONDS = 5.0
# Marks a program whose status somebody else collected. Never a real exit code.
_LOST_RETURN_CODE = 256
# All a guard inherits. The daemon's own environment can hold upstream secrets.
_ENVIRONMENT_NAMES = ("PATH", "HOME", "LANG")


class CallGuardRefused(ValueError):
    """The call must not be sent; the text is for the caller, never for a log."""


@dataclass
class _Scope:
    profile: str | None
    allowed: tuple[CallGuardPolicy, bytes] | None = None


_scope: ContextVar[_Scope | None] = ContextVar("call_guard_scope", default=None)


@contextmanager
def call_guard_scope(profile_name: str | None) -> Iterator[None]:
    """One client request: the profile its guards are told, and its open check."""
    token = _scope.set(_Scope(profile_name))
    try:
        yield
    finally:
        _scope.reset(token)


def check_call(
    upstream: UpstreamConfig, tool_name: str, arguments: Mapping[str, Any], *, separator: str
) -> None:
    """Run the upstream's guard now, before any lock, and remember what it allowed."""
    policy = upstream.call_guard
    if policy is None:
        return
    scope = _scope.get()
    name = _qualified_name(upstream, tool_name, separator)
    payload = _encode_call(upstream, tool_name, name, arguments, scope)
    run_call_guard(policy, payload, qualified_name=name)
    if scope is not None:
        scope.allowed = (policy, payload)


def confirm_call(
    upstream: UpstreamConfig, tool_name: str, arguments: Mapping[str, Any], *, separator: str
) -> None:
    """Let a call go out only on a check of exactly this call. Each check works once."""
    policy = upstream.call_guard
    if policy is None:
        return
    scope = _scope.get()
    name = _qualified_name(upstream, tool_name, separator)
    payload = _encode_call(upstream, tool_name, name, arguments, scope)
    if scope is not None:
        allowed, scope.allowed = scope.allowed, None
        if allowed == (policy, payload):
            return
    run_call_guard(policy, payload, qualified_name=name)


def run_call_guard(
    policy: CallGuardPolicy,
    payload: bytes,
    *,
    qualified_name: str,
    environ: Mapping[str, str] = os.environ,
) -> None:
    """Run the guard program once on ``payload``. Raise unless it exits 0 in time."""
    if signal.getsignal(signal.SIGCHLD) == signal.SIG_IGN:
        # The kernel would drop the exit status, and free the process id while
        # a timeout could still want to signal it. So nothing is started.
        raise CallGuardRefused(
            f"call guard for {qualified_name} could not be started: "
            "this process discards the exit status of its children"
        )
    deadline = time.monotonic() + policy.timeout_seconds
    try:
        process = subprocess.Popen(
            policy.command,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env={name: environ[name] for name in _ENVIRONMENT_NAMES if name in environ},
            start_new_session=True,
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        reason = getattr(exc, "strerror", None) or type(exc).__name__
        raise CallGuardRefused(
            f"call guard for {qualified_name} could not be started: {reason}"
        ) from exc
    try:
        exit_code, stderr = _exchange(process, payload, deadline)
    finally:
        # Still uncollected only on a timeout or an error here, so the process
        # id cannot have been given to anyone else. A lost status sets the
        # return code too: that id is no longer ours to signal.
        if process.returncode is None:
            _kill_group(process)
    if exit_code is None:
        message = (
            f"call guard for {qualified_name} timed out after {policy.timeout_seconds} seconds"
        )
    elif exit_code == _LOST_RETURN_CODE:
        message = f"call guard for {qualified_name} ended, but its exit status was lost"
    elif exit_code < 0:
        message = f"call guard refused {qualified_name} (ended by signal {-exit_code})"
    elif exit_code:
        message = f"call guard refused {qualified_name} (exit code {exit_code})"
    else:
        return
    reason = stderr.decode(errors="replace").strip()[:REASON_CHARS]
    raise CallGuardRefused(f"{message}: {reason}" if reason else message)


def _exchange(
    process: subprocess.Popen[bytes],
    payload: bytes,
    deadline: float,
    poll_seconds: float = _POLL_SECONDS,
) -> tuple[int | None, bytearray]:
    """Feed the program and read its stderr until it ends.

    Its exit code, or None when there was none before the deadline, and what it said.
    """
    assert process.stdin is not None
    assert process.stderr is not None
    unsent: memoryview | None = memoryview(payload)
    said = bytearray()
    with process.stdin, process.stderr, selectors.DefaultSelector() as pipes:
        pipes.register(process.stdin, selectors.EVENT_WRITE)
        pipes.register(process.stderr, selectors.EVENT_READ)
        while True:
            # Asked before the read below, so what it wrote before it ended is
            # in the pipe by then. A child it left behind may keep the pipe open.
            exit_code = _collect(process)
            # An answer collected after the deadline is late, whatever it says.
            # Judged here: the wait below must not make one late that was in time.
            late = _expired(time.monotonic(), deadline)
            for key, _events in pipes.select(poll_seconds):
                if key.fileobj is process.stdin:
                    unsent = _send(process.stdin, unsent)
                    if unsent is None:
                        pipes.unregister(process.stdin)
                        process.stdin.close()
                elif chunk := os.read(process.stderr.fileno(), _CHUNK_BYTES):
                    said.extend(chunk)
                    del said[_REASON_BYTES:]
                else:
                    pipes.unregister(process.stderr)
            if late:
                return None, said
            if exit_code is not None:
                return exit_code, said


def _expired(now: float, deadline: float) -> bool:
    return now >= deadline


def _collect(process: subprocess.Popen[bytes]) -> int | None:
    """The program's exit code once it has ended, or None while it runs.

    ``Popen.poll`` and ``Popen.wait`` answer 0 when somebody else collected the
    status, which here would read as "allowed". So neither may decide a call.
    """
    try:
        pid, status = os.waitpid(process.pid, os.WNOHANG)
    except ChildProcessError:
        process.returncode = _LOST_RETURN_CODE
    else:
        if pid:
            process.returncode = os.waitstatus_to_exitcode(status)
    return process.returncode


def _send(stdin: IO[bytes], unsent: memoryview | None) -> memoryview | None:
    """Write what a ready pipe takes without waiting. None once there is no more to send."""
    if not unsent:
        return None
    try:
        return unsent[os.write(stdin.fileno(), unsent[: select.PIPE_BUF]) :]
    except BrokenPipeError:
        # It may answer without reading its input; the exit code still decides.
        return None


def _kill_group(
    process: subprocess.Popen[bytes], wait_seconds: float = _KILL_WAIT_SECONDS
) -> None:
    # The program leads its own group, so this ends what it started as well.
    # An error means that nothing is left to end: macOS answers EPERM when all of
    # the group has already exited.
    with suppress(OSError):
        os.killpg(process.pid, signal.SIGKILL)
    # The call is refused whatever the status says; this only collects it.
    with suppress(subprocess.TimeoutExpired):
        process.wait(timeout=wait_seconds)


def _qualified_name(upstream: UpstreamConfig, tool_name: str, separator: str) -> str:
    return f"{upstream.tool_prefix or upstream.name}{separator}{tool_name}"


def _encode_call(
    upstream: UpstreamConfig,
    tool_name: str,
    qualified_name: str,
    arguments: Mapping[str, Any],
    scope: _Scope | None,
) -> bytes:
    call = {
        "upstream": upstream.name,
        "tool": tool_name,
        "qualified_name": qualified_name,
        "arguments": arguments,
        "profile": None if scope is None else scope.profile,
    }
    try:
        return json.dumps(call).encode()
    except (TypeError, ValueError, RecursionError) as exc:
        raise CallGuardRefused(
            f"call guard for {qualified_name}: the call could not be encoded"
        ) from exc

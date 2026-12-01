"""Runtime cleanup for broker-owned process and socket metadata."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from typing import Any, Callable, Iterator, Sequence

from mcp_broker.process_marker import carries_marker
from mcp_broker.process_table import process_exists as _process_exists
from mcp_broker.process_table import live_members, run_ps, session_strays, signal_group


OWNER = "mcp-broker"

MetadataReader = Callable[[Path], dict[str, Any]]

# Marks a start time read from ps under a fixed time zone.
_FIXED_ZONE = "utc:"

_PROC_ROOT = Path("/proc")

_PS_TIMEOUT_SECONDS = 5

# A member that exits mid-check shows nothing; a second listing drops it.
_PROOF_LISTINGS = 2


@dataclass(frozen=True)
class RuntimePaths:
    root: Path

    @classmethod
    def from_root(cls, root: Path) -> "RuntimePaths":
        return cls(root=root)

    @property
    def run_dir(self) -> Path:
        return self.root / "run"

    @property
    def sockets_dir(self) -> Path:
        return self.root / "sockets"

    @property
    def upstream_pid_dir(self) -> Path:
        return self.run_dir / "upstreams"

    @property
    def socket_owner_dir(self) -> Path:
        return self.run_dir / "sockets"

    def ensure(self) -> None:
        for path in [
            self.root / "logs",
            self.root / "secrets",
            self.root / "state" / "upstreams",
            self.run_dir,
            self.sockets_dir,
            self.upstream_pid_dir,
            self.socket_owner_dir,
        ]:
            path.mkdir(parents=True, exist_ok=True)


@dataclass(frozen=True)
class ReapReport:
    stale_pidfiles: tuple[str, ...] = ()
    killed_orphans: tuple[str, ...] = ()
    stale_sockets: tuple[str, ...] = ()
    # Groups left running, and their records kept, for want of proof.
    unproven_orphans: tuple[str, ...] = ()
    # Record files left where they are because they cannot be read.
    unreadable_records: tuple[str, ...] = ()


class RuntimeReaper:
    def __init__(
        self,
        paths: RuntimePaths,
        *,
        read_metadata: MetadataReader | None = None,
    ) -> None:
        self.paths = paths
        self._read_metadata = read_metadata or _read_metadata

    def reap(self) -> ReapReport:
        self.paths.ensure()
        stale_pidfiles: list[str] = []
        killed_orphans: list[str] = []
        stale_sockets: list[str] = []
        unproven_orphans: list[str] = []
        unreadable: list[str] = []
        boot = boot_identity()

        for metadata_path, metadata in self._owned_records(
            self.paths.upstream_pid_dir, unreadable
        ):
            name = str(metadata["name"])
            pid = int(metadata["pid"])
            broker_pid = int(metadata.get("broker_pid", pid))
            process_group_id = int(metadata.get("process_group_id", pid))
            # Liveness alone is not ownership. The kernel recycles pids, so a
            # recycled broker pid hides a real orphan from the kill below, and a
            # recycled upstream pid keeps a dead upstream's pidfile alive
            # forever. Both are checked against the identity recorded at spawn.
            broker_alive = _pid_still_owns_metadata(
                broker_pid, _recorded_identity(metadata, "broker_start_time")
            )
            recorded_boot = _recorded_identity(metadata, "boot_id")
            marker = _recorded_identity(metadata, "marker")
            # A pid or group number means something only within the boot that
            # issued it, and can be issued again inside that boot. A record
            # signals nothing unless it names this boot, the group its own leader
            # leads, and a mark every member of that group still shows.
            if (
                recorded_boot is not None
                and recorded_boot == boot
                and marker is not None
                and process_group_id == pid
                and not broker_alive
                and _process_group_exists(process_group_id)
                and not _pid_was_recycled(pid, _recorded_identity(metadata, "start_time"))
            ):
                members = _proven_members(process_group_id, marker)
                if members is None:
                    _set_aside(metadata_path, pid)
                    unproven_orphans.append(name)
                    continue
                # An empty group has nothing to signal; its record is judged below.
                if members:
                    _kill_members(process_group_id, members)
                    metadata_path.unlink(missing_ok=True)
                    killed_orphans.append(name)
                    continue
            if _from_another_boot(recorded_boot, boot) or not _pid_still_owns_metadata(
                pid, _recorded_identity(metadata, "start_time")
            ):
                metadata_path.unlink(missing_ok=True)
                stale_pidfiles.append(name)

        for metadata_path, metadata in self._owned_records(
            self.paths.socket_owner_dir, unreadable
        ):
            socket_name = str(metadata["socket_name"])
            pid = int(metadata["pid"])
            recorded_boot = _recorded_identity(metadata, "boot_id")
            if not _from_another_boot(recorded_boot, boot) and _pid_still_owns_metadata(
                pid, _recorded_identity(metadata, "start_time")
            ):
                continue
            socket_path = self.paths.sockets_dir / socket_name
            socket_path.unlink(missing_ok=True)
            metadata_path.unlink(missing_ok=True)
            stale_sockets.append(socket_name)

        return ReapReport(
            stale_pidfiles=tuple(stale_pidfiles),
            killed_orphans=tuple(killed_orphans),
            stale_sockets=tuple(stale_sockets),
            unproven_orphans=tuple(unproven_orphans),
            unreadable_records=tuple(unreadable),
        )

    def _owned_records(
        self, directory: Path, unreadable: list[str]
    ) -> Iterator[tuple[Path, dict[str, Any]]]:
        """The broker's records there. One that cannot be read is named, not fatal."""
        for metadata_path in sorted(directory.glob("*.json")):
            try:
                metadata = self._read_metadata(metadata_path)
            except FileNotFoundError:
                continue
            except (OSError, ValueError):
                unreadable.append(metadata_path.name)
                continue
            if metadata.get("owner") == OWNER:
                yield metadata_path, metadata


def _set_aside(metadata_path: Path, pid: int) -> None:
    """Move a kept record off the upstream's name, which its next start writes."""
    kept = f".unproven-{pid}.json"
    if not metadata_path.name.endswith(kept):
        metadata_path.replace(metadata_path.with_name(f"{metadata_path.stem}{kept}"))


def write_process_metadata(
    paths: RuntimePaths,
    *,
    name: str,
    pid: int,
    process_group_id: int,
    broker_pid: int,
    marker: str | None = None,
) -> Path:
    paths.ensure()
    metadata_path = paths.upstream_pid_dir / f"{name}.json"
    _write_metadata(
        metadata_path,
        {
            "owner": OWNER,
            "process_group_id": process_group_id,
            "pid": pid,
            "name": name,
            "broker_pid": broker_pid,
            # Identity, so the next startup reaps this record if the kernel has
            # since handed either pid to another process. Null means the
            # platform could not say, and the reaper falls back to liveness.
            "start_time": process_start_time(pid),
            "broker_start_time": process_start_time(broker_pid),
            # Null in either means the reaper will never signal on this record.
            "boot_id": boot_identity(),
            "marker": marker,
        },
    )
    return metadata_path


def write_socket_metadata(
    paths: RuntimePaths,
    *,
    socket_name: str,
    pid: int,
    broker_pid: int,
) -> Path:
    paths.ensure()
    metadata_path = paths.socket_owner_dir / f"{socket_name}.json"
    _write_metadata(
        metadata_path,
        {
            "socket_name": socket_name,
            "pid": pid,
            "owner": OWNER,
            "broker_pid": broker_pid,
            "start_time": process_start_time(pid),
            "boot_id": boot_identity(),
        },
    )
    return metadata_path


def format_report(report: ReapReport) -> list[str]:
    lines: list[str] = []
    if report.stale_pidfiles:
        lines.append(f"reaped stale pidfiles: {', '.join(report.stale_pidfiles)}")
    if report.killed_orphans:
        lines.append(f"killed orphan process groups: {', '.join(report.killed_orphans)}")
    if report.stale_sockets:
        lines.append(f"removed stale sockets: {', '.join(report.stale_sockets)}")
    if report.unproven_orphans:
        lines.append(
            "left running, not proven to be the upstream's, record kept: "
            f"{', '.join(report.unproven_orphans)}"
        )
    if report.unreadable_records:
        lines.append(f"left in place, cannot be read: {', '.join(report.unreadable_records)}")
    if not lines:
        lines.append("runtime reaper found no stale broker-owned resources")
    return lines


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Reap mcp-broker runtime leftovers")
    parser.add_argument("--runtime-root", required=True)
    args = parser.parse_args(argv)
    report = RuntimeReaper(RuntimePaths.from_root(Path(args.runtime_root))).reap()
    for line in format_report(report):
        sys.stdout.write(f"{line}\n")
    return 0


def _read_metadata(metadata_path: Path) -> dict[str, Any]:
    return json.loads(metadata_path.read_bytes())


def _write_metadata(metadata_path: Path, payload: dict[str, object]) -> None:
    metadata_path.write_bytes(f"{json.dumps(payload, sort_keys=True)}\n".encode())


def _linux_start_time(pid: int, proc_root: Path = _PROC_ROOT) -> str | None:
    """Field 22 of `/proc/<pid>/stat`, the process start time in clock ticks."""
    return _stat_start_time(proc_root / str(pid) / "stat")


def _stat_start_time(stat_path: Path) -> str | None:
    try:
        stat = stat_path.read_bytes().decode()
    except OSError:
        return None
    try:
        # The command name is parenthesised and may itself contain spaces and
        # parentheses, so the fields after it start at the last closing paren.
        fields = stat[stat.rindex(")") + 2 :].split()
        return fields[19]
    except (ValueError, IndexError):
        return None


def _darwin_start_time(
    pid: int,
    timeout_seconds: float = _PS_TIMEOUT_SECONDS,
) -> str | None:
    """`ps -o lstart=` for the pid, which Darwin exposes no proc tree for."""
    try:
        done = run_ps(["ps", "-o", "lstart=", "-p", str(pid)], timeout=timeout_seconds)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    started = done.stdout.strip()
    return f"{_FIXED_ZONE}{started}" if started else None


def process_start_time(pid: int) -> str | None:
    """A value that changes when the kernel hands this pid to another process.

    Identity, not liveness. `_process_exists` answers "is this number in use",
    which stops being the same question once the kernel recycles it: a stale
    pidfile naming a dead upstream can outlive it through any unrelated process
    that inherits the number. That is what took the broker down on 2026-09-18.

    None means the platform could not answer. Callers keep the old
    liveness-only behaviour in that case rather than guessing, so a host
    without a proc tree degrades to the previous semantics instead of
    destroying live runtime state.
    """
    if pid < 1:
        return None
    reader = _linux_start_time if sys.platform == "linux" else _darwin_start_time
    return reader(pid)


def boot_identity() -> str | None:
    """A value that changes when the host may hand out earlier pids afresh.

    None when the host will not say.
    """
    if sys.platform == "linux":
        return _linux_boot_identity(_PROC_ROOT)
    return _darwin_boot_identity()


def _linux_boot_identity(proc_root: Path) -> str | None:
    """The kernel's boot id and when pid 1 started.

    A restarted container keeps the first and changes the second.
    """
    try:
        boot = (proc_root / "sys/kernel/random/boot_id").read_bytes().decode().strip()
    except OSError:
        return None
    first_process = _stat_start_time(proc_root / "1" / "stat")
    if not boot or first_process is None:
        return None
    return f"{boot}/{first_process}"


def _darwin_boot_identity() -> str | None:
    try:
        done = subprocess.run(
            ["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"],
            capture_output=True,
            check=False,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    return done.stdout.strip() or None


def _from_another_boot(recorded: str | None, current: str | None) -> bool:
    return recorded is not None and current is not None and recorded != current


def _recorded_identity(metadata: dict[str, object], key: str) -> str | None:
    value = metadata.get(key)
    return value if isinstance(value, str) and value else None


def _pid_still_owns_metadata(
    pid: int,
    recorded: str | None,
    *,
    reader: Callable[[int], str | None] | None = None,
) -> bool:
    """True while `pid` is the process the metadata was written about.

    Legacy metadata carries no identity. It is trusted on liveness alone, which
    is exactly what the metadata written from here on does better, and refusing
    to act on it would leave the old files unreapable forever.
    """
    if not _process_exists(pid):
        return False
    if recorded is None:
        return True
    live = (reader or process_start_time)(pid)
    return live is None or _same_start_time(recorded, live)


def _same_start_time(recorded: str, live: str) -> bool:
    # A time written in the writer's own locale and zone cannot be compared, and
    # calling it a mismatch would kill a live upstream.
    if live.startswith(_FIXED_ZONE) and not recorded.startswith(_FIXED_ZONE):
        return True
    return live == recorded


def _pid_was_recycled(
    pid: int,
    recorded: str | None,
    *,
    reader: Callable[[int], str | None] | None = None,
) -> bool:
    """True when a process other than the recorded leader may hold this number.

    The kernel does not reuse a number while a group still carries it, so a
    recycled leader means the group under that number is a stranger's. A kill
    needs proof: a live holder passes only on an exact match of start times.
    """
    live = (reader or process_start_time)(pid)
    if live is None:
        # A leader that has gone leaves its number to its group. Existence is
        # asked once, after the read, so a leader leaving mid-check is not lost.
        return _process_exists(pid)
    return live != recorded


def _process_group_exists(process_group_id: int) -> bool:
    try:
        os.killpg(process_group_id, 0)
    except ProcessLookupError:
        return bool(session_strays(process_group_id))
    except PermissionError:
        return True
    return True


def _proven_members(process_group_id: int, marker: str) -> tuple[int, ...] | None:
    """The group's live members once every one shows the mark, otherwise None."""
    for _ in range(_PROOF_LISTINGS):
        members = live_members(process_group_id)
        if members is None:
            return None
        if all(carries_marker(pid, marker) for pid in members):
            return members
    return None


def _kill_members(process_group_id: int, proven: tuple[int, ...]) -> None:
    """SIGKILL the group, and only those strays whose mark was read."""

    def proven_strays(session_id: int) -> tuple[int, ...]:
        return tuple(pid for pid in session_strays(session_id) if pid in proven)

    signal_group(process_group_id, signal.SIGKILL, strays=proven_strays)


if __name__ == "__main__":
    raise SystemExit(main())

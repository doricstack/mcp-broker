"""A signal reaches only a process that is provably still the upstream's."""

from __future__ import annotations

import json
import os
import select
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Callable

import pytest
from tests.support import signal_guard

from mcp_broker import process_table, runtime_reaper
from mcp_broker.config import UpstreamConfig
from mcp_broker.process_marker import MARKER_VARIABLE
from mcp_broker.upstream_process import UpstreamProcessSupervisor
from mcp_broker.upstream_stdio import StdioUpstreamProcess


pytestmark = pytest.mark.journey

SOURCE_ROOT = Path(__file__).resolve().parents[2] / "src"
SLEEP = "import time; time.sleep(30)"
MARK = "signal-ownership-upstream"

# The leader starts one child in its own group, then exits when its stdin closes.
LEADER_WITH_MEMBER = """
import os, subprocess, sys
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'],
                         stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
with open(sys.argv[1] + '.next', 'w') as handle:
    handle.write(str(child.pid))
os.replace(sys.argv[1] + '.next', sys.argv[1])
sys.stdin.read()
"""


# A fork is not the parent of the process it inherits, so its own wait finds no
# child and records the exit as collected while that process still holds the
# number: the state after the kernel has issued a collected leader's number again.
STOP_AFTER_COLLECTION = """
import os, subprocess, sys, traceback
from pathlib import Path
from mcp_broker.config import UpstreamConfig
from mcp_broker.upstream_process import UpstreamProcessSupervisor
from mcp_broker.upstream_stdio import StdioUpstreamProcess

kind, state = sys.argv[1], Path(sys.argv[2])
holder = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'],
                          start_new_session=True)
try:
    fork = os.fork()
    if fork == 0:
        passed = False
        try:
            assert holder.poll() == 0
            upstream = UpstreamConfig(name='collected', command=sys.executable)
            if kind == 'stdio':
                client = StdioUpstreamProcess(upstream, runtime_state_dir=state)
                client._process = holder
                passed = client.stop() == () and client._process is None
            else:
                supervisor = UpstreamProcessSupervisor(
                    upstream=upstream, runtime_state_dir=state)
                supervisor._process = holder
                supervisor.stop(timeout_seconds=2)
                passed = supervisor.status == 'stopped'
        except BaseException:
            traceback.print_exc()
        finally:
            os._exit(0 if passed else 3)
    _, status = os.waitpid(fork, 0)
    try:
        sys.exit(f'the process holding the number ended: {holder.wait(timeout=0.3)}')
    except subprocess.TimeoutExpired:
        sys.exit(os.waitstatus_to_exitcode(status))
finally:
    if holder.poll() is None:
        holder.kill()
        holder.wait(timeout=5)
"""


# A stray that heads no group may leave the session whenever it likes.
LEAVER = """
import os, sys, time
while not os.path.exists(sys.argv[1]):
    time.sleep(0.01)
os.setsid()
time.sleep(30)
"""
# A group of its own inside the leader's session, with the leaver as its member.
HEAD_OF_A_LEAVER = f"""
import os, subprocess, sys, time
leaver = subprocess.Popen([sys.executable, '-c', {LEAVER!r}, sys.argv[1]])
with open(sys.argv[2] + '.next', 'w') as handle:
    handle.write(str(leaver.pid))
os.replace(sys.argv[2] + '.next', sys.argv[2])
time.sleep(30)
"""
LEADER_OF_A_LEAVER = f"""
import os, subprocess, sys, time
subprocess.Popen([sys.executable, '-c', {HEAD_OF_A_LEAVER!r}, *sys.argv[1:]],
                 preexec_fn=os.setpgrp)
time.sleep(30)
"""


def _until(condition: Callable[[], bool], seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return condition()


def _is_gone(pid: int) -> bool:
    """Exited, whether or not its parent has collected it yet."""
    done = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, check=False, text=True
    )
    return done.stdout.strip() == "" or done.stdout.strip().startswith("Z")


def _is_uncollected(process: subprocess.Popen[bytes]) -> bool:
    """The child still holds its number: nobody has taken its exit status."""
    if process.returncode is not None:
        return False
    try:
        os.kill(process.pid, 0)
    except ProcessLookupError:
        return False
    return True


@contextmanager
def _leader_with_member(marker: Path) -> Iterator[tuple[subprocess.Popen[bytes], int]]:
    """A session leader as the broker spawns one, and a member of its group."""
    leader = subprocess.Popen(
        [sys.executable, "-c", LEADER_WITH_MEMBER, str(marker)],
        env={**os.environ, MARKER_VARIABLE: MARK},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    member = 0
    try:
        assert _until(marker.exists)
        member = int(marker.read_text(encoding="utf-8"))
        yield leader, member
    finally:
        if member and not _is_gone(member):
            os.kill(member, signal.SIGKILL)
        _end(leader)


@contextmanager
def _bystander() -> Iterator[subprocess.Popen[bytes]]:
    """A process no upstream owns, leading a session of its own."""
    process = subprocess.Popen([sys.executable, "-c", SLEEP], start_new_session=True)
    try:
        yield process
    finally:
        _end(process)


def _end(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is None:
        process.kill()
    process.wait(timeout=5)
    for stream in (process.stdin, process.stdout, process.stderr):
        if stream is not None:
            stream.close()


def _exit_leader(leader: subprocess.Popen[bytes]) -> None:
    """Let the leader exit and leave it uncollected."""
    assert leader.stdin is not None
    leader.stdin.close()
    assert _until(lambda: _is_gone(leader.pid))


def _finished_leader() -> subprocess.Popen[bytes]:
    process = subprocess.Popen(
        [sys.executable, "-c", "pass"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    process.wait(timeout=5)
    return process


def _upstream(*args: str) -> UpstreamConfig:
    return UpstreamConfig(
        name="owned",
        command=sys.executable,
        args=list(args) or ["-c", SLEEP],
        mode="shared",
        enabled=True,
    )


def _stdio(tmp_path: Path, **options: object) -> StdioUpstreamProcess:
    return StdioUpstreamProcess(
        _upstream(),
        runtime_state_dir=tmp_path / "state",
        **options,  # type: ignore[arg-type]
    )


def _supervisor(tmp_path: Path) -> UpstreamProcessSupervisor:
    return UpstreamProcessSupervisor(upstream=_upstream(), runtime_state_dir=tmp_path / "state")


# Records and boots.


def _orphan_record(
    tmp_path: Path,
    leader: subprocess.Popen[bytes],
    change: Callable[[dict[str, object]], None],
) -> tuple[runtime_reaper.RuntimePaths, Path]:
    """The record of a dead broker whose upstream leader has since gone."""
    broker = _finished_leader()
    paths = runtime_reaper.RuntimePaths.from_root(tmp_path / "runtime")
    metadata = runtime_reaper.write_process_metadata(
        paths,
        name="orphan",
        pid=leader.pid,
        process_group_id=leader.pid,
        broker_pid=broker.pid,
        marker=MARK,
    )
    _end(broker)
    payload = json.loads(metadata.read_text(encoding="utf-8"))
    change(payload)
    metadata.write_text(json.dumps(payload), encoding="utf-8")
    _exit_leader(leader)
    leader.wait(timeout=5)
    return paths, metadata


@pytest.mark.parametrize(
    "change",
    [
        lambda payload: payload.__setitem__("boot_id", "an-earlier-boot"),
        lambda payload: payload.pop("boot_id", None),
        lambda payload: payload.__setitem__("boot_id", None),
    ],
    ids=["another-boot", "no-boot-recorded", "boot-unreadable-when-written"],
)
def test_reaper_signals_nothing_for_a_record_it_cannot_place_in_this_boot(
    tmp_path: Path,
    change: Callable[[dict[str, object]], None],
) -> None:
    with _leader_with_member(tmp_path / "member.pid") as (leader, member):
        paths, metadata = _orphan_record(tmp_path, leader, change)

        report = runtime_reaper.RuntimeReaper(paths).reap()

        assert report.killed_orphans == ()
        assert report.stale_pidfiles == ("orphan",)
        assert not metadata.exists()
        assert not _is_gone(member)


def test_reaper_kills_the_orphan_of_a_record_from_this_boot(tmp_path: Path) -> None:
    with _leader_with_member(tmp_path / "member.pid") as (leader, member):
        paths, _ = _orphan_record(tmp_path, leader, lambda _payload: None)

        report = runtime_reaper.RuntimeReaper(paths).reap()

        assert report.killed_orphans == ("orphan",)
        assert _until(lambda: _is_gone(member))


def test_a_record_with_no_boot_is_kept_while_its_own_leader_lives(tmp_path: Path) -> None:
    broker = _finished_leader()
    with _bystander() as leader:
        paths = runtime_reaper.RuntimePaths.from_root(tmp_path / "runtime")
        metadata = runtime_reaper.write_process_metadata(
            paths,
            name="unproven",
            pid=leader.pid,
            process_group_id=leader.pid,
            broker_pid=broker.pid,
        )
        payload = json.loads(metadata.read_text(encoding="utf-8"))
        payload.pop("boot_id", None)
        metadata.write_text(json.dumps(payload), encoding="utf-8")

        report = runtime_reaper.RuntimeReaper(paths).reap()

        assert report == runtime_reaper.ReapReport()
        assert metadata.exists()
        assert leader.poll() is None
    _end(broker)


def test_both_records_name_the_boot_they_were_written_in(tmp_path: Path) -> None:
    paths = runtime_reaper.RuntimePaths.from_root(tmp_path / "runtime")
    process = runtime_reaper.write_process_metadata(
        paths,
        name="here",
        pid=os.getpid(),
        process_group_id=os.getpgrp(),
        broker_pid=os.getpid(),
    )
    socket_record = runtime_reaper.write_socket_metadata(
        paths, socket_name="here.sock", pid=os.getpid(), broker_pid=os.getpid()
    )
    code = "from mcp_broker import runtime_reaper; print(runtime_reaper.boot_identity())"
    elsewhere = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        check=True,
        text=True,
        env={**os.environ, "PYTHONPATH": signal_guard.child_pythonpath(SOURCE_ROOT)},
    ).stdout.strip()

    assert elsewhere not in ("", "None")
    assert json.loads(process.read_text(encoding="utf-8"))["boot_id"] == elsewhere
    assert json.loads(socket_record.read_text(encoding="utf-8"))["boot_id"] == elsewhere


def test_a_socket_record_from_another_boot_is_stale_whoever_holds_its_pid(
    tmp_path: Path,
) -> None:
    paths = runtime_reaper.RuntimePaths.from_root(tmp_path / "runtime")
    paths.ensure()
    socket_path = paths.sockets_dir / "old.sock"
    socket_path.touch()
    metadata = runtime_reaper.write_socket_metadata(
        paths, socket_name="old.sock", pid=os.getpid(), broker_pid=os.getpid()
    )
    payload = json.loads(metadata.read_text(encoding="utf-8"))
    payload["boot_id"] = "an-earlier-boot"
    metadata.write_text(json.dumps(payload), encoding="utf-8")

    report = runtime_reaper.RuntimeReaper(paths).reap()

    assert report.stale_sockets == ("old.sock",)
    assert not socket_path.exists()


def _proc_tree(root: Path, *, boot: str | None, first_start: str | None) -> Path:
    if boot is not None:
        target = root / "sys" / "kernel" / "random" / "boot_id"
        target.parent.mkdir(parents=True)
        target.write_text(f"{boot}\n", encoding="utf-8")
    if first_start is not None:
        (root / "1").mkdir(parents=True)
        (root / "1" / "stat").write_text(
            f"1 (init) S 0 1 1 0 -1 4194560 100 0 0 0 1 2 3 4 20 0 1 0 {first_start} 1\n",
            encoding="utf-8",
        )
    return root


@pytest.mark.parametrize(
    ("boot", "first_start", "expected"),
    [
        ("b1", "7", "b1/7"),
        # A restarted container reissues pids without a reboot.
        ("b1", "900", "b1/900"),
        (None, "7", None),
        ("", "7", None),
        ("b1", None, None),
    ],
)
def test_linux_boot_identity_covers_the_boot_and_the_first_process(
    tmp_path: Path,
    boot: str | None,
    first_start: str | None,
    expected: str | None,
) -> None:
    root = _proc_tree(tmp_path / "proc", boot=boot, first_start=first_start)

    assert runtime_reaper._linux_boot_identity(root) == expected


# A leader that exits while it is being identified.


@pytest.mark.parametrize("readable", [True, False], ids=["after-the-read", "before-the-read"])
def test_a_leader_that_exits_while_being_identified_is_not_recycled(readable: bool) -> None:
    with _bystander() as leader:
        recorded = runtime_reaper.process_start_time(leader.pid)
        assert recorded is not None

        def leaves_during_the_read(pid: int) -> str | None:
            started = runtime_reaper.process_start_time(pid)
            leader.kill()
            leader.wait(timeout=5)
            return started if readable else None

        assert not runtime_reaper._pid_was_recycled(
            leader.pid, recorded, reader=leaves_during_the_read
        )


# One listing for one health snapshot.


def test_a_health_snapshot_lists_the_processes_once(tmp_path: Path) -> None:
    ps = Path("/bin/ps")
    assert ps.exists()
    calls = tmp_path / "ps-calls"
    wrapper = tmp_path / "bin" / "ps"
    wrapper.parent.mkdir()
    wrapper.write_text(f'#!/bin/sh\necho "$@" >> "{calls}"\nexec {ps} "$@"\n', encoding="utf-8")
    wrapper.chmod(0o755)
    code = (
        "import json, subprocess, sys\n"
        "from pathlib import Path\n"
        "from mcp_broker.config import UpstreamConfig\n"
        "from mcp_broker.upstream_stdio import StdioUpstreamProcess\n"
        "client = StdioUpstreamProcess(UpstreamConfig(name='x', command='x'),\n"
        "                              runtime_state_dir=Path(sys.argv[1]))\n"
        f"client._process = subprocess.Popen([sys.executable, '-c', {SLEEP!r}],\n"
        "    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,\n"
        "    start_new_session=True)\n"
        "try:\n"
        "    print(json.dumps(client.health_snapshot()))\n"
        "finally:\n"
        "    client._process.kill()\n"
        "    client._process.wait(timeout=5)\n"
        "    client._process = None\n"
    )

    done = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path / "state")],
        capture_output=True,
        check=True,
        text=True,
        env={
            **os.environ,
            "PATH": f"{wrapper.parent}{os.pathsep}{os.environ['PATH']}",
            "PYTHONPATH": signal_guard.child_pythonpath(SOURCE_ROOT),
        },
    )

    snapshot = json.loads(done.stdout)
    assert snapshot["state"] == "running"
    assert snapshot["cpu_percent"] >= 0
    assert snapshot["memory_mb"] > 0
    assert len(calls.read_text(encoding="utf-8").splitlines()) == 1


# The group of a leader that has already exited.


def test_stdio_stop_ends_the_group_of_a_leader_already_collected(tmp_path: Path) -> None:
    client = _stdio(tmp_path)
    with _leader_with_member(tmp_path / "member.pid") as (leader, member):
        client._process = leader
        _exit_leader(leader)
        leader.wait(timeout=5)

        assert client.stop() == ()

        assert _until(lambda: _is_gone(member))


def test_stdio_stop_ends_the_group_after_status_saw_the_leader_exit(tmp_path: Path) -> None:
    client = _stdio(tmp_path)
    with _leader_with_member(tmp_path / "member.pid") as (leader, member):
        client._process = leader
        _exit_leader(leader)
        assert client.status == "exited"
        assert client.pid is None
        assert _is_uncollected(leader)

        assert client.stop() == ()

        assert _until(lambda: _is_gone(member))
        assert leader.returncode == 0


def test_stdio_restart_ends_the_group_of_the_leader_it_replaces(tmp_path: Path) -> None:
    client = _stdio(tmp_path)
    with _leader_with_member(tmp_path / "member.pid") as (leader, member):
        client._process = leader
        _exit_leader(leader)
        try:
            client.ensure_running()

            assert client.pid not in (None, leader.pid)
            assert _until(lambda: _is_gone(member))
            assert leader.returncode == 0
        finally:
            client.stop()


def test_supervisor_restart_ends_the_group_of_the_leader_it_replaces(tmp_path: Path) -> None:
    supervisor = _supervisor(tmp_path)
    with _leader_with_member(tmp_path / "member.pid") as (leader, member):
        supervisor._process = leader
        _exit_leader(leader)
        assert supervisor.status == "exited"
        assert _is_uncollected(leader)
        try:
            supervisor.start()

            assert supervisor.pid not in (None, leader.pid)
            assert _until(lambda: _is_gone(member))
            assert leader.returncode == 0
        finally:
            supervisor.stop(timeout_seconds=2)


def test_a_leader_that_exited_before_it_was_recorded_still_names_its_group(
    tmp_path: Path,
) -> None:
    paths = runtime_reaper.RuntimePaths.from_root(tmp_path / "runtime")
    client = _stdio(tmp_path, runtime_paths=paths)
    with _leader_with_member(tmp_path / "member.pid") as (leader, _member):
        client._process = leader
        _exit_leader(leader)
        try:
            client._write_process_metadata()

            record = json.loads(
                (paths.upstream_pid_dir / "owned.json").read_text(encoding="utf-8")
            )
            assert record["process_group_id"] == leader.pid
        finally:
            client.stop()


# The number is held until the last signal has gone.


def test_stdio_stop_holds_the_leader_until_the_final_signal(tmp_path: Path) -> None:
    held: list[bool] = []

    def observe(event: str, _upstream: str, fields: dict[str, object]) -> None:
        if event == "upstream.kill" and fields["reason"] == "final_cleanup":
            held.append(_is_uncollected(process))

    client = _stdio(tmp_path, event_logger=observe)
    with _bystander() as process:
        client._process = process

        assert client.stop() == ()

        assert held == [True]
        assert process.returncode == -signal.SIGTERM


_signal_observers: list[Callable[[int, int], None]] = []


def _observe_group_signals(event: str, args: tuple[object, ...]) -> None:
    if event == "os.killpg":
        for observer in _signal_observers:
            observer(int(str(args[0])), int(str(args[1])))


sys.addaudithook(_observe_group_signals)


def test_supervisor_stop_holds_the_leader_until_the_final_signal(tmp_path: Path) -> None:
    supervisor = _supervisor(tmp_path)
    held: list[tuple[int, bool]] = []
    supervisor.start()
    process = supervisor._process
    assert process is not None

    def observe(group: int, sig: int) -> None:
        if group == process.pid and sig != 0:
            held.append((sig, _is_uncollected(process)))

    _signal_observers.append(observe)
    try:
        supervisor.stop(timeout_seconds=2)
    finally:
        _signal_observers.remove(observe)
        supervisor.stop(timeout_seconds=2)

    assert held == [(signal.SIGTERM, True), (signal.SIGKILL, True)]
    assert process.returncode == -signal.SIGTERM


@pytest.mark.parametrize("owner", ["stdio", "supervisor"])
def test_stop_leaves_the_process_that_now_holds_a_collected_number(
    owner: str, tmp_path: Path
) -> None:
    done = subprocess.run(
        [sys.executable, "-c", STOP_AFTER_COLLECTION, owner, str(tmp_path / "state")],
        env=os.environ | {"PYTHONPATH": signal_guard.child_pythonpath(SOURCE_ROOT)},
        capture_output=True,
        check=False,
        text=True,
        timeout=30,
    )

    assert done.returncode == 0, done.stderr


def test_a_listed_stray_whose_number_left_the_session_is_not_signaled(
    tmp_path: Path,
) -> None:
    leave, marker = tmp_path / "leave", tmp_path / "leaver.pid"
    leader = subprocess.Popen(
        [sys.executable, "-c", LEADER_OF_A_LEAVER, str(leave), str(marker)],
        start_new_session=True,
    )
    leaver = 0
    listed: list[int] = []

    def listed_before_it_left(session_id: int) -> tuple[int, ...]:
        strays = process_table.session_strays(session_id)
        listed.extend(strays)
        leave.touch()
        assert _until(lambda: os.getsid(leaver) == leaver)
        return strays

    try:
        assert _until(marker.exists)
        leaver = int(marker.read_text(encoding="utf-8"))

        process_table.signal_group(leader.pid, signal.SIGKILL, strays=listed_before_it_left)

        assert leaver in listed and len(listed) == 2
        assert leader.wait(timeout=5) == -signal.SIGKILL
        # The stray that stayed is ended; the one that left is not.
        assert all(_until(lambda: _is_gone(pid)) for pid in listed if pid != leaver)
        time.sleep(0.2)
        assert not _is_gone(leaver)
    finally:
        if leaver and not _is_gone(leaver):
            # It can exit between the check and the signal.
            with suppress(ProcessLookupError):
                os.kill(leaver, signal.SIGKILL)
        leader.kill()
        leader.wait(timeout=5)


# Learning that a child exited without giving up its number.


@pytest.mark.parametrize(
    "reader",
    [
        pytest.param("child_exited", id="this-interpreter"),
        pytest.param(
            "_kqueue_exited",
            id="kqueue",
            marks=pytest.mark.skipif(not hasattr(select, "kqueue"), reason="needs kqueue"),
        ),
    ],
)
def test_asking_whether_a_child_exited_does_not_collect_it(reader: str) -> None:
    with _bystander() as process:
        ask = getattr(process_table, reader)
        subject = process if reader == "child_exited" else process.pid
        assert ask(subject) is False

        process.kill()

        assert _until(lambda: ask(subject))
        assert ask(subject) is True
        assert _is_uncollected(process)


@pytest.mark.skipif(not hasattr(select, "kqueue"), reason="needs kqueue")
def test_kqueue_reports_a_child_someone_else_collected() -> None:
    process = _finished_leader()
    try:
        with pytest.raises(ChildProcessError):
            process_table._kqueue_exited(process.pid)
    finally:
        _end(process)


def test_a_child_collected_elsewhere_reads_as_exited() -> None:
    with _bystander() as process:
        process.kill()
        os.waitpid(process.pid, 0)

        assert process_table.child_exited(process)
        assert process_table.wait_for_exit(process, 0)
        assert process.returncode is not None

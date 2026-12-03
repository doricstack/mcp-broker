"""The reaper signals an orphan only when every member shows the upstream's marker."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Callable

import pytest
from tests.support import signal_guard
from tests.support.upstream_processes import run_environment

from mcp_broker import process_marker, runtime_reaper


pytestmark = [pytest.mark.journey, pytest.mark.error_simulation]

SOURCE_ROOT = Path(__file__).resolve().parents[2] / "src"
MARKER = "MCP_BROKER_UPSTREAM_MARKER"
SLEEP = "import time; time.sleep(30)"

# One plan per way a group can fail to show the record's marker.
UNPROVABLE = {
    "no-marker": ["bare"],
    "another-marker": ["other"],
    "one-unmarked-member": ["kept", "bare"],
    "one-unmarked-stray": ["kept", "bare-stray"],
}
if sys.platform == "darwin":
    # macOS withholds the environment of an Apple platform binary from every caller.
    UNPROVABLE["platform-binary"] = ["kept", "platform"]

# The leader starts one member per entry in its plan, records their pids and
# exits. A member is `kept` (inherits the leader's environment), `bare` (none of
# the marker), `other` (another upstream's), `platform` (a system binary), or
# `stray` and `bare-stray`, which take a group of their own.
LEADER = """
import json, os, subprocess, sys
marker = 'MCP_BROKER_UPSTREAM_MARKER'
quiet = subprocess.DEVNULL
pids = []
for kind in json.loads(sys.argv[2]):
    env = dict(os.environ)
    if kind.startswith('bare'):
        env.pop(marker, None)
    if kind == 'other':
        env[marker] = 'another-upstream'
    hold = os.path.join(os.path.dirname(sys.argv[1]), 'hold')
    command = ['/bin/cat', hold] if kind == 'platform' else [
        sys.executable, '-c', 'import time; time.sleep(30)']
    pids.append(subprocess.Popen(
        command, env=env, stdin=quiet, stdout=quiet, stderr=quiet,
        preexec_fn=os.setpgrp if kind.endswith('stray') else None).pid)
with open(sys.argv[1] + '.next', 'w') as handle:
    json.dump(pids, handle)
os.replace(sys.argv[1] + '.next', sys.argv[1])
sys.stdin.read()
"""

# A broker that starts an upstream, records it and dies without stopping it.
ABANDONING_BROKER = """
import os, sys, time
from pathlib import Path
from mcp_broker.config import UpstreamConfig
from mcp_broker.runtime_reaper import RuntimePaths
from mcp_broker.upstream_stdio import StdioUpstreamProcess

root, plan, pids = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3])
upstream = UpstreamConfig(
    name='abandoned', command=sys.executable,
    args=['-c', sys.argv[4], str(pids), plan], mode='shared', enabled=True)
client = StdioUpstreamProcess(
    upstream, runtime_state_dir=root / 'state', runtime_paths=RuntimePaths.from_root(root))
client.ensure_running()
deadline = time.monotonic() + 10
while not pids.exists() and time.monotonic() < deadline:
    time.sleep(0.01)
os._exit(0 if pids.exists() else 3)
"""


def _until(condition: Callable[[], bool], seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return condition()


def _is_gone(pid: int) -> bool:
    done = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, check=False, text=True
    )
    return done.stdout.strip() == "" or done.stdout.strip().startswith("Z")


def _finished() -> subprocess.Popen[bytes]:
    process = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    process.wait(timeout=10)
    return process


@contextmanager
def _orphans(directory: Path, marker: str, *plan: str) -> Iterator[tuple[int, list[int]]]:
    """The members a leader left behind, and the number it led them under."""
    pids_file = directory / "members.json"
    # A platform binary shows no marker to the test's signal guard either, so it
    # reads this pipe and ends when the test closes it.
    os.mkfifo(directory / "hold")
    hold = os.open(directory / "hold", os.O_RDWR)
    leader = subprocess.Popen(
        [sys.executable, "-c", LEADER, str(pids_file), json.dumps(plan)],
        env={**os.environ, MARKER: marker},
        stdin=subprocess.PIPE,
        start_new_session=True,
    )
    members: list[int] = []
    try:
        assert _until(pids_file.exists, 10)
        members = json.loads(pids_file.read_text(encoding="utf-8"))
        assert leader.stdin is not None
        leader.stdin.close()
        leader.wait(timeout=10)
        yield leader.pid, members
    finally:
        os.close(hold)
        for kind, pid in zip(plan, members):
            if kind == "platform":
                assert _until(lambda: _is_gone(pid))
            elif not _is_gone(pid):
                # It can exit between the check and the signal.
                with suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
        if leader.poll() is None:
            leader.kill()
            leader.wait(timeout=5)


def _record(
    directory: Path,
    leader_pid: int,
    marker: str | None,
    *,
    process_group_id: int | None = None,
) -> tuple[runtime_reaper.RuntimePaths, Path]:
    """The record a broker that has since died left for this upstream."""
    paths = runtime_reaper.RuntimePaths.from_root(directory / "runtime")
    metadata = runtime_reaper.write_process_metadata(
        paths,
        name="orphan",
        pid=leader_pid,
        process_group_id=process_group_id or leader_pid,
        broker_pid=_finished().pid,
    )
    payload = json.loads(metadata.read_text(encoding="utf-8"))
    payload["marker"] = marker
    if marker is None:
        del payload["marker"]
    metadata.write_text(json.dumps(payload), encoding="utf-8")
    return paths, metadata


@pytest.mark.parametrize("plan", UNPROVABLE.values(), ids=UNPROVABLE.keys())
def test_reaper_leaves_a_group_it_cannot_prove_and_reports_it(
    tmp_path: Path, plan: list[str]
) -> None:
    marker = uuid.uuid4().hex
    with _orphans(tmp_path, marker, *plan) as (leader_pid, members):
        paths, metadata = _record(tmp_path, leader_pid, marker)
        written = metadata.read_text(encoding="utf-8")
        kept = metadata.with_name(f"orphan.unproven-{leader_pid}.json")

        report = runtime_reaper.RuntimeReaper(paths).reap()

        assert report.killed_orphans == ()
        assert report.stale_pidfiles == ()
        assert report.unproven_orphans == ("orphan",)
        assert kept.read_text(encoding="utf-8") == written
        time.sleep(0.2)
        assert [pid for pid in members if _is_gone(pid)] == []
        assert runtime_reaper.format_report(report) == [
            "left running, not proven to be the upstream's, record kept: orphan"
        ]

        # The next start of the upstream writes its own record under its name.
        runtime_reaper.write_process_metadata(
            paths,
            name="orphan",
            pid=os.getpid(),
            process_group_id=os.getpid(),
            broker_pid=os.getpid(),
        )
        again = runtime_reaper.RuntimeReaper(paths).reap()

        assert again.unproven_orphans == ("orphan",)
        assert kept.read_text(encoding="utf-8") == written
        assert sorted(path.name for path in paths.upstream_pid_dir.glob("*.json")) == [
            "orphan.json",
            kept.name,
        ]


@pytest.mark.parametrize(
    "plan",
    [["kept"], ["kept", "kept"], ["kept", "stray"], ["stray"]],
    ids=["one", "two", "with-a-stray", "only-a-stray"],
)
def test_reaper_kills_a_group_whose_every_member_shows_the_marker(
    tmp_path: Path, plan: list[str]
) -> None:
    marker = uuid.uuid4().hex
    with _orphans(tmp_path, marker, *plan) as (leader_pid, members):
        paths, metadata = _record(tmp_path, leader_pid, marker)

        report = runtime_reaper.RuntimeReaper(paths).reap()

        assert report.killed_orphans == ("orphan",)
        assert report.unproven_orphans == ()
        assert not metadata.exists()
        assert _until(lambda: all(_is_gone(pid) for pid in members))


def test_a_record_with_no_marker_signals_nothing(tmp_path: Path) -> None:
    with _orphans(tmp_path, uuid.uuid4().hex, "kept") as (leader_pid, members):
        paths, metadata = _record(tmp_path, leader_pid, None)

        report = runtime_reaper.RuntimeReaper(paths).reap()

        assert report == runtime_reaper.ReapReport(stale_pidfiles=("orphan",))
        assert not metadata.exists()
        time.sleep(0.2)
        assert not _is_gone(members[0])


def test_reaper_signals_no_group_but_the_one_the_recorded_leader_leads(tmp_path: Path) -> None:
    marker = uuid.uuid4().hex
    with _orphans(tmp_path, marker, "kept") as (other_group, members):
        # The record proves one leader and names another group.
        paths, metadata = _record(
            tmp_path, _finished().pid, marker, process_group_id=other_group
        )

        report = runtime_reaper.RuntimeReaper(paths).reap()

        assert report.killed_orphans == ()
        assert report.stale_pidfiles == ("orphan",)
        time.sleep(0.2)
        assert not _is_gone(members[0])


@pytest.mark.parametrize(
    "recorded",
    ["Fri Sep 18 10:25:52 2026", None],
    ids=["written-in-the-writers-zone", "not-recorded"],
)
def test_a_start_time_that_cannot_be_compared_is_no_proof_for_a_kill(
    recorded: str | None,
) -> None:
    assert runtime_reaper._pid_was_recycled(
        os.getpid(), recorded, reader=runtime_reaper._darwin_start_time
    )


def test_a_started_upstream_and_its_children_show_the_marker_it_records(
    tmp_path: Path,
) -> None:
    root = tmp_path / "runtime"
    pids_file = tmp_path / "members.json"
    done = subprocess.run(
        [
            sys.executable,
            "-c",
            ABANDONING_BROKER,
            str(root),
            json.dumps(["kept", "stray"]),
            str(pids_file),
            LEADER,
        ],
        env={**os.environ, "PYTHONPATH": signal_guard.child_pythonpath(SOURCE_ROOT)},
        capture_output=True,
        check=False,
        text=True,
        timeout=60,
    )
    members: list[int] = []
    try:
        assert done.returncode == 0, done.stderr
        members = json.loads(pids_file.read_text(encoding="utf-8"))
        paths = runtime_reaper.RuntimePaths.from_root(root)
        metadata = paths.upstream_pid_dir / "abandoned.json"
        record = json.loads(metadata.read_text(encoding="utf-8"))
        assert len(record["marker"]) == 32
        # The leader loses its stdin with the broker and leaves its children.
        assert _until(lambda: _is_gone(record["pid"]), 10)

        report = runtime_reaper.RuntimeReaper(paths).reap()

        assert report.killed_orphans == ("abandoned",)
        assert _until(lambda: all(_is_gone(pid) for pid in members))
    finally:
        for pid in members:
            if not _is_gone(pid):
                os.kill(pid, signal.SIGKILL)


def test_each_start_of_an_upstream_records_a_new_marker(tmp_path: Path) -> None:
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.upstream_stdio import StdioUpstreamProcess

    paths = runtime_reaper.RuntimePaths.from_root(tmp_path / "runtime")
    client = StdioUpstreamProcess(
        UpstreamConfig(name="fresh", command=sys.executable, args=["-c", SLEEP]),
        runtime_state_dir=tmp_path / "state",
        runtime_paths=paths,
    )
    metadata = paths.upstream_pid_dir / "fresh.json"
    markers = []
    for _ in range(2):
        client.ensure_running()
        try:
            markers.append(json.loads(metadata.read_text(encoding="utf-8"))["marker"])
        finally:
            client.stop()

    assert markers[0] != markers[1]


@pytest.mark.skipif(sys.platform != "linux", reason="the mid-exec read is a /proc one")
def test_a_marked_group_whose_member_is_in_exec_is_still_proven() -> None:
    # A process in the middle of exec shows no environment at all. Two listings
    # back to back can both land in one, and an orphan group set aside unproven
    # is never reaped.
    again = 'exec /bin/sh -c "$0" "$0"'
    marker = uuid.uuid4().hex
    env = {**os.environ, MARKER: marker}
    member = subprocess.Popen(["/bin/sh", "-c", again, again], start_new_session=True, env=env)
    try:
        # Counted, not timed: each listing runs ps, which a loaded host slows.
        asked = unproven = 0
        deadline = time.monotonic() + 30
        while asked < 100 and time.monotonic() < deadline:
            asked += 1
            proven = runtime_reaper._proven_members(member.pid, marker)
            unproven += proven is None
            if proven is not None:
                assert proven == (member.pid,)

        assert asked == 100
        assert unproven == 0
        assert member.poll() is None
    finally:
        member.kill()
        member.wait(timeout=5)


@pytest.mark.skipif(sys.platform != "linux", reason="the mid-exec read is a /proc one")
def test_a_group_whose_member_shows_another_mark_is_refused_after_two_listings() -> None:
    member = subprocess.Popen(
        [sys.executable, "-c", SLEEP],
        start_new_session=True,
        env={**os.environ, MARKER: "another-mark"},
    )
    try:
        # Its program runs once the environment shows; give it the time to start.
        shown_at = time.monotonic() + 5
        while time.monotonic() < shown_at:
            if process_marker.shows_marker(member.pid, "another-mark") is True:
                break
            time.sleep(0.01)
        else:
            pytest.fail("member did not show its marker")
        listings = []

        def list_members(group_id: int, timeout: float) -> tuple[int, ...]:
            members = runtime_reaper.live_members(group_id, timeout)
            assert members == (member.pid,)
            listings.append(members)
            return members

        assert runtime_reaper._proven_members(
            member.pid, uuid.uuid4().hex, list_members=list_members
        ) is None
        assert listings == [(member.pid,), (member.pid,)]
        assert member.poll() is None
    finally:
        member.kill()
        member.wait(timeout=5)


@pytest.mark.skipif(sys.platform != "linux", reason="the torn read is a /proc one")
@pytest.mark.parametrize("shell", ["/bin/sh", "bash"])
def test_a_member_replacing_its_program_never_shows_part_of_its_environment(shell: str) -> None:
    # A shell that replaces itself with itself, with over two pages of
    # environment. No read may show part of a field: a variable the test set is
    # shown whole or not at all. The shell may add fields such as SHLVL and PWD,
    # reorder them, and while bash imports its environment it writes a NUL over
    # each `=` for a moment, so a read then shows name and value apart. Neither
    # can make a marker match that the process does not carry.
    shell_path = shutil.which(shell)
    if shell_path is None:
        pytest.skip(f"needs {shell}")
    again = 'if [ "$2" = wait ]; then read -r ready; fi\nexec "$1" -c "$0" "$0" "$1"'
    # dash exports in the order of its 39-bucket name hash, which puts
    # MORE_THAN_TWO_PAGES (bucket 11) ahead of every other variable here; EARLY
    # (bucket 3) puts a short whole field ahead of it.
    env = run_environment(
        EARLY="1",
        POSIXLY_CORRECT="1",
        PWD=os.getcwd(),
        MORE_THAN_TWO_PAGES="x" * 10_000,
        **{MARKER: "mark-kept"},
    )
    member = subprocess.Popen(
        [shell_path, "-c", again, again, shell_path, "wait"],
        start_new_session=True,
        stdin=subprocess.PIPE,
        env=env,
    )
    try:
        expected = {
            f"MORE_THAN_TWO_PAGES={env['MORE_THAN_TWO_PAGES']}".encode(),
            f"{MARKER}={env[MARKER]}".encode(),
        }
        # Popen returns once exec is past its point of no return, which can be
        # before the new environment is in place.
        started_by = time.monotonic() + 5
        while not expected.issubset(process_marker._linux_start_environment(member.pid)):
            assert time.monotonic() < started_by, "the shell never showed its environment"
            time.sleep(0.01)
        assert member.stdin is not None
        member.stdin.write(b"ready\n")
        member.stdin.close()
        large = f"MORE_THAN_TWO_PAGES={env['MORE_THAN_TWO_PAGES']}".encode()
        names = {field.partition(b"=")[0] + b"=" for field in expected}
        shown = 0
        marked = 0
        deadline = time.monotonic() + 30
        while shown < 1000 and time.monotonic() < deadline:
            environment = process_marker._linux_start_environment(member.pid)
            # Nothing at all is what a process in the middle of exec shows.
            if environment in ([], [b""]):
                continue
            for field in environment:
                if any(field.startswith(name) for name in names):
                    assert field in expected
            # Unless bash is part way through parting names from values, the
            # answer is the whole environment, so both fields are in it.
            if all(b"=" in field for field in environment if field):
                assert expected.issubset(environment)
                # A read torn at 8192 bytes must hold a whole field to show:
                # with the large one first it holds none, comes back empty and
                # is skipped above as an exec, so the test could not see it.
                assert environment.index(large) > 0, "the large field came first"
                marked += 1
            shown += 1

        assert shown == 1000
        assert marked > 0
        assert member.poll() is None
    finally:
        member.kill()
        member.wait(timeout=5)

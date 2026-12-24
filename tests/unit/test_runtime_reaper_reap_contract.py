"""What one reap removes, keeps and signals, against real processes and files."""

import json
import os
import resource
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from functools import partial
from pathlib import Path

import pytest
from tests.support.upstream_processes import finished_pid, marked_leader, running_leader

from mcp_broker import runtime_reaper
from mcp_broker.process_marker import MARKER_VARIABLE
from mcp_broker.process_table import live_members, wait_for_exit
from mcp_broker.runtime_reaper import (
    ReapReport,
    RuntimePaths,
    RuntimeReaper,
    write_process_metadata,
    write_socket_metadata,
)


pytestmark = [pytest.mark.unit, pytest.mark.error_simulation]

# Above every kernel's pid limit, so nobody can hold such a number.
NEVER_ISSUED = 400_000_000
MARK = "reap-contract-upstream"
ANOTHER_START = "utc:Fri Sep 18 10:25:52 2026"


def _paths(tmp_path: Path) -> RuntimePaths:
    paths = RuntimePaths.from_root(tmp_path / "runtime")
    paths.ensure()
    return paths


def _read_then_remove(target: Path) -> runtime_reaper.MetadataReader:
    """The real reader, with the record removed behind it as a second reaper would."""

    def read(metadata_path: Path) -> dict[str, object]:
        payload = runtime_reaper._read_metadata(metadata_path)
        if metadata_path == target:
            target.unlink()
        return payload

    return read


def _upstream_record(
    paths: RuntimePaths,
    pid: int,
    *,
    broker_pid: int,
    **changes: object,
) -> Path:
    """The record the writer makes, then changed as the test needs."""
    metadata_path = write_process_metadata(
        paths,
        name="upstream",
        pid=pid,
        process_group_id=pid,
        broker_pid=broker_pid,
        marker=MARK,
    )
    payload = json.loads(metadata_path.read_text(encoding="utf-8"))
    metadata_path.write_text(json.dumps({**payload, **changes}), encoding="utf-8")
    return metadata_path


def _socket_record(paths: RuntimePaths, socket_name: str, pid: int, **changes: object) -> Path:
    socket_path = paths.sockets_dir / socket_name
    socket_path.touch()
    metadata_path = write_socket_metadata(paths, socket_name=socket_name, pid=pid, broker_pid=pid)
    payload = json.loads(metadata_path.read_text(encoding="utf-8"))
    metadata_path.write_text(json.dumps({**payload, **changes}), encoding="utf-8")
    return metadata_path


def test_a_group_is_signaled_only_once_its_recorded_broker_has_gone(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    with marked_leader(MARK) as upstream, running_leader() as broker:
        metadata_path = _upstream_record(paths, upstream.pid, broker_pid=broker.pid)

        assert RuntimeReaper(paths).reap() == ReapReport()
        assert metadata_path.exists()
        assert upstream.poll() is None

        broker.kill()
        broker.wait(timeout=5)

        assert RuntimeReaper(paths).reap() == ReapReport(killed_orphans=("upstream",))
        assert upstream.wait(timeout=5) == -9
        assert not metadata_path.exists()


def test_runtime_reaper_falls_back_to_pid_for_legacy_upstream_metadata(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    metadata_path = paths.upstream_pid_dir / "legacy.json"
    metadata_path.write_text(
        json.dumps({"name": "legacy", "owner": "mcp-broker", "pid": NEVER_ISSUED + 777}),
        encoding="utf-8",
    )

    report = RuntimeReaper(paths).reap()

    assert report == ReapReport(stale_pidfiles=("legacy",))
    assert not metadata_path.exists()


def test_runtime_reaper_pidfile_cleanup_tolerates_concurrent_orphan_unlink(
    tmp_path: Path,
) -> None:
    paths = _paths(tmp_path)
    with marked_leader(MARK) as upstream:
        metadata_path = _upstream_record(paths, upstream.pid, broker_pid=finished_pid())

        report = RuntimeReaper(paths, read_metadata=_read_then_remove(metadata_path)).reap()

        assert report == ReapReport(killed_orphans=("upstream",))
        assert upstream.wait(timeout=5) == -9
    assert not metadata_path.exists()


def test_runtime_reaper_pidfile_cleanup_tolerates_concurrent_stale_unlink(
    tmp_path: Path,
) -> None:
    paths = _paths(tmp_path)
    metadata_path = _upstream_record(paths, NEVER_ISSUED + 111, broker_pid=NEVER_ISSUED + 222)

    report = RuntimeReaper(paths, read_metadata=_read_then_remove(metadata_path)).reap()

    assert report == ReapReport(stale_pidfiles=("upstream",))
    assert not metadata_path.exists()


def test_runtime_reaper_skips_non_owned_upstream_and_socket_metadata(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    foreign_pid = paths.upstream_pid_dir / "foreign.json"
    foreign_socket_metadata = paths.socket_owner_dir / "foreign.sock.json"
    foreign_socket = paths.sockets_dir / "foreign.sock"
    foreign_pid.write_text(
        json.dumps({"name": "foreign", "owner": "other-owner", "pid": NEVER_ISSUED + 888}),
        encoding="utf-8",
    )
    foreign_socket_metadata.write_text(
        json.dumps(
            {"owner": "other-owner", "pid": NEVER_ISSUED + 999, "socket_name": "foreign.sock"}
        ),
        encoding="utf-8",
    )
    foreign_socket.write_text("foreign socket placeholder", encoding="utf-8")

    report = RuntimeReaper(paths).reap()

    assert report == ReapReport()
    assert foreign_pid.exists()
    assert foreign_socket_metadata.exists()
    assert foreign_socket.exists()


def test_runtime_reaper_foreign_upstream_metadata_does_not_block_owned_cleanup(
    tmp_path: Path,
) -> None:
    paths = _paths(tmp_path)
    foreign_pid = paths.upstream_pid_dir / "aaa-foreign.json"
    owned_pid = paths.upstream_pid_dir / "bbb-owned.json"
    foreign_pid.write_text(
        json.dumps({"name": "foreign", "owner": "other-owner", "pid": NEVER_ISSUED + 888}),
        encoding="utf-8",
    )
    owned_pid.write_text(
        json.dumps({"name": "owned", "owner": "mcp-broker", "pid": NEVER_ISSUED + 999}),
        encoding="utf-8",
    )

    report = RuntimeReaper(paths).reap()

    assert report.stale_pidfiles == ("owned",)
    assert foreign_pid.exists()
    assert not owned_pid.exists()


def test_runtime_reaper_foreign_socket_metadata_does_not_block_owned_cleanup(
    tmp_path: Path,
) -> None:
    paths = _paths(tmp_path)
    foreign_metadata = paths.socket_owner_dir / "aaa-foreign.sock.json"
    foreign_metadata.write_text(
        json.dumps(
            {"owner": "other-owner", "pid": NEVER_ISSUED + 888, "socket_name": "aaa-foreign.sock"}
        ),
        encoding="utf-8",
    )
    owned_metadata = _socket_record(paths, "bbb-owned.sock", NEVER_ISSUED + 999)

    report = RuntimeReaper(paths).reap()

    assert report.stale_sockets == ("bbb-owned.sock",)
    assert foreign_metadata.exists()
    assert not owned_metadata.exists()
    assert not (paths.sockets_dir / "bbb-owned.sock").exists()


def test_runtime_reaper_reports_resources_in_stable_sorted_order(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    for number, name in ((910, "zeta"), (810, "alpha")):
        (paths.upstream_pid_dir / f"{name}.json").write_text(
            json.dumps({"name": name, "owner": "mcp-broker", "pid": NEVER_ISSUED + number}),
            encoding="utf-8",
        )
    _socket_record(paths, "zeta.sock", NEVER_ISSUED + 701)
    _socket_record(paths, "alpha.sock", NEVER_ISSUED + 601)

    report = RuntimeReaper(paths).reap()

    assert report.stale_pidfiles == ("alpha", "zeta")
    assert report.stale_sockets == ("alpha.sock", "zeta.sock")


def test_runtime_reaper_socket_cleanup_tolerates_concurrent_metadata_unlink(
    tmp_path: Path,
) -> None:
    paths = _paths(tmp_path)
    metadata_path = _socket_record(paths, "broker.sock", NEVER_ISSUED + 444)

    report = RuntimeReaper(paths, read_metadata=_read_then_remove(metadata_path)).reap()

    assert report == ReapReport(stale_sockets=("broker.sock",))
    assert not (paths.sockets_dir / "broker.sock").exists()
    assert not metadata_path.exists()


def test_a_stale_record_whose_socket_has_already_gone_is_still_removed(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    metadata_path = _socket_record(paths, "broker.sock", NEVER_ISSUED + 444)
    (paths.sockets_dir / "broker.sock").unlink()

    report = RuntimeReaper(paths).reap()

    assert report == ReapReport(stale_sockets=("broker.sock",))
    assert not metadata_path.exists()


def test_runtime_reaper_live_socket_does_not_block_later_stale_socket(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    live_metadata = _socket_record(paths, "aaa-live.sock", os.getpid())
    stale_metadata = _socket_record(paths, "zzz-stale.sock", NEVER_ISSUED + 202)
    live_payload = live_metadata.read_bytes()

    report = RuntimeReaper(paths).reap()

    assert report == ReapReport(stale_sockets=("zzz-stale.sock",))
    assert (paths.sockets_dir / "aaa-live.sock").exists()
    assert live_metadata.read_bytes() == live_payload
    assert not (paths.sockets_dir / "zzz-stale.sock").exists()
    assert not stale_metadata.exists()


class TestPidIdentity:
    """A live pid number is not proof that the recorded process still holds it."""

    def test_a_recycled_upstream_pid_is_reaped_and_not_signaled(self, tmp_path: Path) -> None:
        paths = _paths(tmp_path)
        with marked_leader(MARK) as holder:
            metadata_path = _upstream_record(
                paths, holder.pid, broker_pid=finished_pid(), start_time=ANOTHER_START
            )

            report = RuntimeReaper(paths).reap()

            assert report == ReapReport(stale_pidfiles=("upstream",))
            assert not metadata_path.exists()
            assert holder.poll() is None

    def test_a_recycled_broker_pid_does_not_hide_a_live_orphan_group(
        self, tmp_path: Path
    ) -> None:
        paths = _paths(tmp_path)
        # The broker's recorded pid now belongs to something else entirely.
        with marked_leader(MARK) as upstream, running_leader() as holder:
            metadata_path = _upstream_record(
                paths, upstream.pid, broker_pid=holder.pid, broker_start_time=ANOTHER_START
            )

            report = RuntimeReaper(paths).reap()

            assert report == ReapReport(killed_orphans=("upstream",))
            assert upstream.wait(timeout=5) == -9
            assert holder.poll() is None
            assert not metadata_path.exists()

    def test_a_matching_identity_protects_the_live_upstream(self, tmp_path: Path) -> None:
        paths = _paths(tmp_path)
        with marked_leader(MARK) as upstream:
            metadata_path = _upstream_record(paths, upstream.pid, broker_pid=os.getpid())

            assert RuntimeReaper(paths).reap() == ReapReport()
            assert metadata_path.exists()
            assert upstream.poll() is None

    def test_an_unreadable_identity_keeps_the_liveness_behavior(self, tmp_path: Path) -> None:
        """Never destroy runtime state on a platform that cannot answer."""
        assert runtime_reaper._pid_still_owns_metadata(
            os.getpid(), ANOTHER_START, reader=partial(runtime_reaper._linux_start_time, proc_root=tmp_path)
        )

    def test_legacy_metadata_without_identity_still_trusts_a_live_pid(
        self, tmp_path: Path
    ) -> None:
        """Files written before identity existed must stay reapable and safe."""
        paths = _paths(tmp_path)
        metadata_path = paths.upstream_pid_dir / "legacy-live.json"
        metadata_path.write_text(
            json.dumps({"name": "legacy-live", "owner": "mcp-broker", "pid": os.getpid()}),
            encoding="utf-8",
        )

        assert RuntimeReaper(paths).reap() == ReapReport()
        assert metadata_path.exists()

    def test_a_recycled_socket_pid_removes_the_socket(self, tmp_path: Path) -> None:
        paths = _paths(tmp_path)
        metadata_path = _socket_record(paths, "broker.sock", os.getpid(), start_time=ANOTHER_START)

        report = RuntimeReaper(paths).reap()

        assert report == ReapReport(stale_sockets=("broker.sock",))
        assert not (paths.sockets_dir / "broker.sock").exists()
        assert not metadata_path.exists()

    def test_a_matching_socket_identity_keeps_the_socket(self, tmp_path: Path) -> None:
        paths = _paths(tmp_path)
        metadata_path = _socket_record(paths, "broker.sock", os.getpid())

        assert RuntimeReaper(paths).reap() == ReapReport()
        assert (paths.sockets_dir / "broker.sock").exists()
        assert metadata_path.exists()


def test_a_group_that_is_only_an_uncollected_leader_is_not_signaled(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    with marked_leader(MARK) as upstream:
        metadata_path = _upstream_record(paths, upstream.pid, broker_pid=finished_pid())
        upstream.kill()
        assert wait_for_exit(upstream, 5)

        assert RuntimeReaper(paths).reap() == ReapReport()
        assert metadata_path.exists()

    assert RuntimeReaper(paths).reap() == ReapReport(stale_pidfiles=("upstream",))
    assert not metadata_path.exists()


def _stale_record(paths: RuntimePaths, name: str) -> Path:
    metadata_path = paths.upstream_pid_dir / f"{name}.json"
    metadata_path.write_text(
        json.dumps({"name": name, "owner": "mcp-broker", "pid": NEVER_ISSUED + 303}),
        encoding="utf-8",
    )
    return metadata_path


def test_a_record_naming_a_group_its_leader_does_not_lead_signals_nothing(
    tmp_path: Path,
) -> None:
    paths = _paths(tmp_path)
    with marked_leader(MARK) as upstream:
        metadata_path = _upstream_record(
            paths, upstream.pid, broker_pid=finished_pid(), process_group_id=NEVER_ISSUED
        )

        assert RuntimeReaper(paths).reap() == ReapReport()
        assert metadata_path.exists()
        assert upstream.poll() is None


def test_a_record_from_another_boot_is_removed_and_signals_nothing(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    with marked_leader(MARK) as upstream:
        metadata_path = _upstream_record(
            paths, upstream.pid, broker_pid=finished_pid(), boot_id="another-boot"
        )

        assert RuntimeReaper(paths).reap() == ReapReport(stale_pidfiles=("upstream",))
        assert not metadata_path.exists()
        assert upstream.poll() is None


def test_a_group_left_unproven_does_not_stop_the_records_after_it(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    with marked_leader(MARK) as upstream:
        _upstream_record(
            paths, upstream.pid, broker_pid=finished_pid(), marker="a-mark-nobody-shows"
        )
        later = _stale_record(paths, "zzz-later")

        report = RuntimeReaper(paths).reap()

        assert report == ReapReport(stale_pidfiles=("zzz-later",), unproven_orphans=("upstream",))
        assert not later.exists()
        assert upstream.poll() is None


def test_a_record_gone_before_its_read_does_not_stop_the_records_after_it(
    tmp_path: Path,
) -> None:
    paths = _paths(tmp_path)
    # Listed but not there to read, as when another reaper removes it in between.
    gone = paths.upstream_pid_dir / "aaa-gone.json"
    gone.symlink_to(tmp_path / "removed.json")
    later = _stale_record(paths, "zzz-later")

    report = RuntimeReaper(paths).reap()

    assert report == ReapReport(stale_pidfiles=("zzz-later",))
    assert not later.exists()
    assert gone.is_symlink()


def test_a_killed_group_does_not_stop_the_records_after_it(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    with marked_leader(MARK) as upstream:
        _upstream_record(paths, upstream.pid, broker_pid=finished_pid())
        later = _stale_record(paths, "zzz-later")

        report = RuntimeReaper(paths).reap()

        assert report == ReapReport(stale_pidfiles=("zzz-later",), killed_orphans=("upstream",))
        assert upstream.wait(timeout=5) == -9
        assert not later.exists()


# A leader, and a member of its session that has taken a process group of its own.
_LEADER_WITH_STRAY = """
import os, subprocess, sys, time
quiet = subprocess.DEVNULL
stray = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'],
                         preexec_fn=os.setpgrp, stdin=quiet, stdout=quiet, stderr=quiet)
print(stray.pid, flush=True)
time.sleep(30)
"""


def _stays_running(group_leader: int, seconds: float) -> bool:
    """False as soon as the leader of its own group is no longer live."""
    deadline = time.monotonic() + seconds
    while group_leader in (live_members(group_leader) or ()):
        if time.monotonic() >= deadline:
            return True
        time.sleep(0.02)
    return False


@contextmanager
def _leader_with_stray() -> Iterator[tuple[subprocess.Popen[bytes], int]]:
    leader = subprocess.Popen(
        [sys.executable, "-c", _LEADER_WITH_STRAY],
        stdout=subprocess.PIPE,
        start_new_session=True,
        env=_marked_env(),
    )
    stdout = leader.stdout
    assert stdout is not None
    stray = 0
    try:
        stray = int(stdout.readline())
        yield leader, stray
    finally:
        if stray and _stays_running(stray, 0):
            os.kill(stray, signal.SIGKILL)
        leader.kill()
        leader.wait(timeout=5)
        stdout.close()


def _marked_env() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key != MARKER_VARIABLE}
    return {**env, MARKER_VARIABLE: MARK}


def test_a_stray_whose_mark_was_not_read_survives_the_group_kill() -> None:
    with _leader_with_stray() as (leader, stray):
        assert runtime_reaper._kill_members((leader.pid,), MARK) is True

        assert leader.wait(timeout=5) == -9
        assert _stays_running(stray, 0.5)


def test_a_stray_whose_mark_was_read_dies_with_the_group() -> None:
    with _leader_with_stray() as (leader, stray):
        assert runtime_reaper._kill_members((leader.pid, stray), MARK) is True

        assert leader.wait(timeout=5) == -9
        assert not _stays_running(stray, 5)


_LEADER_WITH_A_LATE_MEMBER = """
import os, subprocess, sys, time
env = {key: value for key, value in os.environ.items() if key != sys.argv[1]}
quiet = subprocess.DEVNULL
late = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'],
                        env=env, stdin=quiet, stdout=quiet, stderr=quiet)
print(late.pid, flush=True)
time.sleep(30)
"""


def test_a_member_that_joined_after_the_proof_is_not_signaled() -> None:
    # The late member is in the leader's own group and carries no mark: a group
    # signal would reach it unchecked, so only the proven members are signaled.
    leader = subprocess.Popen(
        [sys.executable, "-c", _LEADER_WITH_A_LATE_MEMBER, MARKER_VARIABLE],
        stdout=subprocess.PIPE,
        start_new_session=True,
        env=_marked_env(),
    )
    assert leader.stdout is not None
    late = 0
    try:
        late = int(leader.stdout.readline())
        assert os.getpgid(late) == leader.pid

        assert runtime_reaper._kill_members((leader.pid,), MARK) is True

        assert leader.wait(timeout=5) == -9
        assert late in (live_members(leader.pid) or ())
        time.sleep(0.2)
        assert late in (live_members(leader.pid) or ())
    finally:
        if late:
            with suppress(ProcessLookupError):
                os.kill(late, signal.SIGKILL)
        leader.kill()
        leader.wait(timeout=5)
        leader.stdout.close()


def test_a_proven_number_that_no_longer_shows_the_mark_is_not_signaled() -> None:
    # Between the proof and the signal the number came to name another process.
    with running_leader() as stranger:
        assert runtime_reaper._kill_members((stranger.pid,), MARK) is False

        time.sleep(0.2)
        assert stranger.poll() is None
        assert stranger.pid in (live_members(stranger.pid) or ())


def test_a_proven_member_that_has_already_exited_is_counted_as_ended() -> None:
    with marked_leader(MARK) as upstream:
        assert runtime_reaper._kill_members((finished_pid(), upstream.pid), MARK) is True

        assert upstream.wait(timeout=5) == -9


def test_a_group_whose_kill_was_not_finished_keeps_its_record(tmp_path: Path) -> None:
    # A member that could not be signaled is still running: its record stays,
    # set aside like an unproven group's, so the next reap can finish the job.
    paths = _paths(tmp_path)
    asked: list[tuple[tuple[int, ...], str]] = []

    def refuse(members: tuple[int, ...], marker: str) -> bool:
        asked.append((members, marker))
        return False

    with marked_leader(MARK) as upstream:
        metadata_path = _upstream_record(paths, upstream.pid, broker_pid=finished_pid())
        later = _stale_record(paths, "zzz-later")

        report = RuntimeReaper(paths, kill_members=refuse).reap()

        assert report == ReapReport(stale_pidfiles=("zzz-later",), unproven_orphans=("upstream",))
        assert not later.exists()
        assert asked == [((upstream.pid,), MARK)]
        assert not metadata_path.exists()
        assert list(paths.upstream_pid_dir.glob(f"upstream.unproven-{upstream.pid}.json"))
        assert upstream.poll() is None


def _scripted(*listings: tuple[int, ...] | None):
    """A prover that answers each later listing in turn, then the last one forever."""
    answers = list(listings)

    def prove(process_group_id: int, marker: str) -> tuple[int, ...] | None:
        assert marker == MARK
        return answers.pop(0) if len(answers) > 1 else answers[0]

    return prove


def _born_once(pid: int) -> str:
    return f"start-{pid}"


def test_a_member_whose_number_was_reissued_during_the_kill_is_signaled_again() -> None:
    # 2 died and was collected, and a child forked meanwhile took its number.
    signaled: list[tuple[int, ...]] = []
    starts = {1: ["a"], 2: ["b", "c"]}

    def kill(members: tuple[int, ...], marker: str) -> bool:
        signaled.append(members)
        return True

    def identity(pid: int) -> str:
        seen = starts[pid]
        return seen.pop(0) if len(seen) > 1 else seen[0]

    ended = runtime_reaper._end_proven_group(
        7, (1, 2), MARK, kill=kill, prove=_scripted((1, 2), ()), identity=identity
    )

    assert ended is True
    assert signaled == [(1, 2), (2,)]
    assert starts == {1: ["a"], 2: ["c"]}


@pytest.mark.parametrize(
    ("listings", "expected", "signals"),
    [
        (((1,), (1,), (1,)), False, 3),
        (((),), True, 1),
    ],
    ids=["still-listed", "gone"],
)
def test_a_member_whose_start_time_cannot_be_read_is_never_counted_as_signaled(
    listings: tuple[tuple[int, ...], ...], expected: bool, signals: int
) -> None:
    signaled: list[tuple[int, ...]] = []

    def kill(members: tuple[int, ...], marker: str) -> bool:
        signaled.append(members)
        return True

    ended = runtime_reaper._end_proven_group(
        7, (1,), MARK, kill=kill, prove=_scripted(*listings), identity=lambda pid: None
    )

    assert ended is expected
    assert signaled == [(1,)] * signals


def test_a_last_listing_of_members_already_signaled_ends_the_group() -> None:
    signaled: list[tuple[int, ...]] = []

    def kill(members: tuple[int, ...], marker: str) -> bool:
        signaled.append(members)
        return True

    # Each round meets one new member; the last listing shows only one signaled.
    ended = runtime_reaper._end_proven_group(
        7,
        (1,),
        MARK,
        kill=kill,
        prove=_scripted((2,), (3,), (3,)),
        identity=lambda pid: f"start-{pid}",
    )

    assert ended is True
    assert signaled == [(1,), (2,), (3,)]


def test_a_member_forked_during_the_kill_is_proven_and_signaled_too() -> None:
    signaled: list[tuple[int, ...]] = []

    def kill(members: tuple[int, ...], marker: str) -> bool:
        signaled.append(members)
        return True

    # The first two are still dying when listed again; 3 forked meanwhile.
    ended = runtime_reaper._end_proven_group(
        7, (1, 2), MARK, kill=kill, prove=_scripted((1, 2, 3), (3,), ()), identity=_born_once
    )

    assert ended is True
    assert signaled == [(1, 2), (3,)]


@pytest.mark.parametrize(
    ("kill_answers", "listings", "signaled_rounds"),
    [
        # A group that keeps forking new members outlasts the rounds.
        ([True, True, True], [(2,), (3,), (4,)], 3),
        # A late member that cannot be proven.
        ([True], [None], 1),
        # A member the kill could not finish.
        ([False], [()], 1),
    ],
    ids=["keeps-forking", "late-member-unproven", "kill-unfinished"],
)
def test_a_group_not_proven_empty_after_its_kill_keeps_its_record(
    kill_answers: list[bool],
    listings: list[tuple[int, ...] | None],
    signaled_rounds: int,
) -> None:
    signaled: list[tuple[int, ...]] = []

    def kill(members: tuple[int, ...], marker: str) -> bool:
        signaled.append(members)
        return kill_answers[len(signaled) - 1]

    ended = runtime_reaper._end_proven_group(
        7, (1,), MARK, kill=kill, prove=_scripted(*listings), identity=_born_once
    )

    assert ended is False
    assert len(signaled) == signaled_rounds
    assert signaled[0] == (1,)


# Leads a group, and forks a marked child of the same group on SIGUSR1.
_FORKS_ON_REQUEST = """
import signal, subprocess, sys, time
children = []
signal.signal(signal.SIGUSR1, lambda *_: children.append(
    subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])))
print('running', flush=True)
time.sleep(60)
"""


def test_a_marked_child_forked_between_the_proof_and_the_kill_is_not_left_behind(
    tmp_path: Path,
) -> None:
    paths = _paths(tmp_path)
    env = {key: value for key, value in os.environ.items() if key != MARKER_VARIABLE}
    env[MARKER_VARIABLE] = MARK
    leader = subprocess.Popen(
        [sys.executable, "-c", _FORKS_ON_REQUEST],
        env=env,
        start_new_session=True,
        stdout=subprocess.PIPE,
    )
    late: list[int] = []
    signaled: list[tuple[int, ...]] = []

    def fork_then_kill(members: tuple[int, ...], marker: str) -> bool:
        signaled.append(members)
        if len(signaled) == 1:
            os.kill(leader.pid, signal.SIGUSR1)
            deadline = time.monotonic() + 10
            while len(live_members(leader.pid) or ()) < 2:
                assert time.monotonic() < deadline, "the leader did not fork"
                time.sleep(0.01)
            late.extend(set(live_members(leader.pid) or ()) - {leader.pid})
        return runtime_reaper._kill_members(members, marker)

    try:
        assert leader.stdout is not None
        assert leader.stdout.readline() == b"running\n"
        metadata_path = _upstream_record(paths, leader.pid, broker_pid=finished_pid())

        report = RuntimeReaper(paths, kill_members=fork_then_kill).reap()

        assert report == ReapReport(killed_orphans=("upstream",))
        assert signaled == [(leader.pid,), tuple(late)]
        assert len(late) == 1
        assert wait_for_exit(leader, 5)
        assert not metadata_path.exists()
        deadline = time.monotonic() + 5
        while live_members(leader.pid):
            assert time.monotonic() < deadline, "the late child outlived the reap"
            time.sleep(0.01)
    finally:
        for pid in late:
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        with suppress(ProcessLookupError):
            leader.kill()
        leader.wait(timeout=5)
        assert leader.stdout is not None
        leader.stdout.close()


def test_reaper_skips_stale_socket_recorded_outside_runtime_and_leaves_decoy_alone(
    tmp_path: Path,
) -> None:
    """A socket record naming a path outside runtime/sockets must not unlink a
    same-named file inside runtime/sockets or the external file itself."""
    paths = _paths(tmp_path)
    external_socket = tmp_path / "outside" / "broker.sock"
    external_socket.parent.mkdir(parents=True)
    external_socket.write_text("not ours to remove", encoding="utf-8")
    decoy = paths.sockets_dir / "broker.sock"
    decoy.write_text("decoy", encoding="utf-8")
    metadata_path = write_socket_metadata(
        paths,
        socket_name="broker.sock",
        socket_path=external_socket,
        pid=NEVER_ISSUED + 555,
        broker_pid=NEVER_ISSUED + 555,
    )

    report = RuntimeReaper(paths).reap()

    assert report == ReapReport(skipped_sockets=("broker.sock",))
    assert external_socket.read_text(encoding="utf-8") == "not ours to remove"
    assert decoy.read_text(encoding="utf-8") == "decoy"
    assert not metadata_path.exists()


def test_reaper_skipped_socket_cleanup_tolerates_concurrent_metadata_unlink(
    tmp_path: Path,
) -> None:
    paths = _paths(tmp_path)
    external_socket = tmp_path / "outside" / "broker.sock"
    external_socket.parent.mkdir(parents=True)
    external_socket.write_text("not ours to remove", encoding="utf-8")
    metadata_path = write_socket_metadata(
        paths,
        socket_name="broker.sock",
        socket_path=external_socket,
        pid=NEVER_ISSUED + 558,
        broker_pid=NEVER_ISSUED + 558,
    )

    report = RuntimeReaper(paths, read_metadata=_read_then_remove(metadata_path)).reap()

    assert report == ReapReport(skipped_sockets=("broker.sock",))
    assert external_socket.read_text(encoding="utf-8") == "not ours to remove"
    assert not metadata_path.exists()


def test_reaper_skipped_socket_does_not_block_later_stale_socket(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    external_socket = tmp_path / "outside" / "aaa-outside.sock"
    external_socket.parent.mkdir(parents=True)
    external_socket.write_text("not ours to remove", encoding="utf-8")
    skipped_metadata = write_socket_metadata(
        paths,
        socket_name="aaa-outside.sock",
        socket_path=external_socket,
        pid=NEVER_ISSUED + 559,
        broker_pid=NEVER_ISSUED + 559,
    )
    stale_metadata = _socket_record(paths, "zzz-stale.sock", NEVER_ISSUED + 560)

    report = RuntimeReaper(paths).reap()

    assert report == ReapReport(
        stale_sockets=("zzz-stale.sock",),
        skipped_sockets=("aaa-outside.sock",),
    )
    assert external_socket.read_text(encoding="utf-8") == "not ours to remove"
    assert not skipped_metadata.exists()
    assert not (paths.sockets_dir / "zzz-stale.sock").exists()
    assert not stale_metadata.exists()


def test_reaper_reports_unreadable_records_and_continues(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    torn = paths.upstream_pid_dir / "aaa-torn.json"
    torn.write_text("{not json", encoding="utf-8")
    folder_record = paths.socket_owner_dir / "bbb-folder.json"
    folder_record.mkdir()
    later = _stale_record(paths, "zzz-later")

    report = RuntimeReaper(paths).reap()

    assert report == ReapReport(
        stale_pidfiles=("zzz-later",),
        unreadable_records=("aaa-torn.json", "bbb-folder.json"),
    )
    assert torn.exists()
    assert folder_record.is_dir()
    assert not later.exists()


def test_set_aside_keeps_already_set_aside_record_name_unchanged(tmp_path: Path) -> None:
    record = tmp_path / "upstream.unproven-42.json"
    record.write_text("{}", encoding="utf-8")

    runtime_reaper._set_aside(record, 42)

    assert record.exists()
    assert [path.name for path in tmp_path.iterdir()] == ["upstream.unproven-42.json"]


def test_reaper_unlinks_only_recorded_socket_path_inside_runtime(tmp_path: Path) -> None:
    """When socket_path is recorded inside runtime/sockets, the reaper unlinks
    that recorded file and leaves any unrelated basename alone."""
    paths = _paths(tmp_path)
    recorded_socket = paths.sockets_dir / "actual.sock"
    recorded_socket.touch()
    unrelated_socket = paths.sockets_dir / "broker.sock"
    unrelated_socket.write_text("keep", encoding="utf-8")
    metadata_path = write_socket_metadata(
        paths,
        socket_name="broker.sock",
        socket_path=recorded_socket,
        pid=NEVER_ISSUED + 556,
        broker_pid=NEVER_ISSUED + 556,
    )

    report = RuntimeReaper(paths).reap()

    assert report == ReapReport(stale_sockets=("broker.sock",))
    assert not recorded_socket.exists()
    assert unrelated_socket.read_text(encoding="utf-8") == "keep"
    assert not metadata_path.exists()


@pytest.mark.parametrize("recorded_value", [None, ""], ids=["missing-key", "empty-string"])
def test_reaper_falls_back_to_runtime_sockets_dir_for_legacy_socket_record(
    tmp_path: Path, recorded_value: str | None
) -> None:
    paths = _paths(tmp_path)
    legacy_socket = paths.sockets_dir / "legacy.sock"
    legacy_socket.touch()
    payload: dict[str, object] = {
        "owner": "mcp-broker",
        "socket_name": "legacy.sock",
        "pid": NEVER_ISSUED + 557,
        "broker_pid": NEVER_ISSUED + 557,
    }
    if recorded_value is not None:
        payload["socket_path"] = recorded_value
    metadata_path = paths.socket_owner_dir / "legacy.sock.json"
    metadata_path.write_text(json.dumps(payload), encoding="utf-8")

    report = RuntimeReaper(paths).reap()

    assert report == ReapReport(stale_sockets=("legacy.sock",))
    assert not legacy_socket.exists()
    assert not metadata_path.exists()


@contextmanager
def _no_descriptors_after_reading(target: Path) -> Iterator[runtime_reaper.MetadataReader]:
    """The real reader, and no new descriptor from the target's read to the next.

    Without one neither ps can be started nor a file under /proc opened, so the
    kernel refuses every way to read a start time. The process keeps running.
    """
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)

    def read(metadata_path: Path) -> dict[str, object]:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
        payload = runtime_reaper._read_metadata(metadata_path)
        if metadata_path == target:
            resource.setrlimit(resource.RLIMIT_NOFILE, (0, hard))
        return payload

    try:
        yield read
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


def test_reaper_does_not_signal_live_group_when_leader_start_time_is_unreadable(
    tmp_path: Path,
) -> None:
    """A live leader whose start time cannot be read cannot be distinguished
    from a recycled pid, so its group is not signaled and its record stays."""
    paths = _paths(tmp_path)
    with marked_leader(MARK) as upstream:
        metadata_path = _upstream_record(paths, upstream.pid, broker_pid=finished_pid())
        # Its read ends the shortage, so the rest of the reap runs as usual.
        later = _stale_record(paths, "zzz-later")

        with _no_descriptors_after_reading(metadata_path) as read:
            report = RuntimeReaper(paths, read_metadata=read).reap()

        assert report == ReapReport(stale_pidfiles=("zzz-later",))
        assert not later.exists()
        assert metadata_path.exists()
        assert upstream.poll() is None

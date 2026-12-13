"""What the broker reads from ps, on whichever ps the machine has."""

from __future__ import annotations

import errno
import os
import select
import shutil
import signal
import subprocess
import sys
import threading
import time
from functools import partial
from pathlib import Path
from typing import Callable

import pytest
from tests.support import signal_guard
from tests.support.upstream_processes import finished_pid, running_leader

from mcp_broker import process_table, runtime_reaper


pytestmark = [pytest.mark.unit, pytest.mark.error_simulation]

SOURCE_ROOT = Path(__file__).resolve().parents[2] / "src"


def _python_under(code: str, *args: str, **settings: str) -> str:
    """Run code in a real interpreter that has these environment settings."""
    env = {**os.environ, **settings, "PYTHONPATH": signal_guard.child_pythonpath(SOURCE_ROOT)}
    done = subprocess.run(
        [sys.executable, "-c", code, *args],
        capture_output=True,
        check=True,
        text=True,
        env=env,
    )
    return done.stdout


def _end_session(leader: subprocess.Popen) -> None:
    """Kill all of the session `leader` leads, groups of their own included.

    Call it while the leader is uncollected, so its number is still its own. It
    reads the process list itself, so a broken or mutated `process_table` cannot
    stop the cleanup, and the leader is killed whatever the listing does.
    """
    try:
        listed = subprocess.run(
            ["ps", "-A", "-o", "pid="], capture_output=True, check=True, text=True, timeout=10
        )
        for field in listed.stdout.split():
            pid = int(field)
            try:
                if os.getsid(pid) == leader.pid:
                    os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                continue
    finally:
        leader.kill()
        leader.wait(timeout=5)


def test_ps_runs_under_a_fixed_locale_and_time_zone() -> None:
    code = (
        "import sys\n"
        "from mcp_broker import process_table\n"
        "probe = \"import os; print(os.environ['LC_ALL'], os.environ['TZ'], \"\n"
        "probe += \"os.environ['KEPT_SETTING'])\"\n"
        "print(process_table.run_ps([sys.executable, '-c', probe]).stdout, end='')\n"
    )

    out = _python_under(code, LC_ALL="C.UTF-8", TZ="Asia/Kolkata", KEPT_SETTING="yes")

    assert out == "C UTC0 yes\n"
    # The same promise from this interpreter, whatever settings it started with.
    probe = "import os; print(os.environ['LC_ALL'], os.environ['TZ'])"
    here = process_table.run_ps([sys.executable, "-c", probe])
    assert here.stdout == "C UTC0\n"


def test_a_command_that_fails_is_returned_to_the_caller_not_raised() -> None:
    done = process_table.run_ps([sys.executable, "-c", "raise SystemExit(3)"])

    assert done.returncode == 3


def test_live_members_holds_ps_to_the_time_it_was_given(tmp_path: Path) -> None:
    # A ps that answers, empty, after four seconds: a listing given less
    # stops waiting for it and says the group could not be listed.
    ps = tmp_path / "ps"
    ps.write_text("#!/bin/sh\nexec sleep 4\n", encoding="utf-8")
    ps.chmod(0o755)
    original_path = os.environ["PATH"]
    os.environ["PATH"] = os.pathsep.join([str(tmp_path), original_path])
    try:
        started = time.monotonic()
        assert process_table.live_members(os.getpid(), 0.3) is None
        assert time.monotonic() - started < 3
    finally:
        os.environ["PATH"] = original_path


def test_group_rows_returns_none_when_ps_times_out(tmp_path: Path) -> None:
    ps = tmp_path / "ps"
    ps.write_text("#!/bin/sh\nexec sleep 30\n", encoding="utf-8")
    ps.chmod(0o755)
    original_path = os.environ["PATH"]
    os.environ["PATH"] = os.pathsep.join([str(tmp_path), original_path])
    try:
        started = time.monotonic()
        assert process_table.group_rows(os.getpid(), timeout=0.3) is None
        assert 0.3 <= time.monotonic() - started < 3
    finally:
        os.environ["PATH"] = original_path


def test_the_brokers_own_session_is_never_listed_even_with_a_group_apart() -> None:
    # A session leader of its own, so no other process shares its session id.
    code = (
        "import os, subprocess, sys\n"
        "from mcp_broker import process_table\n"
        "apart = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'],\n"
        "                         preexec_fn=os.setpgrp, stdout=subprocess.DEVNULL)\n"
        "try:\n"
        "    print(process_table.session_strays(os.getsid(0)))\n"
        "finally:\n"
        "    apart.kill()\n"
        "    apart.wait(timeout=5)\n"
    )
    # Called here too: this ties the test to the function when mutants are measured.
    assert process_table.session_strays(os.getsid(0)) == ()
    env = {**os.environ, "PYTHONPATH": signal_guard.child_pythonpath(SOURCE_ROOT)}

    leader = subprocess.Popen(
        [sys.executable, "-c", code],
        stdout=subprocess.PIPE,
        text=True,
        env=env,
        start_new_session=True,
    )
    try:
        out, _ = leader.communicate(timeout=20)
    finally:
        if leader.returncode is None:
            _end_session(leader)

    assert leader.returncode == 0
    assert out == "()\n"


@pytest.mark.parametrize(
    "ask, answer",
    [
        pytest.param(process_table.child_exited, lambda _: False, id="exited"),
        pytest.param(
            partial(process_table.wait_for_exit, timeout_seconds=0.05),
            lambda _: False,
            id="wait-for-exit",
        ),
        pytest.param(
            lambda child: process_table.wait_for_empty_group(child.pid, 0.05),
            lambda pid: (pid,),
            id="wait-for-empty-group",
        ),
    ],
)
def test_asking_about_a_running_child_answers_without_waiting_for_it_to_end(
    ask: Callable[[subprocess.Popen[bytes]], object],
    answer: Callable[[int], object],
) -> None:
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True
    )
    answers: list[object] = []
    # Daemon: an answer that never comes must fail the test, not hang the run.
    asking = threading.Thread(target=lambda: answers.append(ask(child)), daemon=True)
    try:
        asking.start()
        asking.join(timeout=2)

        assert answers == [answer(child.pid)]
        assert child.returncode is None
    finally:
        child.kill()
        asking.join(timeout=2)
        child.wait(timeout=5)


def test_a_worker_whose_group_leader_has_gone_is_still_a_member(tmp_path: Path) -> None:
    marker = tmp_path / "worker.pid"
    # The helper takes a group of its own, starts a worker in it and exits.
    helper = (
        "import subprocess, sys\n"
        "worker = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        "print(worker.pid, flush=True)\n"
        "import os; os._exit(0)\n"
    )
    script = (
        "import os, subprocess, sys, time\n"
        "helper = subprocess.Popen([sys.executable, '-c', sys.argv[2]],\n"
        "                          preexec_fn=os.setpgrp, stdout=subprocess.PIPE)\n"
        "worker = helper.stdout.readline().decode()\n"
        "helper.wait(timeout=5)\n"
        "open(sys.argv[1] + '.next', 'w').write(worker)\n"
        "os.replace(sys.argv[1] + '.next', sys.argv[1])\n"
        "time.sleep(30)\n"
    )
    leader = subprocess.Popen(
        [sys.executable, "-c", script, str(marker), helper], start_new_session=True
    )
    try:
        deadline = time.monotonic() + 5
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        worker_pid = int(marker.read_text())
        assert os.getpgid(worker_pid) not in (leader.pid, worker_pid)

        assert sorted(process_table.group_members(leader.pid)) == sorted(
            (leader.pid, worker_pid)
        )
    finally:
        _end_session(leader)


def test_start_time_reads_the_same_in_every_time_zone() -> None:
    code = (
        "import sys\n"
        "from mcp_broker import runtime_reaper\n"
        "print(runtime_reaper._darwin_start_time(int(sys.argv[1])))\n"
    )
    pid = str(os.getpid())

    new_york = _python_under(code, pid, TZ="America/New_York")
    kolkata = _python_under(code, pid, TZ="Asia/Kolkata")

    assert new_york.startswith("utc:")
    assert kolkata == new_york


def test_a_start_time_recorded_before_the_fixed_zone_is_not_a_mismatch() -> None:
    reader = runtime_reaper._darwin_start_time

    assert runtime_reaper._pid_still_owns_metadata(
        os.getpid(), "Fri Sep 18 10:25:52 2026", reader=reader
    )
    assert not runtime_reaper._pid_still_owns_metadata(
        os.getpid(), "utc:Fri Sep 18 10:25:52 2026", reader=reader
    )


def test_only_an_exact_start_time_match_justifies_a_kill(tmp_path: Path) -> None:
    holder = os.getpid()
    recorded = runtime_reaper.process_start_time(holder)
    assert recorded is not None
    # The real Linux reader over an empty process tree learns nothing about anyone.
    unreadable = partial(runtime_reaper._linux_start_time, proc_root=tmp_path)

    assert runtime_reaper._pid_was_recycled(holder, recorded, reader=unreadable)
    assert runtime_reaper._pid_was_recycled(holder, f"{recorded}0")
    assert not runtime_reaper._pid_was_recycled(holder, recorded)
    # A record with no identity proves nothing about the number's holder.
    assert runtime_reaper._pid_was_recycled(holder, None)


_STOP_CHECKS = pytest.mark.parametrize(
    "code",
    [
        "import sys\n"
        "from mcp_broker import process_table\n"
        "print(process_table.group_members(int(sys.argv[2])))\n",
        "import sys\n"
        "from mcp_broker import upstream_stdio\n"
        "print(upstream_stdio._wait_for_process_group_stop(int(sys.argv[2])))\n",
        "import pathlib, sys\n"
        "from mcp_broker.config import UpstreamConfig\n"
        "from mcp_broker.upstream_process import UpstreamProcessSupervisor\n"
        "supervisor = UpstreamProcessSupervisor(\n"
        "    upstream=UpstreamConfig(name='x', command='x'),\n"
        "    runtime_state_dir=pathlib.Path(sys.argv[1]),\n"
        ")\n"
        "try:\n"
        "    supervisor._verify_process_group_stopped(int(sys.argv[2]), verify_seconds=0)\n"
        "except RuntimeError as exc:\n"
        "    print((int(str(exc).rsplit(' ', 1)[1]),))\n"
        "else:\n"
        "    print(())\n",
    ],
    ids=["listing", "stdio", "supervisor"],
)


def _check_with_a_broken_ps(tmp_path: Path, code: str, group: int) -> str:
    false_binary = shutil.which("false")
    assert false_binary is not None
    # The only `ps` on this PATH is the system's `false`, under that name.
    (tmp_path / "ps").symlink_to(false_binary)
    return _python_under(code, str(tmp_path / "state"), str(group), PATH=str(tmp_path))


@_STOP_CHECKS
def test_a_stop_check_with_a_broken_ps_still_reports_a_living_group(
    tmp_path: Path,
    code: str,
) -> None:
    leader = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        out = _check_with_a_broken_ps(tmp_path, code, leader.pid)
    finally:
        leader.kill()
        leader.wait(timeout=10)

    assert out == f"({leader.pid},)\n"


@_STOP_CHECKS
def test_a_stop_check_with_a_broken_ps_reports_nothing_for_a_group_that_is_gone(
    tmp_path: Path,
    code: str,
) -> None:
    # Hunts: every stop on a host without ps leaving one more orphan record.
    leader = subprocess.Popen(["sleep", "30"], start_new_session=True)
    leader.kill()
    leader.wait(timeout=10)

    out = _check_with_a_broken_ps(tmp_path, code, leader.pid)

    assert out == "()\n"


needs_kqueue = pytest.mark.skipif(not hasattr(select, "kqueue"), reason="needs kqueue")


@needs_kqueue
def test_a_watch_the_kernel_refuses_is_not_an_exit() -> None:
    # macOS refuses to track forks this way, with an error that is not "no such process".
    assert process_table._kqueue_exited(os.getpid(), select.KQ_NOTE_TRACK) is False


@needs_kqueue
def test_a_broker_out_of_descriptors_does_not_read_a_child_as_exited() -> None:
    code = (
        "import os, resource\n"
        "from mcp_broker import process_table\n"
        "_, hard = resource.getrlimit(resource.RLIMIT_NOFILE)\n"
        "resource.setrlimit(resource.RLIMIT_NOFILE, (0, hard))\n"
        "print(process_table._kqueue_exited(os.getpid()))\n"
    )

    assert _python_under(code) == "False\n"


@pytest.mark.parametrize(
    "on_term, escalations",
    [("signal.SIG_DFL", 0), ("signal.SIG_IGN", 1)],
    ids=["ends-on-sigterm", "ignores-sigterm"],
)
def test_stopping_a_child_escalates_only_when_sigterm_did_not_end_it(
    on_term: str, escalations: int
) -> None:
    code = (
        "import signal, time\n"
        f"signal.signal(signal.SIGTERM, {on_term})\n"
        "print('ready', flush=True)\n"
        "time.sleep(30)\n"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", code], stdout=subprocess.PIPE, start_new_session=True
    )
    escalated: list[int | None] = []
    try:
        assert child.stdout is not None
        assert child.stdout.readline() == b"ready\n"

        assert process_table.stop_running_child(
            child,
            term_wait_seconds=1,
            kill_wait_seconds=5,
            on_escalate=lambda: escalated.append(child.returncode),
        )

        assert escalated == [None] * escalations
        # Exited but not collected: the number is still the child's to signal.
        assert child.returncode is None
        process_table.collect_exited_child(child, 5)
        assert child.returncode in (-15, -9)
    finally:
        child.kill()
        child.wait(timeout=5)
        assert child.stdout is not None
        child.stdout.close()


def test_a_descendant_that_left_the_group_but_not_the_session_is_still_a_member(
    tmp_path: Path,
) -> None:
    marker = tmp_path / "child.pid"
    script = (
        "import os, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'],\n"
        "                         preexec_fn=os.setpgrp)\n"
        "open(sys.argv[1] + '.next', 'w').write(str(child.pid))\n"
        "os.replace(sys.argv[1] + '.next', sys.argv[1])\n"
        "time.sleep(30)\n"
    )
    # The shape the broker spawns upstreams with.
    leader = subprocess.Popen(
        [sys.executable, "-c", script, str(marker)], start_new_session=True
    )
    try:
        deadline = time.monotonic() + 5
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        child_pid = int(marker.read_text())
        assert os.getpgid(child_pid) != leader.pid

        assert sorted(process_table.group_members(leader.pid)) == sorted(
            (leader.pid, child_pid)
        )
    finally:
        _end_session(leader)


def test_a_member_is_signaled_only_through_a_handle_taken_before_its_proof() -> None:
    steps: list[str] = []

    def open_handle(pid: int) -> process_table.ProcessHandle:
        steps.append("held")
        return process_table.open_process_handle(pid)

    def proven() -> bool:
        steps.append("read")
        return True

    with running_leader() as member:
        sent = process_table.signal_if_proven(
            member.pid, signal.SIGKILL, proven, open_handle=open_handle
        )

        assert sent is True
        assert steps == ["held", "read"]
        assert member.wait(timeout=5) == -9


def test_a_member_whose_proof_refuses_or_never_settles_is_not_signaled() -> None:
    with running_leader() as member:
        refused = process_table.signal_if_proven(member.pid, signal.SIGKILL, lambda: False)
        answers = iter([None, None, None])
        unsettled = process_table.signal_if_proven(
            member.pid, signal.SIGKILL, lambda: next(answers, None), wait_seconds=0.03
        )

        assert refused is False
        assert unsettled is False
        assert member.poll() is None


def test_a_member_in_flux_is_asked_again_and_one_that_has_gone_counts_as_ended() -> None:
    with running_leader() as member:
        answers = iter([None, None, True])
        sent = process_table.signal_if_proven(
            member.pid, signal.SIGKILL, lambda: next(answers), wait_seconds=5
        )
        assert sent is True
        assert member.wait(timeout=5) == -9

    gone = finished_pid()
    calls: list[int] = []
    ended = process_table.signal_if_proven(
        gone, signal.SIGKILL, lambda: calls.append(1) or None, wait_seconds=5
    )
    assert ended is True
    assert calls == []


def _no_pidfd(pid: int) -> int:
    raise OSError(errno.ENOSYS, os.strerror(errno.ENOSYS))


@pytest.mark.parametrize("pidfd_open", [None, _no_pidfd], ids=["macos", "old-kernel"])
def test_without_a_pidfd_an_exited_number_is_gone_before_its_proof_is_read(
    pidfd_open: Callable[[int], int] | None,
) -> None:
    gone = process_table.open_process_handle(finished_pid(), pidfd_open=pidfd_open)
    assert gone.gone is True
    assert gone.descriptor is None

    with running_leader() as member:
        held = process_table.open_process_handle(member.pid, pidfd_open=pidfd_open)
        assert held.gone is False
        assert held.descriptor is None
        assert held.send(signal.SIGKILL) is True
        assert member.wait(timeout=5) == -9


def _exited_uncollected_child() -> subprocess.Popen[bytes]:
    """A child of this test that has exited and is not collected: a zombie."""
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    assert process_table.wait_for_exit(child, 10), "the child did not exit"
    return child


_OPENERS = pytest.mark.parametrize(
    "pidfd_open",
    [
        pytest.param(
            getattr(os, "pidfd_open", None),
            id="pidfd",
            marks=pytest.mark.skipif(not hasattr(os, "pidfd_open"), reason="Linux pidfd"),
        ),
        pytest.param(None, id="number"),
    ],
)


@_OPENERS
def test_an_exited_member_not_yet_collected_counts_as_ended(
    pidfd_open: Callable[[int], int] | None,
) -> None:
    # Its environment reads empty, so the proof never settles: only its exit can.
    opener = partial(process_table.open_process_handle, pidfd_open=pidfd_open)
    with running_leader() as live:
        held = opener(live.pid)
        try:
            assert held.has_ended() is False
        finally:
            held.close()
    zombie = _exited_uncollected_child()
    try:
        asked: list[int] = []
        held = opener(zombie.pid)
        try:
            assert held.has_ended() is True
        finally:
            held.close()

        answer = process_table.signal_if_proven(
            zombie.pid,
            signal.SIGKILL,
            lambda: asked.append(1),
            open_handle=opener,
            wait_seconds=5.0,
        )

        assert answer is True
        assert len(asked) <= 1
        assert zombie.poll() == 0
    finally:
        zombie.wait(timeout=5)


def _refused(code: int) -> Callable[[int], int]:
    def pidfd_open(pid: int) -> int:
        raise OSError(code, os.strerror(code))

    return pidfd_open


@pytest.mark.parametrize(
    "code", [errno.EMFILE, errno.ENFILE, errno.EPERM], ids=["EMFILE", "ENFILE", "EPERM"]
)
def test_a_pidfd_refused_for_want_of_room_is_not_replaced_by_a_signal_by_number(
    code: int,
) -> None:
    # Only a kernel without pidfd falls back to the number; anything else would
    # reopen the reuse window behind the caller's back.
    with running_leader() as member:
        asked: list[int] = []
        opener = partial(process_table.open_process_handle, pidfd_open=_refused(code))
        with pytest.raises(OSError):
            opener(member.pid)

        answer = process_table.signal_if_proven(
            member.pid, signal.SIGKILL, lambda: asked.append(1) or True, open_handle=opener
        )

        assert answer is False
        assert asked == []
        assert member.poll() is None


@pytest.mark.parametrize("pid", [0, -1, -400_000_001])
def test_a_number_that_names_a_set_of_processes_is_never_signaled(pid: int) -> None:
    asked: list[int] = []
    with pytest.raises(ValueError):
        process_table.open_process_handle(pid)

    answer = process_table.signal_if_proven(pid, signal.SIGKILL, lambda: asked.append(1) or True)

    assert answer is False
    assert asked == []
    assert signal_guard.take_refusals() == []


def test_a_member_that_exits_while_its_read_is_unsettled_counts_as_ended() -> None:
    with running_leader() as member:
        reads: list[int] = []

        def exits_mid_read() -> None:
            reads.append(member.pid)
            member.kill()
            member.wait(timeout=5)
            return None

        ended = process_table.signal_if_proven(
            member.pid, signal.SIGKILL, exits_mid_read, wait_seconds=5
        )

        assert ended is True
        assert reads == [member.pid]
        assert member.returncode == -9


class _ShortRecordLibrary:
    """proc_pidinfo that fills nothing, setting errno only when told to."""

    def __init__(self, sets_errno: int | None) -> None:
        self.sets_errno = sets_errno
        self.asked: list[int] = []
        self.calls: list[tuple[int, int, int, int, int]] = []

    def proc_pidinfo(self, pid, flavor, arg, record, size) -> int:
        import ctypes

        self.asked.append(pid.value)
        self.calls.append((pid.value, flavor.value, arg.value, ctypes.sizeof(record), size.value))
        if self.sets_errno is not None:
            ctypes.set_errno(self.sets_errno)
        return 0


@pytest.mark.parametrize(
    ("sets_errno", "zombie"),
    [(None, False), (errno.ESRCH, True), (errno.EPERM, False)],
    ids=["stale-errno", "no-such-record", "refused"],
)
def test_only_this_calls_esrch_reads_as_a_zombie_on_darwin(
    sets_errno: int | None, zombie: bool
) -> None:
    import ctypes

    library = _ShortRecordLibrary(sets_errno)
    ctypes.set_errno(errno.ESRCH)

    answer = process_table._darwin_is_zombie(4321, library=lambda: library)

    assert answer is zombie
    assert library.asked == [4321]
    assert ctypes.get_errno() == (sets_errno or 0)


def test_darwin_asks_for_the_short_record_of_that_number_into_room_for_it() -> None:
    # <sys/proc_info.h>: PROC_PIDT_SHORTBSDINFO is 13, its record 64 bytes.
    library = _ShortRecordLibrary(errno.ESRCH)

    assert process_table._darwin_is_zombie(4321, library=lambda: library) is True
    assert library.calls == [(4321, 13, 0, 64, 64)]


def test_the_darwin_library_is_loaded_once_and_keeps_errno() -> None:
    import ctypes

    cache: list[object] = []
    first = process_table._darwin_library(cache)

    assert process_table._darwin_library(cache) is first
    assert cache == [first]
    # Only a library loaded with use_errno shows what its own call set.
    ctypes.set_errno(0)
    assert first.kill(signal_guard._NEVER_ISSUED + 7, 0) == -1
    assert ctypes.get_errno() == errno.ESRCH
    assert process_table._darwin_library() is process_table._darwin_library()


def test_darwin_numbers_are_judged_by_the_darwin_reader() -> None:
    asked: list[int] = []

    def darwin(pid: int) -> bool:
        asked.append(pid)
        return True

    assert process_table._is_zombie(4321, "darwin", darwin=darwin) is True
    assert process_table._is_zombie(os.getpid(), "linux", darwin=darwin) is False
    assert asked == [4321]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")
def test_linux_reads_a_zombie_from_its_state_and_a_missing_number_as_none() -> None:
    zombie = _exited_uncollected_child()
    try:
        assert process_table._is_zombie(zombie.pid, "linux") is True
    finally:
        zombie.wait(timeout=5)
    assert process_table._is_zombie(zombie.pid, "linux") is False
    assert process_table._is_zombie(os.getpid(), "linux") is False
    assert process_table._is_zombie(signal_guard._NEVER_ISSUED + 7, "linux") is False


# A command name may hold ')' and what looks like a state after it: the state
# is read after the last ')', never the first.
_TRICK_NAME = """
import sys
with open("/proc/self/comm", "w") as comm:
    comm.write("x) Z X")
print("named", flush=True)
sys.stdin.read()
"""


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")
def test_a_command_name_holding_a_bracket_and_a_state_is_not_read_as_the_state() -> None:
    child = subprocess.Popen(
        [sys.executable, "-c", _TRICK_NAME],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    )
    try:
        assert child.stdout is not None and child.stdin is not None
        assert child.stdout.readline() == b"named\n"
        with open(f"/proc/{child.pid}/stat", "rb") as record:
            assert record.read().startswith(f"{child.pid} (x) Z X) ".encode())
        assert process_table._is_zombie(child.pid, "linux") is False
        child.stdin.close()
        assert process_table.wait_for_exit(child, 10), "the child did not exit"
        assert process_table._is_zombie(child.pid, "linux") is True
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=5)
        if child.stdout is not None:
            child.stdout.close()


def test_a_handle_names_the_number_it_holds() -> None:
    fresh = process_table.open_process_handle(4321, pidfd_open=lambda _pid: 99)
    assert (fresh.pid, fresh.descriptor, fresh.gone) == (4321, 99, False)

    def gone(_pid: int) -> int:
        raise ProcessLookupError

    left = process_table.open_process_handle(4321, pidfd_open=gone)
    assert (left.pid, left.descriptor, left.gone) == (4321, None, True)
    # 1 is one process, init, not a set.
    assert process_table.open_process_handle(1, pidfd_open=lambda _pid: 99).pid == 1
    with pytest.raises(ValueError, match="names a set of processes"):
        process_table.open_process_handle(0, pidfd_open=lambda _pid: 99)


def test_a_closed_handle_holds_nothing_and_closes_once() -> None:
    reader, writer = os.pipe()
    os.close(writer)
    handle = process_table.ProcessHandle(4321, reader)
    assert handle.descriptor == reader

    handle.close()
    handle.close()

    assert handle.descriptor is None
    with pytest.raises(OSError):
        os.fstat(reader)


@pytest.mark.skipif(not hasattr(os, "pidfd_open"), reason="Linux pidfd")
def test_asking_whether_a_running_process_has_ended_never_waits() -> None:
    # This test's own process: it runs throughout, and holding it spawns nothing,
    # so this is the quickest test to show a wait that never returns.
    held = process_table.open_process_handle(os.getpid())
    answers: list[bool] = []
    try:
        asking = threading.Thread(target=lambda: answers.append(held.has_ended()), daemon=True)
        asking.start()
        asking.join(timeout=2)
        assert answers == [False]
        started = time.monotonic()
        for _ in range(1000):
            assert held.has_ended() is False
        assert time.monotonic() - started < 0.5
    finally:
        held.close()


class _UnendingHandle(process_table.ProcessHandle):
    """A hold on a process that never ends and is never signaled."""

    def __init__(self) -> None:
        super().__init__(4321, None)

    def has_ended(self) -> bool:
        return False

    def send(self, sig: int) -> bool:
        raise AssertionError("an unproven process is never signaled")


def _unending(_pid: int) -> process_table.ProcessHandle:
    return _UnendingHandle()


def test_a_refused_proof_is_final_and_asked_once() -> None:
    asked: list[int] = []

    answer = process_table.signal_if_proven(
        4321,
        signal.SIGKILL,
        lambda: asked.append(1) or False,
        open_handle=_unending,
        sleep=lambda _seconds: None,
    )

    assert answer is False
    assert asked == [1]


def test_an_unsettled_proof_is_given_up_once_the_wait_reaches_its_end() -> None:
    asked: list[int] = []
    times = iter([0.0, 0.5, 1.0])

    answer = process_table.signal_if_proven(
        4321,
        signal.SIGKILL,
        lambda: asked.append(1),
        wait_seconds=0.5,
        open_handle=_unending,
        clock=lambda: next(times),
        sleep=lambda _seconds: None,
    )

    assert answer is False
    assert asked == [1]


def test_an_unsettled_proof_is_asked_again_often_for_half_a_second() -> None:
    asked: list[int] = []
    slept: list[float] = []
    times = iter([0.0, 0.125, 0.25, 0.375, 0.5])

    answer = process_table.signal_if_proven(
        4321,
        signal.SIGKILL,
        lambda: asked.append(1),
        open_handle=_unending,
        clock=lambda: next(times),
        sleep=slept.append,
    )

    assert answer is False
    assert len(asked) == 4
    assert slept == [0.01, 0.01, 0.01]


def test_asking_whether_a_group_exists_does_not_signal_it() -> None:
    # A hangup ends this child, whatever the test runner was started under.
    script = (
        "import signal, time\n"
        "signal.signal(signal.SIGHUP, signal.SIG_DFL)\n"
        "print('ready', flush=True)\n"
        "time.sleep(30)\n"
    )
    leader = subprocess.Popen(
        [sys.executable, "-c", script], start_new_session=True, stdout=subprocess.PIPE
    )
    assert leader.stdout is not None
    try:
        assert leader.stdout.readline() == b"ready\n"

        assert process_table._group_exists(leader.pid) is True

        with pytest.raises(subprocess.TimeoutExpired):
            leader.wait(timeout=0.5)
    finally:
        leader.kill()
        leader.wait(timeout=10)
        leader.stdout.close()


def test_batch_process_table_caches_ps_by_columns_and_getsid_by_pid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ps_commands: list[list[str]] = []
    sid_calls: list[int] = []

    def fake_run_ps(
        command: list[str], **options: object
    ) -> subprocess.CompletedProcess[str]:
        ps_commands.append(command)
        if "stat=" in command:
            stdout = "100 100 S\n200 200 S\n300 999 S\n400 888 S\n\n"
        else:
            stdout = "100 100 1.0 1024\n200 200 2.0 2048\n300 999 0.5 512\n400 888 0.1 256\n"
        return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")

    def fake_getsid(pid: int) -> int:
        sid_calls.append(pid)
        if pid == 300:
            return 100
        if pid == 400:
            raise ProcessLookupError(pid)
        return pid

    monkeypatch.setattr(process_table, "run_ps", fake_run_ps)
    monkeypatch.setattr(process_table.os, "getsid", fake_getsid)

    with process_table.batch_process_table():
        first = process_table.group_rows(100, ("pcpu=", "rss="))
        second = process_table.group_rows(200, ("pcpu=", "rss="))
        third = process_table.group_rows(100, ("stat=",))
        fourth = process_table.group_rows(200, ("stat=",))

    assert first == [["100", "100", "1.0", "1024"], ["300", "999", "0.5", "512"]]
    assert second == [["200", "200", "2.0", "2048"]]
    assert third == [["100", "100", "S"], ["300", "999", "S"]]
    assert fourth == [["200", "200", "S"]]
    # One ps per distinct columns tuple.
    assert len(ps_commands) == 2
    # Each pid queried via os.getsid at most once across all 4 calls.
    assert sorted(sid_calls) == [100, 200, 300, 400]

    # Outside the batch context, ps runs fresh and getsid is not cached.
    ps_commands.clear()
    sid_calls.clear()
    assert process_table.group_rows(100, ("pcpu=", "rss=")) == first
    assert process_table.group_rows(100, ("pcpu=", "rss=")) == first
    assert len(ps_commands) == 2
    assert sid_calls.count(300) == 2


def test_batch_process_table_caches_failed_ps_and_resets_after_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    def failing_ps(
        command: list[str], **options: object
    ) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        return subprocess.CompletedProcess(command, 1, stdout="", stderr="err")

    monkeypatch.setattr(process_table, "run_ps", failing_ps)

    with pytest.raises(RuntimeError, match="abort"):
        with process_table.batch_process_table():
            assert process_table.group_rows(100, ("pcpu=",)) is None
            assert process_table.group_rows(200, ("pcpu=",)) is None
            raise RuntimeError("abort")

    assert calls == 1
    assert process_table.group_rows(100, ("pcpu=",)) is None
    assert calls == 2

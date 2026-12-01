"""What the broker reads from ps, on whichever ps the machine has."""

from __future__ import annotations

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

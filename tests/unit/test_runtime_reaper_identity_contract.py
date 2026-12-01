"""How the reaper tells who holds a number: probes and start times, run for real."""

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
from tests.support import signal_guard
from tests.support.upstream_processes import exited_leader, finished_pid, running_leader

from mcp_broker import runtime_reaper


pytestmark = [pytest.mark.unit, pytest.mark.error_simulation]

SOURCE_ROOT = Path(__file__).resolve().parents[2] / "src"
# Above every kernel's pid limit, so nobody can hold such a number.
NEVER_ISSUED = 400_000_000
# A command name with spaces and parentheses, then the fields after it.
STAT = (
    "4242 (café with ) and spaces) S 1 4242 4242 0 -1 4194560 100 0 0 0 "
    "1 2 3 4 20 0 1 0 987654 12345\n"
)


def _stat_file(proc_root: Path, text: str) -> Path:
    path = proc_root / "4242" / "stat"
    path.parent.mkdir(parents=True)
    path.write_text(text, encoding="utf-8")
    return path


def _python(code: str, *args: str, flags: tuple[str, ...] = (), **options: object) -> str:
    """Run code in a real interpreter and return what it printed."""
    env = {**os.environ, "PYTHONPATH": signal_guard.child_pythonpath(SOURCE_ROOT)}
    env.update(options.pop("env", {}))  # type: ignore[call-overload]
    done = subprocess.run(
        [sys.executable, *flags, "-c", code, *args],
        capture_output=True,
        check=False,
        text=True,
        env=env,
        **options,  # type: ignore[arg-type]
    )
    assert done.returncode == 0, done.stderr
    return done.stdout


def test_probing_a_process_leaves_it_running() -> None:
    with running_leader() as process:
        assert runtime_reaper._process_exists(process.pid) is True
        assert runtime_reaper._process_group_exists(process.pid) is True
        time.sleep(0.2)
        assert process.poll() is None


def test_a_number_nobody_holds_is_neither_a_process_nor_a_group() -> None:
    assert runtime_reaper._process_exists(NEVER_ISSUED + 123) is False
    assert runtime_reaper._process_group_exists(NEVER_ISSUED + 123) is False


def test_another_users_process_exists() -> None:
    # Pid 1 belongs to root, which an ordinary user may not signal.
    assert runtime_reaper._process_exists(1) is True


def test_a_group_holding_only_an_exited_leader_exists() -> None:
    # macOS refuses a signal to such a group, which still shows it is there.
    with exited_leader() as process:
        assert runtime_reaper._process_group_exists(process.pid) is True


def test_linux_reads_the_starttime_field(tmp_path: Path) -> None:
    _stat_file(tmp_path, STAT)

    assert runtime_reaper._linux_start_time(4242, tmp_path) == "987654"


def test_linux_returns_none_for_an_absent_or_malformed_entry(tmp_path: Path) -> None:
    _stat_file(tmp_path, "4242 (truncated) S 1\n")

    assert runtime_reaper._linux_start_time(4242, tmp_path) is None
    assert runtime_reaper._linux_start_time(9999, tmp_path) is None


def test_linux_start_time_reads_pid_stat_with_an_explicit_encoding(tmp_path: Path) -> None:
    _stat_file(tmp_path, STAT)
    # The interpreter turns a read that names no encoding into an error. The
    # filter starts after the import: under the mutation runner the import also
    # loads the runner, whose own config read names no encoding.
    code = (
        "import pathlib, sys, warnings\n"
        "from mcp_broker import runtime_reaper\n"
        "warnings.simplefilter('error', EncodingWarning)\n"
        "print(runtime_reaper._linux_start_time(4242, pathlib.Path(sys.argv[1])))\n"
    )

    out = _python(code, str(tmp_path), flags=("-X", "warn_default_encoding"))

    assert out == "987654\n"


def test_darwin_start_time_is_what_ps_prints_under_a_fixed_zone() -> None:
    with running_leader() as process:
        listed = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(process.pid)],
            capture_output=True,
            check=True,
            text=True,
            env={**os.environ, "LC_ALL": "C", "TZ": "UTC0"},
        ).stdout

        started = runtime_reaper._darwin_start_time(process.pid)

    assert listed != listed.strip()
    assert started == f"utc:{listed.strip()}"


def test_darwin_start_time_of_a_process_that_has_gone_is_none() -> None:
    assert runtime_reaper._darwin_start_time(finished_pid()) is None


@pytest.mark.parametrize(
    "found_as_ps",
    [None, "false", "true", "ls"],
    ids=["no-ps", "failed-silently", "printed-nothing", "failed-after-printing"],
)
def test_darwin_start_time_is_none_when_ps_gives_no_answer(
    tmp_path: Path,
    found_as_ps: str | None,
) -> None:
    if found_as_ps is not None:
        binary = shutil.which(found_as_ps)
        assert binary is not None
        (tmp_path / "ps").symlink_to(binary)
    # Under the name of `ls` this file is listed before the other operand fails.
    (tmp_path / "4242").touch()
    # The directory changes after the import: under the mutation runner the
    # import reads the runner's config from the working directory.
    code = (
        "import os, sys\n"
        "from mcp_broker import runtime_reaper\n"
        "os.chdir(sys.argv[1])\n"
        "print(runtime_reaper._darwin_start_time(4242))\n"
    )

    out = _python(code, str(tmp_path), env={"PATH": str(tmp_path)})

    assert out == "None\n"


def test_darwin_start_time_is_none_when_ps_outlasts_its_limit() -> None:
    assert runtime_reaper._darwin_start_time(os.getpid(), timeout_seconds=0) is None


def test_the_platform_picks_the_reader() -> None:
    reader = (
        runtime_reaper._linux_start_time
        if sys.platform == "linux"
        else runtime_reaper._darwin_start_time
    )

    started = runtime_reaper.process_start_time(os.getpid())

    assert started is not None
    assert started == reader(os.getpid())


@pytest.mark.parametrize("pid", [-1, 0])
def test_nonpositive_pids_have_no_identity(pid: int) -> None:
    assert runtime_reaper.process_start_time(pid) is None


def test_the_first_process_has_an_identity() -> None:
    assert runtime_reaper.process_start_time(1) is not None


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        ({}, None),
        ({"start_time": None}, None),
        ({"start_time": ""}, None),
        ({"start_time": 42}, None),
        ({"start_time": True}, None),
        ({"start_time": False}, None),
        ({"start_time": ["start"]}, None),
        ({"start_time": {"value": "start"}}, None),
        ({"start_time": " \t"}, " \t"),
        ({"start_time": "upstream-start", "broker_start_time": "broker-start"}, "upstream-start"),
    ],
)
def test_recorded_identity_accepts_only_nonempty_strings(
    metadata: dict[str, object], expected: str | None
) -> None:
    assert runtime_reaper._recorded_identity(metadata, "start_time") == expected
    assert runtime_reaper._recorded_identity(metadata, "absent") is None

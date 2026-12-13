"""The watchdog samples, read from real processes."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Callable

import pytest
from tests.support import signal_guard

from mcp_broker import watchdog


pytestmark = [pytest.mark.unit, pytest.mark.error_simulation]

SOURCE_ROOT = Path(__file__).resolve().parents[2] / "src"
# Above every kernel's pid limit, so nobody can hold such a number.
NEVER_ISSUED = 400_000_000

# Written pages, so they are resident.
HOLD = "block = b'x' * (int(sys.argv[1]) * 1024 * 1024)\nprint('ready', flush=True)\n"
HOLDER = "import sys, time\n" + HOLD + "time.sleep(30)\n"
# A leader and one member of its group, which holds the memory.
LEADER_OF_A_HOLDER = f"""
import subprocess, sys, time
subprocess.Popen([sys.executable, '-c', {HOLDER!r}, sys.argv[1]])
time.sleep(30)
"""
SPINNER = "print('ready', flush=True)\nwhile True:\n    pass\n"


@contextmanager
def _group(code: str, *args: str) -> Iterator[int]:
    """A session of real processes, ready when one of them has said so."""
    leader = subprocess.Popen(
        [sys.executable, "-c", code, *args],
        stdout=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        assert leader.stdout is not None
        assert leader.stdout.readline() == b"ready\n"
        yield leader.pid
    finally:
        # The leader is uncollected, so the group number is still this test's.
        os.killpg(leader.pid, 9)
        leader.wait(timeout=5)
        leader.stdout.close()


def _until(condition: Callable[[], bool], seconds: float = 10.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return condition()


def test_memory_adds_up_the_members_of_one_group_only() -> None:
    with _group(LEADER_OF_A_HOLDER, "64") as group, _group(HOLDER, "256"):
        memory_mb = watchdog.sample_process_group_memory_mb(group)
        _, sampled_together = watchdog.sample_process_group(group)

    # Two interpreters and 64 MB, without the other group's 256 MB.
    assert memory_mb is not None and 64 < memory_mb < 200
    assert sampled_together is not None and 64 < sampled_together < 200


def test_cpu_counts_a_busy_group_and_not_its_neighbor() -> None:
    with _group(SPINNER) as busy, _group(HOLDER, "1") as idle:
        assert _until(lambda: watchdog.sample_process_group_cpu_percent(busy) > 20)
        assert watchdog.sample_process_group(busy)[0] > 20
        # Linux averages over a process's whole life, so a new one reads high
        # from its own startup until it has aged.
        assert _until(lambda: watchdog.sample_process_group_cpu_percent(idle) < 20)
        assert _until(lambda: watchdog.sample_process_group(idle)[0] < 20)


def test_each_reading_adds_up_its_own_column() -> None:
    rows = [["11", "9", "1.5", "2048"], ["12", "9", "2.0", "1024"]]

    assert watchdog._cpu_percent(rows, 2) == 3.5
    assert watchdog._memory_mb(rows, 3) == 3.0


@pytest.mark.parametrize("rows", [None, []], ids=["no-listing", "no-members"])
def test_no_rows_is_a_float_of_zero_cpu_and_no_memory(rows: list[list[str]] | None) -> None:
    cpu = watchdog._cpu_percent(rows, 2)

    assert type(cpu) is float
    assert cpu == 0.0
    assert watchdog._memory_mb(rows, 2) is None


def test_a_group_with_no_members_gives_no_sample() -> None:
    assert watchdog.sample_process_group_cpu_percent(NEVER_ISSUED) == 0.0
    assert watchdog.sample_process_group_memory_mb(NEVER_ISSUED) is None
    assert watchdog.sample_process_group(NEVER_ISSUED) == (0.0, None)


@pytest.mark.parametrize("found_as_ps", [None, "false"], ids=["no-ps", "ps-fails"])
def test_a_host_whose_ps_gives_no_answer_gives_the_watchdog_no_sample(
    tmp_path: Path,
    found_as_ps: str | None,
) -> None:
    if found_as_ps is not None:
        binary = shutil.which(found_as_ps)
        assert binary is not None
        (tmp_path / "ps").symlink_to(binary)
    code = (
        "import os\n"
        "from mcp_broker import watchdog\n"
        "group = os.getpgrp()\n"
        "print(watchdog.sample_process_group_cpu_percent(group),\n"
        "      watchdog.sample_process_group_memory_mb(group),\n"
        "      watchdog.sample_process_group(group))\n"
    )
    path = signal_guard.child_pythonpath(SOURCE_ROOT)
    env = {**os.environ, "PATH": str(tmp_path), "PYTHONPATH": path}

    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, check=False, text=True, env=env
    )

    assert done.returncode == 0, done.stderr
    assert done.stdout == "0.0 None (0.0, None)\n"


def test_skip_resource_sampling_bypasses_group_rows_and_restores_on_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[int] = []

    def fake_group_rows(pgid: int, columns: tuple[str, ...] = ()) -> list[list[str]]:
        calls.append(pgid)
        return [[str(pgid), str(pgid), "1.5", "2048"]]

    monkeypatch.setattr(watchdog, "group_rows", fake_group_rows)

    with watchdog.skip_resource_sampling():
        cpu, memory = watchdog.sample_process_group(1234)
        assert type(cpu) is float
        assert (cpu, memory) == (0.0, None)
    assert calls == []

    # Sampling resumes after normal exit.
    assert watchdog.sample_process_group(1234) == (1.5, 2.0)
    assert calls == [1234]

    # Sampling also resumes after an exception inside the context.
    with pytest.raises(RuntimeError, match="boom"):
        with watchdog.skip_resource_sampling():
            assert watchdog.sample_process_group(5678) == (0.0, None)
            raise RuntimeError("boom")
    assert calls == [1234]
    assert watchdog.sample_process_group(5678) == (1.5, 2.0)
    assert calls == [1234, 5678]

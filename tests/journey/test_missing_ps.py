"""A host with no `ps`, as a slim container image is, still stops what it started."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from tests.support import signal_guard


pytestmark = [pytest.mark.journey, pytest.mark.error_simulation]

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SOURCE_ROOT = PROJECT_ROOT / "src"

# Runs in an interpreter whose PATH holds no `ps`. It starts an upstream that
# ignores SIGTERM, stops it, and signals nothing but that child.
STOP_WITHOUT_PS = """
import json, shutil, sys, time
from pathlib import Path
from mcp_broker.config import UpstreamConfig
from mcp_broker.upstream_process import UpstreamProcessSupervisor
from mcp_broker.upstream_stdio import StdioUpstreamProcess

kind, scratch = sys.argv[1], Path(sys.argv[2])
assert shutil.which('ps') is None
ready = scratch / 'ready'
stubborn = (
    'import pathlib, signal, sys, time\\n'
    'signal.signal(signal.SIGTERM, signal.SIG_IGN)\\n'
    'pathlib.Path(sys.argv[1]).touch()\\n'
    'time.sleep(30)\\n'
)
upstream = UpstreamConfig(
    name='slim', command=sys.executable, args=['-c', stubborn, str(ready)],
    mode='shared', enabled=True)
if kind == 'stdio':
    owner = StdioUpstreamProcess(upstream, runtime_state_dir=scratch / 'state')
    owner.ensure_running()
else:
    owner = UpstreamProcessSupervisor(upstream=upstream, runtime_state_dir=scratch / 'state')
    owner.start()
process = owner._process
try:
    deadline = time.monotonic() + 5
    while not ready.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert ready.exists()
    outcome = {'pid': process.pid}
    try:
        outcome['remaining'] = owner.stop(timeout_seconds=0.2)
    except RuntimeError as exc:
        outcome['refused'] = str(exc)
    outcome['returncode'] = process.returncode
    outcome['cleared'] = owner._process is None
    print(json.dumps(outcome))
finally:
    if process.poll() is None:
        process.kill()
        process.wait(timeout=5)
"""


def _without_ps(directory: Path, *command: str) -> subprocess.CompletedProcess[str]:
    """Run this interpreter with a PATH that holds nothing."""
    empty = directory / "bin"
    empty.mkdir()
    path = signal_guard.child_pythonpath(SOURCE_ROOT)
    return subprocess.run(
        [sys.executable, *command],
        env={**os.environ, "PATH": str(empty), "PYTHONPATH": path},
        capture_output=True,
        check=False,
        text=True,
        timeout=60,
    )


def test_stdio_stop_without_ps_kills_collects_and_clears(tmp_path: Path) -> None:
    done = _without_ps(tmp_path, "-c", STOP_WITHOUT_PS, "stdio", str(tmp_path))

    assert done.returncode == 0, done.stderr
    outcome = json.loads(done.stdout)
    assert outcome["returncode"] == -9
    assert outcome["cleared"] is True
    # With no listing nothing shows the group emptied, so its leader is reported.
    assert outcome["remaining"] == [outcome["pid"]]


def test_supervisor_stop_without_ps_kills_collects_and_clears(tmp_path: Path) -> None:
    done = _without_ps(tmp_path, "-c", STOP_WITHOUT_PS, "supervisor", str(tmp_path))

    assert done.returncode == 0, done.stderr
    outcome = json.loads(done.stdout)
    assert outcome["returncode"] == -9
    assert outcome["cleared"] is True
    assert outcome["refused"] == (
        f"process group still has members after stop: {outcome['pid']}: {outcome['pid']}"
    )


def test_the_reaper_runs_to_the_end_without_ps(tmp_path: Path) -> None:
    from mcp_broker import runtime_reaper

    finished = [
        subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
        for _ in range(2)
    ]
    for process in finished:
        process.wait(timeout=10)
    leader, broker = finished
    paths = runtime_reaper.RuntimePaths.from_root(tmp_path / "runtime")
    metadata = runtime_reaper.write_process_metadata(
        paths,
        name="gone",
        pid=leader.pid,
        process_group_id=leader.pid,
        broker_pid=broker.pid,
    )

    done = _without_ps(
        tmp_path, "-m", "mcp_broker.runtime_reaper", "--runtime-root", str(paths.root)
    )

    assert done.returncode == 0, done.stderr
    assert done.stdout == "reaped stale pidfiles: gone\n"
    assert not metadata.exists()


def test_the_reaper_without_ps_leaves_a_group_it_cannot_list(tmp_path: Path) -> None:
    from mcp_broker import runtime_reaper

    broker = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    broker.wait(timeout=10)
    # The leader exits and leaves one member in its group.
    leader = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import subprocess, sys; subprocess.Popen("
            "[sys.executable, '-c', 'import sys; sys.stdin.read()'])",
        ],
        stdin=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        leader.wait(timeout=10)
        paths = runtime_reaper.RuntimePaths.from_root(tmp_path / "runtime")
        metadata = runtime_reaper.write_process_metadata(
            paths,
            name="unlisted",
            pid=leader.pid,
            process_group_id=leader.pid,
            broker_pid=broker.pid,
        )
        payload = json.loads(metadata.read_text(encoding="utf-8"))
        payload["marker"] = "recorded-marker"
        metadata.write_text(json.dumps(payload), encoding="utf-8")

        done = _without_ps(
            tmp_path, "-m", "mcp_broker.runtime_reaper", "--runtime-root", str(paths.root)
        )

        assert done.returncode == 0, done.stderr
        assert done.stdout == (
            "left running, not proven to be the upstream's, record kept: unlisted\n"
        )
        assert metadata.with_name(f"unlisted.unproven-{leader.pid}.json").exists()
        # The member still holds the group open.
        os.killpg(leader.pid, 0)
    finally:
        # Closing its input is how the member ends: no signal is needed.
        assert leader.stdin is not None
        leader.stdin.close()


def test_the_published_image_installs_ps() -> None:
    dockerfile = (PROJECT_ROOT / "Dockerfile").read_text(encoding="utf-8")

    installs = [
        line for line in dockerfile.replace("\\\n", " ").splitlines() if "apt-get install" in line
    ]
    assert len(installs) == 1
    assert "procps" in installs[0].split()

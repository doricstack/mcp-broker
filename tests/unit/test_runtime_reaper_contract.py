"""The reaper's command line, its record writers and its report.

What it reaps is in test_runtime_reaper_reap_contract.py, and how it identifies
processes is in test_runtime_reaper_identity_contract.py.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from tests.support import signal_guard
from tests.support.argparse_output import without_ansi
from tests.support.upstream_processes import finished_pid, running_leader


pytestmark = [pytest.mark.unit, pytest.mark.error_simulation]

SOURCE_ROOT = Path(__file__).resolve().parents[2] / "src"
# Above every kernel's pid limit, so nobody can hold such a number.
NEVER_ISSUED = 400_000_000


def test_runtime_reaper_main_reports_no_stale_resources(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from mcp_broker.runtime_reaper import main

    assert main(["--runtime-root", str(tmp_path / "runtime")]) == 0
    assert capsys.readouterr().out == "runtime reaper found no stale broker-owned resources\n"


def test_runtime_reaper_main_help_pins_cli_contract(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from mcp_broker.runtime_reaper import main

    with pytest.raises(SystemExit) as exc_info:
        main(["--help"])

    assert exc_info.value.code == 0
    output = capsys.readouterr().out
    assert "\nReap mcp-broker runtime leftovers\n\noptions:" in without_ansi(output)
    assert "--runtime-root RUNTIME_ROOT" in without_ansi(output)


def test_runtime_reaper_main_requires_runtime_root(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from mcp_broker.runtime_reaper import main

    with pytest.raises(SystemExit) as exc_info:
        main([])

    assert exc_info.value.code == 2
    assert "--runtime-root" in without_ansi(capsys.readouterr().err)


def test_runtime_reaper_main_reports_stale_pidfile(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from mcp_broker.runtime_reaper import RuntimePaths, main

    runtime_root = tmp_path / "runtime"
    paths = RuntimePaths.from_root(runtime_root)
    paths.upstream_pid_dir.mkdir(parents=True, exist_ok=True)
    (paths.upstream_pid_dir / "dead.json").write_text(
        json.dumps(
            {
                "broker_pid": NEVER_ISSUED + 998,
                "name": "dead",
                "owner": "mcp-broker",
                "pid": NEVER_ISSUED + 999,
                "process_group_id": NEVER_ISSUED + 999,
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )

    assert main(["--runtime-root", str(runtime_root)]) == 0
    assert capsys.readouterr().out == "reaped stale pidfiles: dead\n"


def test_write_process_metadata_persists_contract_fields(tmp_path: Path) -> None:
    from mcp_broker import runtime_reaper
    from mcp_broker.runtime_reaper import RuntimePaths, write_process_metadata

    paths = RuntimePaths.from_root(tmp_path / "runtime")

    # Three different numbers, so a field written from the wrong one shows.
    with running_leader() as upstream, running_leader() as broker:
        metadata_path = write_process_metadata(
            paths,
            name="upstream-alpha",
            pid=upstream.pid,
            process_group_id=202,
            broker_pid=broker.pid,
            marker="mark-1",
        )
        started = runtime_reaper.process_start_time(upstream.pid)
        broker_started = runtime_reaper.process_start_time(broker.pid)

    assert started is not None and broker_started is not None
    expected = {
        "boot_id": runtime_reaper.boot_identity(),
        "broker_pid": broker.pid,
        "broker_start_time": broker_started,
        "marker": "mark-1",
        "name": "upstream-alpha",
        "owner": "mcp-broker",
        "pid": upstream.pid,
        "process_group_id": 202,
        "start_time": started,
    }
    assert metadata_path == paths.upstream_pid_dir / "upstream-alpha.json"
    # One line, keys in order.
    assert metadata_path.read_bytes() == f"{json.dumps(expected)}\n".encode()


def test_write_process_metadata_records_a_null_identity_it_cannot_read(tmp_path: Path) -> None:
    """An unreadable identity is written explicitly, not omitted."""
    from mcp_broker.runtime_reaper import RuntimePaths, write_process_metadata

    metadata_path = write_process_metadata(
        RuntimePaths.from_root(tmp_path / "runtime"),
        name="upstream-alpha",
        pid=NEVER_ISSUED + 101,
        process_group_id=NEVER_ISSUED + 101,
        broker_pid=NEVER_ISSUED + 303,
    )

    payload = json.loads(metadata_path.read_text(encoding="utf-8"))
    for key in ("start_time", "broker_start_time", "marker"):
        assert key in payload
        assert payload[key] is None


def test_write_socket_metadata_persists_contract_fields(tmp_path: Path) -> None:
    from mcp_broker import runtime_reaper
    from mcp_broker.runtime_reaper import RuntimePaths, write_socket_metadata

    paths = RuntimePaths.from_root(tmp_path / "runtime")
    socket_path = paths.sockets_dir / "broker.sock"
    broker_pid = finished_pid()

    with running_leader() as holder:
        metadata_path = write_socket_metadata(
            paths,
            socket_name="broker.sock",
            socket_path=socket_path,
            pid=holder.pid,
            broker_pid=broker_pid,
        )
        default_metadata_path = write_socket_metadata(
            paths,
            socket_name="default.sock",
            pid=holder.pid,
            broker_pid=broker_pid,
        )
        started = runtime_reaper.process_start_time(holder.pid)

    assert started is not None
    expected = {
        "boot_id": runtime_reaper.boot_identity(),
        "broker_pid": broker_pid,
        "owner": "mcp-broker",
        "pid": holder.pid,
        "socket_name": "broker.sock",
        "socket_path": str(socket_path),
        "start_time": started,
    }
    assert metadata_path == paths.socket_owner_dir / "broker.sock.json"
    assert metadata_path.read_bytes() == f"{json.dumps(expected, sort_keys=True)}\n".encode()
    assert json.loads(default_metadata_path.read_text(encoding="utf-8"))["socket_path"] == str(
        paths.sockets_dir / "default.sock"
    )


def test_runtime_paths_ensure_creates_full_layout(tmp_path: Path) -> None:
    from mcp_broker.runtime_reaper import RuntimePaths

    paths = RuntimePaths.from_root(tmp_path / "runtime")

    paths.ensure()

    assert sorted(
        path.relative_to(paths.root).as_posix()
        for path in paths.root.rglob("*")
        if path.is_dir()
    ) == [
        "logs",
        "run",
        "run/sockets",
        "run/upstreams",
        "secrets",
        "sockets",
        "state",
        "state/upstreams",
    ]


def test_format_report_orders_all_resource_categories() -> None:
    from mcp_broker.runtime_reaper import ReapReport, format_report

    report = ReapReport(
        stale_pidfiles=("alpha", "zeta"),
        killed_orphans=("orphan-a", "orphan-b"),
        stale_sockets=("alpha.sock", "zeta.sock"),
        skipped_sockets=("outside-a.sock", "outside-b.sock"),
        unproven_orphans=("kept-a", "kept-b"),
        unreadable_records=("torn.json",),
    )

    assert format_report(report) == [
        "reaped stale pidfiles: alpha, zeta",
        "killed orphan process groups: orphan-a, orphan-b",
        "removed stale sockets: alpha.sock, zeta.sock",
        "skipped socket records that name a socket outside the runtime: outside-a.sock, outside-b.sock",
        "left running, not proven to be the upstream's, record kept: kept-a, kept-b",
        "left in place, cannot be read: torn.json",
    ]


def test_runtime_reaper_module_entrypoint_executes_main(
    tmp_path: Path,
) -> None:
    # A clean return and SystemExit(0) leave a process with the same status, so
    # the interpreter that runs the module also prints how the module ended.
    code = (
        "import runpy\n"
        "try:\n"
        "    runpy.run_module('mcp_broker.runtime_reaper', run_name='__main__')\n"
        "except SystemExit as ended:\n"
        "    print(f'exit code {ended.code!r}')\n"
    )

    done = subprocess.run(
        [sys.executable, "-c", code, "--runtime-root", str(tmp_path / "runtime")],
        capture_output=True,
        check=False,
        text=True,
        env={**os.environ, "PYTHONPATH": signal_guard.child_pythonpath(SOURCE_ROOT)},
    )

    assert done.returncode == 0, done.stderr
    assert done.stdout == (
        "runtime reaper found no stale broker-owned resources\n"
        "exit code 0\n"
    )

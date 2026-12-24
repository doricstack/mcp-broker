from __future__ import annotations

import json
from pathlib import Path
import sys
import zipapp

import pytest


pytestmark = pytest.mark.unit

VERSION = "7.6.5"


def _build_entrypoint(path: Path) -> Path:
    """The real broker CLI as one executable file, built from this source tree."""
    import mcp_broker

    zipapp.create_archive(
        Path(mcp_broker.__file__).parent.parent,
        path,
        interpreter=sys.executable,
        main="mcp_broker.cli:main",
        filter=lambda member: (
            member.parts[0] == "mcp_broker" and "__pycache__" not in member.parts
        ),
    )
    return path


def _install_runtime(state_dir: Path, tmp_path: Path) -> Path:
    from mcp_broker.runtime_install import RuntimeInstallStore

    runtime_path = tmp_path / "installed" / "versions" / VERSION
    (runtime_path / "bin").mkdir(parents=True)
    entrypoint = _build_entrypoint(runtime_path / "bin" / "mcp-broker")
    RuntimeInstallStore(state_dir).record_installed_runtime(
        version=VERSION,
        runtime_path=runtime_path,
        entrypoint="bin/mcp-broker",
        artifact_digest="sha256:launch-plan-surface",
    )
    return entrypoint


def test_the_cli_launch_plan_prints_the_active_runtime_argv(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from mcp_broker.cli import main

    state_dir = tmp_path / "state"
    entrypoint = _install_runtime(state_dir, tmp_path)

    assert main(["runtime", "launch-plan", "--state-dir", str(state_dir)]) == 0

    raw = capsys.readouterr().out
    plan = json.loads(raw)
    assert raw == json.dumps(plan, sort_keys=True) + "\n"
    assert plan["argv"] == [str(entrypoint)]
    assert plan["entrypoint"] == "bin/mcp-broker"
    assert plan["runtime_path"] == str(entrypoint.parent.parent)


def test_the_cli_launch_plan_drops_one_bare_double_dash_before_the_runtime_arguments(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from mcp_broker.cli import main

    state_dir = tmp_path / "state"
    entrypoint = _install_runtime(state_dir, tmp_path)

    assert main(
        ["runtime", "launch-plan", "--state-dir", str(state_dir), "--", "serve", "--profile", "x"]
    ) == 0

    plan = json.loads(capsys.readouterr().out)
    assert plan["argv"] == [str(entrypoint), "serve", "--profile", "x"]


def test_the_cli_launch_plan_keeps_runtime_arguments_that_do_not_open_with_a_double_dash(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from mcp_broker.cli import main

    state_dir = tmp_path / "state"
    entrypoint = _install_runtime(state_dir, tmp_path)

    assert main(
        ["runtime", "launch-plan", "--state-dir", str(state_dir), "serve", "--profile", "x"]
    ) == 0

    plan = json.loads(capsys.readouterr().out)
    assert plan["argv"] == [str(entrypoint), "serve", "--profile", "x"]


def test_the_cli_launch_plan_keeps_a_double_dash_the_runtime_owns(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from mcp_broker.cli import main

    state_dir = tmp_path / "state"
    entrypoint = _install_runtime(state_dir, tmp_path)

    assert main(
        ["runtime", "launch-plan", "--state-dir", str(state_dir), "--", "--", "serve"]
    ) == 0

    plan = json.loads(capsys.readouterr().out)
    assert plan["argv"] == [str(entrypoint), "--", "serve"]


def test_the_cli_launch_plan_reports_a_missing_active_runtime(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from mcp_broker.cli import main

    assert main(["runtime", "launch-plan", "--state-dir", str(tmp_path / "empty")]) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "active runtime" in captured.err
    assert captured.err.endswith("\n")


def test_handle_runtime_bootstrap_omits_approved_when_flag_is_absent(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The real ``status`` parser takes only ``--state-dir``: an ``--approved``
    or ``--metadata`` the caller did not give ends it with a usage error."""
    import argparse
    from mcp_broker import cli
    from mcp_broker.runtime_install import RuntimeInstallStore

    state_dir = tmp_path / "state"
    _install_runtime(state_dir, tmp_path)
    pointer = json.loads(
        RuntimeInstallStore(state_dir).active_pointer.read_text(encoding="utf-8")
    )

    args = argparse.Namespace(bootstrap_command="status", state_dir=state_dir)
    assert cli.handle_runtime_bootstrap(args) == 0

    # The id comes from the runtime installed in this state directory, so a
    # handler that named another directory would report none.
    assert json.loads(capsys.readouterr().out) == {
        "active_runtime_id": pointer["runtime_id"],
        "latest_transaction": None,
        "status": "ok",
    }


def test_handle_runtime_launch_plan_sorts_json_keys(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The plan's own keys are already built in order, so they cannot show
    whether the handler sorts. A mapping among the runtime arguments, which
    the launcher passes through untouched, arrives out of order and can."""
    import argparse
    from mcp_broker import cli

    state_dir = tmp_path / "state"
    entrypoint = _install_runtime(state_dir, tmp_path)
    unsorted = {"zeta": "last", "alpha": "first"}

    args = argparse.Namespace(state_dir=state_dir, runtime_args=["--", "status", unsorted])
    assert cli.handle_runtime_launch_plan(args) == 0

    raw = capsys.readouterr().out
    plan = json.loads(raw)
    assert plan["argv"] == [str(entrypoint), "status", unsorted]
    assert '{"alpha": "first", "zeta": "last"}' in raw
    assert raw == json.dumps(plan, sort_keys=True) + "\n"

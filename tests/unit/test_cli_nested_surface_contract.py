from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import zipapp
import zipfile

import pytest


pytestmark = pytest.mark.unit

ZIP_MODE = 0o755 << 16
ENTRYPOINT = "bin/mcp-broker"
VERSION = "7.6.5"


def _parse(argv: list[str]) -> argparse.Namespace:
    from mcp_broker.cli import build_parser

    return build_parser().parse_args(argv)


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


def _write_zip(path: Path) -> Path:
    program = _build_entrypoint(path.with_suffix(".pyz"))
    info = zipfile.ZipInfo(ENTRYPOINT)
    info.external_attr = ZIP_MODE
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(info, program.read_bytes())
    return path


def _sha256(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def _write_runtime_metadata(tmp_path: Path) -> Path:
    artifact = _write_zip(tmp_path / "runtime.zip")
    runtime_dir = tmp_path / "runtime"
    entrypoint = runtime_dir / ENTRYPOINT
    entrypoint.parent.mkdir(parents=True)
    _build_entrypoint(entrypoint)
    metadata = tmp_path / "runtime-metadata.json"
    metadata.write_text(
        json.dumps(
            {
                "artifact_path": artifact.name,
                "artifact_digest": _sha256(artifact),
                "entrypoint": ENTRYPOINT,
                "runtime_path": runtime_dir.name,
                "version": VERSION,
            }
        ),
        encoding="utf-8",
    )
    return metadata


PARSE_CASES = [
    pytest.param(
        ["config", "compose"],
        {
            "command": "config",
            "config_command": "compose",
            "org": None,
            "team": None,
            "addon": [],
            "user": None,
        },
        id="config-compose-defaults",
    ),
    pytest.param(
        [
            "config",
            "compose",
            "--org",
            "org.yaml",
            "--team",
            "team.yaml",
            "--addon",
            "one.yaml",
            "--addon",
            "two.yaml",
            "--user",
            "user.yaml",
        ],
        {
            "org": Path("org.yaml"),
            "team": Path("team.yaml"),
            "addon": [Path("one.yaml"), Path("two.yaml")],
            "user": Path("user.yaml"),
        },
        id="config-compose-layers",
    ),
    pytest.param(
        ["bundle", "validate", "--bundle", "bundle.json"],
        {"command": "bundle", "bundle_command": "validate", "bundle": Path("bundle.json")},
        id="bundle-validate",
    ),
    pytest.param(
        ["deployment", "stage", "--bundle", "bundle.json", "--state-dir", "state"],
        {
            "command": "deployment",
            "deployment_command": "stage",
            "bundle": Path("bundle.json"),
            "state_dir": Path("state"),
            "dry_run": False,
        },
        id="deployment-stage-defaults",
    ),
    pytest.param(
        ["deployment", "stage", "--bundle", "bundle.json", "--state-dir", "state", "--dry-run"],
        {"deployment_command": "stage", "dry_run": True},
        id="deployment-stage-dry-run",
    ),
    pytest.param(
        ["deployment", "rollback", "--state-dir", "state"],
        {"deployment_command": "rollback", "state_dir": Path("state")},
        id="deployment-rollback",
    ),
    pytest.param(
        ["deployment", "recover", "--state-dir", "state"],
        {"deployment_command": "recover", "state_dir": Path("state")},
        id="deployment-recover",
    ),
    pytest.param(
        [
            "break-glass",
            "create",
            "--state-dir",
            "state",
            "--reason",
            "incident 42",
            "--operator",
            "oncall",
            "--expires-at",
            "2026-11-26T00:00:00Z",
            "--bypass-policy",
            "policy-a.yaml",
            "--bypass-policy",
            "policy-b.yaml",
        ],
        {
            "command": "break-glass",
            "break_glass_command": "create",
            "state_dir": Path("state"),
            "reason": "incident 42",
            "operator": "oncall",
            "expires_at": "2026-11-26T00:00:00Z",
            "bypass_policy": ["policy-a.yaml", "policy-b.yaml"],
        },
        id="break-glass-create",
    ),
    pytest.param(
        ["break-glass", "status", "--state-dir", "state"],
        {"break_glass_command": "status", "state_dir": Path("state")},
        id="break-glass-status",
    ),
    pytest.param(
        ["rollout", "simulate", "--bundle", "bundle.json", "--fleet-status", "fleet.json"],
        {
            "command": "rollout",
            "rollout_command": "simulate",
            "bundle": Path("bundle.json"),
            "fleet_status": Path("fleet.json"),
            "approved": False,
        },
        id="rollout-simulate-defaults",
    ),
    pytest.param(
        [
            "rollout",
            "simulate",
            "--bundle",
            "bundle.json",
            "--fleet-status",
            "fleet.json",
            "--approved",
        ],
        {"approved": True},
        id="rollout-simulate-approved",
    ),
    pytest.param(
        ["runtime", "artifact-verify"],
        {"runtime_command": "artifact-verify", "artifact": None, "digest": None, "metadata": None},
        id="runtime-artifact-verify-defaults",
    ),
    pytest.param(
        [
            "runtime",
            "artifact-verify",
            "--artifact",
            "runtime.zip",
            "--digest",
            "sha256:abc",
            "--metadata",
            "metadata.json",
        ],
        {"artifact": Path("runtime.zip"), "digest": "sha256:abc", "metadata": Path("metadata.json")},
        id="runtime-artifact-verify-inputs",
    ),
    pytest.param(
        [
            "runtime",
            "bootstrap",
            "preflight",
            "--metadata",
            "metadata.json",
            "--state-dir",
            "state",
        ],
        {
            "bootstrap_command": "preflight",
            "metadata": Path("metadata.json"),
            "state_dir": Path("state"),
        },
        id="runtime-bootstrap-preflight",
    ),
    pytest.param(
        [
            "runtime",
            "bootstrap",
            "plan",
            "--metadata",
            "metadata.json",
            "--state-dir",
            "state",
        ],
        {"bootstrap_command": "plan"},
        id="runtime-bootstrap-plan",
    ),
    pytest.param(
        [
            "runtime",
            "bootstrap",
            "apply",
            "--metadata",
            "metadata.json",
            "--state-dir",
            "state",
        ],
        {"bootstrap_command": "apply", "approved": False},
        id="runtime-bootstrap-apply-defaults",
    ),
    pytest.param(
        [
            "runtime",
            "bootstrap",
            "apply",
            "--metadata",
            "metadata.json",
            "--state-dir",
            "state",
            "--approved",
        ],
        {"approved": True},
        id="runtime-bootstrap-apply-approved",
    ),
    pytest.param(
        ["runtime", "bootstrap", "status", "--state-dir", "state"],
        {"bootstrap_command": "status", "state_dir": Path("state")},
        id="runtime-bootstrap-status",
    ),
    pytest.param(
        ["runtime", "bootstrap", "rollback", "--state-dir", "state"],
        {"bootstrap_command": "rollback", "approved": False},
        id="runtime-bootstrap-rollback-defaults",
    ),
    pytest.param(
        ["runtime", "bootstrap", "uninstall", "--state-dir", "state", "--approved"],
        {"bootstrap_command": "uninstall", "approved": True},
        id="runtime-bootstrap-uninstall-approved",
    ),
    pytest.param(
        [
            "service",
            "plan",
            "--platform",
            "linux",
            "--runtime-root",
            "runtime",
            "--socket-path",
            "runtime/broker.sock",
            "--config",
            "runtime/broker.yaml",
            "--daemon-command",
            "mcp-broker-daemon",
            "--home-dir",
            "home",
        ],
        {
            "command": "service",
            "service_command": "plan",
            "platform": "linux",
            "runtime_root": Path("runtime"),
            "socket_path": Path("runtime/broker.sock"),
            "config": Path("runtime/broker.yaml"),
            "daemon_command": "mcp-broker-daemon",
            "home_dir": Path("home"),
        },
        id="service-plan",
    ),
]


@pytest.mark.parametrize(("argv", "expected"), PARSE_CASES)
def test_the_cli_parses_every_nested_command_surface(
    argv: list[str],
    expected: dict[str, object],
) -> None:
    parsed = _parse(argv)

    for name, value in expected.items():
        assert getattr(parsed, name) == value, name


@pytest.mark.parametrize("platform", ["macos", "linux", "windows"])
def test_the_cli_service_plan_accepts_every_supported_platform(platform: str) -> None:
    parsed = _parse(
        [
            "service",
            "plan",
            "--platform",
            platform,
            "--runtime-root",
            "runtime",
            "--socket-path",
            "runtime/broker.sock",
            "--config",
            "runtime/broker.yaml",
            "--daemon-command",
            "mcp-broker-daemon",
            "--home-dir",
            "home",
        ]
    )

    assert parsed.platform == platform


MISSING_REQUIRED_CASES = [
    pytest.param(["config"], id="config-needs-a-subcommand"),
    pytest.param(["config", "compose", "--addon"], id="config-compose-addon-needs-a-value"),
    pytest.param(["bundle"], id="bundle-needs-a-subcommand"),
    pytest.param(["bundle", "validate"], id="bundle-validate-needs-bundle"),
    pytest.param(["deployment"], id="deployment-needs-a-subcommand"),
    pytest.param(["deployment", "stage", "--state-dir", "state"], id="deployment-stage-needs-bundle"),
    pytest.param(["deployment", "stage", "--bundle", "bundle.json"], id="deployment-stage-needs-state"),
    pytest.param(["deployment", "rollback"], id="deployment-rollback-needs-state"),
    pytest.param(["deployment", "recover"], id="deployment-recover-needs-state"),
    pytest.param(["break-glass"], id="break-glass-needs-a-subcommand"),
    pytest.param(
        [
            "break-glass",
            "create",
            "--state-dir",
            "state",
            "--reason",
            "incident",
            "--operator",
            "oncall",
            "--expires-at",
            "2026-11-26T00:00:00Z",
        ],
        id="break-glass-create-needs-bypass-policy",
    ),
    pytest.param(
        ["break-glass", "create", "--state-dir", "state", "--bypass-policy", "policy.yaml"],
        id="break-glass-create-needs-reason-operator-and-expiry",
    ),
    pytest.param(["break-glass", "status"], id="break-glass-status-needs-state"),
    pytest.param(["rollout"], id="rollout-needs-a-subcommand"),
    pytest.param(
        ["rollout", "simulate", "--bundle", "bundle.json"],
        id="rollout-simulate-needs-fleet-status",
    ),
    pytest.param(
        ["rollout", "simulate", "--fleet-status", "fleet.json"],
        id="rollout-simulate-needs-bundle",
    ),
    pytest.param(["runtime"], id="runtime-needs-a-subcommand"),
    pytest.param(["runtime", "bootstrap"], id="runtime-bootstrap-needs-a-subcommand"),
    pytest.param(
        ["runtime", "bootstrap", "preflight", "--state-dir", "state"],
        id="runtime-bootstrap-preflight-needs-metadata",
    ),
    pytest.param(
        ["runtime", "bootstrap", "preflight", "--metadata", "metadata.json"],
        id="runtime-bootstrap-preflight-needs-state",
    ),
    pytest.param(
        ["runtime", "bootstrap", "status"],
        id="runtime-bootstrap-status-needs-state",
    ),
    pytest.param(
        ["runtime", "bootstrap", "rollback"],
        id="runtime-bootstrap-rollback-needs-state",
    ),
    pytest.param(
        ["runtime", "bootstrap", "uninstall"],
        id="runtime-bootstrap-uninstall-needs-state",
    ),
    pytest.param(["service"], id="service-needs-a-subcommand"),
    pytest.param(
        [
            "service",
            "plan",
            "--runtime-root",
            "runtime",
            "--socket-path",
            "runtime/broker.sock",
            "--config",
            "runtime/broker.yaml",
            "--daemon-command",
            "mcp-broker-daemon",
            "--home-dir",
            "home",
        ],
        id="service-plan-needs-platform",
    ),
    pytest.param(
        [
            "service",
            "plan",
            "--platform",
            "linux",
            "--socket-path",
            "runtime/broker.sock",
            "--config",
            "runtime/broker.yaml",
            "--daemon-command",
            "mcp-broker-daemon",
            "--home-dir",
            "home",
        ],
        id="service-plan-needs-runtime-root",
    ),
    pytest.param(
        [
            "service",
            "plan",
            "--platform",
            "linux",
            "--runtime-root",
            "runtime",
            "--config",
            "runtime/broker.yaml",
            "--daemon-command",
            "mcp-broker-daemon",
            "--home-dir",
            "home",
        ],
        id="service-plan-needs-socket-path",
    ),
    pytest.param(
        [
            "service",
            "plan",
            "--platform",
            "linux",
            "--runtime-root",
            "runtime",
            "--socket-path",
            "runtime/broker.sock",
            "--daemon-command",
            "mcp-broker-daemon",
            "--home-dir",
            "home",
        ],
        id="service-plan-needs-config",
    ),
    pytest.param(
        [
            "service",
            "plan",
            "--platform",
            "linux",
            "--runtime-root",
            "runtime",
            "--socket-path",
            "runtime/broker.sock",
            "--config",
            "runtime/broker.yaml",
            "--home-dir",
            "home",
        ],
        id="service-plan-needs-daemon-command",
    ),
    pytest.param(
        [
            "service",
            "plan",
            "--platform",
            "linux",
            "--runtime-root",
            "runtime",
            "--socket-path",
            "runtime/broker.sock",
            "--config",
            "runtime/broker.yaml",
            "--daemon-command",
            "mcp-broker-daemon",
        ],
        id="service-plan-needs-home-dir",
    ),
    pytest.param(
        [
            "service",
            "plan",
            "--platform",
            "solaris",
            "--runtime-root",
            "runtime",
            "--socket-path",
            "runtime/broker.sock",
            "--config",
            "runtime/broker.yaml",
            "--daemon-command",
            "mcp-broker-daemon",
            "--home-dir",
            "home",
        ],
        id="service-plan-rejects-an-unknown-platform",
    ),
]


@pytest.mark.parametrize("argv", MISSING_REQUIRED_CASES)
def test_the_cli_refuses_a_nested_command_that_is_missing_required_input(
    argv: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exc_info:
        _parse(argv)

    assert exc_info.value.code == 2
    capsys.readouterr()


def test_the_cli_keeps_optional_bootstrap_inputs_absent_when_not_given() -> None:
    preflight = _parse(
        [
            "runtime",
            "bootstrap",
            "preflight",
            "--metadata",
            "metadata.json",
            "--state-dir",
            "state",
        ]
    )
    status = _parse(["runtime", "bootstrap", "status", "--state-dir", "state"])

    assert not hasattr(preflight, "approved")
    assert not hasattr(status, "metadata")
    assert not hasattr(status, "approved")


HELP_CASES = [
    pytest.param(
        [],
        [
            "Inspect and validate desired-state bundles",
            "Manage desired-state deployment records",
            "Manage local break-glass audit records",
            "Simulate governance rollout decisions locally",
            "Inspect installed runtime launcher state",
            "Render dry-run service manager plans",
        ],
        id="top-level-command-listing",
    ),
    pytest.param(
        ["config"],
        ["compose", "Compose org, team, add-on, and user config layers without changing runtime state"],
        id="config-listing",
    ),
    pytest.param(
        ["bundle"],
        ["validate", "Validate a desired-state bundle without changing runtime state"],
        id="bundle-listing",
    ),
    pytest.param(
        ["deployment"],
        [
            "Validate and record a bundle deployment",
            "Roll back to the previous deployment",
            "Recover deployment state after partial writes",
        ],
        id="deployment-listing",
    ),
    pytest.param(
        ["break-glass"],
        ["Create an expiring break-glass audit record", "Report active break-glass status"],
        id="break-glass-listing",
    ),
    pytest.param(
        ["rollout"],
        ["Simulate canary, staged rollout, rollback, and compatibility decisions"],
        id="rollout-listing",
    ),
    pytest.param(
        ["runtime"],
        [
            "Print the active installed runtime argv without executing it",
            "Verify runtime artifact digest and archive safety",
            "Run approval-gated runtime bootstrap transactions",
        ],
        id="runtime-listing",
    ),
    pytest.param(
        ["runtime", "bootstrap"],
        ["preflight", "plan", "apply", "status", "rollback", "uninstall"],
        id="runtime-bootstrap-listing",
    ),
    pytest.param(
        ["service"],
        ["Print a non-mutating service manager plan"],
        id="service-listing",
    ),
]


@pytest.mark.parametrize(("path", "needles"), HELP_CASES)
def test_the_cli_help_text_names_every_nested_command(
    path: list[str],
    needles: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    previous_columns = os.environ.get("COLUMNS")
    os.environ["COLUMNS"] = "400"
    try:
        with pytest.raises(SystemExit) as exc_info:
            _parse([*path, "--help"])
    finally:
        if previous_columns is None:
            os.environ.pop("COLUMNS", None)
        else:
            os.environ["COLUMNS"] = previous_columns

    assert exc_info.value.code == 0
    help_text = capsys.readouterr().out
    assert "XX" not in help_text
    for needle in needles:
        assert needle in help_text, needle


def test_the_cli_module_resolves_the_daemon_names_on_demand() -> None:
    from mcp_broker import cli, daemon

    assert cli.daemon_main is daemon.main
    assert cli.BrokerDaemon is daemon.BrokerDaemon
    assert cli.BrokerDaemonError is daemon.BrokerDaemonError


def test_the_cli_bootstrap_commands_forward_their_inputs_and_approval_gate(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from mcp_broker import cli

    metadata = _write_runtime_metadata(tmp_path)
    state_dir = tmp_path / "state"

    assert (
        cli.main(
            [
                "runtime",
                "bootstrap",
                "preflight",
                "--metadata",
                str(metadata),
                "--state-dir",
                str(state_dir),
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["status"] == "preflight_passed"

    assert (
        cli.main(
            [
                "runtime",
                "bootstrap",
                "plan",
                "--metadata",
                str(metadata),
                "--state-dir",
                str(state_dir),
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["status"] == "planned"

    assert (
        cli.main(
            [
                "runtime",
                "bootstrap",
                "apply",
                "--metadata",
                str(metadata),
                "--state-dir",
                str(state_dir),
            ]
        )
        == 1
    )
    denied = capsys.readouterr()
    assert denied.out == ""
    assert "bootstrap apply requires approval" in denied.err

    assert (
        cli.main(
            [
                "runtime",
                "bootstrap",
                "apply",
                "--metadata",
                str(tmp_path / "missing-metadata.json"),
                "--state-dir",
                str(state_dir),
                "--approved",
            ]
        )
        == 1
    )
    approved = capsys.readouterr()
    assert approved.out == ""
    assert "runtime artifact metadata not found" in approved.err

    assert cli.main(["runtime", "bootstrap", "status", "--state-dir", str(state_dir)]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "ok"

    assert cli.main(["runtime", "bootstrap", "rollback", "--state-dir", str(state_dir)]) == 1
    assert "bootstrap rollback requires approval" in capsys.readouterr().err

    assert (
        cli.main(
            ["runtime", "bootstrap", "rollback", "--state-dir", str(state_dir), "--approved"]
        )
        == 1
    )
    assert "active runtime pointer is missing" in capsys.readouterr().err

    assert cli.main(["runtime", "bootstrap", "uninstall", "--state-dir", str(state_dir)]) == 1
    assert "bootstrap uninstall requires approval" in capsys.readouterr().err

    assert (
        cli.main(
            ["runtime", "bootstrap", "uninstall", "--state-dir", str(state_dir), "--approved"]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["status"] == "uninstalled"
    # The transaction records land in the store the CLI was told to use: a
    # handler that forwarded a different directory would report the same
    # status and leave the records somewhere else.
    assert (state_dir / "bootstrap-transactions" / "latest.json").is_file()
    assert list((state_dir / "bootstrap-transactions" / "records").iterdir())


def test_the_cli_artifact_verify_reports_one_verified_artifact(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from mcp_broker import cli

    artifact = _write_zip(tmp_path / "runtime.zip")

    assert cli.main(
        [
            "runtime",
            "artifact-verify",
            "--artifact",
            str(artifact),
            "--digest",
            _sha256(artifact),
        ]
    ) == 0

    report = json.loads(capsys.readouterr().out)
    assert report["artifact_path"] == str(artifact)
    assert report["archive_format"] == "zip"
    assert report["digest_algorithm"] == "sha256"
    assert report["digest_verified"] is True
    assert report["members_checked"] == 1
    assert report["safe_to_activate"] is True


def test_the_cli_artifact_verify_reads_a_metadata_file(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from mcp_broker import cli

    metadata = _write_runtime_metadata(tmp_path)

    assert cli.main(["runtime", "artifact-verify", "--metadata", str(metadata)]) == 0

    printed = capsys.readouterr().out
    assert printed.startswith('{"archive_format": "zip", "artifact_path": ')
    report = json.loads(printed)
    assert report["metadata_path"] == str(metadata)
    assert report["entrypoint"] == ENTRYPOINT
    assert report["version"] == VERSION
    assert report["safe_to_activate"] is True


def test_the_cli_artifact_verify_refuses_ambiguous_inputs(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from mcp_broker import cli

    artifact = _write_zip(tmp_path / "runtime.zip")
    metadata = tmp_path / "runtime-metadata.json"

    assert (
        cli.main(
            [
                "runtime",
                "artifact-verify",
                "--metadata",
                str(metadata),
                "--artifact",
                str(artifact),
            ]
        )
        == 1
    )
    assert capsys.readouterr().err == (
        "runtime artifact verification accepts either --metadata or --artifact with --digest\n"
    )

    assert (
        cli.main(
            [
                "runtime",
                "artifact-verify",
                "--metadata",
                str(metadata),
                "--digest",
                _sha256(artifact),
            ]
        )
        == 1
    )
    assert capsys.readouterr().err == (
        "runtime artifact verification accepts either --metadata or --artifact with --digest\n"
    )


@pytest.mark.parametrize(
    "argv",
    [
        pytest.param(["runtime", "artifact-verify"], id="no-inputs"),
        pytest.param(
            ["runtime", "artifact-verify", "--artifact", "runtime.zip"],
            id="artifact-without-digest",
        ),
        pytest.param(
            ["runtime", "artifact-verify", "--digest", "sha256:abc"],
            id="digest-without-artifact",
        ),
    ],
)
def test_the_cli_artifact_verify_requires_both_artifact_and_digest(
    argv: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    from mcp_broker import cli

    assert cli.main(argv) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "runtime artifact verification requires --artifact and --digest\n"


def test_the_cli_artifact_verify_reports_a_verifier_error(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from mcp_broker import cli

    artifact = _write_zip(tmp_path / "runtime.zip")

    assert (
        cli.main(
            [
                "runtime",
                "artifact-verify",
                "--artifact",
                str(artifact),
                "--digest",
                "sha256:" + "0" * 64,
            ]
        )
        == 1
    )

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "digest mismatch" in captured.err


BREAK_GLASS_CREATE_ARGV = [
    "break-glass",
    "create",
    "--state-dir",
    "state",
    "--reason",
    "incident",
    "--operator",
    "oncall",
    "--expires-at",
    "2026-11-26T00:00:00Z",
    "--bypass-policy",
    "policy.yaml",
]


def _without_flag(argv: list[str], flag: str) -> list[str]:
    index = argv.index(flag)
    return argv[:index] + argv[index + 2 :]


MISSING_FLAG_CASES = [
    pytest.param(["runtime", "launch-plan"], "--state-dir", id="runtime-launch-plan"),
    *[
        pytest.param(
            _without_flag(BREAK_GLASS_CREATE_ARGV, flag),
            flag,
            id=f"break-glass-create-{flag}",
        )
        for flag in ("--state-dir", "--reason", "--operator", "--expires-at", "--bypass-policy")
    ],
]


@pytest.mark.parametrize(("argv", "flag"), MISSING_FLAG_CASES)
def test_the_cli_names_each_required_flag_that_is_missing(
    argv: list[str],
    flag: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exc_info:
        _parse(argv)

    assert exc_info.value.code == 2
    assert f"the following arguments are required: {flag}" in capsys.readouterr().err


def test_the_cli_bundle_validate_runs_the_bundle_loader(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from mcp_broker import cli
    from tests.support.bundles import write_signed_bundle

    bundle = write_signed_bundle(tmp_path / "bundle.json")

    assert cli.main(["bundle", "validate", "--bundle", str(bundle)]) == 0
    assert capsys.readouterr().out == (
        f"bundle validated: {bundle} (personal-local 2026.07.01)\n"
    )


def test_the_cli_deployment_commands_stage_roll_back_and_recover(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from mcp_broker import cli
    from tests.support.bundles import write_signed_bundle

    bundle = write_signed_bundle(tmp_path / "bundle.json")
    state_dir = tmp_path / "state"

    assert (
        cli.main(["deployment", "stage", "--bundle", str(bundle), "--state-dir", str(state_dir)])
        == 0
    )
    staged = capsys.readouterr().out
    assert staged.startswith(f"deployment staged: {bundle} (personal-local-2026.07.01-")
    assert staged.endswith(")\n")

    assert cli.main(["deployment", "rollback", "--state-dir", str(state_dir)]) == 1
    assert capsys.readouterr().out == "previous deployment pointer is missing\n"

    assert cli.main(["deployment", "recover", "--state-dir", str(state_dir)]) == 0
    recovered = capsys.readouterr().out
    assert recovered.startswith("deployment recovery: active=personal-local-2026.07.01-")
    assert recovered.endswith(" recovered=False\n")


def test_the_cli_deployment_rollback_returns_to_the_previous_deployment(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from mcp_broker import cli
    from tests.support.bundles import minimal_bundle, write_signed_bundle

    first = write_signed_bundle(tmp_path / "first.json")
    second_bundle = minimal_bundle()
    second_bundle["version"] = "2026.07.02"
    second = write_signed_bundle(tmp_path / "second.json", second_bundle)
    state_dir = tmp_path / "state"

    staged_ids: list[str] = []
    for bundle in (first, second):
        assert (
            cli.main(
                ["deployment", "stage", "--bundle", str(bundle), "--state-dir", str(state_dir)]
            )
            == 0
        )
        staged = capsys.readouterr().out
        assert staged.startswith(f"deployment staged: {bundle} (")
        assert staged.endswith(")\n")
        staged_ids.append(staged.rstrip("\n").rsplit("(", 1)[1][:-1])
    first_id, second_id = staged_ids
    assert first_id.startswith("personal-local-2026.07.01-")
    assert second_id.startswith("personal-local-2026.07.02-")

    assert cli.main(["deployment", "rollback", "--state-dir", str(state_dir)]) == 0
    assert capsys.readouterr().out == (
        f"deployment rolled back: {first_id} previous={second_id}\n"
    )

    assert cli.main(["deployment", "recover", "--state-dir", str(state_dir)]) == 0
    assert capsys.readouterr().out == (
        f"deployment recovery: active={first_id} recovered=False\n"
    )


def test_the_cli_service_plan_runs_the_template_renderer(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from mcp_broker import cli

    runtime_root = tmp_path / "runtime"
    assert (
        cli.main(
            [
                "service",
                "plan",
                "--platform",
                "linux",
                "--runtime-root",
                str(runtime_root),
                "--socket-path",
                str(runtime_root / "broker.sock"),
                "--config",
                str(runtime_root / "broker.yaml"),
                "--daemon-command",
                "mcp-broker-daemon",
                "--home-dir",
                str(tmp_path / "home"),
            ]
        )
        == 0
    )

    plan = json.loads(capsys.readouterr().out)
    assert plan["platform"] == "linux"
    assert plan["service_manager"] == "systemd-user"
    assert plan["would_mutate"] is False
    assert plan["dry_run"] is True
    assert plan["command_args"] == [
        "mcp-broker-daemon",
        "serve",
        "--runtime-root",
        str(runtime_root),
        "--socket-path",
        str(runtime_root / "broker.sock"),
        "--config",
        str(runtime_root / "broker.yaml"),
    ]
    assert plan["render_path"] == str(runtime_root / "renders" / "mcp-broker.service")
    assert plan["target_path"] == str(
        tmp_path / "home" / ".config" / "systemd" / "user" / "mcp-broker.service"
    )

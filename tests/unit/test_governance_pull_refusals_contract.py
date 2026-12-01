"""The exact refusal a governance pull or apply gives for each bad input."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

import pytest

from mcp_broker.governance_pull import (
    GovernancePullError,
    _safe_cache_part,
    apply_cached_bundle,
    main,
    pull_assigned_bundle,
)
from tests.support.argparse_output import without_ansi
from tests.support.governance_pull import AUTH_REF, approval, assigned_bundle, entry_names


pytestmark = pytest.mark.unit


def _refusal(
    tmp_path: Path,
    *,
    change: Callable[[dict[str, Any]], None] = lambda decision: None,
    source_url: str | None = None,
    auth_ref: str = AUTH_REF,
    auth_present: bool = True,
    bundle_id: str = "personal-local",
) -> str:
    """Pull once with one thing wrong and return the refusal text."""
    bundle_path, decision = assigned_bundle(tmp_path / "source", bundle_id=bundle_id)
    change(decision)
    with pytest.raises(GovernancePullError) as raised:
        pull_assigned_bundle(
            source_url=bundle_path.as_uri() if source_url is None else source_url,
            assignment_decision=decision,
            state_dir=tmp_path / "state",
            auth_ref=auth_ref,
            auth_present=auth_present,
        )
    assert not (tmp_path / "state").exists()
    return str(raised.value)


@pytest.mark.parametrize(
    ("auth_ref", "auth_present"),
    [("", True), ("   ", True), (AUTH_REF, False), ("keychain:governance-fetch", False)],
)
def test_pull_without_auth_is_refused_as_auth_required(
    tmp_path: Path,
    auth_ref: str,
    auth_present: bool,
) -> None:
    refusal = _refusal(tmp_path, auth_ref=auth_ref, auth_present=auth_present)

    assert refusal == "governance fetch auth is required"


@pytest.mark.parametrize(
    "auth_ref",
    ["plain:GOVERNANCE_FETCH_TOKEN", "ENV:GOVERNANCE_FETCH_TOKEN", "KEYCHAIN:governance-fetch"],
)
def test_pull_with_an_unknown_auth_scheme_names_the_two_accepted_schemes(
    tmp_path: Path,
    auth_ref: str,
) -> None:
    refusal = _refusal(tmp_path, auth_ref=auth_ref)

    assert refusal == "governance fetch auth_ref must use env: or keychain:"


def _drop_assignment_id(decision: dict[str, Any]) -> None:
    del decision["assignment_id"]


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (
            lambda decision: decision.update({"schema_version": 99}),
            "unsupported assignment decision schema_version",
        ),
        (lambda decision: decision.update({"assignment_id": ""}), "assignment_id is required"),
        (lambda decision: decision.update({"assignment_id": "  "}), "assignment_id is required"),
        (lambda decision: decision.update({"assignment_id": None}), "assignment_id is required"),
        (_drop_assignment_id, "assignment_id is required"),
        (lambda decision: decision.update({"target": None}), "assignment target is required"),
        (
            lambda decision: decision["target"].update({"digest": None}),
            "assignment target digest is required",
        ),
    ],
)
def test_pull_refuses_a_malformed_assignment_decision_by_name(
    tmp_path: Path,
    change: Callable[[dict[str, Any]], None],
    expected: str,
) -> None:
    assert _refusal(tmp_path, change=change) == expected


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (
            lambda decision: decision["target"].update({"bundle_id": "other-bundle"}),
            "assigned bundle target mismatch",
        ),
        (
            lambda decision: decision["target"].update({"version": "2099.01.01"}),
            "assigned bundle target mismatch",
        ),
        (
            lambda decision: decision["target"]["digest"].update({"algorithm": "sha512"}),
            "assigned bundle digest mismatch",
        ),
        (
            lambda decision: decision["target"]["digest"].update({"value": "f" * 64}),
            "assigned bundle digest mismatch",
        ),
    ],
)
def test_pull_refuses_a_bundle_that_differs_from_its_assignment(
    tmp_path: Path,
    change: Callable[[dict[str, Any]], None],
    expected: str,
) -> None:
    assert _refusal(tmp_path, change=change) == expected


@pytest.mark.parametrize(
    "source_url",
    [
        "ftp://localhost/bundle.json",
        "http://example.invalid/bundle.json",
        "https://example.invalid/bundle.json",
        "bundle.json",
    ],
)
def test_pull_refuses_a_source_that_is_neither_a_file_nor_localhost(
    tmp_path: Path,
    source_url: str,
) -> None:
    refusal = _refusal(tmp_path, source_url=source_url)

    assert refusal == "governance fetch supports only file:// or localhost URLs"


def test_pull_names_the_missing_source_file(tmp_path: Path) -> None:
    missing = tmp_path / "missing.json"

    refusal = _refusal(tmp_path, source_url=missing.as_uri())

    assert refusal == f"governance bundle source not found: {missing}"


@pytest.mark.parametrize("unsafe", ["team/local", "../escape", "", "a b", "bundle\n"])
def test_a_cache_path_part_outside_the_safe_alphabet_is_refused(unsafe: str) -> None:
    with pytest.raises(GovernancePullError) as raised:
        _safe_cache_part(unsafe)

    assert str(raised.value) == "unsafe governance cache field"


def test_a_safe_cache_path_part_is_returned_unchanged() -> None:
    assert _safe_cache_part("personal-local_2026.07.01") == "personal-local_2026.07.01"


def test_pull_refuses_a_bundle_whose_id_would_escape_the_cache(tmp_path: Path) -> None:
    refusal = _refusal(tmp_path, bundle_id="../escape")

    assert refusal.startswith("schema validation failed: bundle_id: '../escape' does not match ")
    assert not (tmp_path / "escape").exists()


@pytest.mark.parametrize(
    ("approval_update", "expected"),
    [
        ({"schema_version": 99}, "unsupported approval schema_version"),
        ({"approved": False}, "local approval is required"),
        ({"approved": "yes"}, "local approval is required"),
        ({"approved_by": ""}, "approval field is required: approved_by"),
        ({"reason": ""}, "approval field is required: reason"),
        ({"assignment_id": ""}, "approval field is required: assignment_id"),
        ({"target": {}}, "approval field is required: target"),
        (
            {"assignment_id": "other-assignment"},
            "approval assignment does not match pull record",
        ),
        ({"target": {"bundle_id": "other"}}, "approval target does not match pull record"),
    ],
)
def test_apply_refuses_an_approval_by_naming_what_is_wrong(
    tmp_path: Path,
    approval_update: dict[str, object],
    expected: str,
) -> None:
    bundle_path, decision = assigned_bundle(tmp_path / "source")
    state_dir = tmp_path / "state"
    pull_report = pull_assigned_bundle(
        source_url=bundle_path.as_uri(),
        assignment_decision=decision,
        state_dir=state_dir,
        auth_ref=AUTH_REF,
        auth_present=True,
    )

    with pytest.raises(GovernancePullError) as raised:
        apply_cached_bundle(
            pull_record_path=Path(pull_report["cache_record_path"]),
            state_dir=state_dir,
            approval_record={**approval(decision), **approval_update},
        )

    assert str(raised.value) == expected
    assert entry_names(state_dir) == ["governance-pull"]


def test_cli_refuses_a_decision_file_that_starts_with_a_byte_order_mark(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bundle_path, decision = assigned_bundle(tmp_path / "source")
    decision_path = tmp_path / "decision.json"
    decision_path.write_bytes(b"\xef\xbb\xbf" + json.dumps(decision).encode("utf-8"))

    status = main(
        [
            "pull",
            "--source",
            bundle_path.as_uri(),
            "--assignment-decision",
            str(decision_path),
            "--state-dir",
            str(tmp_path / "state"),
            "--auth-ref",
            AUTH_REF,
            "--auth-present",
        ]
    )

    assert status == 1
    assert capsys.readouterr().out.startswith("Unexpected UTF-8 BOM")
    assert not (tmp_path / "state").exists()


COMMAND_OPTIONS = {
    "pull": ("--source", "--assignment-decision", "--state-dir", "--auth-ref"),
    "apply": ("--pull-record", "--state-dir", "--approval"),
    "rollback": ("--state-dir",),
}


@pytest.mark.parametrize(
    ("command", "omitted"),
    [(command, option) for command, options in COMMAND_OPTIONS.items() for option in options],
)
def test_cli_exits_with_usage_when_a_required_option_is_missing(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    command: str,
    omitted: str,
) -> None:
    argv = [command]
    for option in COMMAND_OPTIONS[command]:
        if option != omitted:
            argv.extend([option, str(tmp_path / f"absent{option}")])

    with pytest.raises(SystemExit) as exited:
        main(argv)

    assert exited.value.code == 2
    error_line = without_ansi(capsys.readouterr().err).rstrip().splitlines()[-1]
    assert error_line.endswith(f"error: the following arguments are required: {omitted}")
    assert entry_names(tmp_path) == []


def test_cli_help_describes_the_tool_and_each_command(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exited:
        main(["--help"])

    assert exited.value.code == 0
    # Whitespace is folded so the terminal width cannot move the words.
    help_words = " ".join(without_ansi(capsys.readouterr().out).split())
    assert (
        " ... Pull, apply, and roll back governance bundles "
        "positional arguments: {pull,apply,rollback} "
        "pull Fetch an assigned governance bundle into cache "
        "apply Apply a cached governance bundle after approval "
        "rollback Roll back the active governance deployment "
    ) in help_words


def test_cli_exits_with_usage_when_no_command_is_given(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exited:
        main([])

    assert exited.value.code == 2
    error_line = without_ansi(capsys.readouterr().err).rstrip().splitlines()[-1]
    assert error_line.endswith("error: the following arguments are required: governance_command")

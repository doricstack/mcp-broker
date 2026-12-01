"""What a governance pull, apply and rollback leave on disk and report."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mcp_broker.governance_pull import (
    _unlink_if_temp,
    apply_cached_bundle,
    main,
    pull_assigned_bundle,
    rollback_governance_bundle,
)
from tests.support.governance_pull import (
    AUTH_REF,
    approval,
    assigned_bundle,
    entry_names,
    write_json,
)


pytestmark = pytest.mark.unit


def _pull(bundle_path: Path, decision: dict, state_dir: Path, auth_ref: str = AUTH_REF) -> dict:
    return pull_assigned_bundle(
        source_url=bundle_path.as_uri(),
        assignment_decision=decision,
        state_dir=state_dir,
        auth_ref=auth_ref,
        auth_present=True,
    )


def _cache_dir(state_dir: Path, decision: dict) -> Path:
    target = decision["target"]
    return (
        state_dir
        / "governance-pull"
        / "cache"
        / target["bundle_id"]
        / target["version"]
        / target["digest"]["value"]
    )


def test_pull_caches_the_bundle_under_its_id_version_and_digest(tmp_path: Path) -> None:
    bundle_path, decision = assigned_bundle(tmp_path / "source")
    state_dir = tmp_path / "state"

    report = _pull(bundle_path, decision, state_dir)

    cache_dir = _cache_dir(state_dir, decision)
    assert report == {
        "schema_version": 1,
        "action": "pull",
        "assignment_id": "team-stable-ring",
        "target": decision["target"],
        "cached_bundle_path": str(cache_dir / "bundle.json"),
        "cache_record_path": str(cache_dir / "pull-record.json"),
        "auth": {"required": True, "auth_ref": AUTH_REF, "secret_stored": False},
        "changed_runtime_state": False,
    }
    assert entry_names(cache_dir) == ["bundle.json", "pull-record.json"]
    assert (cache_dir / "bundle.json").read_bytes() == bundle_path.read_bytes()


def test_pull_from_a_file_leaves_the_source_and_creates_only_the_cache(tmp_path: Path) -> None:
    bundle_path, decision = assigned_bundle(tmp_path / "source")
    source_bytes = bundle_path.read_bytes()
    state_dir = tmp_path / "state"

    _pull(bundle_path, decision, state_dir)

    assert bundle_path.read_bytes() == source_bytes
    assert entry_names(state_dir) == ["governance-pull"]
    assert entry_names(state_dir / "governance-pull") == ["cache"]


def test_pull_record_names_the_source_target_and_auth_reference(tmp_path: Path) -> None:
    bundle_path, decision = assigned_bundle(tmp_path / "source")
    state_dir = tmp_path / "state"

    report = _pull(bundle_path, decision, state_dir)

    record_text = Path(report["cache_record_path"]).read_text(encoding="utf-8")
    record = json.loads(record_text)
    assert record == {
        "schema_version": 1,
        "assignment_id": "team-stable-ring",
        "source": {"scheme": "file", "localhost_only": True},
        "target": decision["target"],
        "cached_bundle_path": report["cached_bundle_path"],
        "auth": {"required": True, "auth_ref": AUTH_REF, "secret_stored": False},
        "changed_runtime_state": False,
    }


def test_pull_record_is_sorted_two_space_json_with_a_final_newline(tmp_path: Path) -> None:
    bundle_path, decision = assigned_bundle(tmp_path / "source")

    report = _pull(bundle_path, decision, tmp_path / "state")

    record_text = Path(report["cache_record_path"]).read_text(encoding="utf-8")
    record = json.loads(record_text)
    assert record_text == json.dumps(record, indent=2, sort_keys=True) + "\n"
    assert list(record) == sorted(record)
    assert record_text.splitlines()[1].startswith('  "')


def test_pull_reads_a_utf8_decision_and_escapes_it_in_the_record(tmp_path: Path) -> None:
    bundle_path, decision = assigned_bundle(tmp_path / "source", assignment_id="équipe-stable")
    decision_path = write_json(tmp_path / "decision.json", decision)
    assert "équipe".encode("utf-8") in decision_path.read_bytes()
    state_dir = tmp_path / "state"

    status = main(
        [
            "pull",
            "--source",
            bundle_path.as_uri(),
            "--assignment-decision",
            str(decision_path),
            "--state-dir",
            str(state_dir),
            "--auth-ref",
            AUTH_REF,
            "--auth-present",
        ]
    )

    record_bytes = (_cache_dir(state_dir, decision) / "pull-record.json").read_bytes()
    assert status == 0
    assert json.loads(record_bytes)["assignment_id"] == "équipe-stable"
    assert record_bytes.isascii()
    assert b"\\u00e9quipe-stable" in record_bytes


def test_pull_twice_into_one_state_dir_gives_the_same_report(tmp_path: Path) -> None:
    bundle_path, decision = assigned_bundle(tmp_path / "source")
    state_dir = tmp_path / "state"

    first = _pull(bundle_path, decision, state_dir)
    second = _pull(bundle_path, decision, state_dir)

    assert second == first
    assert entry_names(_cache_dir(state_dir, decision)) == ["bundle.json", "pull-record.json"]


def test_pull_accepts_a_keychain_auth_reference(tmp_path: Path) -> None:
    bundle_path, decision = assigned_bundle(tmp_path / "source")

    report = _pull(bundle_path, decision, tmp_path / "state", auth_ref="keychain:governance-fetch")

    assert report["auth"] == {
        "required": True,
        "auth_ref": "keychain:governance-fetch",
        "secret_stored": False,
    }


def test_pull_lowercases_the_assigned_digest_before_caching(tmp_path: Path) -> None:
    bundle_path, decision = assigned_bundle(tmp_path / "source")
    lower_digest = decision["target"]["digest"]["value"]
    assert lower_digest != lower_digest.upper()
    decision["target"]["digest"]["value"] = lower_digest.upper()
    state_dir = tmp_path / "state"

    report = _pull(bundle_path, decision, state_dir)

    assert report["target"]["digest"] == {"algorithm": "sha256", "value": lower_digest}
    assert Path(report["cached_bundle_path"]).parent.name == lower_digest


def test_apply_and_rollback_report_the_deployments_they_changed(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    first_bundle, first_decision = assigned_bundle(tmp_path / "first", version="2026.07.01")
    second_bundle, second_decision = assigned_bundle(tmp_path / "second", version="2026.07.02")
    first_pull = _pull(first_bundle, first_decision, state_dir)
    second_pull = _pull(second_bundle, second_decision, state_dir)

    first_apply = apply_cached_bundle(
        pull_record_path=Path(first_pull["cache_record_path"]),
        state_dir=state_dir,
        approval_record=approval(first_decision),
    )
    second_apply = apply_cached_bundle(
        pull_record_path=Path(second_pull["cache_record_path"]),
        state_dir=state_dir,
        approval_record=approval(second_decision),
    )
    rollback = rollback_governance_bundle(state_dir)

    assert first_apply["deployment_id"] != second_apply["deployment_id"]
    assert second_apply == {
        "schema_version": 1,
        "action": "apply",
        "deployment_id": second_apply["deployment_id"],
        "bundle_id": "personal-local",
        "bundle_version": "2026.07.02",
        "changed_runtime_state": True,
    }
    assert rollback == {
        "schema_version": 1,
        "action": "rollback",
        "active_deployment_id": first_apply["deployment_id"],
        "previous_deployment_id": second_apply["deployment_id"],
        "changed_runtime_state": True,
    }
    active = json.loads((state_dir / "deployments" / "active.json").read_text(encoding="utf-8"))
    assert active["deployment_id"] == first_apply["deployment_id"]


def test_temp_cleanup_accepts_a_temp_file_that_is_already_gone(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    temp_dir = state_dir / "governance-pull" / "tmp"
    temp_dir.mkdir(parents=True)
    present = temp_dir / "fetched"
    present.write_bytes(b"{}")
    missing = temp_dir / "already-removed"

    _unlink_if_temp(present, state_dir)
    _unlink_if_temp(missing, state_dir)

    assert entry_names(temp_dir) == []


def test_temp_cleanup_never_removes_a_file_outside_the_temp_directory(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    operator_file = tmp_path / "operator-bundle.json"
    operator_file.write_bytes(b"{}")
    cached_file = state_dir / "governance-pull" / "cache" / "bundle.json"
    cached_file.parent.mkdir(parents=True)
    cached_file.write_bytes(b"{}")

    _unlink_if_temp(operator_file, state_dir)
    _unlink_if_temp(cached_file, state_dir)

    assert operator_file.read_bytes() == b"{}"
    assert cached_file.read_bytes() == b"{}"


def test_cli_prints_one_exact_line_for_pull_apply_and_rollback(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state_dir = tmp_path / "state"
    deployment_ids = []
    for version in ("2026.07.01", "2026.07.02"):
        bundle_path, decision = assigned_bundle(tmp_path / version, version=version)
        decision_path = write_json(tmp_path / f"decision-{version}.json", decision)
        approval_path = write_json(tmp_path / f"approval-{version}.json", approval(decision))
        record_path = _cache_dir(state_dir, decision) / "pull-record.json"

        pull_status = main(
            [
                "pull",
                "--source",
                bundle_path.as_uri(),
                "--assignment-decision",
                str(decision_path),
                "--state-dir",
                str(state_dir),
                "--auth-ref",
                AUTH_REF,
                "--auth-present",
            ]
        )
        pull_output = capsys.readouterr().out
        apply_status = main(
            [
                "apply",
                "--pull-record",
                str(record_path),
                "--state-dir",
                str(state_dir),
                "--approval",
                str(approval_path),
            ]
        )
        apply_output = capsys.readouterr().out
        active = json.loads(
            (state_dir / "deployments" / "active.json").read_text(encoding="utf-8")
        )
        deployment_ids.append(active["deployment_id"])

        assert (pull_status, apply_status) == (0, 0)
        assert pull_output == (
            f"governance bundle pulled: personal-local {version} record={record_path}\n"
        )
        assert apply_output == f"governance bundle applied: {active['deployment_id']}\n"

    rollback_status = main(["rollback", "--state-dir", str(state_dir)])

    assert rollback_status == 0
    assert capsys.readouterr().out == (
        f"governance bundle rolled back: {deployment_ids[0]} previous={deployment_ids[1]}\n"
    )

"""Governance pull against a real localhost bundle source, and the real CLI."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler
import inspect
import json
import os
from pathlib import Path
import subprocess
import sys
import threading

import pytest

from mcp_broker.governance_pull import (
    FETCH_TIMEOUT_SECONDS,
    GovernancePullError,
    _fetch_localhost_url,
    pull_assigned_bundle,
)
from tests.support.governance_pull import (
    AUTH_REF,
    assigned_bundle,
    bundle_source,
    entry_names,
    serving,
    write_json,
)
from tests.support.refused_resources import no_room_in_files
from tests.support.repo_paths import repo_root


pytestmark = pytest.mark.journey

ROOT = repo_root()
STALL_LIMIT_SECONDS = 1.5
ASCII_LOCALE = {"LC_ALL": "C", "LANG": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0"}


def _pull(source_url: str, decision: dict, state_dir: Path) -> dict:
    return pull_assigned_bundle(
        source_url=source_url,
        assignment_decision=decision,
        state_dir=state_dir,
        auth_ref=AUTH_REF,
        auth_present=True,
    )


def test_pull_from_localhost_caches_the_served_bundle_and_clears_its_temp_file(
    tmp_path: Path,
) -> None:
    bundle_path, decision = assigned_bundle(tmp_path / "source")
    state_dir = tmp_path / "state"
    seen_headers: list[dict[str, str]] = []

    with serving(bundle_source(bundle_path.read_bytes(), seen_headers)) as base_url:
        report = _pull(f"{base_url}/bundle.json", decision, state_dir)

    record = json.loads(Path(report["cache_record_path"]).read_text(encoding="utf-8"))
    assert record["source"] == {"scheme": "http", "localhost_only": True}
    assert Path(report["cached_bundle_path"]).read_bytes() == bundle_path.read_bytes()
    assert entry_names(state_dir) == ["governance-pull"]
    assert entry_names(state_dir / "governance-pull") == ["cache", "tmp"]
    assert entry_names(state_dir / "governance-pull" / "tmp") == []


def test_fetch_marks_its_request_with_the_governance_fetch_header(tmp_path: Path) -> None:
    bundle_path, decision = assigned_bundle(tmp_path / "source")
    seen_headers: list[dict[str, str]] = []

    with serving(bundle_source(bundle_path.read_bytes(), seen_headers)) as base_url:
        _pull(f"{base_url}/bundle.json", decision, tmp_path / "state")

    assert len(seen_headers) == 1
    assert seen_headers[0].get("x-mcp-broker-governance-fetch") == "present"


def test_a_second_localhost_pull_into_the_same_state_dir_succeeds(tmp_path: Path) -> None:
    bundle_path, decision = assigned_bundle(tmp_path / "source")
    state_dir = tmp_path / "state"
    seen_headers: list[dict[str, str]] = []

    with serving(bundle_source(bundle_path.read_bytes(), seen_headers)) as base_url:
        first = _pull(f"{base_url}/bundle.json", decision, state_dir)
        second = _pull(f"{base_url}/bundle.json", decision, state_dir)

    assert second == first
    assert len(seen_headers) == 2
    assert entry_names(state_dir / "governance-pull" / "tmp") == []


def test_fetch_writes_the_response_into_the_pull_temp_directory(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    payload = b'{"served": "bytes \xc3\xa9"}'

    with serving(bundle_source(payload, [])) as base_url:
        fetched = _fetch_localhost_url(source_url=f"{base_url}/bundle.json", state_dir=state_dir)

    try:
        assert fetched.parent == state_dir / "governance-pull" / "tmp"
        assert fetched.read_bytes() == payload
    finally:
        fetched.unlink()


def test_each_fetch_writes_its_own_file_so_two_pulls_cannot_take_each_others(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"

    with serving(bundle_source(b'{"served": "bytes"}', [])) as base_url:
        url = f"{base_url}/bundle.json"
        first = _fetch_localhost_url(source_url=url, state_dir=state_dir)
        second = _fetch_localhost_url(source_url=url, state_dir=state_dir)

    try:
        assert first != second
        assert first.read_bytes() == second.read_bytes() == b'{"served": "bytes"}'
    finally:
        first.unlink(missing_ok=True)
        second.unlink(missing_ok=True)


def test_a_fetched_bundle_refused_for_its_digest_leaves_no_temp_file(tmp_path: Path) -> None:
    bundle_path, decision = assigned_bundle(tmp_path / "source")
    decision["target"]["digest"]["value"] = "f" * 64
    state_dir = tmp_path / "state"

    with serving(bundle_source(bundle_path.read_bytes(), [])) as base_url:
        with pytest.raises(GovernancePullError) as raised:
            _pull(f"{base_url}/bundle.json", decision, state_dir)

    assert str(raised.value) == "assigned bundle digest mismatch"
    assert entry_names(state_dir / "governance-pull") == ["tmp"]
    assert entry_names(state_dir / "governance-pull" / "tmp") == []


def test_a_fetched_document_that_is_not_a_bundle_leaves_no_temp_file(tmp_path: Path) -> None:
    _bundle_path, decision = assigned_bundle(tmp_path / "source")
    state_dir = tmp_path / "state"

    with serving(bundle_source(b"{}", [])) as base_url:
        with pytest.raises(GovernancePullError):
            _pull(f"{base_url}/bundle.json", decision, state_dir)

    assert entry_names(state_dir / "governance-pull") == ["tmp"]
    assert entry_names(state_dir / "governance-pull" / "tmp") == []


def test_an_https_localhost_source_is_fetched_rather_than_refused(tmp_path: Path) -> None:
    bundle_path, decision = assigned_bundle(tmp_path / "source")
    state_dir = tmp_path / "state"

    # The loopback source speaks plain HTTP, so the TLS handshake fails for real.
    with serving(bundle_source(bundle_path.read_bytes(), [])) as base_url:
        https_url = base_url.replace("http://", "https://", 1)
        with pytest.raises(GovernancePullError) as raised:
            _pull(f"{https_url}/bundle.json", decision, state_dir)

    assert str(raised.value).startswith("governance fetch failed: ")
    assert entry_names(state_dir / "governance-pull" / "tmp") == []


def test_a_closed_localhost_port_is_reported_as_a_failed_fetch(tmp_path: Path) -> None:
    _bundle_path, decision = assigned_bundle(tmp_path / "source")
    with serving(bundle_source(b"", [])) as base_url:
        closed_url = base_url

    with pytest.raises(GovernancePullError) as raised:
        _pull(f"{closed_url}/bundle.json", decision, tmp_path / "state")

    assert str(raised.value).startswith("governance fetch failed: ")
    assert isinstance(raised.value.__cause__, OSError)


def test_a_source_that_stalls_past_the_fetch_deadline_is_a_failed_fetch(tmp_path: Path) -> None:
    release = threading.Event()

    class _Stalled(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            release.wait(timeout=STALL_LIMIT_SECONDS)
            try:
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")
            except OSError:
                return

        def log_message(self, format: str, *args: object) -> None:
            return

    state_dir = tmp_path / "state"
    with serving(_Stalled) as base_url:
        try:
            with pytest.raises(GovernancePullError) as raised:
                _fetch_localhost_url(
                    source_url=f"{base_url}/bundle.json",
                    state_dir=state_dir,
                    timeout_seconds=0.2,
                )
        finally:
            release.set()

    assert isinstance(raised.value.__cause__, TimeoutError)
    assert entry_names(state_dir / "governance-pull" / "tmp") == []


def test_fetch_waits_ten_seconds_for_a_source_unless_told_otherwise() -> None:
    parameters = inspect.signature(_fetch_localhost_url).parameters

    assert FETCH_TIMEOUT_SECONDS == 10
    assert parameters["timeout_seconds"].default == 10


def test_a_fetch_that_cannot_be_written_leaves_no_temp_file(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"

    with serving(bundle_source(b'{"served": "bytes"}', [])) as base_url:
        with no_room_in_files(), pytest.raises(GovernancePullError) as raised:
            _fetch_localhost_url(source_url=f"{base_url}/bundle.json", state_dir=state_dir)

    assert str(raised.value).startswith("governance fetch failed: ")
    assert isinstance(raised.value.__cause__, OSError)
    assert entry_names(state_dir / "governance-pull" / "tmp") == []


@pytest.mark.parametrize("absent", ["removed", "null"])
@pytest.mark.parametrize(
    "field_name", ["bundle_id", "version", "channel", "digest.algorithm", "digest.value"]
)
def test_a_target_without_a_required_field_is_refused_by_name(
    tmp_path: Path, field_name: str, absent: str
) -> None:
    bundle_path, decision = assigned_bundle(tmp_path / "source")
    holder = decision["target"]
    *parents, key = field_name.split(".")
    for parent in parents:
        holder = holder[parent]
    if absent == "removed":
        del holder[key]
    else:
        holder[key] = None

    with pytest.raises(GovernancePullError) as raised:
        _pull(bundle_path.as_uri(), decision, tmp_path / "state")

    assert str(raised.value) == f"assignment target field is required: {field_name}"
    assert not (tmp_path / "state").exists()


def test_a_bundle_published_on_another_channel_is_refused(tmp_path: Path) -> None:
    bundle_path, decision = assigned_bundle(tmp_path / "source")
    decision["target"]["channel"] = "another-channel"
    state_dir = tmp_path / "state"

    with pytest.raises(GovernancePullError) as raised:
        _pull(bundle_path.as_uri(), decision, state_dir)

    assert str(raised.value) == "assigned bundle target mismatch"
    assert not (state_dir / "governance-pull" / "cache").exists()
    assert bundle_path.exists()


@pytest.mark.parametrize("spelling", ["relative", "through-a-parent"])
def test_a_state_dir_spelled_any_way_leaves_no_temp_file(tmp_path: Path, spelling: str) -> None:
    bundle_path, decision = assigned_bundle(tmp_path / "source")
    state_dir = tmp_path / "state"
    if spelling == "relative":
        spelled = Path(os.path.relpath(state_dir))
    else:
        (tmp_path / "beside").mkdir()
        spelled = tmp_path / "beside" / ".." / "state"

    with serving(bundle_source(bundle_path.read_bytes(), [])) as base_url:
        _pull(f"{base_url}/bundle.json", decision, spelled)

    assert entry_names(state_dir / "governance-pull" / "tmp") == []


def test_a_file_source_named_through_the_temp_directory_is_kept(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    temp_dir = state_dir / "governance-pull" / "tmp"
    temp_dir.mkdir(parents=True)
    bundle_path, decision = assigned_bundle(tmp_path / "state" / "governance-pull" / "source")
    source_url = f"{temp_dir.as_uri()}/../source/{bundle_path.name}"

    _pull(source_url, decision, state_dir)

    assert bundle_path.exists()


def _run_governance_cli(*args: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "mcp_broker.cli", "governance", *args],
        cwd=ROOT,
        env={**os.environ, **env},
        check=False,
        text=True,
        encoding="utf-8",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=20,
    )


def test_cli_reads_utf8_json_when_the_locale_encoding_is_ascii(tmp_path: Path) -> None:
    locale_probe = subprocess.run(
        [sys.executable, "-c", "import locale; print(locale.getencoding())"],
        env={**os.environ, **ASCII_LOCALE},
        check=True,
        text=True,
        stdout=subprocess.PIPE,
        timeout=20,
    )
    assert "utf" not in locale_probe.stdout.lower()
    bundle_path, decision = assigned_bundle(tmp_path / "source", assignment_id="équipe-stable")
    decision_path = write_json(tmp_path / "decision.json", decision)
    assert "équipe".encode("utf-8") in decision_path.read_bytes()
    state_dir = tmp_path / "state"

    result = _run_governance_cli(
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
        env=ASCII_LOCALE,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    record_path = Path(result.stdout.rsplit("record=", maxsplit=1)[1].strip())
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert record["assignment_id"] == "équipe-stable"

"""The mutation gate reuses a green slice instead of measuring it again.

Each case builds a real git repository holding the files the gate binds, runs the
shipped gate as a process, and reads the receipt store it wrote. The measuring
command is a real script (`MUTATION_GATE_MEASURE`) that leaves mutmut's metadata
behind: Docker and a full mutmut run are what the slice command is a stand-in for,
not anything in this repo, and a red measurement is all the gate needs to read.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
GATE = ROOT / "scripts" / "mutation_gate.py"
pytestmark = pytest.mark.unit

CONTRACT = {
    "schema": 1,
    "receipts_dir": ".mutation-receipts",
    "base_ref": "origin/main",
    "reuse_commands": ["python3 scripts/mutation_gate.py"],
    "full_measure_env": "MUTATION_IGNORE_RECEIPT",
    "scope": {"include": ["src/mcp_broker/**/*.py"]},
}

MEASURE = """#!/bin/bash
set -euo pipefail
printf '%s\\n' "$MUTATION_GATE_SLICE_ID" >> "$MUTATION_GATE_INVOCATIONS"
mkdir -p "$(dirname "$MUTATION_GATE_STATS")"
printf '{"total": 1}\\n' > "$MUTATION_GATE_STATS"
mkdir -p "$MUTATION_GATE_MUTANTS/src/mcp_broker"
if [[ "${MUTATION_GATE_MUTANT_STATUS:-1}" != "empty" ]]; then
  printf '{"exit_code_by_key": {"src__mcp_broker__alpha.py__mutmut_1": %s}}\\n' \\
    "${MUTATION_GATE_MUTANT_STATUS:-1}" \\
    > "$MUTATION_GATE_MUTANTS/src/mcp_broker/alpha.py.meta"
fi
if [[ -n "${MUTATION_GATE_DURING:-}" ]]; then
  cd "$MUTATION_GATE_DURING"
  printf 'VALUE = 1\\n' > src/mcp_broker/gamma.py
  git add -- src/mcp_broker/gamma.py
  git -c user.email=test@example.invalid -c user.name=Test \\
    commit -q -m "committed while the slice was measuring"
fi
"""


def _gate_module():
    spec = importlib.util.spec_from_file_location("mutation_gate_contract", GATE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _bound_files() -> list[str]:
    module = _gate_module()
    bound = set(module.CONFIG_FILES)
    bound |= set(module.SELECTOR_FILES)
    bound |= set(module.LOCKFILE_FILES)
    bound |= set(module.HELPER_FILES)
    return sorted(bound)


def _git(repo: Path, *arguments: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *arguments],
        check=True,
        capture_output=True,
        text=True,
        env={key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
    )


def _commit(repo: Path, message: str, *paths: str) -> None:
    _git(repo, "add", "--", *paths)
    _git(repo, "commit", "-q", "-m", message)


def _repository(tmp_path: Path) -> Path:
    """A real checkout holding every file the gate binds, at one base commit."""
    repo = tmp_path / "repo"
    for relative in _bound_files():
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if relative == ".mutation-gate.json":
            target.write_text(json.dumps(CONTRACT), encoding="utf-8")
        else:
            shutil.copy2(ROOT / relative, target)
    (repo / ".gitignore").write_text(".mutation-receipts/\nvar/\n", encoding="utf-8")
    (repo / "src/mcp_broker/alpha.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "tests/unit").mkdir(parents=True, exist_ok=True)
    (repo / "tests/unit/test_alpha.py").write_text(
        "from mcp_broker.alpha import VALUE\n"
        "\n"
        "\n"
        "def test_value():\n"
        "    assert VALUE == 1\n",
        encoding="utf-8",
    )
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    return repo


def _change_source(repo: Path) -> None:
    (repo / "src/mcp_broker/alpha.py").write_text("VALUE = 2\n", encoding="utf-8")
    _commit(repo, "change alpha", "src/mcp_broker/alpha.py")


def _run_gate(
    repo: Path,
    tmp_path: Path,
    *,
    mutant_status: str = "1",
    extra_env: dict | None = None,
) -> subprocess.CompletedProcess[str]:
    measure = tmp_path / "measure.sh"
    measure.write_text(MEASURE, encoding="utf-8")
    measure.chmod(0o755)
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(
        MCP_BROKER_VERSION="0.0.0",
        MUTATION_GATE_MEASURE=str(measure),
        MUTATION_GATE_INVOCATIONS=str(tmp_path / "invocations.txt"),
        MUTATION_GATE_STATS=str(tmp_path / "stats.json"),
        MUTATION_GATE_MUTANTS=str(tmp_path / "mutants"),
        MUTATION_GATE_MUTANT_STATUS=mutant_status,
    )
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, str(repo / "scripts/mutation_gate.py"), "--repo", str(repo)],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )


def _invocations(tmp_path: Path) -> list[str]:
    path = tmp_path / "invocations.txt"
    if not path.is_file():
        return []
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line]


def _last_verdict(repo: Path) -> dict:
    path = repo / ".mutation-receipts" / "last-verdict.json"
    return json.loads(path.read_text(encoding="utf-8"))


def test_a_green_slice_is_reused_instead_of_measured_again(
    tmp_path: Path,
) -> None:
    repo = _repository(tmp_path)
    _change_source(repo)

    first = _run_gate(repo, tmp_path)
    assert first.returncode == 0, first.stdout + first.stderr
    assert _invocations(tmp_path) == ["src/mcp_broker/alpha.py"]

    second = _run_gate(repo, tmp_path)
    assert second.returncode == 0, second.stdout + second.stderr
    assert _invocations(tmp_path) == ["src/mcp_broker/alpha.py"]
    assert "1 reused, 0 to measure" in second.stdout
    assert _last_verdict(repo)["passed"] is True


def test_a_changed_covering_test_forces_the_slice_to_be_measured_again(
    tmp_path: Path,
) -> None:
    repo = _repository(tmp_path)
    _change_source(repo)
    assert _run_gate(repo, tmp_path).returncode == 0

    test_file = repo / "tests/unit/test_alpha.py"
    test_file.write_text(
        test_file.read_text(encoding="utf-8")
        + "\n\ndef test_value_is_positive():\n    assert VALUE > 0\n",
        encoding="utf-8",
    )
    _commit(repo, "strengthen the covering test", "tests/unit/test_alpha.py")

    second = _run_gate(repo, tmp_path)
    assert second.returncode == 0, second.stdout + second.stderr
    assert _invocations(tmp_path) == ["src/mcp_broker/alpha.py", "src/mcp_broker/alpha.py"]
    assert "0 reused, 1 to measure" in second.stdout


def test_the_full_measure_escape_measures_a_green_slice_again(
    tmp_path: Path,
) -> None:
    repo = _repository(tmp_path)
    _change_source(repo)
    assert _run_gate(repo, tmp_path).returncode == 0

    again = _run_gate(repo, tmp_path, extra_env={"MUTATION_IGNORE_RECEIPT": "1"})

    assert again.returncode == 0, again.stdout + again.stderr
    assert _invocations(tmp_path) == ["src/mcp_broker/alpha.py", "src/mcp_broker/alpha.py"]
    assert "0 reused, 1 to measure" in again.stdout


def test_an_empty_expected_set_is_reported_and_judged_over_zero_slices(
    tmp_path: Path,
) -> None:
    repo = _repository(tmp_path)
    (repo / "docs/note.md").write_text("no mutable source changed\n", encoding="utf-8")
    _commit(repo, "docs only", "docs/note.md")

    result = _run_gate(repo, tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "expected set is empty: 0 changed mutable sources against origin/main" in result.stdout
    assert "passed over 0 expected slice(s)" in result.stdout
    assert _invocations(tmp_path) == []
    assert _last_verdict(repo)["passed"] is True


def _write_carveout_row(repo: Path, relative: str) -> None:
    """Register a whole-file exemption the way the registry binds one: to a digest."""
    digest = hashlib.sha256((repo / relative).read_bytes()).hexdigest()
    registry = repo / "docs/mutation-carveouts.md"
    registry.write_text(
        registry.read_text(encoding="utf-8")
        + "\n| `%s` | whole file | tool-incompatible | mutmut 3.7.0; SHA-256 `%s` |\n"
        % (relative, digest),
        encoding="utf-8",
    )


def test_an_exemption_the_contract_does_not_declare_fails_by_name(
    tmp_path: Path,
) -> None:
    """The gate and the store each drop the file; both have to be told."""
    repo = _repository(tmp_path)
    (repo / "src/mcp_broker/beta.py").write_text("VALUE = 1\n", encoding="utf-8")
    _write_carveout_row(repo, "src/mcp_broker/beta.py")
    _commit(
        repo,
        "carve out a module",
        "src/mcp_broker/beta.py",
        "docs/mutation-carveouts.md",
    )

    result = _run_gate(repo, tmp_path)

    assert result.returncode != 0
    assert (
        "registry-only ['src/mcp_broker/beta.py']" in result.stdout + result.stderr
    )


def test_an_exclusion_the_registry_does_not_back_fails_by_name(
    tmp_path: Path,
) -> None:
    """The store would excuse the file while the gate still measured it."""
    repo = _repository(tmp_path)
    document = json.loads((repo / ".mutation-gate.json").read_text(encoding="utf-8"))
    document["scope"]["exclude"] = ["src/mcp_broker/beta.py"]
    (repo / ".mutation-gate.json").write_text(json.dumps(document), encoding="utf-8")
    _commit(repo, "exclude a file", ".mutation-gate.json")

    result = _run_gate(repo, tmp_path)

    assert result.returncode != 0
    assert "contract-only ['src/mcp_broker/beta.py']" in result.stdout + result.stderr
    assert _invocations(tmp_path) == []


def test_a_declared_exemption_leaves_both_the_manifest_and_the_changed_set(
    tmp_path: Path,
) -> None:
    """With both declarations the file is excused, and no slice is measured for it."""
    repo = _repository(tmp_path)
    (repo / "src/mcp_broker/beta.py").write_text("VALUE = 1\n", encoding="utf-8")
    _write_carveout_row(repo, "src/mcp_broker/beta.py")
    document = json.loads((repo / ".mutation-gate.json").read_text(encoding="utf-8"))
    document["scope"]["exclude"] = ["src/mcp_broker/beta.py"]
    (repo / ".mutation-gate.json").write_text(json.dumps(document), encoding="utf-8")
    _commit(
        repo,
        "carve out a module",
        "src/mcp_broker/beta.py",
        "docs/mutation-carveouts.md",
        ".mutation-gate.json",
    )

    result = _run_gate(repo, tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _invocations(tmp_path) == []
    assert "expected set is empty" in result.stdout


def test_a_gate_that_cannot_name_its_set_invalidates_the_pass_on_disk(
    tmp_path: Path,
) -> None:
    """A pass for this head must not outlive a gate that refused to judge it."""
    repo = _repository(tmp_path)
    _change_source(repo)
    assert _run_gate(repo, tmp_path).returncode == 0
    assert _last_verdict(repo)["passed"] is True

    document = json.loads((repo / ".mutation-gate.json").read_text(encoding="utf-8"))
    document["scope"]["exclude"] = ["src/mcp_broker/ghost.py"]
    (repo / ".mutation-gate.json").write_text(json.dumps(document), encoding="utf-8")

    refused = _run_gate(repo, tmp_path)

    assert refused.returncode == 2, refused.stdout + refused.stderr
    assert "contract-only ['src/mcp_broker/ghost.py']" in refused.stdout + refused.stderr
    published = _last_verdict(repo)
    assert published["passed"] is False
    assert "could not name its expected set" in published["reason"]


def test_a_set_that_changes_while_measuring_is_invalidated_not_judged(
    tmp_path: Path,
) -> None:
    """A carved file's digest is read once; a head the run never saw is not judged."""
    repo = _repository(tmp_path)
    _change_source(repo)
    assert _run_gate(repo, tmp_path).returncode == 0

    result = _run_gate(
        repo,
        tmp_path,
        extra_env={"MUTATION_IGNORE_RECEIPT": "1", "MUTATION_GATE_DURING": str(repo)},
    )

    assert result.returncode == 2, result.stdout + result.stderr
    assert "changed while the run was measuring" in result.stdout + result.stderr
    assert _last_verdict(repo)["passed"] is False


def test_the_gate_refuses_an_exclusion_no_registry_row_backs(tmp_path: Path) -> None:
    """The agreement check must see the mutable set the gate itself enumerated."""
    repo = _repository(tmp_path)
    document = json.loads((repo / ".mutation-gate.json").read_text(encoding="utf-8"))
    document["scope"]["exclude"] = ["src/mcp_broker/*.py"]
    (repo / ".mutation-gate.json").write_text(json.dumps(document), encoding="utf-8")
    _commit(repo, "broaden the contract", ".mutation-gate.json")
    _change_source(repo)

    result = _run_gate(repo, tmp_path)

    assert result.returncode == 2, result.stdout + result.stderr
    assert "excluded-with-no-row" in result.stderr
    assert "src/mcp_broker/alpha.py" in result.stderr
    assert _invocations(tmp_path) == []


def test_a_missing_repo_is_a_gate_error_and_not_a_crash(tmp_path: Path) -> None:
    """A --repo that is not there has no verdict to invalidate; the store has no cwd."""
    missing = tmp_path / "gone"

    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "mutation_gate.py"), "--repo", str(missing)],
        cwd=tmp_path,
        env={key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 2, result.stdout + result.stderr
    assert "cannot be read" in result.stderr
    assert "Traceback" not in result.stderr


def test_a_repo_that_is_a_regular_file_is_a_gate_error_and_not_a_crash(tmp_path: Path) -> None:
    """Existence is not enough: invalidating a file as a checkout raises mid-handler."""
    plain = tmp_path / "checkout.txt"
    plain.write_text("not a repository\n", encoding="utf-8")

    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "mutation_gate.py"), "--repo", str(plain)],
        cwd=tmp_path,
        env={key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 2, result.stdout + result.stderr
    assert "cannot be read" in result.stderr
    assert "Traceback" not in result.stderr


def test_a_surviving_mutant_fails_the_verdict(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    _change_source(repo)

    result = _run_gate(repo, tmp_path, mutant_status="0")

    assert result.returncode != 0
    assert "survived expected=1 killed=0 survived=1 not_run=0" in result.stdout
    assert "survived: src/mcp_broker/alpha.py" in result.stdout
    published = _last_verdict(repo)
    assert published["passed"] is False
    assert published["counts"]["survived"] == 1


def test_a_slice_with_no_mutant_is_recorded_empty_and_never_green(
    tmp_path: Path,
) -> None:
    """An empty scope over changed source is recorded with its reason, and is not a pass.

    The recording half is what makes the gap auditable; the verdict half is
    `empty-scope-is-not-success`: a run that measured no mutant for source the
    change moved cannot certify it, whatever the reason the slice was empty.
    """
    repo = _repository(tmp_path)
    _change_source(repo)

    result = _run_gate(repo, tmp_path, mutant_status="empty")

    assert result.returncode != 0, result.stdout + result.stderr
    assert "empty expected=0" in result.stdout
    assert ("mutmut generated no mutant for src/mcp_broker/alpha.py "
            "with the tests selected for it") in result.stdout
    published = _last_verdict(repo)
    assert published["passed"] is False


def test_a_single_surviving_mutant_is_never_green() -> None:
    gate = _gate_module()

    assert gate.verdict_of({"expected": 3, "killed": 2, "survived": 1, "not_run": 0}) == "survived"


def test_a_slice_that_did_not_run_is_never_green() -> None:
    gate = _gate_module()

    assert gate.verdict_of({"expected": 3, "killed": 2, "survived": 0, "not_run": 1}) == "not-run"


def test_zero_mutants_is_an_empty_result_not_a_green_one() -> None:
    gate = _gate_module()

    assert gate.verdict_of({"expected": 0, "killed": 0, "survived": 0, "not_run": 0}) == "empty"

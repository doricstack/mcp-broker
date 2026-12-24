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
printf '{"total": %s}\\n' "${MUTATION_GATE_MUTANT_COUNT:-1}" > "$MUTATION_GATE_STATS"
mkdir -p "$MUTATION_GATE_MUTANTS/src/mcp_broker"
if [[ "${MUTATION_GATE_MUTANT_STATUS:-1}" == "empty" ]]; then
  # What mutmut writes for a module with nothing to mutate: the file exists and
  # both of its maps are empty.
  printf '{"exit_code_by_key": {}, "hash_by_function_name": {}}\\n' \\
    > "$MUTATION_GATE_MUTANTS/src/mcp_broker/alpha.py.meta"
elif [[ "${MUTATION_GATE_MUTANT_STATUS:-1}" != "none" ]]; then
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


NO_STATS_MEASURE = """#!/bin/bash
set -euo pipefail
printf '%s\\n' "$MUTATION_GATE_SLICE_ID" >> "$MUTATION_GATE_INVOCATIONS"
mkdir -p "$(dirname "$MUTATION_GATE_STATS")"
exit 2
"""

# Writes where `make mutation-linux` writes: the report at MUTATION_STATS_JSON
# and the metadata at MUTATION_MUTANTS_DIR. The gate names both for a slice.
DEFAULT_PATHS_MEASURE = """#!/bin/bash
set -euo pipefail
printf '%s\\n' "$MUTATION_GATE_SLICE_ID" >> "$MUTATION_GATE_INVOCATIONS"
printf '%s\\n' "$MUTATION_STATS_JSON" "$MUTATION_MUTANTS_DIR" >> "$MUTATION_GATE_PATHS"
mkdir -p "$(dirname "$MUTATION_STATS_JSON")"
printf '{"total": 1}\\n' > "$MUTATION_STATS_JSON"
mkdir -p "$MUTATION_MUTANTS_DIR/src/mcp_broker"
printf '{"exit_code_by_key": {"src__mcp_broker__alpha.py__mutmut_1": 1}}\\n' \\
  > "$MUTATION_MUTANTS_DIR/src/mcp_broker/alpha.py.meta"
"""

FAILING_EMPTY_MEASURE = """#!/bin/bash
set -euo pipefail
printf '%s\\n' "$MUTATION_GATE_SLICE_ID" >> "$MUTATION_GATE_INVOCATIONS"
mkdir -p "$(dirname "$MUTATION_GATE_STATS")"
printf '{"total": 0}\\n' > "$MUTATION_GATE_STATS"
mkdir -p "$MUTATION_GATE_MUTANTS/src/mcp_broker"
printf '{"exit_code_by_key": {}, "hash_by_function_name": {}}\\n' \\
  > "$MUTATION_GATE_MUTANTS/src/mcp_broker/alpha.py.meta"
exit 2
"""

# What a command does when its own gate rejected something after the mutants
# ran: a complete all-killed report, then a failure.
KILLED_THEN_FAILED_MEASURE = """#!/bin/bash
set -euo pipefail
printf '%s\\n' "$MUTATION_GATE_SLICE_ID" >> "$MUTATION_GATE_INVOCATIONS"
mkdir -p "$(dirname "$MUTATION_GATE_STATS")"
printf '{"total": 1}\\n' > "$MUTATION_GATE_STATS"
mkdir -p "$MUTATION_GATE_MUTANTS/src/mcp_broker"
printf '{"exit_code_by_key": {"src__mcp_broker__alpha.py__mutmut_1": 1}}\\n' \\
  > "$MUTATION_GATE_MUTANTS/src/mcp_broker/alpha.py.meta"
exit 2
"""

# Metadata another slice's run left behind, in the directory this one reads.
FOREIGN_MEASURE = """#!/bin/bash
set -euo pipefail
printf '%s\\n' "$MUTATION_GATE_SLICE_ID" >> "$MUTATION_GATE_INVOCATIONS"
mkdir -p "$(dirname "$MUTATION_GATE_STATS")"
printf '{"total": 1}\\n' > "$MUTATION_GATE_STATS"
mkdir -p "$MUTATION_GATE_MUTANTS/src/mcp_broker"
printf '{"exit_code_by_key": {"src__mcp_broker__beta.py__mutmut_1": 0}}\\n' \\
  > "$MUTATION_GATE_MUTANTS/src/mcp_broker/beta.py.meta"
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
    # Start each fixture repo with an empty registry: the gate hashes only each
    # slice's own rows via per-slice execution_id (MD-RU-16) and rejects
    # carve-out rows naming absent files.
    carveouts_file = repo / "docs/mutation-carveouts.md"
    carveouts_file.parent.mkdir(parents=True, exist_ok=True)
    carveouts_file.write_text(
        "# Mutation carve-outs\n\n"
        "| file | line range | reason class | tool signature |\n"
        "|---|---|---|---|\n",
        encoding="utf-8",
    )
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
    mutant_count: str | None = None,
    extra_env: dict | None = None,
    measure_script: str = MEASURE,
) -> subprocess.CompletedProcess[str]:
    measure = tmp_path / "measure.sh"
    measure.write_text(measure_script, encoding="utf-8")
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
    if mutant_count is not None:
        env["MUTATION_GATE_MUTANT_COUNT"] = mutant_count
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

    result = _run_gate(repo, tmp_path, mutant_status="empty", mutant_count="0")

    assert result.returncode != 0, result.stdout + result.stderr
    assert "empty expected=0" in result.stdout
    assert ("mutmut generated no mutant for src/mcp_broker/alpha.py "
            "with the tests selected for it") in result.stdout
    published = _last_verdict(repo)
    assert published["passed"] is False


def test_a_report_that_counts_mutants_the_metadata_lacks_is_not_measured(
    tmp_path: Path,
) -> None:
    """The stats file and the metadata are two views of one run; neither may outvote the other."""
    repo = _repository(tmp_path)
    _change_source(repo)

    result = _run_gate(repo, tmp_path, mutant_status="empty", mutant_count="1")

    assert result.returncode != 0
    assert "the report declares 1 mutant(s) and the metadata holds 0" in result.stderr
    published = _last_verdict(repo)
    assert published["passed"] is False


def test_an_empty_verdict_from_a_failed_measure_command_is_not_measured(
    tmp_path: Path,
) -> None:
    """A command that failed cannot give the empty verdict it left behind."""
    repo = _repository(tmp_path)
    _change_source(repo)

    result = _run_gate(repo, tmp_path, measure_script=FAILING_EMPTY_MEASURE)

    assert result.returncode != 0
    assert "the measure command exited 2" in result.stderr
    published = _last_verdict(repo)
    assert published["passed"] is False


def test_a_zero_report_with_no_metadata_at_all_is_not_measured(
    tmp_path: Path,
) -> None:
    """A run that leaves no .meta never reached mutmut, whatever its report says."""
    repo = _repository(tmp_path)
    _change_source(repo)

    result = _run_gate(repo, tmp_path, mutant_status="none", mutant_count="0")

    assert result.returncode != 0
    assert "holds no mutmut .meta file" in result.stderr
    published = _last_verdict(repo)
    assert published["passed"] is False


def test_a_measure_that_writes_no_stats_is_not_measured(tmp_path: Path) -> None:
    repo = _repository(tmp_path)
    _change_source(repo)

    result = _run_gate(repo, tmp_path, measure_script=NO_STATS_MEASURE)

    assert result.returncode != 0
    assert "wrote no stats" in result.stderr
    published = _last_verdict(repo)
    assert published["passed"] is False


def test_a_stale_interrupted_report_does_not_make_a_slice_empty(tmp_path: Path) -> None:
    """A run that writes nothing fails the slice, whatever a past run left behind.

    mutmut's no-mutant exit is settled inside the measure command, which writes
    the report for it in the same run. A gate that guessed from a report beside
    the stats path would call any later failure an empty slice, so the gate reads
    no such file at all: this stale one, with total zero, changes nothing.
    """
    repo = _repository(tmp_path)
    _change_source(repo)
    # Written where the gate reads its report, not beside it: a stale file
    # anywhere else proves nothing about what the gate would do with one.
    (tmp_path / "stats.json").write_text('{"total": 0}\n', encoding="utf-8")

    result = _run_gate(repo, tmp_path, measure_script=NO_STATS_MEASURE)

    assert result.returncode != 0
    assert "wrote no stats" in result.stderr
    published = _last_verdict(repo)
    assert published["passed"] is False


def test_an_all_killed_report_from_a_failed_command_is_not_measured(
    tmp_path: Path,
) -> None:
    """Red is the survivors' exit; nothing red means the command failed for
    another reason, and its mutants are not a measurement."""
    repo = _repository(tmp_path)
    _change_source(repo)

    result = _run_gate(repo, tmp_path, measure_script=KILLED_THEN_FAILED_MEASURE)

    assert result.returncode != 0
    assert "with no survivor and no unrun mutant" in result.stderr
    assert _last_verdict(repo)["passed"] is False


def test_metadata_for_another_source_is_not_measured(tmp_path: Path) -> None:
    """One slice mutates one source; a receipt must not be built from a
    neighbour's run that shares the mutants directory."""
    repo = _repository(tmp_path)
    _change_source(repo)

    result = _run_gate(repo, tmp_path, measure_script=FOREIGN_MEASURE)

    assert result.returncode != 0
    assert "the metadata holds mutants for src/mcp_broker/beta.py" in result.stderr
    assert _last_verdict(repo)["passed"] is False


def test_a_slice_with_no_paths_named_measures_where_make_writes(tmp_path: Path) -> None:
    """The default measure command is `make mutation-linux`, whose report lands
    at MUTATION_STATS_JSON and whose metadata at MUTATION_MUTANTS_DIR. A gate
    that reads a scratch path without naming it to the command finds nothing
    and calls every default slice unmeasured."""
    repo = _repository(tmp_path)
    _change_source(repo)
    paths_file = tmp_path / "measured-paths.txt"
    measure = tmp_path / "measure.sh"
    measure.write_text(DEFAULT_PATHS_MEASURE, encoding="utf-8")
    measure.chmod(0o755)
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.pop("MUTATION_STATS_JSON", None)
    env.pop("MUTATION_MUTANTS_DIR", None)
    env.update(
        MCP_BROKER_VERSION="0.0.0",
        MUTATION_GATE_MEASURE=str(measure),
        MUTATION_GATE_INVOCATIONS=str(tmp_path / "invocations.txt"),
        MUTATION_GATE_PATHS=str(paths_file),
    )

    result = subprocess.run(
        [sys.executable, str(repo / "scripts/mutation_gate.py"), "--repo", str(repo)],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    measured = paths_file.read_text(encoding="utf-8").splitlines()
    assert len(measured) == 2
    assert all("/var/quality/mutation-gate-" in path for path in measured)
    assert all(not Path(path).exists() for path in measured), (
        "a per-slice scratch path must not outlive its measurement"
    )
    assert _last_verdict(repo)["passed"] is True


def test_a_single_surviving_mutant_is_never_green() -> None:
    gate = _gate_module()

    assert gate.verdict_of({"expected": 3, "killed": 2, "survived": 1, "not_run": 0}) == "survived"


def test_a_slice_that_did_not_run_is_never_green() -> None:
    gate = _gate_module()

    assert gate.verdict_of({"expected": 3, "killed": 2, "survived": 0, "not_run": 1}) == "not-run"


def test_zero_mutants_is_an_empty_result_not_a_green_one() -> None:
    gate = _gate_module()

    assert gate.verdict_of({"expected": 0, "killed": 0, "survived": 0, "not_run": 0}) == "empty"


def test_default_measure_command_passes_explicit_make_cli_overrides(tmp_path: Path) -> None:
    """Gate-owned variables must be passed as explicit Make CLI arguments so
    inherited MAKEFLAGS command-line overrides cannot redirect slice outputs."""
    gate = _gate_module()
    entry = {
        "slice_id": "src/mcp_broker/alpha.py",
        "source": ["src/mcp_broker/alpha.py"],
        "tests": ["tests/unit/test_alpha.py", "tests/unit/test_beta.py"],
    }
    stats = tmp_path / "stats.json"
    mutants = tmp_path / "mutants"

    cmd = gate.slice_measure_command({}, entry, stats, mutants)

    assert cmd == [
        "make",
        "mutation-linux",
        "MUTATION_PATHS_TO_MUTATE=src/mcp_broker/alpha.py",
        "MUTATION_TESTS_TO_RUN=tests/unit/test_alpha.py tests/unit/test_beta.py",
        f"MUTATION_STATS_JSON={stats}",
        f"MUTATION_MUTANTS_DIR={mutants}",
    ]
    override_cmd = gate.slice_measure_command(
        {"MUTATION_GATE_MEASURE": "/bin/true"}, entry, stats, mutants
    )
    assert override_cmd == ["bash", "-c", "/bin/true"]


def test_make_cli_overrides_defeat_inherited_makeflags_in_default_measure(
    tmp_path: Path,
) -> None:
    """Running the real gate with a fake Makefile and hostile MAKEFLAGS proves
    explicit CLI overrides win over inherited GNU Make command-line overrides."""
    repo = _repository(tmp_path)
    _change_source(repo)
    (repo / "Makefile").write_text(
        "MUTATION_STATS_JSON ?= /wrong/default/stats.json\n"
        "MUTATION_MUTANTS_DIR ?= /wrong/default/mutants\n"
        "mutation-linux:\n"
        "\t@mkdir -p $$(dirname \"$(MUTATION_STATS_JSON)\")\n"
        "\t@printf '{\"total\": 1}\\n' > \"$(MUTATION_STATS_JSON)\"\n"
        "\t@mkdir -p \"$(MUTATION_MUTANTS_DIR)/src/mcp_broker\"\n"
        "\t@printf '{\"exit_code_by_key\": {\"src__mcp_broker__alpha.py__mutmut_1\": 1}}\\n' "
        "> \"$(MUTATION_MUTANTS_DIR)/src/mcp_broker/alpha.py.meta\"\n",
        encoding="utf-8",
    )
    _commit(repo, "stub Makefile for MAKEFLAGS override test", "Makefile")

    wrong_dir = tmp_path / "hijacked"
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.pop("MUTATION_GATE_MEASURE", None)
    env.pop("MUTATION_GATE_STATS", None)
    env.pop("MUTATION_GATE_MUTANTS", None)
    env["MCP_BROKER_VERSION"] = "0.0.0"
    env["MAKEFLAGS"] = (
        f"MUTATION_STATS_JSON={wrong_dir}/stats.json "
        f"MUTATION_MUTANTS_DIR={wrong_dir}/mutants"
    )

    result = subprocess.run(
        [sys.executable, str(repo / "scripts/mutation_gate.py"), "--repo", str(repo)],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert not wrong_dir.exists()
    assert _last_verdict(repo)["passed"] is True


def test_scratch_cleanup_failure_is_surfaced_not_swallowed(tmp_path: Path) -> None:
    """If the per-slice scratch dir cannot be deleted, the gate must surface
    the error instead of silently ignoring it."""
    if os.geteuid() == 0:
        pytest.skip("root bypasses directory write permissions")
    repo = _repository(tmp_path)
    _change_source(repo)
    locked_record = tmp_path / "locked-dir.txt"
    lock_script = (
        "#!/bin/bash\n"
        "set -euo pipefail\n"
        'mkdir -p "$(dirname "$MUTATION_GATE_STATS")"\n'
        'printf \'{"total": 1}\\n\' > "$MUTATION_GATE_STATS"\n'
        'mkdir -p "$MUTATION_GATE_MUTANTS/src/mcp_broker"\n'
        'printf \'{"exit_code_by_key": {"src__mcp_broker__alpha.py__mutmut_1": 1}}\\n\' '
        '> "$MUTATION_GATE_MUTANTS/src/mcp_broker/alpha.py.meta"\n'
        'printf "%s\\n" "$MUTATION_GATE_MUTANTS" > "$LOCKED_RECORD"\n'
        'chmod 500 "$MUTATION_GATE_MUTANTS/src/mcp_broker"\n'
        'chmod 500 "$MUTATION_GATE_MUTANTS"\n'
    )
    measure = tmp_path / "lock-measure.sh"
    measure.write_text(lock_script, encoding="utf-8")
    measure.chmod(0o755)
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.pop("MUTATION_GATE_STATS", None)
    env.pop("MUTATION_GATE_MUTANTS", None)
    env.update(
        MCP_BROKER_VERSION="0.0.0",
        MUTATION_GATE_MEASURE=str(measure),
        LOCKED_RECORD=str(locked_record),
    )
    try:
        result = subprocess.run(
            [sys.executable, str(repo / "scripts/mutation_gate.py"), "--repo", str(repo)],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            timeout=180,
        )
        assert result.returncode != 0, result.stdout + result.stderr
        assert "PermissionError" in result.stderr or "Permission denied" in result.stderr
    finally:
        if locked_record.is_file():
            locked = Path(locked_record.read_text(encoding="utf-8").strip())
            if locked.exists():
                locked.chmod(0o700)
                sub = locked / "src" / "mcp_broker"
                if sub.exists():
                    sub.chmod(0o700)
                shutil.rmtree(locked.parent, ignore_errors=True)


def test_per_slice_carveout_digest_isolates_unrelated_slices(tmp_path: Path) -> None:
    """Editing carve-out entries for beta.py must not move alpha.py's execution_id,
    while any Carveout field change (mutants, approved, problem) for alpha.py must (MD-RU-16)."""
    repo = _repository(tmp_path)
    (repo / "src/mcp_broker/beta.py").write_text("VALUE = 1\n", encoding="utf-8")
    module = _gate_module()
    alpha_before = module.slice_carveout_digest(repo, "src/mcp_broker/alpha.py")
    beta_before = module.slice_carveout_digest(repo, "src/mcp_broker/beta.py")

    beta_sha = hashlib.sha256((repo / "src/mcp_broker/beta.py").read_bytes()).hexdigest()
    registry = repo / "docs/mutation-carveouts.md"
    registry.write_text(
        "# Mutation carve-outs\n\n"
        "| file | line range | reason class | tool signature | sign-off |\n"
        "|---|---|---|---|---|\n"
        f"| `src/mcp_broker/beta.py` | `fn__mutmut_1` | equivalent | mutmut 3.7.0; SHA-256 `{beta_sha}` | Approved by Navin B. Agrawal, 2026-12-15 |\n",
        encoding="utf-8",
    )
    assert module.slice_carveout_digest(repo, "src/mcp_broker/alpha.py") == alpha_before
    assert module.slice_carveout_digest(repo, "src/mcp_broker/beta.py") != beta_before

    alpha_sha = hashlib.sha256((repo / "src/mcp_broker/alpha.py").read_bytes()).hexdigest()
    # Unapproved row vs approved row vs different mutant ordinal must each move alpha's digest.
    registry.write_text(
        "# Mutation carve-outs\n\n"
        "| file | line range | reason class | tool signature | sign-off |\n"
        "|---|---|---|---|---|\n"
        f"| `src/mcp_broker/alpha.py` | `fn__mutmut_1` | equivalent | mutmut 3.7.0; SHA-256 `{alpha_sha}` | PENDING |\n",
        encoding="utf-8",
    )
    alpha_pending = module.slice_carveout_digest(repo, "src/mcp_broker/alpha.py")
    assert alpha_pending != alpha_before

    registry.write_text(
        "# Mutation carve-outs\n\n"
        "| file | line range | reason class | tool signature | sign-off |\n"
        "|---|---|---|---|---|\n"
        f"| `src/mcp_broker/alpha.py` | `fn__mutmut_1` | equivalent | mutmut 3.7.0; SHA-256 `{alpha_sha}` | Approved by Navin B. Agrawal, 2026-12-15 |\n",
        encoding="utf-8",
    )
    alpha_approved = module.slice_carveout_digest(repo, "src/mcp_broker/alpha.py")
    assert alpha_approved != alpha_pending

    registry.write_text(
        "# Mutation carve-outs\n\n"
        "| file | line range | reason class | tool signature | sign-off |\n"
        "|---|---|---|---|---|\n"
        f"| `src/mcp_broker/alpha.py` | `fn__mutmut_2` | equivalent | mutmut 3.7.0; SHA-256 `{alpha_sha}` | Approved by Navin B. Agrawal, 2026-12-15 |\n",
        encoding="utf-8",
    )
    alpha_diff_mutant = module.slice_carveout_digest(repo, "src/mcp_broker/alpha.py")
    assert alpha_diff_mutant != alpha_approved

    # manifest() emits execution_id matching slice_carveout_digest.
    _change_source(repo)
    entries = module.manifest(repo)
    assert len(entries) == 1
    assert entries[0]["execution_id"] == module.slice_carveout_digest(repo, "src/mcp_broker/alpha.py")

    # Missing registry surfaces GateError rather than a raw OSError.
    registry.unlink()
    with pytest.raises(module.GateError, match="cannot read carve-out registry"):
        module.slice_carveout_digest(repo, "src/mcp_broker/alpha.py")


def test_measure_into_refuses_plan_to_run_carveout_mismatch_without_running_measure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """If the slice's carve-out digest already moved before measurement starts,
    _measure_into returns None and never runs the measure command."""
    repo = _repository(tmp_path)
    _change_source(repo)
    module = _gate_module()
    invocations = tmp_path / "invocations.txt"
    measure = tmp_path / "measure.sh"
    measure.write_text(MEASURE, encoding="utf-8")
    measure.chmod(0o755)
    entry = module.manifest(repo)[0]
    entry["execution_id"] = "0" * 64
    env = dict(os.environ, MUTATION_GATE_MEASURE=str(measure), MUTATION_GATE_INVOCATIONS=str(invocations))

    result = module._measure_into(repo, entry, env, tmp_path / "stats.json", tmp_path / "mutants")

    assert result is None
    assert not invocations.exists()
    assert "carve-out entries changed since plan" in capsys.readouterr().err


def test_measure_into_refuses_mid_run_carveout_edit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Editing a slice's carve-out rows during its measurement returns None."""
    repo = _repository(tmp_path)
    _change_source(repo)
    module = _gate_module()
    entry = module.manifest(repo)[0]
    alpha_sha = hashlib.sha256((repo / "src/mcp_broker/alpha.py").read_bytes()).hexdigest()
    edit_row = (
        f"| `src/mcp_broker/alpha.py` | `fn__mutmut_1` | equivalent | mutmut 3.7.0; SHA-256 `{alpha_sha}` |"
    )
    edit_script = (
        MEASURE
        + "printf '%s\\n' \"$MUTATION_GATE_EDIT_ROW\" >> \"$REPO_ROOT/docs/mutation-carveouts.md\"\n"
    )
    measure = tmp_path / "measure-edit.sh"
    measure.write_text(edit_script, encoding="utf-8")
    measure.chmod(0o755)
    env = dict(
        os.environ,
        REPO_ROOT=str(repo),
        MUTATION_GATE_EDIT_ROW=edit_row,
        MUTATION_GATE_MEASURE=str(measure),
        MUTATION_GATE_INVOCATIONS=str(tmp_path / "invocations.txt"),
    )

    result = module._measure_into(repo, entry, env, tmp_path / "stats.json", tmp_path / "mutants")

    assert result is None
    assert "carve-out entries changed during measurement" in capsys.readouterr().err


MULTI_SLICE_MEASURE = """#!/bin/bash
set -euo pipefail
printf '%s\\n' "$MUTATION_GATE_SLICE_ID" >> "$MUTATION_GATE_INVOCATIONS"
mkdir -p "$(dirname "$MUTATION_GATE_STATS")"
printf '{"total": 1}\\n' > "$MUTATION_GATE_STATS"
meta="$MUTATION_GATE_MUTANTS/${MUTATION_GATE_SLICE_ID}.meta"
mkdir -p "$(dirname "$meta")"
key="${MUTATION_GATE_SLICE_ID//\\//__}__mutmut_1"
printf '{"exit_code_by_key": {"%s": 1}}\\n' "$key" > "$meta"
if [[ -n "${MUTATION_GATE_DRIFT_CARVEOUT:-}" && "$MUTATION_GATE_SLICE_ID" == "src/mcp_broker/beta.py" ]]; then
  printf '%s\\n' "$MUTATION_GATE_DRIFT_CARVEOUT" >> "$MUTATION_GATE_DRIFT_TARGET"
fi
"""


def _add_beta_slice(repo: Path) -> None:
    (repo / "src/mcp_broker/beta.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "tests/unit/test_beta.py").write_text(
        "from mcp_broker.beta import VALUE\n\n\ndef test_beta():\n    assert VALUE == 1\n",
        encoding="utf-8",
    )
    _commit(repo, "add beta", "src/mcp_broker/beta.py", "tests/unit/test_beta.py")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    (repo / "src/mcp_broker/alpha.py").write_text("VALUE = 2\n", encoding="utf-8")
    (repo / "src/mcp_broker/beta.py").write_text("VALUE = 2\n", encoding="utf-8")
    _commit(repo, "change alpha and beta", "src/mcp_broker/alpha.py", "src/mcp_broker/beta.py")


def test_editing_unrelated_slice_carveout_reuses_untouched_slice_in_real_store(
    tmp_path: Path,
) -> None:
    """End-to-end against real mutation_receipts: adding a carve-out row for beta.py
    reuses alpha.py's green receipt and re-measures only beta.py (MD-RU-16)."""
    repo = _repository(tmp_path)
    _add_beta_slice(repo)

    first = _run_gate(repo, tmp_path, measure_script=MULTI_SLICE_MEASURE)
    assert first.returncode == 0, first.stdout + first.stderr
    assert sorted(_invocations(tmp_path)) == ["src/mcp_broker/alpha.py", "src/mcp_broker/beta.py"]

    beta_sha = hashlib.sha256((repo / "src/mcp_broker/beta.py").read_bytes()).hexdigest()
    registry = repo / "docs/mutation-carveouts.md"
    registry.write_text(
        registry.read_text(encoding="utf-8")
        + f"| `src/mcp_broker/beta.py` | `fn__mutmut_1` | equivalent | mutmut 3.7.0; SHA-256 `{beta_sha}` |\n",
        encoding="utf-8",
    )
    _commit(repo, "carveout for beta", "docs/mutation-carveouts.md")
    (tmp_path / "invocations.txt").unlink()

    second = _run_gate(repo, tmp_path, measure_script=MULTI_SLICE_MEASURE)
    assert second.returncode == 0, second.stdout + second.stderr
    assert "1 reused, 1 to measure" in second.stdout
    assert _invocations(tmp_path) == ["src/mcp_broker/beta.py"]
    assert _last_verdict(repo)["passed"] is True


def test_pre_verdict_reused_slice_carveout_drift_invalidates_verdict(
    tmp_path: Path,
) -> None:
    """Editing a reused slice's carve-out row while another slice is measuring must
    invalidate the verdict and exit 2."""
    repo = _repository(tmp_path)
    _add_beta_slice(repo)

    first = _run_gate(repo, tmp_path, measure_script=MULTI_SLICE_MEASURE)
    assert first.returncode == 0, first.stdout + first.stderr

    # Change only beta.py so run 2 reuses alpha.py and measures beta.py.
    (repo / "src/mcp_broker/beta.py").write_text("VALUE = 3\n", encoding="utf-8")
    _commit(repo, "change beta only", "src/mcp_broker/beta.py")
    alpha_sha = hashlib.sha256((repo / "src/mcp_broker/alpha.py").read_bytes()).hexdigest()
    drift_row = (
        f"| `src/mcp_broker/alpha.py` | `fn__mutmut_1` | equivalent | mutmut 3.7.0; SHA-256 `{alpha_sha}` |"
    )

    second = _run_gate(
        repo,
        tmp_path,
        measure_script=MULTI_SLICE_MEASURE,
        extra_env={
            "MUTATION_GATE_DRIFT_CARVEOUT": drift_row,
            "MUTATION_GATE_DRIFT_TARGET": str(repo / "docs/mutation-carveouts.md"),
        },
    )
    assert second.returncode == 2, second.stdout + second.stderr
    assert "carve-out entries changed before verdict for src/mcp_broker/alpha.py" in second.stderr
    assert _last_verdict(repo)["passed"] is False


def test_pre_and_post_verdict_carveout_error_and_drift_invalidate_verdict(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Exercises pre-verdict GateError via verify_planned_carveouts and post-verdict
    drift/GateError via run_gate's judge_fn seam against a real repo and store."""
    repo = _repository(tmp_path)
    _change_source(repo)
    module = _gate_module()

    # 1) Pre-verdict GateError invalidates the real receipt store and returns False.
    first = _run_gate(repo, tmp_path)
    assert first.returncode == 0, first.stdout + first.stderr
    assert _last_verdict(repo)["passed"] is True

    entries = module.manifest(repo)
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["MCP_BROKER_VERSION"] = "0.0.0"

    def raise_gate_error(_r: Path, _s: str) -> str:
        raise module.GateError("simulated pre-verdict registry failure")

    assert module.verify_planned_carveouts(repo, entries, env, "before", digest_fn=raise_gate_error) is False
    assert "could not be verified before verdict" in capsys.readouterr().err
    assert _last_verdict(repo)["passed"] is False

    # 2) Post-verdict drift: edit alpha's carve-outs inside judge_fn -> exit 2 + invalidated store.
    assert _run_gate(repo, tmp_path).returncode == 0
    assert _last_verdict(repo)["passed"] is True
    alpha_sha = hashlib.sha256((repo / "src/mcp_broker/alpha.py").read_bytes()).hexdigest()

    def drift_during_judge(r: Path, _m: str, _e: dict) -> int:
        reg = r / "docs/mutation-carveouts.md"
        reg.write_text(
            reg.read_text(encoding="utf-8")
            + f"| `src/mcp_broker/alpha.py` | `fn__mutmut_1` | equivalent | mutmut 3.7.0; SHA-256 `{alpha_sha}` |\n",
            encoding="utf-8",
        )
        return 0

    assert module.run_gate(repo, env, judge_fn=drift_during_judge) == 2
    assert "carve-out entries changed after verdict" in capsys.readouterr().err
    assert _last_verdict(repo)["passed"] is False

    # 3) Post-verdict GateError: delete registry inside judge_fn -> exit 2 + invalidated store.
    (repo / "docs/mutation-carveouts.md").write_text(
        "# Mutation carve-outs\n\n| file | line range | reason class | tool signature |\n|---|---|---|---|\n",
        encoding="utf-8",
    )
    assert _run_gate(repo, tmp_path).returncode == 0
    assert _last_verdict(repo)["passed"] is True

    def delete_during_judge(r: Path, _m: str, _e: dict) -> int:
        (r / "docs/mutation-carveouts.md").unlink()
        return 0

    assert module.run_gate(repo, env, judge_fn=delete_during_judge) == 2
    assert "could not be verified after verdict" in capsys.readouterr().err
    assert _last_verdict(repo)["passed"] is False


def test_measure_into_handles_missing_registry_before_and_after_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Both before-run and after-run GateError branches in _measure_into return None."""
    repo = _repository(tmp_path)
    _change_source(repo)
    module = _gate_module()
    entry = module.manifest(repo)[0]
    measure = tmp_path / "measure.sh"
    measure.write_text(MEASURE, encoding="utf-8")
    measure.chmod(0o755)
    env = dict(
        os.environ,
        MUTATION_GATE_MEASURE=str(measure),
        MUTATION_GATE_INVOCATIONS=str(tmp_path / "invocations.txt"),
    )

    # Before-run missing registry returns None without invoking measure.
    (repo / "docs/mutation-carveouts.md").unlink()
    assert module._measure_into(repo, entry, env, tmp_path / "stats.json", tmp_path / "mutants") is None
    assert "carve-out registry could not be read before run" in capsys.readouterr().err

    # Restore registry; after-run GateError when digest_fn fails on second call.
    (repo / "docs/mutation-carveouts.md").write_text(
        "# Mutation carve-outs\n\n| file | line range | reason class | tool signature |\n|---|---|---|---|\n",
        encoding="utf-8",
    )
    calls = {"n": 0}
    orig_digest = module.slice_carveout_digest

    def flaky_digest(r: Path, s: str) -> str:
        calls["n"] += 1
        if calls["n"] == 2:
            raise module.GateError("simulated after-run read error")
        return orig_digest(r, s)

    assert (
        module._measure_into(
            repo, entry, env, tmp_path / "stats2.json", tmp_path / "mutants2", digest_fn=flaky_digest
        )
        is None
    )
    assert "carve-out registry could not be re-read after run" in capsys.readouterr().err

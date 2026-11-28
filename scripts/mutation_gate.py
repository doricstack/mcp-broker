#!/usr/bin/env python3
"""mcp-broker's per-slice mutation gate (mutation-discipline.md MD-RU-11).

`make mutation` runs mutmut over the whole tree and `make mutation-linux` is the
scoped path: one source file and the tests that reach it, in the Linux container.
This gate drives that scoped path one slice at a time. It decides which changed
modules are worth measuring, binds each to the tests selected for it, the mutmut
declaration and the tooling that scores it, measures only the slices whose
fingerprint moved, records what each proved, and asks the shared receipt store
for a verdict over the whole expected set. A slice proved green and unchanged
since is reused, so a rerun costs what the diff costs.

    python3 scripts/mutation_gate.py              plan, measure what changed, record, judge
    python3 scripts/mutation_gate.py --manifest   print the slices the plan would use

A slice is one source file. Its fingerprint binds the source, the tests selected
for it, the declaration mutmut reads (setup.cfg), the test selector, the lockfile
and the measurement tooling, so editing a covering test forces a re-measure even
when the source is untouched.

`MUTATION_IGNORE_RECEIPT=1` measures every slice again (the contract's full-measure
escape). `MUTATION_GATE_MEASURE` replaces the measuring command, which is how the
tests run the gate without Docker: it must leave the run's mutmut metadata under
`$MUTATION_GATE_MUTANTS` and write `$MUTATION_GATE_STATS` once mutmut has scored,
and it receives `MUTATION_PATHS_TO_MUTATE` and `MUTATION_TESTS_TO_RUN`.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPT_ROOT / "src"))

from mcp_broker.mutation_scope import (  # noqa: E402
    changed_paths_from_git,
    check_contract_agreement,
    load_mutation_roots,
    load_whole_file_carveouts,
    select_all_mutation_paths,
    select_changed_mutation_paths,
)
from mcp_broker.mutation_stats import build_report  # noqa: E402

LIBRARY = os.path.expanduser("~/.llm-shared/scripts/mutation_receipts.py")
TOOL_VERSION = "mcp-broker-mutation/1"
CONTRACT = ".mutation-gate.json"
FULL_MEASURE_ENV = "MUTATION_IGNORE_RECEIPT"
MEASURE_ENV = "MUTATION_GATE_MEASURE"
STATS_ENV = "MUTATION_GATE_STATS"
MUTANTS_ENV = "MUTATION_GATE_MUTANTS"
SLICE_ENV = "MUTATION_GATE_SLICE_ID"
DEFAULT_STATS = Path("var/quality/mutation_stats.json")
DEFAULT_MUTANTS = Path("var/quality/mutants-linux")
DEFAULT_MEASURE = ("make", "mutation-linux")
DEFAULT_BASE_REF = "origin/main"
MUTMUT_DECLARATION = "setup.cfg"
CARVEOUTS = "docs/mutation-carveouts.md"
TEST_SELECTOR = "scripts/select_affected_tests.py"
# What the fingerprint binds beyond the slice's own source and tests. Editing any of
# these changes how a mutant is scored, so every slice is measured again.
CONFIG_FILES = (CONTRACT, MUTMUT_DECLARATION, "pytest.ini")
SELECTOR_FILES = (
    "scripts/changed_mutation_paths.py",
    TEST_SELECTOR,
    "src/mcp_broker/mutation_scope.py",
)
LOCKFILE_FILES = ("requirements.txt",)
HELPER_FILES = (
    "scripts/mutation_gate.py",
    "scripts/linux-mutation.sh",
    "scripts/mutation_source_archive.sh",
    "scripts/check_mutation_stats.py",
    "src/mcp_broker/__init__.py",
    "src/mcp_broker/mutation_stats.py",
    "src/mcp_broker/mutation_carveouts.py",
    "Makefile",
    "mk/config.mk",
    "mk/release.mk",
    CARVEOUTS,
)
PASSING = ("green", "empty")


class GateError(RuntimeError):
    """The gate cannot name its expected set or cannot ask the receipt store."""


def repository_root() -> Path:
    return Path(__file__).resolve().parents[1]


def contract(repo: Path) -> dict:
    path = repo / CONTRACT
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise GateError("%s cannot be read: %s" % (path, error)) from None
    if not isinstance(value, dict):
        raise GateError("%s must be a JSON object" % path)
    return value


def base_ref(repo: Path) -> str:
    value = contract(repo).get("base_ref")
    return value if isinstance(value, str) and value else DEFAULT_BASE_REF


def source_files(repo: Path) -> list[str]:
    """Changed modules under the mutmut declaration's roots, with carve-outs applied."""
    try:
        roots = load_mutation_roots(repo / MUTMUT_DECLARATION)
        carveouts = load_whole_file_carveouts(repo / CARVEOUTS, repo_root=repo)
        universe = {
            path.as_posix()
            for path in select_all_mutation_paths(repo, mutation_roots=roots)
        }
        check_contract_agreement(repo, carveouts, universe=universe)
        changed = changed_paths_from_git(repo, base_ref(repo))
    except (OSError, UnicodeDecodeError, ValueError, RuntimeError) as error:
        raise GateError("cannot select the changed mutation paths: %s" % error) from None
    selected = select_changed_mutation_paths(
        repo,
        changed,
        mutation_roots=roots,
        whole_file_carveouts=carveouts,
    )
    return [path.as_posix() for path in selected]


def affected_tests(repo: Path, source: str, env: dict) -> list[str]:
    """The tests the repo's own selector routes this source file to."""
    completed = subprocess.run(
        [
            sys.executable,
            str(repo / TEST_SELECTOR),
            "--root",
            str(repo),
            "--tier",
            "commit",
        ],
        cwd=repo,
        env=dict(env, CITS_CHANGED_FILES=source),
        capture_output=True,
        text=True,
    )
    tests = [line.strip() for line in completed.stdout.splitlines() if line.strip()]
    if completed.returncode != 0 or not tests:
        detail = (completed.stderr or completed.stdout).strip() or "exit %d" % completed.returncode
        raise GateError("no affected tests for %s: %s" % (source, detail))
    return tests


def manifest(repo: Path, env: dict | None = None) -> list[dict]:
    """One slice per changed module, bound to its tests and to everything that scores it."""
    environment = dict(os.environ if env is None else env)
    return [
        {
            "slice_id": source,
            "source": [source],
            "tests": affected_tests(repo, source, environment),
            "config": list(CONFIG_FILES),
            "selector": list(SELECTOR_FILES),
            "lockfile": list(LOCKFILE_FILES),
            "helpers": list(HELPER_FILES),
        }
        for source in source_files(repo)
    ]


def measure_command(env: dict) -> list[str]:
    override = env.get(MEASURE_ENV, "").strip()
    return ["bash", "-c", override] if override else list(DEFAULT_MEASURE)


def execution_identity(env: dict) -> str:
    """A hash of the measuring command: a different command is a different measurement."""
    return hashlib.sha256(" ".join(measure_command(env)).encode("utf-8")).hexdigest()


def receipt_counts(report) -> dict:
    """The report's statuses as the receipt's four counts.

    A survivor the carve-out registry adjudicated equivalent, bound to the file's
    current hash, counts as killed: that is what the registry means. Every other
    non-killed status is not-run, which fails the slice rather than hiding it.
    """
    killed = (
        report.counts["killed"]
        + report.counts["caught_by_type_check"]
        + report.excused_count
    )
    survived = report.counts["survived"] - report.excused_by_status.get("survived", 0)
    not_run = report.total - killed - survived
    if min(killed, survived, not_run) < 0:
        raise GateError(
            "the mutants report does not add up: killed=%d survived=%d not_run=%d"
            % (killed, survived, not_run)
        )
    return {
        "expected": report.total,
        "killed": killed,
        "survived": survived,
        "not_run": not_run,
    }


def verdict_of(counts: dict) -> str:
    if counts["expected"] == 0:
        return "empty"
    if counts["survived"]:
        return "survived"
    if counts["not_run"]:
        return "not-run"
    return "green"


def empty_reason(source: str) -> str:
    return "mutmut generated no mutant for %s with the tests selected for it" % source


def measure_slice(repo: Path, entry: dict, env: dict) -> dict | None:
    """Measure one slice, or None when the run never reached its own stats gate.

    Red is not a failure here: a run that scored a survivor exits nonzero and still
    leaves its metadata, which is the ordinary red measurement the store records.
    Returns None only when the measurement never happened.
    """
    stats = Path(env.get(STATS_ENV) or repo / DEFAULT_STATS)
    mutants = Path(env.get(MUTANTS_ENV) or repo / DEFAULT_MUTANTS)
    try:
        stats.unlink()
    except FileNotFoundError:
        pass
    if mutants.is_dir():
        shutil.rmtree(mutants)
    child_env = dict(
        env,
        MUTATION_PATHS_TO_MUTATE=entry["source"][0],
        MUTATION_TESTS_TO_RUN=" ".join(entry["tests"]),
        MUTATION_MUTANTS_DIR=str(mutants),
        MUTATION_GATE_MUTANTS=str(mutants),
        MUTATION_GATE_STATS=str(stats),
        MUTATION_GATE_SLICE_ID=entry["slice_id"],
    )
    completed = subprocess.run(
        measure_command(env), cwd=repo, env=child_env, stdin=subprocess.DEVNULL
    )
    if not stats.is_file():
        sys.stderr.write(
            "mutation-gate: %s wrote no stats at %s (exit %d); it was not measured\n"
            % (entry["slice_id"], stats, completed.returncode)
        )
        return None
    if not mutants.is_dir():
        sys.stderr.write(
            "mutation-gate: %s wrote no mutmut metadata under %s; it was not measured\n"
            % (entry["slice_id"], mutants)
        )
        return None
    try:
        report = build_report(mutants, carveouts_path=repo / CARVEOUTS, repo_root=repo)
    except (OSError, ValueError) as error:
        sys.stderr.write(
            "mutation-gate: %s: the mutants it wrote cannot be read: %s\n"
            % (entry["slice_id"], error)
        )
        return None
    return receipt_counts(report)


def begin_run(repo: Path, env: dict) -> str | None:
    completed = subprocess.run(
        [sys.executable, LIBRARY, "begin", "--repo=%s" % repo],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )
    try:
        return json.loads(completed.stdout)["run_id"]
    except (ValueError, KeyError, TypeError):
        sys.stderr.write(
            "mutation-gate: begin issued no run id; nothing was measured\n%s\n"
            % completed.stderr[-2000:]
        )
        return None


def plan_run(repo: Path, manifest_path: str, env: dict, run_id: str) -> dict | None:
    completed = subprocess.run(
        [
            sys.executable,
            LIBRARY,
            "plan",
            "--repo=%s" % repo,
            "--manifest=%s" % manifest_path,
            "--tool-version=%s" % TOOL_VERSION,
            "--execution-id=%s" % execution_identity(env),
            "--run-id=%s" % run_id,
            *(
                ["--full", "--full-reason=%s: measure every slice" % FULL_MEASURE_ENV]
                if env.get(FULL_MEASURE_ENV) == "1"
                else []
            ),
        ],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )
    try:
        plan = json.loads(completed.stdout)
        plan["token"], plan["fingerprints"], plan["measure"]
    except (ValueError, KeyError, TypeError):
        sys.stderr.write(
            "mutation-gate: the plan could not be read; nothing was measured\n%s\n"
            % completed.stderr[-2000:]
        )
        return None
    return plan


def record_slice(
    repo: Path, entry: dict, counts: dict, verdict: str, plan: dict, run_id: str, env: dict
) -> bool:
    handle, report_path = tempfile.mkstemp(suffix=".json")
    with os.fdopen(handle, "w", encoding="utf-8") as report:
        json.dump(counts, report)
    try:
        completed = subprocess.run(
            [
                sys.executable,
                LIBRARY,
                "record",
                "--repo=%s" % repo,
                "--slice-id=%s" % entry["slice_id"],
                "--verdict=%s" % verdict,
                "--expected=%d" % counts["expected"],
                "--killed=%d" % counts["killed"],
                "--survived=%d" % counts["survived"],
                "--not-run=%d" % counts["not_run"],
                "--fingerprint=%s" % plan["fingerprints"][entry["slice_id"]],
                "--token=%s" % plan["token"],
                "--run-id=%s" % run_id,
                "--report=%s" % report_path,
                "--base-ref=%s" % base_ref(repo),
                *(
                    ["--empty-reason=%s" % empty_reason(entry["slice_id"])]
                    if verdict == "empty"
                    else []
                ),
            ],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
        )
    finally:
        os.unlink(report_path)
    if completed.returncode != 0:
        sys.stderr.write(
            "mutation-gate: record refused %s\n%s\n"
            % (entry["slice_id"], completed.stderr[-2000:])
        )
        return False
    return True


def judge(repo: Path, manifest_path: str, env: dict) -> int:
    """The verdict over the expected set, and the only place last-verdict.json is written."""
    completed = subprocess.run(
        [
            sys.executable,
            LIBRARY,
            "verdict",
            "--repo=%s" % repo,
            "--manifest=%s" % manifest_path,
            "--tool-version=%s" % TOOL_VERSION,
            "--execution-id=%s" % execution_identity(env),
            "--changed-from=%s" % base_ref(repo),
        ],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )
    sys.stdout.write(completed.stdout)
    sys.stderr.write(completed.stderr)
    return completed.returncode


def invalidate(repo: Path, reason: str, env: dict) -> None:
    """Fail the last verdict for HEAD, so a stale pass cannot outlive a gate that never judged."""
    subprocess.run(
        [sys.executable, LIBRARY, "invalidate", "--repo=%s" % repo, "--reason=%s" % reason],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )


def run_gate(repo: Path, env: dict) -> int:
    base = base_ref(repo)
    entries = manifest(repo, env)
    with tempfile.NamedTemporaryFile(
        "w", suffix=".json", delete=False, encoding="utf-8"
    ) as handle:
        json.dump(entries, handle)
        manifest_path = handle.name
    try:
        if not entries:
            # Stated, not silent: the verdict below passes only because the store
            # checks the changed set against the contract's scope and finds nothing
            # to cover. A changed file the selector missed fails it as uncovered.
            sys.stdout.write(
                "mutation-gate: expected set is empty: 0 changed mutable sources against %s; "
                "no slice was measured\n" % base
            )
            return judge(repo, manifest_path, env)
        run_id = begin_run(repo, env)
        if run_id is None:
            invalidate(repo, "begin issued no run id; nothing was measured", env)
            return 2
        plan = plan_run(repo, manifest_path, env, run_id)
        if plan is None:
            invalidate(repo, "the plan could not be read; nothing was measured", env)
            return 2
        measure = plan["measure"] or {}
        reused = plan.get("reuse") or []
        sys.stdout.write(
            "mutation-gate: %d expected slice(s) against %s: %d reused, %d to measure\n"
            % (len(entries), base, len(reused), len(measure))
        )
        for slice_id in reused:
            sys.stdout.write("mutation-gate: %s: reused (green, unchanged)\n" % slice_id)
        failed = False
        by_id = {entry["slice_id"]: entry for entry in entries}
        for slice_id in sorted(measure):
            entry = by_id[slice_id]
            counts = measure_slice(repo, entry, env)
            if counts is None:
                failed = True
                continue
            verdict = verdict_of(counts)
            if not record_slice(repo, entry, counts, verdict, plan, run_id, env):
                failed = True
                continue
            sys.stdout.write(
                "mutation-gate: %s: %s expected=%d killed=%d survived=%d not_run=%d\n"
                % (
                    slice_id,
                    verdict,
                    counts["expected"],
                    counts["killed"],
                    counts["survived"],
                    counts["not_run"],
                )
            )
            if verdict not in PASSING:
                failed = True
        # A carved file's digest binds it to one revision, and that revision is
        # read once, before the run. An edit to the file or to the registry while
        # a slice is measuring would leave the store judging a set the run never
        # saw, so the expected set is read again and must be the same one.
        if source_files(repo) != [entry["slice_id"] for entry in entries]:
            invalidate(
                repo, "the expected set changed while the run was measuring", env
            )
            sys.stderr.write(
                "mutation-gate: the expected set changed while the run was measuring; "
                "the verdict is invalidated\n"
            )
            return 2
        outcome = judge(repo, manifest_path, env)
        if failed and outcome == 0:
            sys.stderr.write(
                "mutation-gate: a measured slice did not pass but the verdict published a pass\n"
            )
            return 1
        return outcome
    finally:
        os.unlink(manifest_path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--manifest", action="store_true", help="print the slices the plan would use"
    )
    parser.add_argument("--repo", default=None, help="the checkout to judge")
    args = parser.parse_args(argv)
    repo = Path(args.repo).resolve() if args.repo else repository_root()
    try:
        if args.manifest:
            sys.stdout.write(json.dumps(manifest(repo), indent=2, sort_keys=True) + "\n")
            return 0
        return run_gate(repo, dict(os.environ))
    except GateError as error:
        sys.stderr.write("mutation-gate: %s\n" % error)
        # A gate that could not name its set judged nothing, and a pass left on
        # disk from an earlier head would outlive it. A --repo that is not a
        # directory has no verdict on disk to invalidate, and the store would be
        # asked to run in a cwd that does not exist.
        if not args.manifest and repo.is_dir():
            invalidate(repo, "the gate could not name its expected set: %s" % error,
                       dict(os.environ))
        return 2


if __name__ == "__main__":
    sys.exit(main())

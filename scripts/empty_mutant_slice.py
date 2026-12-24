#!/usr/bin/env python3
"""Decide whether a mutation slice generated no mutant at all.

mutmut writes one ``.meta`` file per module it prepared, holding
``exit_code_by_key``: one key per generated mutant. A module with nothing to
mutate, such as one holding only a docstring, still gets its file, with an empty
map.

An empty map alone is not enough. mutmut fills the maps before it runs the tests
that collect coverage, so a failing test at that stage leaves empty maps behind
on a module that has mutants, and its own output says it failed to collect
stats. It mutates functions and methods only, and it generates a mutant for a
function only when the selected tests execute it; a module full of unexercised
functions therefore looks exactly like a docstring-only one in the metadata, so
the source is read too: a module that declares a function and produced no mutant
is not empty, its tests do not exercise it, and the slice is unmeasured. The
remaining case, a module with no function to mutate, counts as empty only when
the run's log also carries mutmut's own stopping line, at the start of a line,
with no failing test reported anywhere in the same log: the selected tests can
print that text, so a failure beside it refutes it. mutmut failing to collect
stats refutes it too, and so does a FAILED or ERROR line or a FAILURES or ERRORS
banner; a short-summary banner does not, since skips print it as well. A pytest
summary reporting no pass refutes it too: every test skipped is no test passing.

Every source the run declared must have its own map. mutmut writes one per
module it prepared, so a declared module without one was not measured, and its
silence is a gap rather than evidence. A map whose mutant entries are empty
while its ``hash_by_function_name`` still names functions is a module mutmut saw
functions in and generated nothing for, which is not a module with nothing to
mutate either.

    empty_mutant_slice.py <mutants-dir> --workspace <tree> [--run-log <log>]
      0  no module declares a function, every map is empty, and the log agrees
      1  at least one mutant was generated
      2  no metadata to judge, or the log does not settle it; not measured
      3  a module declares a function but generated no mutant; not measured

    empty_mutant_slice.py settle --mutants <dir> --workspace <tree>
        --run-log <log> --run-status <n> --stats-out <path> --selector <text>
      Settles the decision inside the container after a failed run: when the
      evidence says the slice is empty and no explicit selector was given, it
      writes the zero report and exits 0; otherwise it exits with the run's own
      status, so a failure is never turned into a receipt.
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import re
import sys
from pathlib import Path
from typing import Iterable, Sequence

NO_MUTANTS = 0
HAS_MUTANTS = 1
NO_METADATA = 2
CODE_NOT_EXERCISED = 3
STOPPED_LINE = (
    "Stopping early, because we could not find any test case for any mutant"
)
FAILED_TEST = re.compile(r"^(?:FAILED|ERROR) |^=+ (?:FAILURES|ERRORS) =+$")
STATS_FAILED = (
    "failed to collect stats. runner returned",
    "failed to collect stats, no active tests found",
)


def declares_a_function(source: Path) -> bool | None:
    """Whether the module defines a function or method, or None when unreadable."""
    try:
        tree = ast.parse(source.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, ValueError, RecursionError):
        return None
    return any(
        isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        for node in ast.walk(tree)
    )


def map_state(path: Path) -> tuple[bool, bool] | None:
    """Whether ``(exit_code_by_key, hash_by_function_name)`` are empty, or None.

    Both maps matter. An empty mutant map beside a hash map that still names
    functions is a module mutmut saw functions in and generated nothing for,
    which is not a module with nothing to mutate.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    exit_codes = data.get("exit_code_by_key")
    hashes = data.get("hash_by_function_name")
    if not isinstance(exit_codes, dict) or not isinstance(hashes, dict):
        return None
    return (not exit_codes, not hashes)


def maps_are_empty(path: Path) -> bool | None:
    """Whether both of the module's mutmut maps are empty, or None when unreadable."""
    state = map_state(path)
    return None if state is None else state == (True, True)


def classify(
    root: Path,
    workspace: Path | None,
    run_log: Path | None,
    expected: Sequence[Path] = (),
) -> int:
    metas = sorted(root.rglob("*.meta"))
    if not metas or workspace is None:
        return NO_METADATA
    if expected:
        # mutmut writes a map per module it prepared. A run that names three
        # modules and wrote maps for two measured two, and the third's silence
        # is not evidence of anything.
        prepared = {path.relative_to(root).with_suffix("") for path in metas}
        for source in expected:
            if source not in prepared:
                sys.stderr.write(
                    "%s was asked for and mutmut wrote no map for it: the run "
                    "did not measure it\n" % source
                )
                return NO_METADATA
    for path in metas:
        state = map_state(path)
        if state is None:
            return NO_METADATA
        exit_empty, hashes_empty = state
        if not exit_empty:
            return HAS_MUTANTS
        if exit_empty and not hashes_empty:
            source = workspace / path.relative_to(root).with_suffix("")
            sys.stderr.write(
                "%s names functions and mutmut generated no mutant for it: the "
                "tests selected for this slice do not execute it, or nothing in "
                "it is mutable\n" % source
            )
            return CODE_NOT_EXERCISED
    for path in metas:
        source = workspace / path.relative_to(root).with_suffix("")
        functions = declares_a_function(source)
        if functions is None:
            return NO_METADATA
        if functions:
            sys.stderr.write(
                "%s declares a function and mutmut generated no mutant: the "
                "tests selected for this slice do not execute it, or nothing "
                "in it is mutable\n" % source
            )
            return CODE_NOT_EXERCISED
    if run_log is None:
        return NO_METADATA
    try:
        stopped = _log_verdict(run_log)
    except OSError:
        return NO_METADATA
    return NO_MUTANTS if stopped else NO_METADATA


# pytest's summary line, with or without the "=== ... ===" banner a verbose run
# adds. It opens with a count, or with "no tests ran", and always ends in
# " in 12.34s"; once a run passes a minute pytest appends the long form,
# " (0:01:01)". The count words are not enumerated: a plugin adds its own
# ("422 subtests passed"), and an unknown word is not a reason to certify a
# slice empty or to refuse one. The opening count is required: a log line that
# merely ends in "in 2s" is not a summary, and taking it for one moved the
# verdict off the real summary.
SUMMARY_HEAD = re.compile(r"^(?:no tests ran|\d+ \S)")
SUMMARY_TAIL = re.compile(r" in \d+(?:\.\d+)?s(?: \(\d+:\d+:\d+\))?$")
# A passing test count, read as a whole count: "3 subtests passed" names a
# skipped test's subtests, not a test that passed.
PASSED_COUNT = re.compile(r"(?:^|, )\d+ passed\b")


def summary_counts(line):
    """The pytest summary line without its banner, or None.

    A quiet run prints the counts with no rule around them; a verbose one wraps
    the same line in "=" characters. Both are read so an all-skipped run
    refutes the stopping line whichever way the run printed. The summary starts
    in the column pytest writes it in: an indented copy is captured test output,
    the same ground the stopping line is read on, and reading one as the summary
    replaced an all-skipped run's counts with a test's quoted text.
    """
    body = line.rstrip()
    if body[:1].isspace():
        return None
    if body.startswith("="):
        body = body.strip("=").strip()
    if not SUMMARY_HEAD.match(body):
        return None
    return body if SUMMARY_TAIL.search(body) else None


def _log_verdict(run_log: Path) -> bool:
    """Whether the log says mutmut stopped and shows no test failing or skipping.

    Read line by line: a large run's log is the biggest artifact here, and this
    only needs one line at a time.
    """
    with run_log.open("r", encoding="utf-8", errors="replace") as handle:
        return _lines_settle_it(handle)


def _lines_settle_it(lines: Iterable[str]) -> bool:
    """Whether these log lines say mutmut stopped, with no failing or skipped test.

    The selected tests can print the stopping text themselves, and a test that
    asserts on it prints it inside its own failure output. The stopping line is
    read only where mutmut emits it, at the start of a line. A failure marker
    anywhere in the same log refutes it: a FAILED or ERROR line, a FAILURES or
    ERRORS banner, or mutmut saying it failed to collect stats. A pytest run
    whose summary reports no pass refutes it too: every test skipped is no test
    passing, and a run in which nothing passed is no evidence about any mutant.
    """
    stopped = False
    summary = ""
    for line in lines:
        stripped = line.strip()
        if FAILED_TEST.match(stripped) or stripped.startswith(STATS_FAILED):
            return False
        counts = summary_counts(line)
        if counts is not None:
            summary = counts
        # At the start of a line, as mutmut writes it: an indented copy is
        # captured output from a test, not the engine saying it stopped.
        if line.startswith(STOPPED_LINE):
            stopped = True
    # The verdict needs a summary that names a pass, and the stopping line is
    # printed after pytest's summary: a log cut before it, or one whose summary
    # spells its counts in a shape neither pattern knows, has a skipped count
    # the reader cannot see and used to certify an empty slice.
    if not summary or not PASSED_COUNT.search(summary):
        return False
    return stopped


# The source paths the run was told to mutate, set by the mutation wrapper.
DECLARED_SOURCES_ENV = "MCP_BROKER_MUTATION_PATHS_TO_MUTATE"


def _declared_sources(workspace: Path) -> list[Path]:
    """The modules the run named, each relative to ``workspace``.

    A directory names every module under it, which is what mutmut mutates when
    it is handed one.
    """
    sources: list[Path] = []
    for entry in os.environ.get(DECLARED_SOURCES_ENV, "").split():
        path = workspace / entry
        if path.is_dir():
            sources.extend(
                sorted(module.relative_to(workspace) for module in path.rglob("*.py"))
            )
        else:
            sources.append(Path(entry))
    return sources


def settle_main(arguments: list[str]) -> int:
    """Write the zero report only when the evidence settles it; else keep the failure."""
    parser = argparse.ArgumentParser(
        prog="empty_mutant_slice.py settle",
        description="Settle a failed slice inside the container, or keep its failure.",
    )
    parser.add_argument("--mutants", required=True)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--run-log", required=True)
    parser.add_argument("--run-status", required=True, type=int)
    parser.add_argument("--stats-out", required=True)
    parser.add_argument("--selector", required=True)
    try:
        args = parser.parse_args(arguments)
    except SystemExit as error:
        return error.code if isinstance(error.code, int) else NO_METADATA
    if args.run_status == 0:
        return 0
    # make mutate-file names the mutant it wants. A selector that matched
    # nothing is a failure, never an empty slice.
    if args.selector.strip():
        return args.run_status
    root = Path(args.mutants)
    if not root.is_dir():
        return args.run_status
    workspace = Path(args.workspace)
    declared = _declared_sources(workspace)
    if not declared:
        # The wrapper names the modules the run asked for. Nothing named is
        # nothing measured, and a run that cannot say what it asked for must
        # not settle as an empty slice: an omitted module disappears.
        sys.stderr.write(
            "the run named no source to mutate (%s unset): nothing was measured\n"
            % DECLARED_SOURCES_ENV
        )
        return args.run_status
    verdict = classify(
        root, workspace, Path(args.run_log), declared
    )
    if verdict != NO_MUTANTS:
        return args.run_status
    try:
        stats = Path(args.stats_out)
        stats.parent.mkdir(parents=True, exist_ok=True)
        stats.write_text(json.dumps({"total": 0}) + "\n", encoding="utf-8")
    except OSError as error:
        sys.stderr.write("could not write %s: %s\n" % (args.stats_out, error))
        return args.run_status
    sys.stdout.write("no mutant was generated: recording the slice as empty\n")
    return 0


def main(argv: list[str]) -> int:
    if len(argv) > 1 and argv[1] == "settle":
        return settle_main(argv[2:])
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mutants", help="the tree mutmut wrote its .meta files under")
    parser.add_argument(
        "--workspace", default=None, help="the tree the mutated sources live in"
    )
    parser.add_argument("--run-log", default=None, help="the run's console log")
    try:
        args = parser.parse_args(argv[1:])
    except SystemExit as error:
        return error.code if isinstance(error.code, int) else NO_METADATA
    root = Path(args.mutants)
    if not root.is_dir():
        return NO_METADATA
    return classify(
        root,
        Path(args.workspace) if args.workspace else None,
        Path(args.run_log) if args.run_log else None,
    )


if __name__ == "__main__":
    sys.exit(main(sys.argv))

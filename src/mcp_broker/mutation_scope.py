"""Resolve mutation paths from the repo's mutmut configuration and git diff."""

from __future__ import annotations

import argparse
import configparser
import fnmatch
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path


DEFAULT_CARVEOUT_REGISTRY = Path("docs/mutation-carveouts.md")
CONTRACT_PATH = Path(".mutation-gate.json")
REQUIREMENTS_PATH = Path("requirements.txt")
REGISTRY_TEXT_ENCODING = "utf-8"
WHOLE_FILE_CELL = "whole file"
WHOLE_FILE_DIGEST = re.compile(r"SHA-256 `([0-9a-f]{64})`")
# A PEP 440 version as pip writes it: an optional leading `v`, which compares
# equal to the same version without it, then dots, local `+`, epoch `!` and
# underscore segments. One character class serves the pin and the row, so a
# version cannot be read in full on one side and truncated on the other.
ENGINE_VERSION = r"v?[0-9][0-9A-Za-z._+!\-]*"
# A row's version ends where the cell's text does: whitespace, the separator
# before the digest, a comma or a closing bracket. A version followed by
# anything else is a spelling this reader cannot honour, and reading its
# prefix would bind a pin the row never named. A `.` is not a terminator: it
# belongs to a version, so `3.7.0*` must not read as `3.7`. Case-insensitive
# because a leading `v` may be written either way.
ROW_ENGINE = re.compile(
    r"\bmutmut (" + ENGINE_VERSION + r")(?=$|[\s,;|)\]}])", re.I
)
# A requirements line that names mutmut as a requirement, however it spells the
# rest, so a pin this file cannot read is refused rather than read as no pin.
# Requirement names compare case-insensitively (PEP 503), so both patterns do.
ENGINE_PIN_ENTRY = re.compile(r"^[ \t]*mutmut(?![\w.\-])", re.M | re.I)
# An exact pin in any of pip's spellings: `==` or arbitrary equality `===`,
# parentheses only when paired, an extras group, and trailing per-requirement
# options in the `=` form, the space form or `-C`'s glued form. A value is read
# the way shlex splits it: a backslash outside quotes escapes one character,
# inside single quotes it is literal and cannot escape the closing quote, and
# inside double quotes an escaped quote does not close the value. A value never
# spans a line: an option with no value is a line pip rejects, and letting the
# value cross into the next requirement would read one that is not there.
# Option names are case-sensitive, as pip's are, so `--HASH` is not a pin.
# The comment rule has run, so `#` only survives inside a token. A PEP 508
# marker may follow the pin with or without a space after the `;`, but not one
# carrying a word that starts with a dash: pip reads that as an option, and
# this reader does not, so refusing it is how an unreadable line stays loud. A
# marker token never spans a line either, or a broken trailing marker would
# swallow the requirement that follows it. Only the first token's space is
# optional; every later token needs separating whitespace, so the repeat is not
# a nullable separator inside `+`, which would make a failing marker line
# backtrack exponentially instead of raising.
ENGINE_PIN_OPTION = r"(?:--hash|--config-settings|-C)"
# The `=` form is only for the long options: `-C`'s glued form below also
# accepts a value that starts with `=`, so letting `-C` reach the `=` form
# would make `-C=a` match two branches and a repeated option list backtrack
# exponentially. Each option spelling matches exactly one branch.
ENGINE_PIN_LONG_OPTION = r"(?:--hash|--config-settings)"
ENGINE_PIN_VALUE = r"""(?:\\[^\n]|[^ \t"'\\\n]|"(?:[^"\\\n]|\\[^\n])*"|'[^'\n]*')+"""
ENGINE_PIN = re.compile(
    r"^[ \t]*(?i:mutmut)[ \t]*(?:\[[^\]\n]*\])?[ \t]*"
    r"(?:\([ \t]*={2,3}[ \t]*((?i:" + ENGINE_VERSION + r"))[ \t]*\)"
    r"|={2,3}[ \t]*((?i:" + ENGINE_VERSION + r")))"
    r"(?:[ \t]+" + ENGINE_PIN_LONG_OPTION + r"=" + ENGINE_PIN_VALUE
    + r"|[ \t]+" + ENGINE_PIN_OPTION + r"[ \t]+" + ENGINE_PIN_VALUE
    + r"|[ \t]+-C" + ENGINE_PIN_VALUE + r")*"
    r"(?:[ \t]*;[ \t]*(?!-)[^ \t\n]+(?:[ \t]+(?!-)[^ \t\n]+)*)?[ \t]*$",
    re.M,
)
# pip's own comment rule: a `#` starts a comment only at the start of a line or
# after whitespace.
PIP_COMMENT = re.compile(r"(^|\s+)#.*$")


def _canonical_version(version: str) -> str:
    """A version with pip's optional `v` prefix dropped, for comparing two pins.

    `v3.8.0` and `3.8.0` are the same release (PEP 440), so the comparison is
    made on the version without the prefix. The registry row and the installed
    pin are still reported as written.
    """
    return version[1:] if version[:1] in ("v", "V") else version


def _join_pip_lines(text: str) -> str:
    """Join a requirements file's continuations the way pip's reader does.

    pip continues a line only when its last character is a backslash and the
    line is not a whole-line comment, and joins with the backslashes stripped
    and nothing inserted. Joining a comment line, a line with spaces after its
    backslash, or inserting a space all merge lines pip keeps separate, and a
    merged line can hide the requirement that follows one.

    pip's reader then drops every comment from the joined text, inline ones
    included, and that order matters: a marker followed by an inline comment
    (`; python_version >= "3.10" # pinned`) is common output, and reading the
    comment as part of the marker refuses the pin. Dropping comments first also
    stops an option from taking a comment as its value.

    A comment line gets one leading space, as pip gives it, so a continuation
    that ends its backslash against the next line's comment cannot glue the
    comment onto the requirement and hide the `#`.
    """
    lines: list[str] = []
    pending = ""
    for line in text.splitlines():
        if not line.endswith("\\") or PIP_COMMENT.match(line):
            if PIP_COMMENT.match(line):
                line = " " + line
            lines.append(pending + line)
            pending = ""
        else:
            pending += line.strip("\\")
    if pending:
        lines.append(pending)
    return "\n".join(PIP_COMMENT.sub("", line) for line in lines)


def _split_config_paths(value: str) -> list[Path]:
    return [Path(line.strip()) for line in value.splitlines() if line.strip()]


def load_mutation_roots(config_path: Path) -> list[Path]:
    parser = configparser.ConfigParser()
    parser.optionxform = str
    parser.read(config_path)
    if not parser.has_option("mutmut", "paths_to_mutate"):
        raise ValueError(f"{config_path} has no mutmut paths_to_mutate")
    return _split_config_paths(parser.get("mutmut", "paths_to_mutate"))


def _current_digest(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _engine_pin(repo_root: Path) -> str | None:
    """The one mutmut version the repo installs, or None when it does not name it.

    A requirements file that is absent pins nothing. A file that cannot be read
    for any other reason raises: reading it as "no pin" would silently drop the
    engine-drift guard every row depends on. So does a mutmut line whose version
    cannot be read, and a file that pins two versions, since either way the
    guard cannot say which engine the rows' evidence belongs to.
    """
    try:
        text = (repo_root / REQUIREMENTS_PATH).read_text(encoding=REGISTRY_TEXT_ENCODING)
    except FileNotFoundError:
        return None
    joined = _join_pip_lines(text)
    pins: list[str] = []
    for entry in ENGINE_PIN_ENTRY.finditer(joined):
        line = joined[entry.start():].splitlines()[0].strip()
        match = ENGINE_PIN.match(joined, entry.start())
        if match is None:
            raise ValueError(
                "%s names mutmut on a line the pin cannot be read from: %r; the "
                "engine-drift guard would be skipped" % (REQUIREMENTS_PATH, line)
            )
        pins.append(match.group(1) or match.group(2))
    if not pins:
        return None
    versions = sorted({_canonical_version(pin) for pin in pins})
    if len(versions) > 1:
        raise ValueError(
            "%s pins more than one mutmut version (%s); the engine-drift guard "
            "cannot say which engine the rows belong to"
            % (REQUIREMENTS_PATH, ", ".join(versions))
        )
    return pins[0]


def load_whole_file_carveouts(registry_path: Path, *, repo_root: Path) -> set[Path]:
    """Whole-file rows whose recorded digest still matches the file on disk.

    A row is a claim about one revision of one file under one engine. Reading it
    without the digest would keep an edited file out of the expected set while
    the registry itself says drift invalidates the row, so a row with no digest,
    a file that is gone, and a file whose bytes changed all exclude nothing. The
    cell must say exactly `whole file`: a row for a line range is a narrower
    claim, and treating it as whole would stop the rest of the file being
    mutated. A row naming an absolute or parent-relative path is skipped rather
    than read from outside the checkout. A recorded engine that differs from the
    installed pin raises, because the engine is half of why the row exists.
    """
    rows = registry_path.read_bytes().decode(REGISTRY_TEXT_ENCODING).splitlines()
    pin = _engine_pin(repo_root)
    resolved_root = repo_root.resolve()
    carveouts: set[Path] = set()
    for row in rows:
        table_row = row.strip().removeprefix("|")
        cells = [cell.strip() for cell in table_row.split("|")]
        # A digest lives past the file and range cells, so a row with fewer than
        # three cells cannot carry the claim this reader honours.
        if len(cells) < 3 or cells[1].lower() != WHOLE_FILE_CELL:
            continue
        file_cell = cells[0]
        if not (file_cell.startswith("`") and file_cell.endswith("`")):
            continue
        # The digest and the engine are one claim, so both come from the cell
        # that carries the digest. Reading the whole row would let a version
        # named later in the explanation bind a cell whose own version this
        # reader cannot read.
        signatures = [
            match for cell in cells if (match := WHOLE_FILE_DIGEST.search(cell))
        ]
        if not signatures:
            continue
        recorded = signatures[0]
        signature = recorded.string
        relative = Path(file_cell[1:-1])
        if relative.is_absolute() or ".." in relative.parts:
            continue
        candidate = (repo_root / relative).resolve()
        if candidate != resolved_root and resolved_root not in candidate.parents:
            continue
        engine = ROW_ENGINE.search(signature)
        if pin is not None and (
            engine is None
            or _canonical_version(engine.group(1)) != _canonical_version(pin)
        ):
            raise ValueError(
                "%s exempts %s under mutmut %s while the repo pins %s; engine "
                "drift invalidates the row, so its evidence has to be re-derived"
                % (
                    registry_path,
                    relative.as_posix(),
                    engine.group(1) if engine else "no version",
                    pin,
                )
            )
        if _current_digest(repo_root / relative) != recorded.group(1):
            continue
        carveouts.add(relative)
    return carveouts


def load_contract_scope_excludes(repo_root: Path) -> list[str]:
    """The paths or globs the receipt store takes out of its changed-set check."""
    path = repo_root / CONTRACT_PATH
    try:
        value = json.loads(path.read_text(encoding=REGISTRY_TEXT_ENCODING))
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as error:
        raise ValueError("%s cannot be read: %s" % (path, error)) from None
    if not isinstance(value, dict):
        raise ValueError("%s must be a JSON object" % path)
    scope = value.get("scope")
    if scope is None:
        scope = {}
    if not isinstance(scope, dict):
        raise ValueError("%s: scope must be an object" % path)
    excludes = scope.get("exclude")
    if excludes is None:
        excludes = []
    if not isinstance(excludes, list) or not all(isinstance(item, str) for item in excludes):
        raise ValueError("%s: scope.exclude must be a list of paths" % path)
    return excludes


def _glob_spellings(glob: str) -> tuple[str, ...]:
    """`glob` plus every spelling with a whole-segment `**/` dropped.

    The receipt store matches scope entries with fnmatch over these spellings,
    because fnmatch reads `**/` as `*` then `/` and would otherwise need a
    directory. Expanding the same way here keeps one entry naming the same
    files on both sides.
    """
    found = {glob}
    pending = [glob]
    while pending:
        current = pending.pop()
        for hit in re.finditer(re.escape("**/"), current):
            at = hit.start()
            if at != 0 and current[at - 1] != "/":
                continue
            dropped = current[:at] + current[hit.end():]
            if dropped not in found:
                found.add(dropped)
                pending.append(dropped)
    return tuple(sorted(found))


def _scope_glob_matches(path: str, glob: str) -> bool:
    return any(fnmatch.fnmatchcase(path, spelling) for spelling in _glob_spellings(glob))


def check_contract_agreement(
    repo_root: Path, carveouts: set[Path], *, universe: set[str]
) -> None:
    """The registry's carve-outs and the contract's exclusions must name the same files.

    Two consumers decide whether one file is measured, and neither reads the
    other: the gate drops a registry row's file from the manifest, and the store
    drops a contract exclusion from the changed set it fails by name. Declaring
    a file on one side only fails either way, and the failure reads like an
    unrelated one - `uncovered` for a file the engine cannot score, or a slice
    measured until the run exits without stats. Comparing them here names the
    cause instead. Both sides are matched with the store's own semantics, globs
    included. An exclusion that also covers a mutable file no row names is
    refused: the store would excuse that file while nothing here accounts for
    it, which is how a broad glob turns one exemption into cover for a file
    nobody reviewed.
    """
    declared = load_contract_scope_excludes(repo_root)
    registered = {path.as_posix() for path in carveouts}
    covered = {
        path
        for path in registered
        if any(_scope_glob_matches(path, glob) for glob in declared)
    }
    overbroad = sorted(
        path
        for path in universe
        if path not in registered
        and any(_scope_glob_matches(path, glob) for glob in declared)
    )
    used = {
        glob
        for glob in declared
        if any(_scope_glob_matches(path, glob) for path in registered)
    }
    contract_only = sorted(set(declared) - used)
    registry_only = sorted(registered - covered)
    if not contract_only and not registry_only and not overbroad:
        return
    raise ValueError(
        "%s scope.exclude and the registry's active whole-file rows name different "
        "files: contract-only %s, registry-only %s, excluded-with-no-row %s; declare "
        "an exemption in both places or in neither"
        % (CONTRACT_PATH.as_posix(), contract_only, registry_only, overbroad)
    )


def _is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True


def select_changed_mutation_paths(
    repo_root: Path,
    changed_paths: list[Path],
    *,
    mutation_roots: list[Path],
    whole_file_carveouts: set[Path] | None = None,
) -> list[Path]:
    selected: list[Path] = []
    seen: set[Path] = set()
    carveouts = whole_file_carveouts or set()
    for path in changed_paths:
        normalized = Path(path.as_posix())
        absolute = repo_root / normalized
        if normalized.suffix != ".py" or not absolute.is_file():
            continue
        if normalized in carveouts:
            continue
        if not any(_is_relative_to(normalized, root) for root in mutation_roots):
            continue
        if normalized not in seen:
            selected.append(normalized)
            seen.add(normalized)
    return selected


def select_all_mutation_paths(
    repo_root: Path,
    *,
    mutation_roots: list[Path],
    whole_file_carveouts: set[Path] | None = None,
) -> list[Path]:
    candidates: list[Path] = []
    for root in mutation_roots:
        absolute_root = repo_root / root
        if absolute_root.is_file():
            candidates.append(root)
            continue
        candidates.extend(
            path.relative_to(repo_root) for path in absolute_root.rglob("*.py")
        )
    return select_changed_mutation_paths(
        repo_root,
        sorted(candidates, key=Path.as_posix),
        mutation_roots=mutation_roots,
        whole_file_carveouts=whole_file_carveouts,
    )


def changed_paths_from_git(repo_root: Path, diff_base: str) -> list[Path]:
    result = subprocess.run(
        [
            "git",
            "diff",
            "--name-only",
            "--diff-filter=ACMRT",
            diff_base,
            "--",
        ],
        cwd=repo_root,
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git diff failed for {diff_base}: {result.stderr.strip()}")
    return [Path(line.strip()) for line in result.stdout.splitlines() if line.strip()]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--diff-base", default="origin/main")
    parser.add_argument("--all", action="store_true", dest="select_all")
    parser.add_argument("--format", choices=["lines", "make"], default="lines")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    repo_root = args.root.resolve()
    roots = load_mutation_roots(repo_root / "setup.cfg")
    whole_file_carveouts = load_whole_file_carveouts(
        repo_root / DEFAULT_CARVEOUT_REGISTRY, repo_root=repo_root
    )
    universe = {
        path.as_posix()
        for path in select_all_mutation_paths(repo_root, mutation_roots=roots)
    }
    check_contract_agreement(repo_root, whole_file_carveouts, universe=universe)
    if args.select_all:
        selected = select_all_mutation_paths(
            repo_root,
            mutation_roots=roots,
            whole_file_carveouts=whole_file_carveouts,
        )
    else:
        changed_paths = changed_paths_from_git(repo_root, args.diff_base)
        selected = select_changed_mutation_paths(
            repo_root,
            changed_paths,
            mutation_roots=roots,
            whole_file_carveouts=whole_file_carveouts,
        )
    separator = " " if args.format == "make" else "\n"
    sys.stdout.write(separator.join(path.as_posix() for path in selected))
    if selected:
        sys.stdout.write("\n")
    return 0

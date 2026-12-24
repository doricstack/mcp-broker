#!/usr/bin/env python3
"""Select pytest files affected by changed mcp-broker files."""

from __future__ import annotations

import argparse
import ast
from fnmatch import fnmatchcase
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from typing import Sequence


# Rename detection names only the new path of a moved file, and a test still
# importing the old name would go unselected; without it a move is a delete of
# the old path and an add of the new one.
DIFF_NAMES = ["diff", "--name-only", "-z", "--no-renames", "--diff-filter=ACMTD"]
# The largest file the deletion check will read to prove nothing names a deleted
# module. Past it the file is not searched and no exemption is granted, so a
# large untracked artifact costs time only if it is small enough to read.
MAX_SEARCH_BYTES = 4 * 1024 * 1024
# What every file read together may hold. A checkout of large files under the
# per-file cap would otherwise cost gigabytes to answer one deletion.
MAX_SEARCH_TOTAL_BYTES = 256 * 1024 * 1024


def _git_lines(root: Path, args: list[str]) -> list[str]:
    result = subprocess.run(
        ["git", *args],
        cwd=root,
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(detail or "git change selection failed")
    # Bytes, not text: text mode translates carriage returns, which can be part
    # of a filename, and a reader whose name was rewritten is not found.
    if "-z" in args:
        # A name with a space, a quote or a non-ASCII byte comes back quoted in
        # git's line output, which then matches no path and no file's text: a
        # deleted module could hide behind the quote marks and look unread.
        return [
            item.decode("utf-8", "surrogateescape")
            for item in result.stdout.split(b"\0")
            if item
        ]
    return [
        line.decode("utf-8", "surrogateescape")
        for line in result.stdout.splitlines()
        if line
    ]


def changed_files(root: Path, tier: str, base: str) -> list[str]:
    override = os.environ.get("CITS_CHANGED_FILES")
    if override is not None:
        return sorted({line.strip() for line in override.splitlines() if line.strip()})
    if tier == "commit":
        committed = []
    else:
        committed = _git_lines(root, [*DIFF_NAMES, f"{base}...HEAD"])
    working = _git_lines(root, [*DIFF_NAMES, "HEAD"])
    staged = _git_lines(root, [*DIFF_NAMES, "--cached", "HEAD"])
    untracked = _git_lines(root, ["ls-files", "-z", "--others", "--exclude-standard"])
    return sorted(set(committed + working + staged + untracked))


def _is_regular_file(path: Path, *, root: Path | None = None) -> bool:
    """Return True when PATH exists as a non-symlink regular file without symlinked dirs under ROOT."""
    if root is not None:
        try:
            rel_parts = path.relative_to(root).parts
        except ValueError:
            return False
        if not rel_parts or ".." in rel_parts or "." in rel_parts:
            return False
        cur = root
        for part in rel_parts[:-1]:
            cur = cur / part
            try:
                if stat.S_ISLNK(cur.lstat().st_mode):
                    return False
            except OSError:
                return False
    try:
        st = path.lstat()
    except OSError:
        return False
    return not stat.S_ISLNK(st.st_mode) and stat.S_ISREG(st.st_mode)


def _test_files(root: Path) -> list[tuple[Path, str]]:
    tests_root = root / "tests"
    if not tests_root.is_dir() or tests_root.is_symlink():
        return []
    files: list[tuple[Path, str]] = []
    for path in sorted(tests_root.rglob("test_*.py")):
        if not _is_regular_file(path, root=root):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            relative = path.relative_to(root).as_posix()
            raise ValueError(f"cannot read test file {relative}: {exc}") from exc
        files.append((path, text))
    return files


def _python_dependency_tests(root: Path, changed: str, tests: list[tuple[Path, str]]) -> set[str]:
    path = Path(changed)
    if path.suffix != ".py":
        return set()
    if path.parts[:2] == ("src", "mcp_broker"):
        module_parts = path.with_suffix("").parts[1:]
    elif path.parts[:2] == ("tests", "support"):
        module_parts = path.with_suffix("").parts
    else:
        return set()
    module = ".".join(module_parts)
    stem = path.stem
    selected: set[str] = set()
    for test, text in tests:
        relative = test.relative_to(root).as_posix()
        if stem in test.stem:
            selected.add(relative)
            continue
        if module in text or f"from mcp_broker import {stem}" in text:
            selected.add(relative)
    return selected


def _module_name(root: Path, path: Path) -> str | None:
    relative = path.relative_to(root)
    if relative.suffix != ".py":
        return None
    parts = relative.with_suffix("").parts
    if parts[:1] == ("src",):
        parts = parts[1:]
    if not parts or parts[0] not in {"mcp_broker", "tests"}:
        return None
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _imported_modules(path: Path, module: str) -> set[str]:
    imported, _ = _analyze_python_source(
        path.read_text(encoding="utf-8"), str(path), module
    )
    return imported


def _resolve_import_module_literal(name: str, package: str | None) -> str | None:
    if not name:
        return None
    if not name.startswith("."):
        return name
    if not package:
        return None
    dots = len(name) - len(name.lstrip("."))
    remainder = name[dots:]
    package_parts = package.split(".")
    if dots > len(package_parts):
        return None
    base_parts = package_parts[: len(package_parts) - dots + 1]
    if remainder:
        base_parts.extend(remainder.split("."))
    return ".".join(base_parts)


def _static_dynamic_import_target(
    call: ast.Call, *, is_import_module: bool
) -> tuple[bool, str | None]:
    """Return ``(is_static, resolved_module)`` for an import_module/__import__ call."""
    if any(isinstance(arg, ast.Starred) for arg in call.args):
        return False, None
    if any(kw.arg is None for kw in call.keywords):
        return False, None
    keywords = {kw.arg: kw.value for kw in call.keywords if kw.arg is not None}
    name_node = call.args[0] if call.args else keywords.get("name")
    if not (isinstance(name_node, ast.Constant) and isinstance(name_node.value, str)):
        return False, None
    package_value: str | None = None
    if is_import_module:
        package_node = call.args[1] if len(call.args) >= 2 else keywords.get("package")
        if package_node is not None:
            if not (
                isinstance(package_node, ast.Constant)
                and (package_node.value is None or isinstance(package_node.value, str))
            ):
                return False, None
            package_value = package_node.value
        resolved = _resolve_import_module_literal(name_node.value, package_value)
        if name_node.value.startswith(".") and resolved is None:
            return False, None
        return True, resolved
    return True, name_node.value


def _analyze_python_source(
    source: str, filename: str, module: str | None
) -> tuple[set[str], bool]:
    """Return ``(imported_modules, has_dynamic_import)`` for Python source text."""
    tree = ast.parse(source, filename=filename)
    imported: set[str] = set()
    has_dynamic_import = False
    package = (
        ""
        if module is None
        else (module if Path(filename).name == "__init__.py" else module.rpartition(".")[0])
    )
    import_module_aliases: set[str] = set()
    builtin_import_aliases: set[str] = set()
    importlib_aliases: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "importlib":
                    importlib_aliases.add(alias.asname or alias.name)
            if module is not None:
                imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module == "importlib":
                for alias in node.names:
                    if alias.name == "import_module":
                        import_module_aliases.add(alias.asname or alias.name)
            elif node.level == 0 and node.module == "builtins":
                for alias in node.names:
                    if alias.name == "__import__":
                        builtin_import_aliases.add(alias.asname or alias.name)
            if module is None:
                continue
            base_parts = package.split(".") if package else []
            if node.level:
                base_parts = base_parts[: max(0, len(base_parts) - node.level + 1)]
            else:
                base_parts = []
            if node.module:
                base_parts.extend(node.module.split("."))
            base = ".".join(base_parts)
            if base:
                imported.add(base)
                imported.update(
                    f"{base}.{alias.name}" for alias in node.names if alias.name != "*"
                )

    static_call_funcs: set[int] = set()
    static_attr_bases: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        is_import_module = False
        is_dynamic_call = False
        if isinstance(node.func, ast.Name):
            if node.func.id in ({"import_module"} | import_module_aliases):
                is_dynamic_call = True
                is_import_module = True
            elif node.func.id in ({"__import__"} | builtin_import_aliases):
                is_dynamic_call = True
        elif isinstance(node.func, ast.Attribute):
            if node.func.attr == "import_module":
                is_dynamic_call = True
                is_import_module = True
            elif node.func.attr == "__import__":
                is_dynamic_call = True
        if not is_dynamic_call:
            continue
        is_static, target = _static_dynamic_import_target(
            node, is_import_module=is_import_module
        )
        if is_static:
            static_call_funcs.add(id(node.func))
            if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
                static_attr_bases.add(id(node.func.value))
            if target:
                imported.add(target)
        else:
            has_dynamic_import = True

    if not has_dynamic_import:
        tracked_names = (
            {"__import__"} | import_module_aliases | builtin_import_aliases | importlib_aliases
        )
        for node in ast.walk(tree):
            if id(node) in static_call_funcs or id(node) in static_attr_bases:
                continue
            if isinstance(node, ast.Attribute) and node.attr in {
                "import_module",
                "__import__",
            }:
                has_dynamic_import = True
                break
            if isinstance(node, ast.Name) and node.id in tracked_names:
                has_dynamic_import = True
                break

    return imported, has_dynamic_import


def _transitive_dependency_tests(
    root: Path,
    changed: str,
    *,
    graph: tuple[list[tuple[str, str, bool]], dict[str, list[int]]] | None = None,
) -> set[str]:
    changed_module = _module_name(root, root / changed)
    if changed_module is None:
        return set()
    if graph is None:
        graph = _build_python_dependency_graph(root)
    node_meta, importers_of = graph
    affected_modules = {changed_module}
    frontier = [changed_module]
    visited_nodes: set[int] = set()
    selected: set[str] = set()
    while frontier:
        module_name = frontier.pop()
        for idx in importers_of.get(module_name, ()):
            if idx in visited_nodes:
                continue
            visited_nodes.add(idx)
            relative, node_module, is_test = node_meta[idx]
            if is_test:
                selected.add(relative)
            elif node_module not in affected_modules:
                affected_modules.add(node_module)
                frontier.append(node_module)
    return selected


def _build_python_dependency_graph(
    root: Path,
    cached_texts: dict[Path, str] | None = None,
) -> tuple[list[tuple[str, str, bool]], dict[str, list[int]]]:
    node_meta: list[tuple[str, str, bool]] = []
    importers_of: dict[str, list[int]] = {}
    for scope in (root / "src", root / "tests"):
        if not scope.is_dir() or scope.is_symlink():
            continue
        for path in sorted(scope.rglob("*.py")):
            if not _is_regular_file(path, root=root):
                continue
            module = _module_name(root, path)
            if not module:
                continue
            relative = path.relative_to(root).as_posix()
            is_test = relative.startswith("tests/") and path.name.startswith("test_")
            text = cached_texts.get(path) if cached_texts else None
            try:
                if text is None:
                    imports = _imported_modules(path, module)
                else:
                    imports, _ = _analyze_python_source(text, str(path), module)
            except (OSError, UnicodeDecodeError, SyntaxError, ValueError) as exc:
                raise ValueError(f"cannot inspect Python imports for {relative}: {exc}") from exc
            idx = len(node_meta)
            node_meta.append((relative, module, is_test))
            for imported_mod in imports:
                importers_of.setdefault(imported_mod, []).append(idx)
    return node_meta, importers_of


def _is_safe_impact_pattern(pattern: object, *, non_empty: bool = True) -> bool:
    if not isinstance(pattern, str):
        return False
    if non_empty and not pattern:
        return False
    if "\\" in pattern:
        return False
    parts = pattern.split("/")
    if pattern.startswith("/") or ".." in parts or "." in parts or "" in parts:
        return False
    if ":" in parts[0]:
        return False
    return True


def _load_test_impact_payload(root: Path) -> dict | None:
    config_path = root / ".test-impact.json"
    try:
        st = config_path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(f"cannot inspect .test-impact.json: {exc}") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise ValueError(".test-impact.json must be a regular file")
    try:
        payload = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid .test-impact.json: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError(".test-impact.json root must be an object")
    if "map" not in payload or not isinstance(payload["map"], list):
        raise ValueError(".test-impact.json map must be a list")
    rows = payload["map"]
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError(".test-impact.json map entries must be objects")
        if "changed" not in row or "runTests" not in row:
            raise ValueError(".test-impact.json map entries require changed and runTests")
        if not _is_safe_impact_pattern(row["changed"], non_empty=True):
            raise ValueError(".test-impact.json map entry changed must be a safe non-empty relative string")
        run_tests = row["runTests"]
        if not isinstance(run_tests, list) or not all(
            _is_safe_impact_pattern(p, non_empty=True) for p in run_tests
        ):
            raise ValueError(".test-impact.json runTests must be a list of safe non-empty relative strings")
    return payload


def _declared_tests(
    root: Path,
    changed: str,
    *,
    payload: dict | None = None,
    glob_cache: dict[str, list[str]] | None = None,
) -> set[str]:
    if payload is None:
        payload = _load_test_impact_payload(root)
        if payload is None:
            return set()
    selected: set[str] = set()
    for row in payload.get("map", []):
        pattern = row.get("changed")
        if not isinstance(pattern, str) or not fnmatchcase(changed, pattern):
            continue
        for test_pattern in row.get("runTests", []):
            matches = glob_cache.get(test_pattern) if glob_cache is not None else None
            if matches is None:
                try:
                    matches = [
                        path.relative_to(root).as_posix()
                        for path in root.glob(test_pattern)
                        if _is_regular_file(path, root=root)
                    ]
                except (OSError, ValueError, IndexError, NotImplementedError) as exc:
                    raise ValueError(f"invalid .test-impact.json glob pattern {test_pattern!r}: {exc}") from exc
                if glob_cache is not None:
                    glob_cache[test_pattern] = matches
            selected.update(matches)
    return selected


def _is_git_repo_root(root: Path) -> bool:
    try:
        top = _git_lines(root, ["rev-parse", "--show-toplevel"])
    except RuntimeError:
        return False
    return bool(top) and Path(top[0]).resolve() == root.resolve()


def _tree_files(root: Path) -> list[Path]:
    """Every file left in the tree: git's list when ``root`` is a repository's
    top level, otherwise a walk that leaves out ``.git``."""
    if _is_git_repo_root(root):
        listed = _git_lines(
            root, ["ls-files", "-z", "--cached", "--others", "--exclude-standard"]
        )
        return [root / line for line in listed if _readable_entry(root / line)]
    found: list[Path] = []
    for directory, subdirectories, names in os.walk(root):
        subdirectories[:] = [name for name in subdirectories if name != ".git"]
        found.extend(
            Path(directory, name) for name in names if _readable_entry(Path(directory, name))
        )
    return found


def _git_index_entries(root: Path) -> list[tuple[str, str, str, str]]:
    """Return ``(mode, oid, stage, relative_path)`` entries from the Git index."""
    result = subprocess.run(
        ["git", "ls-files", "--stage", "-z"],
        cwd=root,
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(detail or "git index inspection failed")
    entries: list[tuple[str, str, str, str]] = []
    for record in result.stdout.split(b"\0"):
        if not record:
            continue
        meta_bytes, path_bytes = record.split(b"\t", 1)
        mode, oid, stage = meta_bytes.decode("ascii").split(" ")
        path_str = path_bytes.decode("utf-8", "surrogateescape")
        entries.append((mode, oid, stage, path_str))
    return entries


def _read_index_blobs(
    root: Path, oids: list[str]
) -> tuple[dict[str, bytes], bool]:
    """Read Git index blobs within size caps; returns ``(blobs_by_oid, complete)``."""
    unique_oids = list(dict.fromkeys(oids))
    if not unique_oids:
        return {}, True
    query = ("\n".join(unique_oids) + "\n").encode("ascii")
    check = subprocess.run(
        ["git", "cat-file", "--batch-check=%(objecttype) %(objectsize)"],
        cwd=root,
        input=query,
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if check.returncode != 0:
        return {}, False
    lines = check.stdout.splitlines()
    if len(lines) != len(unique_oids):
        return {}, False
    fetch_oids: list[str] = []
    complete = True
    total = 0
    for oid, line in zip(unique_oids, lines):
        parts = line.decode("ascii", "replace").split()
        if len(parts) != 2 or parts[0] != "blob":
            complete = False
            continue
        try:
            size = int(parts[1])
        except ValueError:
            complete = False
            continue
        if size > MAX_SEARCH_BYTES or total + size > MAX_SEARCH_TOTAL_BYTES:
            complete = False
            continue
        fetch_oids.append(oid)
        total += size
    if not fetch_oids:
        return {}, complete
    batch = subprocess.run(
        ["git", "cat-file", "--batch"],
        cwd=root,
        input=("\n".join(fetch_oids) + "\n").encode("ascii"),
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if batch.returncode != 0:
        return {}, False
    raw = batch.stdout
    blobs: dict[str, bytes] = {}
    offset = 0
    for expected_oid in fetch_oids:
        newline = raw.find(b"\n", offset)
        if newline == -1:
            return blobs, False
        header = raw[offset:newline].decode("ascii", "replace").split()
        if len(header) != 3 or header[1] != "blob":
            return blobs, False
        try:
            size = int(header[2])
        except ValueError:
            return blobs, False
        start = newline + 1
        end = start + size
        if end > len(raw):
            return blobs, False
        blobs[expected_oid] = raw[start:end]
        offset = end + 1 if end < len(raw) and raw[end : end + 1] == b"\n" else end
    return blobs, complete


def _readable_entry(path: Path) -> bool:
    """A file, or a symlink: a link whose target is gone still names the target."""
    return path.is_file() or path.is_symlink()


def _read_regular_file(path: Path, limit: int) -> bytes | None:
    """The file's bytes when it is a regular file no larger than ``limit``.

    Opened non-blocking and read through the descriptor that was checked. A
    symlink to a FIFO can then be refused instead of blocking the whole run,
    and a device reporting size zero cannot yield more than that size. A link
    whose target is gone raises here, which is also what this check looks for.
    """
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            return None
        data = os.read(descriptor, info.st_size)
    except OSError:
        return None
    finally:
        os.close(descriptor)
    return data if len(data) == info.st_size else None


class _RemainingTree:
    """What is left in the tree, read once and only when a deletion asks."""

    def __init__(self, root: Path, *, source: str = "working") -> None:
        self.root = root
        self.source = source
        self._texts: list[bytes] | None = None
        self._imports: set[str] | None = None
        self._has_dynamic_imports = False
        self._complete = True
        self._index_entries: list[tuple[str, str, str, str]] | None = None
        self._index_paths: set[str] | None = None
        self._index_blobs: dict[str, bytes] | None = None

    def _load_index_entries(self) -> list[tuple[str, str, str, str]]:
        if self._index_entries is None:
            try:
                self._index_entries = _git_index_entries(self.root)
            except RuntimeError:
                self._index_entries = []
                self._complete = False
            self._index_paths = {path for _, _, _, path in self._index_entries}
        return self._index_entries

    def _load_index_blobs(self) -> dict[str, bytes]:
        if self._index_blobs is None:
            entries = self._load_index_entries()
            oids: list[str] = []
            for mode, oid, stage, _ in entries:
                if stage != "0" or mode == "160000":
                    self._complete = False
                    continue
                oids.append(oid)
            blobs, complete = _read_index_blobs(self.root, oids)
            if not complete:
                self._complete = False
            self._index_blobs = blobs
        return self._index_blobs

    def contains(self, relative: str) -> bool:
        """Whether ``relative`` is present in this tree snapshot."""
        if self.source == "index":
            self._load_index_entries()
            return Path(relative).as_posix() in (self._index_paths or set())
        return (self.root / relative).exists()

    def texts(self) -> list[bytes]:
        if self._texts is None:
            if self.source == "index":
                entries = self._load_index_entries()
                blobs = self._load_index_blobs()
                texts: list[bytes] = []
                for mode, oid, stage, _ in entries:
                    if stage != "0" or mode == "160000":
                        continue
                    data = blobs.get(oid)
                    if data is None:
                        self._complete = False
                        continue
                    texts.append(data)
                self._texts = texts
            else:
                texts = []
                total = 0
                for path in _tree_files(self.root):
                    # A file too large to read whole, a special file, or one the
                    # run cannot hold beside what it already read is one whose
                    # silence this check cannot prove, so the exemption is refused
                    # below.
                    data = _read_regular_file(path, MAX_SEARCH_BYTES)
                    if data is None or total + len(data) > MAX_SEARCH_TOTAL_BYTES:
                        self._complete = False
                        continue
                    texts.append(data)
                    total += len(data)
                self._texts = texts
        return self._texts

    def complete(self) -> bool:
        """Whether every file left in the tree was searched whole."""
        return self._complete

    def index_test_files(self) -> list[tuple[Path, str]]:
        """Return ``(path, text)`` for every ``tests/**/test_*.py`` entry in the Git index."""
        if self.source != "index":
            return []
        entries = self._load_index_entries()
        blobs = self._load_index_blobs()
        result: list[tuple[Path, str]] = []
        for mode, oid, stage, rel in entries:
            if stage != "0" or mode == "160000":
                continue
            rel_path = Path(rel)
            if (
                rel_path.parts[:1] != ("tests",)
                or rel_path.suffix != ".py"
                or not rel_path.name.startswith("test_")
            ):
                continue
            data = blobs.get(oid)
            if data is None:
                self._complete = False
                continue
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                self._complete = False
                continue
            result.append((self.root / rel_path, text))
        return result

    def _scan_python(self) -> None:
        if self._imports is not None:
            return
        imported: set[str] = set()
        if self.source == "index":
            entries = self._load_index_entries()
            blobs = self._load_index_blobs()
            for mode, oid, stage, rel_path in entries:
                if stage != "0" or mode == "160000" or mode == "120000":
                    continue
                path = self.root / rel_path
                if path.suffix != ".py":
                    continue
                module = _module_name(self.root, path)
                data = blobs.get(oid)
                if data is None:
                    self._complete = False
                    continue
                try:
                    file_imports, dynamic = _analyze_python_source(
                        data.decode("utf-8"), str(path), module
                    )
                except (UnicodeDecodeError, SyntaxError, ValueError):
                    self._complete = False
                    continue
                imported.update(file_imports)
                if dynamic:
                    self._has_dynamic_imports = True
        else:
            for path in _tree_files(self.root):
                if path.suffix != ".py":
                    continue
                module = _module_name(self.root, path)
                data = _read_regular_file(path, MAX_SEARCH_BYTES)
                if data is None:
                    self._complete = False
                    continue
                try:
                    file_imports, dynamic = _analyze_python_source(
                        data.decode("utf-8"), str(path), module
                    )
                except (OSError, UnicodeDecodeError, SyntaxError, ValueError):
                    # A file this cannot parse may be the reader being looked
                    # for, so nothing is exempted on its silence.
                    self._complete = False
                    continue
                imported.update(file_imports)
                if dynamic:
                    self._has_dynamic_imports = True
        self._imports = imported

    def imports(self) -> set[str]:
        self._scan_python()
        return self._imports or set()

    def has_dynamic_imports(self) -> bool:
        """Whether any remaining Python file has a non-literal dynamic import."""
        self._scan_python()
        return self._has_dynamic_imports


def _encodings(name: str) -> list[bytes]:
    """How ``name`` looks in the UTF-8 or the UTF-16 text of a file.

    A reader written in UTF-16, such as a Windows script, does not hold the
    name's UTF-8 bytes, and a scan of those alone reports it as no reader.
    """
    encoded = [name.encode("utf-8", "surrogateescape")]
    for codec in ("utf-16-le", "utf-16-be"):
        try:
            encoded.append(name.encode(codec))
        except UnicodeEncodeError:
            continue
    return encoded


def _validate_paths(paths: Sequence[str], *, label: str) -> None:
    """Reject paths containing newlines or carriage returns.

    The selector emits newline-delimited paths for line-oriented callers, so a
    filename containing ``\\n`` or ``\\r`` would split into bogus entries.
    """
    for path in paths:
        if "\n" in path or "\r" in path:
            raise ValueError(
                f"{label} path contains unsupported newline or carriage return: {path!r}"
            )


def _deleted_without_readers(
    root: Path,
    relative: str,
    remaining: _RemainingTree,
    *,
    check_exists: bool = True,
) -> bool:
    """A deleted file no reader is left for cannot break anything.

    That holds only for a Python module under ``src/`` and a test file, and
    only when nothing left in the tree names it: not its path, not its dotted
    module name (``-m mcp_broker.old_worker`` is a reader no import graph
    sees), not its file name, no static import, and no non-literal dynamic
    import (``importlib.import_module`` / ``__import__``) whose target cannot
    be proven absent. Any other deleted file, such as a Dockerfile or a support
    script a test opens by path, stays unmapped so the selector refuses rather
    than guess which test reads it.
    """
    path = Path(relative)
    if (check_exists and remaining.contains(relative)) or path.suffix != ".py":
        return False
    is_source = path.parts[:1] == ("src",)
    is_test = path.parts[:1] == ("tests",) and path.name.startswith("test_")
    if not (is_source or is_test):
        return False
    module = _module_name(root, root / path)
    if module is None:
        # A module under src/ outside the mcp_broker namespace (a console script
        # in pyproject.toml can name one, e.g. tools.emit:main) has no dotted
        # name this check knows how to search for, so its deletion stays
        # unmapped rather than being exempted on evidence it cannot gather.
        return False
    # The stem too: `from mcp_broker import old_worker` in a script names the
    # module without a path, a file name or an import the AST scan can see,
    # since that scan covers src/ and tests/ and not scripts/.
    names = {relative, path.name, path.stem, module}
    needles = [encoded for name in names for encoded in _encodings(name)]
    for text in remaining.texts():
        if any(needle in text for needle in needles):
            return False
    imports = remaining.imports()
    if remaining.has_dynamic_imports():
        return False
    if not remaining.complete():
        return False
    return module not in imports


def select_affected_tests(
    root: Path, changed: list[str], *, tier: str = "push"
) -> tuple[list[str], list[str]]:
    _validate_paths(changed, label="changed")
    if not changed:
        return [], []
    declared_payload = _load_test_impact_payload(root)
    glob_cache: dict[str, list[str]] = {}
    tests: list[tuple[Path, str]] | None = None
    working_text_by_rel: dict[str, str] | None = None
    working_texts_by_path: dict[Path, str] | None = None
    working_remaining: _RemainingTree | None = None
    index_checked = False
    index_remaining: _RemainingTree | None = None
    index_tests: list[tuple[Path, str]] | None = None
    index_text_by_rel: dict[str, str] | None = None
    dependency_graph: tuple[list[tuple[str, str, bool]], dict[str, list[int]]] | None = None

    def get_tests() -> tuple[list[tuple[Path, str]], dict[str, str], dict[Path, str]]:
        nonlocal tests, working_text_by_rel, working_texts_by_path
        if tests is None:
            tests = _test_files(root)
            working_text_by_rel = {p.relative_to(root).as_posix(): text for p, text in tests}
            working_texts_by_path = dict(tests)
        assert working_text_by_rel is not None and working_texts_by_path is not None
        return tests, working_text_by_rel, working_texts_by_path

    def get_working_remaining() -> _RemainingTree:
        nonlocal working_remaining
        if working_remaining is None:
            working_remaining = _RemainingTree(root, source="working")
        return working_remaining

    def get_index_remaining() -> _RemainingTree | None:
        nonlocal index_checked, index_remaining
        if not index_checked:
            index_checked = True
            if tier == "commit" and _is_git_repo_root(root):
                index_remaining = _RemainingTree(root, source="index")
        return index_remaining

    def get_index_tests() -> tuple[list[tuple[Path, str]], dict[str, str]] | None:
        nonlocal index_tests, index_text_by_rel
        idx_rem = get_index_remaining()
        if idx_rem is None:
            return None
        if index_tests is None:
            index_tests = idx_rem.index_test_files()
            index_text_by_rel = {p.relative_to(root).as_posix(): text for p, text in index_tests}
        assert index_text_by_rel is not None
        return index_tests, index_text_by_rel

    selected: set[str] = set()
    unmapped: list[str] = []
    for relative in changed:
        path = root / relative
        mapped: set[str] = set()
        if (
            relative.startswith("tests/")
            and _is_regular_file(path, root=root)
            and path.suffix == ".py"
            and path.name.startswith("test_")
        ):
            mapped.add(relative)
        rel_path = Path(relative)
        is_tracked_py = (
            rel_path.suffix == ".py"
            and (
                rel_path.parts[:2] == ("src", "mcp_broker")
                or rel_path.parts[:2] == ("tests", "support")
                or _module_name(root, path) is not None
            )
        )
        if is_tracked_py:
            loaded_tests, work_rel_texts, work_path_texts = get_tests()
            mapped.update(_python_dependency_tests(root, relative, loaded_tests))
            idx_rem = get_index_remaining()
            if idx_rem is not None and not idx_rem.contains(relative):
                loaded_index = get_index_tests()
                if loaded_index is not None:
                    idx_tests, idx_rel_texts = loaded_index
                    if idx_tests:
                        index_deps = _python_dependency_tests(root, relative, idx_tests)
                        if any(
                            candidate not in mapped
                            or idx_rel_texts.get(candidate) != work_rel_texts.get(candidate)
                            for candidate in index_deps
                        ):
                            # A staged test references this deleted module in the index,
                            # and an unstaged edit or deletion changed or hid that test in
                            # the working tree; refuse narrowing so the broken staged
                            # import cannot slip through.
                            unmapped.append(relative)
            if _module_name(root, path) is not None:
                if dependency_graph is None:
                    dependency_graph = _build_python_dependency_graph(root, work_path_texts)
                mapped.update(_transitive_dependency_tests(root, relative, graph=dependency_graph))
        if declared_payload is not None:
            mapped.update(
                _declared_tests(root, relative, payload=declared_payload, glob_cache=glob_cache)
            )
        if not mapped:
            readerless = _deleted_without_readers(root, relative, get_working_remaining())
            if readerless:
                idx_rem = get_index_remaining()
                if idx_rem is not None and not idx_rem.contains(relative):
                    # During commit checks, a staged deletion must also be proven
                    # readerless against the Git index so an unstaged deletion or
                    # edit of a reader cannot hide a staged import.
                    readerless = _deleted_without_readers(
                        root, relative, idx_rem, check_exists=False
                    )
            if not readerless:
                unmapped.append(relative)
        selected.update(mapped)
    selected_sorted = sorted(selected)
    _validate_paths(selected_sorted, label="selected")
    return selected_sorted, unmapped


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--tier", choices=["commit", "push"], required=True)
    parser.add_argument("--base", default="origin/main")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    root = args.root.resolve()
    try:
        changed = changed_files(root, args.tier, args.base)
        if not changed:
            # An empty change set has nothing to miss, so it is not a failure.
            # A change set that selects no test is, and the caller says so.
            return 0
        selected, unmapped = select_affected_tests(root, changed, tier=args.tier)
    except (OSError, RuntimeError, ValueError, json.JSONDecodeError) as exc:
        sys.stderr.write(f"affected test selection failed: {exc}\n")
        return 2
    if unmapped:
        for path in unmapped:
            sys.stderr.write(f"no affected tests: {path}\n")
        return 2
    if not selected:
        sys.stderr.write("affected test selection returned zero tests\n")
        return 2
    sys.stdout.write("\n".join(selected) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

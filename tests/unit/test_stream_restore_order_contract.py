"""A test that swaps a standard stream must not hand back a closed capture stream.

pytest undoes fixtures in reverse setup order. With `monkeypatch` requested before
`capsys`, monkeypatch records the capture stream as the value to restore, and
restores it after capsys has closed it: `sys.stdout` stays closed for every later
test in the process.
"""

from __future__ import annotations

import ast
from pathlib import Path

TESTS_ROOT = Path(__file__).resolve().parents[1]
CAPTURE_FIXTURES = ("capsys", "capsysbinary", "capfd", "capfdbinary")
STREAMS = ("stdin", "stdout", "stderr")


def _replaces_a_stream(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
        return False
    if node.func.attr != "setattr" or ast.unparse(node.func.value) != "monkeypatch":
        return False
    target = ast.unparse(node.args[0]) if node.args else ""
    if target.strip("'\"") in {f"sys.{name}" for name in STREAMS}:
        return True
    if target != "sys" or len(node.args) < 2:
        return False
    return ast.unparse(node.args[1]).strip("'\"") in STREAMS


def _restores_a_closed_stream(function: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    names = [argument.arg for argument in function.args.args + function.args.kwonlyargs]
    captures = [names.index(name) for name in CAPTURE_FIXTURES if name in names]
    if "monkeypatch" not in names or not captures:
        return False
    if names.index("monkeypatch") > min(captures):
        return False
    return any(_replaces_a_stream(node) for node in ast.walk(function))


def _offenders(source: str) -> list[str]:
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if _restores_a_closed_stream(node):
            found.append(node.name)
    return found


def test_the_scan_names_a_stream_swap_requested_before_the_capture() -> None:
    source = (
        "def test_bad(monkeypatch, capsys):\n"
        "    monkeypatch.setattr(sys, 'stdout', object())\n"
        "def test_bad_dotted(monkeypatch, capfd):\n"
        "    monkeypatch.setattr('sys.stderr', object())\n"
        "def test_capture_first(capsys, monkeypatch):\n"
        "    monkeypatch.setattr(sys, 'stdout', object())\n"
        "def test_other_attribute(monkeypatch, capsys):\n"
        "    monkeypatch.setattr(sys, 'argv', [])\n"
    )

    assert _offenders(source) == ["test_bad", "test_bad_dotted"]


def test_no_test_leaves_a_closed_standard_stream_behind() -> None:
    paths = sorted(TESTS_ROOT.rglob("*.py"))
    assert len(paths) > 50

    found = []
    for path in paths:
        for name in _offenders(path.read_text(encoding="utf-8")):
            found.append(f"{path.relative_to(TESTS_ROOT)}::{name}")

    assert found == [], "request capsys/capfd before monkeypatch in these tests"

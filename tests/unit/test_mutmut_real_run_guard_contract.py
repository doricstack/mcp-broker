"""The installed mutmut survives a leaked thread that starts children.

The guard recognizes mutmut's forks and waits by the file they are called from,
so a mutmut release that moves either one would disarm it. These cases run the
installed mutmut on a small project whose test leaves a thread starting children
in mutmut's own process.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
GUARD_DIRECTORY = REPO_ROOT / "scripts" / "mutmut_guard"
INHERITED_RUNNER_PREFIXES = ("MUTANT_", "MUTMUT_", "PYTEST_")

PROJECT_FILES = {
    "setup.cfg": "[mutmut]\npaths_to_mutate=pkg\ntests_dir=tests\n",
    "pkg/__init__.py": "",
    "pkg/totals.py": (
        "def total(first: int, second: int) -> int:\n"
        "    return first + second + 0\n"
    ),
    "tests/test_totals.py": """
import subprocess
import sys
import threading
import time

from pkg.totals import total

STRAYS = []


def _keep_starting_children():
    for _ in range(300):
        STRAYS.append(subprocess.Popen([sys.executable, "-c", "pass"]))
        time.sleep(0.05)


def test_total_while_a_leaked_thread_starts_children():
    if not STRAYS:
        threading.Thread(target=_keep_starting_children, daemon=True).start()
        time.sleep(0.5)
    assert total(2, 3) == 5
""",
}


def _run_mutmut(project: Path, *, guarded: bool) -> subprocess.CompletedProcess:
    for name, text in PROJECT_FILES.items():
        path = project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(INHERITED_RUNNER_PREFIXES)
    }
    environment.pop("PYTHONPATH", None)
    if guarded:
        environment["MUTMUT_UNLOAD_GUARD"] = "1"
        environment["PYTHONPATH"] = str(GUARD_DIRECTORY)

    return subprocess.run(
        [str(Path(sys.executable).parent / "mutmut"), "run", "--max-children", "2"],
        cwd=project,
        env=environment,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def test_guarded_mutmut_measures_every_mutant(tmp_path: Path) -> None:
    completed = _run_mutmut(tmp_path, guarded=True)

    assert completed.returncode == 0, completed.stdout[-2000:] + completed.stderr[-2000:]
    meta = json.loads((tmp_path / "mutants" / "pkg" / "totals.py.meta").read_text(encoding="utf-8"))
    exit_codes = list(meta["exit_code_by_key"].values())
    assert exit_codes
    assert None not in exit_codes


def test_unguarded_mutmut_loses_the_run_on_the_same_project(tmp_path: Path) -> None:
    """Without this failure the guarded case above would prove nothing."""
    completed = _run_mutmut(tmp_path, guarded=False)

    assert completed.returncode != 0
    assert "KeyError" in completed.stderr

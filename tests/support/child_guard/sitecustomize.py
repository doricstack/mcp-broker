"""Guard every interpreter a test run starts against signaling a stranger.

On the path of those interpreters only. Python imports one `sitecustomize`, so
this one runs the next on the path before it installs the guard.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import sys
from pathlib import Path


_HERE = Path(__file__).resolve().parent
_REPOSITORY = _HERE.parents[2]


def _run_the_next_sitecustomize() -> None:
    elsewhere = [entry for entry in sys.path if Path(entry or ".").resolve() != _HERE]
    spec = importlib.machinery.PathFinder.find_spec("sitecustomize", elsewhere)
    if spec is not None and spec.loader is not None:
        spec.loader.exec_module(importlib.util.module_from_spec(spec))


def _guard_this_interpreter() -> None:
    # Last on the path, and only for this import.
    sys.path.append(str(_REPOSITORY))
    try:
        from tests.support import signal_guard
    finally:
        sys.path.pop()
    signal_guard.install(started_by_the_run=True)


_run_the_next_sitecustomize()
_guard_this_interpreter()

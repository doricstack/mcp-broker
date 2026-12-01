"""The mutation runner's self-check may leak; no other run may."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest


pytestmark = [pytest.mark.unit, pytest.mark.error_simulation]

ROOT = Path(__file__).resolve().parents[2]

# A socket in a cycle with collection off is only found when pytest shuts down.
LEAKS_AND_FAILS = """
import gc
import socket


def _leak_into_a_cycle():
    leaked = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    cycle = [leaked]
    cycle.append(cycle)


def test_fails_and_leaks_a_socket():
    gc.disable()
    _leak_into_a_cycle()
    raise AssertionError("sabotaged")
"""


def _run_leaking_suite(directory: Path, mutant: str | None) -> subprocess.CompletedProcess[str]:
    (directory / "pytest.ini").write_text("[pytest]\nfilterwarnings =\n    error\n", encoding="utf-8")
    (directory / "conftest.py").write_text(
        "from tests.support.forced_fail import pytest_configure\n", encoding="utf-8"
    )
    (directory / "test_leak.py").write_text(LEAKS_AND_FAILS, encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    env.pop("MUTANT_UNDER_TEST", None)
    env.pop("PYTEST_ADDOPTS", None)
    if mutant is not None:
        env["MUTANT_UNDER_TEST"] = mutant
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "test_leak.py"],
        cwd=directory,
        env=env,
        capture_output=True,
        check=False,
        text=True,
        timeout=60,
    )


def test_the_self_check_reports_a_failed_test_and_nothing_worse(tmp_path: Path) -> None:
    done = _run_leaking_suite(tmp_path, "fail")

    assert done.returncode == 1, done.stdout + done.stderr
    assert "1 failed" in done.stdout
    assert "Traceback" not in done.stderr
    assert "PytestUnraisableExceptionWarning" not in done.stderr


@pytest.mark.parametrize("mutant", [None, "", "module.x__mutmut_1"], ids=["plain", "stats", "mutant"])
def test_every_other_run_still_turns_a_leak_into_an_error(
    tmp_path: Path,
    mutant: str | None,
) -> None:
    done = _run_leaking_suite(tmp_path, mutant)

    assert done.returncode != 0
    assert "PytestUnraisableExceptionWarning" in done.stdout + done.stderr


def test_the_suite_installs_the_same_rule() -> None:
    conftest = (ROOT / "tests" / "conftest.py").read_text(encoding="utf-8")

    assert "from tests.support.forced_fail import pytest_configure" in conftest

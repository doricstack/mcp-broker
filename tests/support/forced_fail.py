"""Let the mutation runner's self-check end with a plain test failure."""

from __future__ import annotations

import os

import pytest


def pytest_configure(config: pytest.Config) -> None:
    """Under the self-check every mutated function raises, so teardowns are skipped.

    What that leaks is its own doing. Turned into an error at shutdown it crashes
    the runner before it can count the failure it asked for.
    """
    if os.environ.get("MUTANT_UNDER_TEST") == "fail":
        config.addinivalue_line("filterwarnings", "ignore::pytest.PytestUnraisableExceptionWarning")

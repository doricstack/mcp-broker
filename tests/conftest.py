"""Suite-wide guards."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from tests.support import signal_guard
from tests.support.forced_fail import pytest_configure


signal_guard.install()

__all__ = ["pytest_configure"]


@pytest.fixture(autouse=True)
def _no_signal_to_a_stranger() -> Iterator[None]:
    """Fail the test even when the code under test swallowed the refusal."""
    signal_guard.take_refusals()
    yield
    refused = signal_guard.take_refusals()
    assert not refused, f"signaled a process this run did not start: {refused}"

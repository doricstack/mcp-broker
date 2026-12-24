"""Package-level POSIX support helper for ``mcp_broker.testing``."""

from __future__ import annotations

import sys

import pytest

from mcp_broker.testing import posix_harness_supported

pytestmark = pytest.mark.unit


def test_posix_harness_supported_checks_explicit_and_host_platforms() -> None:
    assert posix_harness_supported("win32") is False
    assert posix_harness_supported("linux") is True
    assert posix_harness_supported("darwin") is True
    assert posix_harness_supported() is (sys.platform != "win32")

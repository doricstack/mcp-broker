"""The launcher reads a stop answer before it decides to exit without one.

Only the daemon's own ``stopping`` acknowledgement proves the stop ended it; a
listener that replaced the socket can answer anything, including a JSON value
that is not an object at all.
"""

from __future__ import annotations

import sys

import pytest

from tests.support.platforms import skip_module_without_posix_harness

# The launcher imports the daemon, which imports fcntl, so the module is
# skipped before that import is reached on Windows.
skip_module_without_posix_harness()

from mcp_broker.testing.daemon_launcher import _stopped

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (b'{"result": {"stopping": true}}', True),
        (b'{"result": {"stopping": false}}', False),
        (b'{"result": {"stopped": true}}', False),
        (b'{"error": {"code": -32603}}', False),
        (b"42", False),
        (b'"stopping"', False),
        (b"[true]", False),
        (b"null", False),
        (b"not json", False),
        (b"\xff", False),
    ],
    ids=[
        "acknowledged",
        "declined",
        "wrong-key",
        "error",
        "number",
        "string",
        "array",
        "null",
        "not-json",
        "not-utf8",
    ],
)
def test_only_the_stops_own_acknowledgement_counts(answer: bytes, expected: bool) -> None:
    assert _stopped(answer) is expected


@pytest.mark.skipif(
    sys.version_info >= (3, 12),
    reason="this interpreter parses a body this deep without RecursionError; "
    "the 3.11 mutation container is where the handler runs",
)
def test_an_answer_nested_past_the_interpreter_depth_is_not_a_stop() -> None:
    """A replacement listener can answer with a body nested past the decoder's
    limit. The lifeline thread must treat it as no acknowledgement and carry on
    to the fallback exit, not die with the directory still there."""
    assert _stopped(b"[" * 2000 + b"]" * 2000) is False

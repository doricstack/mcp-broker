"""A write whose deadline has passed fails at once, and says why."""

from __future__ import annotations

import os
import threading
import time

import pytest

from mcp_broker.stdio_pipes import send_bytes


pytestmark = [pytest.mark.unit, pytest.mark.error_simulation]


def _fill(descriptor: int) -> None:
    """Leave no room in the pipe, down to the last byte."""
    os.set_blocking(descriptor, False)
    for size in (4096, 1):
        with pytest.raises(BlockingIOError):
            while True:
                os.write(descriptor, b"x" * size)


def test_send_bytes_does_not_wait_once_its_deadline_has_passed() -> None:
    read_end, write_end = os.pipe()
    try:
        with os.fdopen(write_end, "wb") as stream:
            _fill(write_end)
            started = time.monotonic()

            with pytest.raises(TimeoutError, match=r"^pipe did not accept the bytes in time$"):
                send_bytes(stream, b"late", deadline=started, lock=threading.Lock())

            assert time.monotonic() - started < 0.9
    finally:
        os.close(read_end)

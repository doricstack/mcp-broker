"""Use an upstream's pipes without ever blocking on one while it may be closed."""

from __future__ import annotations

from contextlib import closing
import os
from pathlib import Path
import select
import threading
import time
from typing import IO


def send_bytes(
    stream: IO[bytes],
    data: bytes,
    *,
    deadline: float,
    lock: threading.Lock,
) -> None:
    """Write it all by the deadline, holding the lock only for writes that return.

    A blocking write on a pipe nobody reads never ends, and closing the stream
    waits for it. Nothing is left in the stream's own buffer, so closing it under
    the same lock returns at once. ValueError means the stream was closed.
    """
    view = memoryview(data)
    while view:
        remaining = max(0, deadline - time.monotonic())
        _, writable, _ = select.select([], [stream], [], remaining)
        if not writable:
            raise TimeoutError("pipe did not accept the bytes in time")
        with lock:
            descriptor = stream.fileno()
            os.set_blocking(descriptor, False)
            try:
                view = view[os.write(descriptor, view) :]
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("pipe did not accept the bytes in time") from None


def close_streams(*streams: IO[bytes] | None) -> None:
    for stream in streams:
        if stream is None:
            continue
        try:
            stream.close()
        except BrokenPipeError:
            # A reader that has gone cannot take buffered bytes. close() reports
            # that after it has closed the descriptor.
            continue


def start_stderr_drainer(stream: IO[bytes], path: Path) -> threading.Thread:
    def drain() -> None:
        with closing(stream), path.open("ab") as handle:
            while chunk := read_stderr_chunk(stream):
                handle.write(chunk)
                handle.flush()

    thread = threading.Thread(target=drain, name=f"mcp-broker-stderr-{path.parent.name}")
    thread.daemon = True
    thread.start()
    return thread


def read_stderr_chunk(stream: IO[bytes] | None) -> bytes:
    if stream is None:
        return b""
    try:
        return stream.read(4096)
    except ValueError:
        return b""

"""Make the system refuse a resource for real, and see what was spawned meanwhile."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import resource
import subprocess
import sys
import threading
from types import FrameType

# More address space than any machine can give one thread.
NO_SUCH_STACK = 1 << 50


@contextmanager
def no_new_threads() -> Iterator[None]:
    """Every thread started meanwhile fails with "can't start new thread"."""
    previous = threading.stack_size(NO_SUCH_STACK)
    try:
        yield
    finally:
        threading.stack_size(previous)


@contextmanager
def no_new_thread_named(name: str) -> Iterator[None]:
    """The same refusal, for one thread this thread starts, found by its name."""
    # Asking for the size also resets it, so put it straight back.
    previous_size = threading.stack_size()
    threading.stack_size(previous_size)

    def watch(frame: FrameType, event: str, _argument: object) -> None:
        if frame.f_code is not threading.Thread.start.__code__:
            return
        if frame.f_locals["self"].name != name:
            return
        # The calls Thread.start itself makes in between must stay refused.
        if event == "call":
            threading.stack_size(NO_SUCH_STACK)
        elif event == "return":
            threading.stack_size(previous_size)

    previous_profile = sys.getprofile()
    sys.setprofile(watch)
    try:
        yield
    finally:
        sys.setprofile(previous_profile)
        threading.stack_size(previous_size)


@contextmanager
def processes_started() -> Iterator[list[subprocess.Popen[bytes]]]:
    """Every process this thread spawns meanwhile, collected as it is created."""
    started: list[subprocess.Popen[bytes]] = []

    def watch(frame: FrameType, event: str, _argument: object) -> None:
        if event == "return" and frame.f_code is subprocess.Popen.__init__.__code__:
            started.append(frame.f_locals["self"])

    previous_profile = sys.getprofile()
    sys.setprofile(watch)
    try:
        yield started
    finally:
        sys.setprofile(previous_profile)


@contextmanager
def no_room_in_files() -> Iterator[None]:
    """Every write that would grow a file fails with "File too large".

    A child process inherits the limit and is killed by it, so start none inside.
    """
    soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, hard))
    try:
        yield
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))

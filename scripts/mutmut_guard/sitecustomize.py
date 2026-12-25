"""Narrow mutmut's module unload so the mutation run cannot segfault.

mutmut 3.7.0 gathers "which lines do the tests cover" by running the whole suite
inside its own process, and then calls `_unload_modules_not_in`, which pops from
`sys.modules` every module that the run imported. The point is to make the
mutated copies importable afterwards. It also unloads third-party modules, and
re-importing a compiled extension in the same process loads a second copy of it.
Upstream documents the resulting crashes (issue 528); here the release gate died
with SIGSEGV in `record_trampoline_hit`, with `yaml._yaml` and
`setproctitle._setproctitle` loaded.

Only the mutated copies need to come out, and every one of them is imported from
`<workspace>/mutants`. Keeping everything else loaded removes the second import
without changing which code the mutants exercise.

It also keeps mutmut's `os.wait()` to the mutants mutmut forked. Tests run
inside the mutmut process can leave a child there: the forced-failure pass breaks
the broker's own process helpers, so its cleanup cannot stop the upstream it
started. mutmut looks every reaped pid up among its mutants, so a stray one
raised `KeyError` and lost the whole slice.

It keeps mutmut's wall timers to running mutants too. mutmut 3.7.0 sends SIGXCPU
to a mutant's pid when its time is up and never cancels that timer, although the
OS can hand the pid of a reaped mutant to any new process, so a late timer could
kill a program that had nothing to do with the run. Upstream fixed it on
2026-12-14 (pull request 677), after release 3.10.0.

Loaded through `PYTHONPATH` on the mutmut invocation, not into the repository's
normal test runs: the guard returns immediately unless `MUTMUT_UNLOAD_GUARD=1`.
"""

from __future__ import annotations

import heapq
import os
import sys
from pathlib import Path

GUARD_ENV_VAR = "MUTMUT_UNLOAD_GUARD"
MUTATED_SOURCE_DIRECTORY = "mutants"
MUTMUT_ENTRY_SUFFIX = os.path.join("mutmut", "__main__.py")
MUTMUT_TIMER_SUFFIX = os.path.join("mutmut", "threading", "timeout.py")


def _mutants_root() -> str:
    return str((Path.cwd() / MUTATED_SOURCE_DIRECTORY).resolve()) + os.sep


def _came_from_the_mutant_tree(module: object, root: str) -> bool:
    filename = getattr(module, "__file__", None)
    if not filename:
        return False
    try:
        return str(Path(filename).resolve()).startswith(root)
    except OSError:
        return False


def install() -> bool:
    """Narrow the unload in place. True when the patch was applied."""
    try:
        from mutmut import code_coverage
    except Exception:
        return False

    if getattr(code_coverage, "_mcp_broker_unload_narrowed", False):
        return True

    root = _mutants_root()

    def _unload_modules_not_in(modules: dict) -> None:
        for name in list(sys.modules):
            if name == "mutmut.code_coverage":
                continue
            if name in modules:
                continue
            if not _came_from_the_mutant_tree(sys.modules.get(name), root):
                continue
            sys.modules.pop(name, None)
        import importlib

        importlib.invalidate_caches()

    code_coverage._unload_modules_not_in = _unload_modules_not_in
    code_coverage.__dict__["_mcp_broker_unload_narrowed"] = True
    return True


def _called_from_mutmut(suffix: str = MUTMUT_ENTRY_SUFFIX) -> bool:
    """True when the caller of the patched function is that file of mutmut."""
    return sys._getframe(2).f_code.co_filename.endswith(suffix)


def _drop_timers(pid: int) -> None:
    """Forget a reaped mutant's timers, so a later mutant with its pid keeps its own."""
    timers = sys.modules.get("mutmut.threading.timeout")
    if timers is None:
        return
    with timers._heap_lock:
        timers._timeout_heap[:] = [entry for entry in timers._timeout_heap if entry[1] != pid]
        heapq.heapify(timers._timeout_heap)


def keep_wait_and_timers_to_mutants() -> None:
    """Make mutmut wait for, and time out, only the children mutmut forked.

    Other callers, including the tests mutmut runs, keep the real behavior. A
    stray child is still reaped here, and its `Popen` owner reads that as
    exited. mutmut waits only while a mutant is running, so an empty record means
    the forks were missed: that wait is left unfiltered and fails loudly instead
    of discarding mutants. A timer that fires for any other pid is told the
    process is gone, which mutmut already expects, so a mutant whose fork was
    missed has no wall limit. A timer that fires between the reap and the discard
    below is still sent; as in the upstream fix, only that instant is open.
    """
    real_fork, real_wait, real_kill = os.fork, os.wait, os.kill
    mutants: set[int] = set()

    def fork() -> int:
        pid = real_fork()
        if pid and _called_from_mutmut():
            mutants.add(pid)
        return pid

    def wait() -> tuple[int, int]:
        if not _called_from_mutmut() or not mutants:
            return real_wait()
        while True:
            pid, status = real_wait()
            if pid in mutants:
                mutants.discard(pid)
                _drop_timers(pid)
                return pid, status

    def kill(pid: int, number: int) -> None:
        if _called_from_mutmut(MUTMUT_TIMER_SUFFIX) and pid not in mutants:
            raise ProcessLookupError(pid)
        real_kill(pid, number)

    os.fork, os.wait, os.kill = fork, wait, kill


if os.environ.get(GUARD_ENV_VAR) == "1":
    install()
    keep_wait_and_timers_to_mutants()

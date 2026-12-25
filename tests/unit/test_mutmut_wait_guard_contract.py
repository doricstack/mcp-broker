"""mutmut reaps its mutants with `os.wait()` and indexes them by pid.

A test that leaves a thread running inside mutmut's own process can start a
child there. `os.wait()` hands that child to mutmut, which raises `KeyError` and
loses the whole slice. The guard makes mutmut's wait return only the children
mutmut forked. mutmut also never cancels a mutant's wall timer, so the guard
lets that timer signal only a mutant that has not been reaped. Every case runs
real processes in a fresh interpreter, loaded the way the Makefile loads the
guard.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
GUARD_DIRECTORY = REPO_ROOT / "scripts" / "mutmut_guard"
MUTANT_EXIT_CODE = 7

MUTMUT_STAND_IN = """
import os
import time


def start_mutant(exit_code):
    pid = os.fork()
    if pid == 0:
        time.sleep(0.5)
        os._exit(exit_code)
    return pid


def reap():
    return os.wait()
"""

PRELUDE = """
import importlib.util
import os
import signal
import subprocess
import sys
import time

spec = importlib.util.spec_from_file_location("mutmut_main", sys.argv[1])
mutmut_main = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mutmut_main)


def start_running_stray():
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])


def start_exited_stray():
    stray = subprocess.Popen([sys.executable, "-c", "pass"])
    os.waitid(os.P_PID, stray.pid, os.WEXITED | os.WNOWAIT)
    return stray
"""


def _run_guarded(tmp_path: Path, scenario: str) -> list[str]:
    package = tmp_path / "mutmut"
    package.mkdir()
    stand_in = package / "__main__.py"
    stand_in.write_text(MUTMUT_STAND_IN, encoding="utf-8")
    environment = dict(os.environ)
    environment["MUTMUT_UNLOAD_GUARD"] = "1"
    environment["PYTHONPATH"] = str(GUARD_DIRECTORY)

    completed = subprocess.run(
        [sys.executable, "-c", PRELUDE + textwrap.dedent(scenario), str(stand_in)],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    return completed.stdout.split()


def test_mutmut_wait_skips_a_child_it_did_not_fork(tmp_path: Path) -> None:
    output = _run_guarded(
        tmp_path,
        """
        stray = start_exited_stray()
        mutant = mutmut_main.start_mutant(7)
        pid, status = mutmut_main.reap()
        print(pid == mutant, pid == stray.pid, os.waitstatus_to_exitcode(status))
        print(stray.wait(timeout=10))
        """,
    )

    assert output == ["True", "False", str(MUTANT_EXIT_CODE), "0"]


def test_mutmut_wait_returns_every_mutant_once(tmp_path: Path) -> None:
    output = _run_guarded(
        tmp_path,
        """
        stray = start_exited_stray()
        mutants = {mutmut_main.start_mutant(code): code for code in (3, 4)}
        for _ in range(2):
            pid, status = mutmut_main.reap()
            print(os.waitstatus_to_exitcode(status) == mutants.pop(pid))
        print(len(mutants), stray.wait(timeout=10))
        """,
    )

    assert output == ["True", "True", "0", "0"]


def test_mutmut_wait_still_reports_that_no_children_are_left(tmp_path: Path) -> None:
    output = _run_guarded(
        tmp_path,
        """
        try:
            mutmut_main.reap()
        except ChildProcessError:
            print("no-children")
        """,
    )

    assert output == ["no-children"]


def test_a_wait_with_no_recorded_mutant_is_not_filtered(tmp_path: Path) -> None:
    """An empty record means the guard missed the forks: let mutmut fail loudly."""
    output = _run_guarded(
        tmp_path,
        """
        stray = start_exited_stray()
        pid, status = mutmut_main.reap()
        print(pid == stray.pid, os.waitstatus_to_exitcode(status))
        """,
    )

    assert output == ["True", "0"]


def test_other_callers_still_wait_for_any_child(tmp_path: Path) -> None:
    output = _run_guarded(
        tmp_path,
        """
        stray = start_exited_stray()
        pid, status = os.wait()
        print(pid == stray.pid, os.waitstatus_to_exitcode(status))
        """,
    )

    assert output == ["True", "0"]


def test_the_wall_timer_leaves_a_process_mutmut_did_not_fork_alone(tmp_path: Path) -> None:
    """The OS gives a reaped mutant's pid to any new process, such as this one."""
    output = _run_guarded(
        tmp_path,
        """
        from mutmut.threading.timeout import register_timeout

        stray = start_running_stray()
        register_timeout(stray.pid, 0.1)
        time.sleep(1)
        print(stray.poll())
        stray.terminate()
        print(stray.wait(timeout=10) == -signal.SIGTERM)
        """,
    )

    assert output == ["None", "True"]


def test_the_wall_timer_stops_a_running_mutant(tmp_path: Path) -> None:
    output = _run_guarded(
        tmp_path,
        """
        from mutmut.threading.timeout import register_timeout

        mutant = mutmut_main.start_mutant(7)
        register_timeout(mutant, 0.1)
        pid, status = mutmut_main.reap()
        print(pid == mutant, os.waitstatus_to_exitcode(status) == -signal.SIGXCPU)
        """,
    )

    assert output == ["True", "True"]


def test_reaping_a_mutant_drops_its_timers_and_no_other(tmp_path: Path) -> None:
    """A later mutant can get the same pid, and must not inherit the old deadline."""
    output = _run_guarded(
        tmp_path,
        """
        from mutmut.threading import timeout

        mutants = [mutmut_main.start_mutant(code) for code in (3, 4)]
        for deadline in (40, 30):
            for mutant in mutants:
                timeout.register_timeout(mutant, deadline)
        reaped, _ = mutmut_main.reap()
        running = next(mutant for mutant in mutants if mutant != reaped)
        print([pid == running for _, pid in timeout._timeout_heap])
        print(timeout._timeout_heap == sorted(timeout._timeout_heap))
        mutmut_main.reap()
        print(len(timeout._timeout_heap))
        """,
    )

    assert output == ["[True,", "True]", "True", "0"]


def test_other_callers_still_signal_any_process(tmp_path: Path) -> None:
    output = _run_guarded(
        tmp_path,
        """
        stray = start_running_stray()
        os.kill(stray.pid, signal.SIGTERM)
        print(stray.wait(timeout=10) == -signal.SIGTERM)
        """,
    )

    assert output == ["True"]

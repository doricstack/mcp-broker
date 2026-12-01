"""The suite refuses to signal a process it did not start."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.support import signal_guard
from tests.support.upstream_processes import running_leader


ROOT = Path(__file__).resolve().parents[2]

pytestmark = [
    pytest.mark.journey,
    pytest.mark.skipif(
        not (sys.platform == "darwin" or Path("/proc/self/stat").exists()),
        reason="ownership is read from /proc, or from the kernel on macOS",
    ),
]


def _is_gone(pid: int) -> bool:
    """Exited, whether or not its parent has collected it yet. Asked of ps, not the guard."""
    done = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, check=False, text=True
    )
    return done.stdout.strip() == "" or done.stdout.strip().startswith("Z")


def _wait_until_gone(pid: int) -> bool:
    deadline = time.monotonic() + 5
    while not _is_gone(pid) and time.monotonic() < deadline:
        time.sleep(0.01)
    return _is_gone(pid)


def _start_orphan(*, with_the_runs_marker: bool) -> int:
    """A real process in its own group whose parent has already exited."""
    environment = "None" if with_the_runs_marker else "{'PATH': '/usr/bin:/bin'}"
    started = subprocess.run(
        [
            sys.executable,
            "-c",
            "import subprocess, sys\n"
            "child = subprocess.Popen(\n"
            "    [sys.executable, '-c', 'import time; time.sleep(20)'],\n"
            f"    env={environment}, start_new_session=True,\n"
            "    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,\n"
            "    stderr=subprocess.DEVNULL,\n"
            ")\n"
            "print(child.pid)\n",
        ],
        capture_output=True,
        check=True,
        text=True,
    )
    return int(started.stdout)


def _end(pid: int) -> None:
    """End a helper with the system's kill, which the guard does not judge."""
    if not _is_gone(pid):
        subprocess.run(["kill", "-KILL", str(pid)], check=False)
    _wait_until_gone(pid)


@pytest.fixture
def stranger() -> Iterator[int]:
    """A real process with its own group, no ancestor here and no run marker."""
    pid = _start_orphan(with_the_runs_marker=False)
    try:
        yield pid
    finally:
        # The guard refuses this test's own signal, so a real helper ends it.
        _end(pid)


@pytest.mark.parametrize("send", [os.kill, os.killpg], ids=["kill", "killpg"])
def test_a_signal_to_a_stranger_is_refused_and_recorded(send, stranger: int) -> None:
    with pytest.raises(signal_guard.ForeignSignalRefused):
        send(stranger, signal.SIGTERM)

    assert signal_guard.take_refusals() == [(stranger, signal.SIGTERM)]
    os.kill(stranger, 0)
    assert not _is_gone(stranger)


def test_a_refusal_swallowed_by_the_code_under_test_still_fails_that_test(
    tmp_path: Path,
    stranger: int,
) -> None:
    probe = tmp_path / "test_probe.py"
    probe.write_text(
        "import os, signal\n"
        "def test_swallows():\n"
        "    try:\n"
        f"        os.kill({stranger}, signal.SIGTERM)\n"
        "    except BaseException:\n"
        "        pass\n",
        encoding="utf-8",
    )
    done = subprocess.run(
        [
            sys.executable, "-m", "pytest", str(probe), "-q",
            "-p", "no:cacheprovider", "-p", "tests.conftest",
        ],
        capture_output=True,
        check=False,
        text=True,
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": f"{ROOT}{os.pathsep}{ROOT / 'src'}"},
    )

    assert done.returncode == 1, done.stdout
    assert "signaled a process this run did not start" in done.stdout
    os.kill(stranger, 0)


@pytest.mark.parametrize(
    ("event", "target"),
    [
        ("os.kill", 0),
        ("os.kill", -1),
        ("os.killpg", 0),
        ("os.killpg", -1),
    ],
)
def test_a_signal_that_reaches_a_whole_set_is_refused(event: str, target: int) -> None:
    # sys.audit raises the event the guard watches and sends nothing.
    with pytest.raises(signal_guard.ForeignSignalRefused):
        sys.audit(event, target, signal.SIGKILL)

    assert signal_guard.take_refusals() == [(target, signal.SIGKILL)]


def test_a_negative_pid_is_judged_as_the_group_it_names(stranger: int) -> None:
    with pytest.raises(signal_guard.ForeignSignalRefused):
        sys.audit("os.kill", -stranger, signal.SIGKILL)

    assert signal_guard.take_refusals() == [(-stranger, signal.SIGKILL)]
    sys.audit("os.kill", -400_000_001, signal.SIGKILL)
    sys.audit("os.kill", -1, 0)
    assert signal_guard.take_refusals() == []


@pytest.mark.parametrize("send", [os.kill, os.killpg], ids=["kill", "killpg"])
def test_an_orphan_that_inherited_the_runs_marker_may_be_signaled(send) -> None:
    # Its parent has exited, so only the marker ties it to this run.
    orphan = _start_orphan(with_the_runs_marker=True)
    try:
        send(orphan, signal.SIGTERM)

        assert _wait_until_gone(orphan)
    finally:
        _end(orphan)
    assert signal_guard.take_refusals() == []


# Starts a child, never collects it, and says its number once it has exited.
_KEEPS_AN_EXITED_CHILD = """
import os, subprocess, sys, time
child = subprocess.Popen([sys.executable, '-c', 'pass'], stdout=subprocess.PIPE)
child.stdout.read()
print(os.getpid(), child.pid, flush=True)
time.sleep(20)
"""
# Leaves that process behind with no ancestor in the run.
_LEAVES_IT_BEHIND = f"""
import subprocess, sys
keeper = subprocess.Popen(
    [sys.executable, '-c', {_KEEPS_AN_EXITED_CHILD!r}],
    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
print(keeper.stdout.readline().decode(), end='')
"""


def test_an_exited_process_with_no_ancestor_here_may_be_signaled() -> None:
    # Linux refuses an unprivileged read of an exited process's environment.
    started = subprocess.run(
        [sys.executable, "-c", _LEAVES_IT_BEHIND], capture_output=True, check=True, text=True
    )
    keeper, exited = (int(part) for part in started.stdout.split())
    try:
        assert _wait_until_gone(exited)

        os.kill(exited, signal.SIGTERM)

        assert signal_guard.take_refusals() == []
    finally:
        _end(keeper)


def test_a_process_of_the_run_is_recognized_while_it_replaces_its_program() -> None:
    # The kernel cannot say what a process was started with while it is in exec.
    again = "import os, sys; os.execv(sys.executable, [sys.executable, '-c', *sys.argv[1:] * 2])"
    child = subprocess.Popen(
        [sys.executable, "-c", again, again], start_new_session=True
    )
    try:
        unrecognized = 0
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            unrecognized += not signal_guard._inherited_the_marker(child.pid)

        assert unrecognized == 0
        assert child.poll() is None
    finally:
        child.kill()
        child.wait(timeout=5)


def test_the_runs_own_processes_and_unissued_numbers_pass() -> None:
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(20)"],
        env={"PATH": "/usr/bin:/bin"},
        start_new_session=True,
    )
    try:
        os.killpg(child.pid, signal.SIGTERM)

        assert child.wait(timeout=5) == -signal.SIGTERM
    finally:
        child.kill()
        child.wait(timeout=5)
    with pytest.raises(ProcessLookupError):
        os.kill(400_000_001, signal.SIGKILL)
    assert signal_guard.take_refusals() == []


def _new_interpreter(code: str, **settings: str) -> subprocess.CompletedProcess[str]:
    """Run code in an interpreter started the way tests and the broker start one."""
    return subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        check=False,
        text=True,
        env={**os.environ, **settings},
    )


def test_an_interpreter_the_run_starts_is_guarded_too(stranger: int) -> None:
    # sys.audit raises the event the guard watches and sends nothing.
    done = _new_interpreter(
        f"import signal, sys; sys.audit('os.kill', {stranger}, signal.SIGKILL)"
    )

    assert done.returncode == 1, done.stderr
    assert "reaches a process this run did not start" in done.stderr


def test_an_interpreter_the_run_starts_may_signal_the_runs_processes() -> None:
    with running_leader() as process:
        done = _new_interpreter(f"import os, signal; os.kill({process.pid}, signal.SIGTERM)")

        assert done.returncode == 0, done.stderr
        assert process.wait(timeout=5) == -signal.SIGTERM


@pytest.mark.parametrize("worker", [None, "gw0"], ids=["new-run", "xdist-worker"])
def test_only_an_xdist_worker_keeps_an_inherited_marker(worker: str | None) -> None:
    inherited = "an-earlier-run"
    code = (
        "import os\n"
        "from tests.support import signal_guard\n"
        "signal_guard.install()\n"
        "print(os.environ['MCP_BROKER_TEST_RUN'])\n"
    )
    # Started from outside a run: the repository on the path and nothing else.
    env = {**os.environ, "MCP_BROKER_TEST_RUN": inherited, "PYTHONPATH": str(ROOT)}
    env.pop("PYTEST_XDIST_WORKER", None)
    if worker is not None:
        env["PYTEST_XDIST_WORKER"] = worker

    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, check=True, text=True, env=env
    )

    assert (done.stdout.strip() == inherited) is (worker is not None)


def test_a_guard_loaded_again_in_one_interpreter_still_knows_its_own_processes() -> None:
    # The mutation runner unloads test modules between its in-process pytest runs,
    # and an audit hook, once added, stays.
    code = (
        "import os, signal, subprocess, sys\n"
        "from tests.support import signal_guard\n"
        "signal_guard.install()\n"
        "for name in [name for name in sys.modules if name.startswith('tests')]:\n"
        "    del sys.modules[name]\n"
        "from tests.support import signal_guard as loaded_again\n"
        "loaded_again.install()\n"
        "leaves_it = (\n"
        "    'import subprocess, sys\\n'\n"
        "    'quiet = subprocess.DEVNULL\\n'\n"
        "    'print(subprocess.Popen([sys.executable, \"-c\", \"import time; time.sleep(20)\"],'\n"
        "    ' stdin=quiet, stdout=quiet, stderr=quiet, start_new_session=True).pid)\\n')\n"
        "orphan = int(subprocess.check_output([sys.executable, '-c', leaves_it]))\n"
        "try:\n"
        "    os.kill(orphan, signal.SIGKILL)\n"
        "    print('signaled', loaded_again.take_refusals())\n"
        "finally:\n"
        "    subprocess.run(['kill', '-KILL', str(orphan)], capture_output=True)\n"
    )
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    env.pop("PYTEST_XDIST_WORKER", None)

    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, check=False, text=True, env=env
    )

    assert done.stdout == "signaled []\n", done.stderr


_PRIVATE_PROC = ["unshare", "--mount", "--pid", "--fork", "--mount-proc"]
_NOBODY, _SOMEONE_ELSE = 65534, 65533
# As the unprivileged user: a stranger first, then what stays allowed.
_ASKS_ABOUT_A_STRANGER = """
import os, signal, subprocess, sys
from tests.support import signal_guard

signal_guard.install()
stranger = int(sys.argv[1])
for send in (os.kill, os.killpg):
    try:
        send(stranger, signal.SIGTERM)
    except signal_guard.ForeignSignalRefused:
        print(send.__name__, 'refused')
    except PermissionError:
        print(send.__name__, 'allowed')
print('recorded', signal_guard.take_refusals() == [(stranger, signal.SIGTERM)] * 2)
own = subprocess.Popen(['sleep', '30'], start_new_session=True)
os.killpg(own.pid, signal.SIGTERM)
print('own', own.wait(timeout=5) == -signal.SIGTERM)
try:
    os.killpg(own.pid, signal.SIGTERM)
except ProcessLookupError:
    print('ended group', signal_guard.take_refusals())
"""
# As root in a process table of its own, with other users' processes hidden.
_HIDES_OTHER_USERS = f"""
import os, subprocess, sys
subprocess.run(['mount', '-o', 'remount,hidepid=' + sys.argv[1], '/proc'], check=True)
stranger = subprocess.Popen(
    ['sleep', '30'], env={{}}, start_new_session=True,
    user={_NOBODY}, group={_NOBODY}, extra_groups=[])
subprocess.run(
    [sys.executable, '-c', {_ASKS_ABOUT_A_STRANGER!r}, str(stranger.pid)],
    env={{'PYTHONPATH': sys.argv[2], 'PATH': os.environ['PATH']}}, check=True,
    user={_SOMEONE_ELSE}, group={_SOMEONE_ELSE}, extra_groups=[])
"""


def _can_make_a_private_proc() -> bool:
    if sys.platform != "linux" or os.geteuid() != 0:
        return False
    return subprocess.run([*_PRIVATE_PROC, "true"], capture_output=True, check=False).returncode == 0


@pytest.mark.skipif(
    not _can_make_a_private_proc(), reason="needs a privileged Linux root to hide processes"
)
@pytest.mark.parametrize("level", ["1", "2"])
def test_a_stranger_hidden_by_the_process_table_is_still_refused(level: str) -> None:
    done = subprocess.run(
        [*_PRIVATE_PROC, sys.executable, "-c", _HIDES_OTHER_USERS, level, str(ROOT)],
        capture_output=True,
        check=False,
        text=True,
    )

    assert done.stdout.splitlines() == [
        "kill refused",
        "killpg refused",
        "recorded True",
        "own True",
        "ended group []",
    ], done.stderr


def test_the_guard_runs_the_next_sitecustomize_on_the_path(tmp_path: Path) -> None:
    (tmp_path / "sitecustomize.py").write_text(
        "import os\nos.environ['NEXT_SITECUSTOMIZE'] = 'ran'\n", encoding="utf-8"
    )

    done = _new_interpreter(
        "import os, sys; print(os.environ.get('NEXT_SITECUSTOMIZE'), "
        "'tests.support.signal_guard' in sys.modules)",
        PYTHONPATH=signal_guard.child_pythonpath(tmp_path),
    )

    assert done.stdout == "ran True\n", done.stderr

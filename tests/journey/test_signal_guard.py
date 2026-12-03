"""The suite refuses to signal a process it did not start."""

from __future__ import annotations

import ctypes
import errno
import os
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from itertools import cycle
from pathlib import Path
from typing import NoReturn

import pytest

from tests.support import signal_guard
from tests.support.upstream_processes import running_leader

from mcp_broker import process_table


ROOT = Path(__file__).resolve().parents[2]

pytestmark = [
    pytest.mark.journey,
    pytest.mark.skipif(
        not (sys.platform == "darwin" or Path("/proc/self/stat").exists()),
        reason="ownership is read from /proc, or from the kernel on macOS",
    ),
]


@pytest.mark.parametrize(
    "answers, expected",
    [
        pytest.param(["old", None, None], False, id="first-mark-is-stale"),
        pytest.param(["old", "old"], True, id="mark-repeats"),
        pytest.param([None, "new", "new"], True, id="mark-appears-and-repeats"),
        pytest.param(["old", "new", "new"], True, id="marked-environment-changes"),
    ],
)
def test_darwin_guard_requires_two_equal_reads(
    answers: list[str | None], expected: bool
) -> None:
    signal_guard.install(started_by_the_run=True)
    pending = iter(answers)

    def read(_pid: int) -> list[bytes]:
        answer = next(pending)
        if answer is None:
            return [b"OTHER=value"]
        return [signal_guard._installed[0], f"OTHER={answer}".encode()]

    assert signal_guard._darwin_inherited_the_marker(os.getpid(), read=read) is expected
    assert list(pending) == []


@pytest.mark.parametrize("repeats", [True, False], ids=["equal", "unequal"])
def test_darwin_guard_confirms_a_first_read_past_the_deadline(repeats: bool) -> None:
    signal_guard.install(started_by_the_run=True)
    marker = signal_guard._installed[0]
    marked = [marker, b"OTHER=first"]
    now = 0.0
    reads = 0

    def read(_pid: int) -> list[bytes]:
        nonlocal now, reads
        reads += 1
        if reads == 1:
            now += 0.6
            return marked
        return marked if repeats else [marker, b"OTHER=second"]

    assert signal_guard._darwin_inherited_the_marker(
        os.getpid(), read=read, clock=lambda: now
    ) is repeats
    assert reads == 2


@pytest.mark.parametrize("first", [None, []], ids=["unreadable", "unparsed"])
@pytest.mark.parametrize("repeats", [True, False], ids=["equal", "unequal"])
def test_darwin_guard_confirms_a_late_first_readable_answer(
    repeats: bool, first: list[bytes] | None
) -> None:
    # Unreadable while it execs, then readable only once the wait is used up:
    # that answer still gets its confirming read.
    signal_guard.install(started_by_the_run=True)
    marker = signal_guard._installed[0]
    marked = [marker, b"OTHER=first"]
    now = 0.0
    reads = 0

    def read(_pid: int) -> list[bytes] | None:
        nonlocal now, reads
        reads += 1
        if reads == 1:
            return first
        if reads == 2:
            now += 0.6
            return marked
        return marked if repeats else [marker, b"OTHER=second"]

    assert signal_guard._darwin_inherited_the_marker(
        os.getpid(), read=read, clock=lambda: now, parent=lambda _pid: 1
    ) is repeats
    assert reads == 3


def test_darwin_guard_refuses_alternating_reads_after_the_wait() -> None:
    signal_guard.install(started_by_the_run=True)
    pending = cycle([[signal_guard._installed[0]], [b"OTHER=value"]])
    started = time.monotonic()

    assert signal_guard._darwin_inherited_the_marker(
        os.getpid(), read=lambda _pid: next(pending)
    ) is False
    assert 0.5 <= time.monotonic() - started < 1.5


def test_darwin_guard_waits_out_an_environment_it_could_not_parse() -> None:
    # A KERN_PROCARGS2 answer that does not parse comes back empty, as an
    # unreadable one would: it is asked again until the wait is used up, and
    # two empty answers prove nothing.
    signal_guard.install(started_by_the_run=True)
    now = 0.0
    reads = 0

    def read(_pid: int) -> list[bytes]:
        nonlocal now, reads
        reads += 1
        now += 0.1
        return []

    assert signal_guard._darwin_inherited_the_marker(
        os.getpid(), read=read, clock=lambda: now, parent=lambda _pid: 1
    ) is False
    assert reads >= 5

    def gone(_pid: int) -> NoReturn:
        raise ProcessLookupError

    assert signal_guard._darwin_inherited_the_marker(
        os.getpid(), read=lambda _pid: [], parent=gone
    ) is None
    marked = [signal_guard._installed[0], b"OTHER=value"]
    answers = iter([[], marked, marked])
    assert signal_guard._darwin_inherited_the_marker(
        os.getpid(), read=lambda _pid: next(answers), parent=lambda _pid: 1
    ) is True


class _NoRecordLibrary:
    """proc_pidinfo that fills no record, setting errno only when told to."""

    def __init__(self, sets: int | None) -> None:
        self.sets = sets

    def proc_pidinfo(self, *_args: object) -> int:
        if self.sets is not None:
            ctypes.set_errno(self.sets)
        return 0


@pytest.mark.parametrize(
    ("sets", "exited"),
    [
        pytest.param(None, False, id="stale-errno"),
        pytest.param(errno.ESRCH, True, id="no-such-record"),
        pytest.param(errno.EPERM, False, id="refused"),
    ],
)
def test_only_this_calls_esrch_reads_as_an_exit_on_darwin(
    sets: int | None, exited: bool
) -> None:
    # An ESRCH left over from an earlier call must not turn a refusal into an exit.
    ctypes.set_errno(errno.ESRCH)

    with pytest.raises(OSError) as raised:
        signal_guard._darwin_parent(os.getpid(), libc=_NoRecordLibrary(sets))

    assert isinstance(raised.value, ProcessLookupError) is exited
    assert raised.value.errno == (0 if sets is None else sets)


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


def _send_through_a_handle(pid: int, sig: int) -> None:
    # On Linux this is a pidfd signal, which raises no audit event of its own.
    handle = process_table.open_process_handle(pid)
    try:
        handle.send(sig)
    finally:
        handle.close()


def _send_through_a_pidfd(pid: int, sig: int) -> None:
    # Straight to the kernel, past anything mcp_broker raises first.
    descriptor = os.pidfd_open(pid)
    try:
        signal.pidfd_send_signal(descriptor, sig)
    finally:
        os.close(descriptor)


_SENDERS = pytest.mark.parametrize(
    "send",
    [
        os.kill,
        os.killpg,
        _send_through_a_handle,
        pytest.param(
            _send_through_a_pidfd,
            marks=pytest.mark.skipif(not hasattr(os, "pidfd_open"), reason="Linux pidfd"),
        ),
    ],
    ids=["kill", "killpg", "handle", "pidfd"],
)


# A marked leader whose marked child makes a group of its own, starts an
# unmarked grandchild in it, then moves back into the leader's group.
_CHILD_BACK_IN_THE_LEADERS_GROUP = """
import os, subprocess, sys, time
out = sys.argv[1]
child = os.fork()
if child == 0:
    os.setpgid(0, 0)
    stranger = subprocess.Popen(
        [sys.executable, '-c', 'import time; time.sleep(20)'], env={'PATH': '/usr/bin:/bin'}
    )
    os.setpgid(0, os.getpgid(os.getppid()))
    with open(out + '.tmp', 'w') as note:
        note.write(f'{os.getpid()} {stranger.pid}')
    os.rename(out + '.tmp', out)
    time.sleep(20)
    os._exit(0)
time.sleep(20)
"""


@pytest.mark.skipif(not hasattr(os, "pidfd_open"), reason="Linux pidfd")
def test_a_pidfd_signal_to_a_whole_group_is_judged_as_the_group_it_reaches(
    tmp_path: Path,
) -> None:
    # PIDFD_SIGNAL_PROCESS_GROUP (Linux 6.9) reaches the group numbered like the
    # target, not the group the target is in now.
    leader_script = tmp_path / "leader.py"
    leader_script.write_text(_CHILD_BACK_IN_THE_LEADERS_GROUP)
    note = tmp_path / "note"
    started = subprocess.run(
        [
            sys.executable,
            "-c",
            "import subprocess, sys\n"
            f"leader = subprocess.Popen([sys.executable, {str(leader_script)!r}, "
            f"{str(note)!r}], start_new_session=True, stdin=subprocess.DEVNULL, "
            "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            "print(leader.pid)\n",
        ],
        capture_output=True,
        check=True,
        text=True,
    )
    leader = int(started.stdout)
    deadline = time.monotonic() + 10
    while not note.exists():
        assert time.monotonic() < deadline, "the leader's child did not start"
        time.sleep(0.01)
    child, stranger = (int(part) for part in note.read_text().split())
    assert os.getpgid(child) == leader
    assert os.getpgid(stranger) == child
    descriptor = os.pidfd_open(child)
    try:
        with pytest.raises(signal_guard.ForeignSignalRefused):
            signal.pidfd_send_signal(descriptor, signal.SIGTERM, None, 4)

        assert signal_guard.take_refusals() == [(child, signal.SIGTERM)]
        assert not _is_gone(stranger)
        assert not _is_gone(child)
        assert not _is_gone(leader)
    finally:
        os.close(descriptor)
        _end(stranger)
        _end(child)
        _end(leader)


@pytest.mark.skipif(not hasattr(os, "pidfd_open"), reason="Linux pidfd")
def test_a_descriptor_that_is_not_a_pidfd_fails_as_the_kernel_would(tmp_path: Path) -> None:
    with open(tmp_path / "plain", "w") as plain:
        for sig in (0, signal.SIGTERM):
            with pytest.raises(OSError) as raised:
                signal.pidfd_send_signal(plain.fileno(), sig)
            assert raised.value.errno == errno.EBADF
    assert signal_guard.take_refusals() == []


def _fake_descriptor(proc: Path, number: int, link: str, info: str) -> None:
    (proc / "self" / "fd").mkdir(parents=True, exist_ok=True)
    (proc / "self" / "fdinfo").mkdir(parents=True, exist_ok=True)
    (proc / "self" / "fd" / str(number)).symlink_to(link)
    (proc / "self" / "fdinfo" / str(number)).write_text(info)


def test_a_pidfd_whose_process_the_guard_cannot_see_is_refused(tmp_path: Path) -> None:
    # Pid: 0 is a live process in a namespace this one cannot see.
    _fake_descriptor(tmp_path, 7, "anon_inode:[pidfd]", "pos:\t0\nPid:\t0\n")
    _fake_descriptor(tmp_path, 8, "anon_inode:[pidfd]", "pos:\t0\nflags:\t02\n")
    _fake_descriptor(tmp_path, 9, "anon_inode:[pidfd]", "Pid:\t-1\n")
    _fake_descriptor(tmp_path, 10, "/tmp/plain", "pos:\t0\n")

    for unseen in (7, 8):
        with pytest.raises(signal_guard.ForeignSignalRefused):
            signal_guard._pidfd_target(unseen, signal.SIGTERM, proc=tmp_path)
        # Signal 0 delivers nothing: it passes, as a number nobody holds.
        assert signal_guard._pidfd_target(unseen, 0, proc=tmp_path) == signal_guard._NEVER_ISSUED
    with pytest.raises(ProcessLookupError):
        signal_guard._pidfd_target(9, signal.SIGTERM, proc=tmp_path)
    with pytest.raises(OSError) as raised:
        signal_guard._pidfd_target(10, signal.SIGTERM, proc=tmp_path)

    assert raised.value.errno == errno.EBADF
    assert signal_guard.take_refusals() == [(-7, signal.SIGTERM), (-8, signal.SIGTERM)]


@pytest.mark.skipif(not hasattr(os, "pidfd_open"), reason="Linux pidfd")
def test_a_pidfd_is_judged_by_the_process_it_names(stranger: int) -> None:
    # A handle that carries the run's own number over a stranger's descriptor.
    descriptor = os.pidfd_open(stranger)
    handle = process_table.ProcessHandle(os.getpid(), descriptor)
    try:
        with pytest.raises(signal_guard.ForeignSignalRefused):
            handle.send(signal.SIGTERM)
    finally:
        handle.close()

    assert signal_guard.take_refusals() == [(stranger, signal.SIGTERM)]
    assert not _is_gone(stranger)


@_SENDERS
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


@_SENDERS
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


def test_linux_guard_requires_a_nul_after_the_marker(tmp_path: Path) -> None:
    environ = tmp_path / "environ"
    marker = signal_guard._installed[0]
    environ.write_bytes(b"OTHER=value\0" + marker)

    def inherited() -> bool | None:
        return signal_guard._linux_inherited_the_marker(
            os.getpid(), read=lambda _path: signal_guard._read_in_one_call(environ)
        )

    assert inherited() is False
    environ.write_bytes(environ.read_bytes() + b"\0")
    assert inherited() is True


def test_linux_guard_asks_again_while_bash_imports_its_environment() -> None:
    # bash writes a NUL over each `=` for a moment: name and value apart.
    marker = signal_guard._installed[0]
    answers = iter([b"OTHER\0value\0", b"OTHER=value\0" + marker + b"\0"])
    reads = 0

    def read(_path: Path) -> bytes:
        nonlocal reads
        reads += 1
        return next(answers)

    assert signal_guard._linux_inherited_the_marker(
        os.getpid(), read=read, has_exited=lambda _pid: False
    ) is True
    assert reads == 2


def test_linux_guard_takes_an_empty_string_in_the_environment_as_final() -> None:
    # An empty string is no name parted from its value: the answer is whole.
    reads = 0

    def read(_path: Path) -> bytes:
        nonlocal reads
        reads += 1
        return b"OTHER=value\0\0"

    started = time.monotonic()
    assert signal_guard._linux_inherited_the_marker(
        os.getpid(), read=read, has_exited=lambda _pid: False
    ) is False
    assert reads == 1
    assert time.monotonic() - started < 0.4


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_an_exit_observed_during_the_marker_read_cannot_authorize_a_signal(
    platform: str,
) -> None:
    def gone(_target: object) -> NoReturn:
        raise ProcessLookupError

    if platform == "linux":
        inherited = signal_guard._linux_inherited_the_marker(
            os.getpid(), read=gone, has_exited=lambda _pid: True
        )
    else:
        inherited = signal_guard._darwin_inherited_the_marker(
            os.getpid(), read=lambda _pid: None, parent=gone
        )
    assert inherited is None


def test_a_signal_to_an_exited_process_is_a_noop() -> None:
    # Linux refuses an unprivileged read of an exited process's environment.
    started = subprocess.run(
        [sys.executable, "-c", _LEAVES_IT_BEHIND], capture_output=True, check=True, text=True
    )
    keeper, exited = (int(part) for part in started.stdout.split())
    try:
        assert _wait_until_gone(exited)

        # Exited but not collected, its number is still held: the signal goes on
        # to the kernel, which delivers nothing, and no later audit hook misses it.
        sys.audit("os.kill", exited, signal.SIGTERM)

        assert signal_guard.take_refusals() == []
    finally:
        _end(keeper)
    assert _until_collected(exited)

    # Collected, the number may be reissued: the audit hook stops the call before
    # the syscall, and ESRCH is what callers already expect of a process gone.
    with pytest.raises(ProcessLookupError):
        sys.audit("os.kill", exited, signal.SIGTERM)
    assert signal_guard.take_refusals() == []


def _until_collected(pid: int) -> bool:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.01)
    return False


def test_a_marked_group_with_an_exited_member_is_still_signaled() -> None:
    # The keeper leads its own group and carries the run's marker; its child has
    # exited and shows nothing. The live member's proof lets the signal through.
    started = subprocess.run(
        [sys.executable, "-c", _LEAVES_IT_BEHIND], capture_output=True, check=True, text=True
    )
    keeper, exited = (int(part) for part in started.stdout.split())
    try:
        assert _wait_until_gone(exited)

        os.killpg(keeper, signal.SIGTERM)

        assert _wait_until_gone(keeper)
        assert signal_guard.take_refusals() == []
    finally:
        _end(keeper)


def _exited_leader() -> subprocess.Popen[bytes]:
    """A child of this test that leads its own group, has exited and is not collected."""
    child = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    assert process_table.wait_for_exit(child, 10), "the child did not exit"
    return child


@pytest.mark.parametrize("listing", ["shows-it", "leaves-it-out"])
def test_a_leader_not_yet_collected_is_signaled_and_a_collected_one_is_not(
    listing: str,
) -> None:
    # Linux lists an exited member of a group until it is collected; XNU leaves
    # it out, and cannot read its parent either. Until it is collected the
    # leader holds the group's number, so the signal reaches nothing it should
    # not and goes on to the kernel and to every later audit hook.
    leader = _exited_leader()
    shown: list[int] = [leader.pid] if listing == "shows-it" else []
    try:
        signal_guard._judge(
            "os.killpg", (leader.pid, signal.SIGKILL), members=lambda _group: shown
        )
        signal_guard._judge(
            "os.kill", (leader.pid, signal.SIGKILL), belongs=lambda _pid: None
        )
        assert signal_guard.take_refusals() == []
    finally:
        leader.wait(timeout=5)

    # Collected, the number holds nothing: the call stops as the kernel would stop it.
    with pytest.raises(ProcessLookupError):
        signal_guard._judge("os.killpg", (leader.pid, signal.SIGKILL), members=lambda _group: [])
    with pytest.raises(ProcessLookupError):
        signal_guard._judge("os.kill", (leader.pid, signal.SIGKILL), belongs=lambda _pid: None)
    assert signal_guard.take_refusals() == []


def test_a_process_of_the_run_is_recognized_while_it_replaces_its_program() -> None:
    # The kernel cannot say what a process was started with while it is in exec.
    again = "import os, sys; os.execv(sys.executable, [sys.executable, '-c', *sys.argv[1:] * 2])"
    # A read of /proc environ made over several read() calls returns only the
    # calls made before the exec: 8192 or 16640 bytes of it. The marker goes
    # past both, where a gate run's large environment puts it.
    marker = signal_guard.MARKER_NAME
    environ = {name: value for name, value in os.environ.items() if name != marker}
    environ["SIGNAL_GUARD_PAGES"] = "x" * 10_000
    environ[marker] = os.environ[marker]
    child = subprocess.Popen(
        [sys.executable, "-c", again, again], start_new_session=True, env=environ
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


# A shell that replaces itself with itself: an exec image far shorter-lived
# than an interpreter's, so far more reads land in the middle of one.
_SHELL_AGAIN = 'exec /bin/sh -c "$0" "$0"'


def _bytes_ahead_of_the_marker(pid: int) -> int:
    """How far into the process's environment the run's marker starts."""
    marker = f"{signal_guard.MARKER_NAME}={os.environ[signal_guard.MARKER_NAME]}".encode()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        descriptor = os.open(f"/proc/{pid}/environ", os.O_RDONLY)
        try:
            # One call, with room for all of it: nothing, or the whole of it.
            environ = os.read(descriptor, 1 << 20)
        finally:
            os.close(descriptor)
        if marker in environ:
            return environ.index(marker)
    return -1


@pytest.mark.skipif(sys.platform == "darwin", reason="the cut-short read is a /proc one")
def test_a_process_of_the_run_is_recognized_through_a_fast_exec() -> None:
    # A shell passes its environment on in an order of its own, so the marker
    # goes among variables that each fill more than two pages: wherever it lands
    # but first, a read that ends early ends before it. bash sorts what it
    # exports, so their names sort ahead of the marker's too.
    environ = {f"GUARD_PAGES_{number}": "x" * 9_000 for number in range(8)}
    environ["PWD"] = os.getcwd()
    environ[signal_guard.MARKER_NAME] = os.environ[signal_guard.MARKER_NAME]
    child = subprocess.Popen(
        ["/bin/sh", "-c", _SHELL_AGAIN, _SHELL_AGAIN], start_new_session=True, env=environ
    )
    try:
        assert _bytes_ahead_of_the_marker(child.pid) > 8192

        asked = unrecognized = 0
        deadline = time.monotonic() + 30
        while asked < 1000 and time.monotonic() < deadline:
            asked += 1
            unrecognized += not signal_guard._inherited_the_marker(child.pid)

        assert asked == 1000
        assert unrecognized == 0
        assert child.poll() is None
    finally:
        child.kill()
        child.wait(timeout=5)


def test_the_guard_reads_a_file_whole_in_one_call(tmp_path: Path) -> None:
    longer = tmp_path / "longer"
    longer.write_bytes(bytes(range(100)))
    exact = tmp_path / "exact"
    exact.write_bytes(b"x" * 16)

    # A read that fills its room may have stopped short of the end.
    assert signal_guard._read_in_one_call(longer, 16) == bytes(range(100))
    assert signal_guard._read_in_one_call(exact, 16) == b"x" * 16
    assert signal_guard._read_in_one_call(longer) == bytes(range(100))
    with pytest.raises(FileNotFoundError):
        signal_guard._read_in_one_call(tmp_path / "9999" / "environ")


@pytest.mark.skipif(
    os.geteuid() == 0
    or not Path("/proc/1/environ").exists()
    or os.stat("/proc/1").st_uid == os.geteuid(),
    reason="needs another user's process under /proc",
)
def test_the_guard_is_refused_another_users_environment() -> None:
    with pytest.raises(PermissionError):
        signal_guard._read_in_one_call(Path("/proc/1/environ"))
    assert signal_guard._inherited_the_marker(1) is False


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

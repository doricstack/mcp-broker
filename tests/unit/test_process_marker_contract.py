"""Which process carries an upstream's mark, read from real processes."""

from __future__ import annotations

import os
import struct
from pathlib import Path
from types import ModuleType

import pytest
from tests.support import signal_guard
from tests.support.upstream_processes import finished_pid, marked_leader

from mcp_broker import process_marker


pytestmark = [pytest.mark.unit, pytest.mark.error_simulation]


def test_a_process_carries_the_mark_it_was_started_with_and_no_other() -> None:
    with marked_leader("mark-one") as process:
        assert process_marker.carries_marker(process.pid, "mark-one") is True
        assert process_marker.carries_marker(process.pid, "mark-two") is False
        assert process_marker.carries_marker(process.pid, "mark-on") is False


def test_a_process_that_has_gone_carries_no_mark() -> None:
    assert process_marker.carries_marker(finished_pid(), "mark-one") is False
    assert process_marker.carries_marker(os.getpid(), process_marker.new_marker()) is False


def test_a_read_taken_while_a_shell_imports_its_environment_proves_nothing(
    tmp_path: Path,
) -> None:
    # Bash writes a NUL over each `=` for a moment while it imports its
    # environment: the read is not the whole of it, so it is not a refusal.
    proc = tmp_path / "proc"
    (proc / "42").mkdir(parents=True)
    environ = proc / "42" / "environ"
    marked = f"{process_marker.MARKER_VARIABLE}=mark-one".encode()

    def shows(data: bytes) -> bool | None:
        environ.write_bytes(data)
        environment = process_marker._linux_start_environment(42, proc_root=proc)
        return process_marker._shows_in(environment, "mark-one")

    assert shows(b"SHLVL\x001\0" + marked.replace(b"=", b"\0") + b"\0") is None
    assert shows(b"SHLVL=1\0OTHER=value\0") is False
    assert shows(b"SHLVL\x001\0" + marked + b"\0") is True


def test_a_process_shows_its_mark_another_or_nothing_at_all() -> None:
    with marked_leader("mark-one") as process:
        assert process_marker.shows_marker(process.pid, "mark-one") is True
        assert process_marker.shows_marker(process.pid, "mark-two") is False
    # Gone: nothing to read, which is not the same as another mark.
    assert process_marker.shows_marker(finished_pid(), "mark-one") is None
    assert process_marker.shows_marker(os.getpid(), process_marker.new_marker()) is False


def test_each_supported_platform_has_its_own_reader() -> None:
    assert process_marker._ENVIRONMENT_READERS == {
        "darwin": process_marker._darwin_start_environment,
        "linux": process_marker._linux_start_environment,
    }


def test_a_platform_with_no_reader_shows_no_environment() -> None:
    assert process_marker._start_environment(os.getpid(), "freebsd14") == []


@pytest.mark.parametrize(
    "reader, marker_key",
    [(signal_guard, signal_guard.MARKER_NAME), (process_marker, process_marker.MARKER_VARIABLE)],
    ids=["guard", "broker"],
)
@pytest.mark.parametrize(
    "payload, expected",
    [
        pytest.param(
            struct.pack("i", 2) + b"/bin/tool\0\0\0\0\0\0\0tool\0RUN=mark\0OTHER=value\0",
            [],
            id="marker-in-argv",
        ),
        pytest.param(
            struct.pack("i", 2) + b"/bin/tool\0\0\0\0\0\0\0tool\0\0RUN=mark\0OTHER=value\0",
            [],
            id="ambiguous-empty-argv-field",
        ),
        pytest.param(
            struct.pack("i", 2) + b"/bin/tool\0\0\0\0\0\0\0tool\0part\0flag\0RUN=mark\0",
            [],
            id="unexpected-argument-after-argc",
        ),
        pytest.param(
            struct.pack("i", 1) + b"/bin/tool\0tool\0RUN=mark\0",
            [],
            id="missing-executable-padding",
        ),
        pytest.param(
            struct.pack("i", 1) + b"RUN=mark\0tool\0OTHER=value\0",
            [b"OTHER=value"],
            id="marker-in-executable-path",
        ),
        pytest.param(
            struct.pack("i", 2) + b"/bin/tool\0\0\0\0\0\0\0tool\0arg\0RUN=mark\0",
            [b"RUN=mark"],
            id="marker-in-environment",
        ),
        pytest.param(
            struct.pack("i", 1) + b"/bin/sh\0sh\0RUN=mark\0",
            [b"RUN=mark"],
            id="already-aligned-executable-path",
        ),
        pytest.param(
            struct.pack("i", 1)
            + b"/bin/sh\0sh\0RUN=mark\0\0\0\0pfz=0x1\0executable_path=/bin/sh\0",
            [b"RUN=mark"],
            id="padded-applev-after-environment",
        ),
        pytest.param(
            struct.pack("i", 1) + b"/bin/sh\0sh\0RUN=mark\0ptr_munge=\0",
            [b"RUN=mark", b"ptr_munge="],
            id="applev-straight-after-environment",
        ),
        pytest.param(
            struct.pack("i", 3) + b"/bin/sh\0sh\0", [], id="argc-exceeds-strings"
        ),
        pytest.param(
            struct.pack("i", 1) + b"/bin/sh\0sh\0", [], id="no-environment"
        ),
        pytest.param(
            struct.pack("i", 1) + b"/bin/sh\0sh\0RUN=mark", [], id="unterminated-string"
        ),
        pytest.param(
            struct.pack("i", 1) + b"/bin/sh\0sh\0A=1\0RUN=ma",
            [],
            id="truncated-environment",
        ),
        pytest.param(b"\0", [], id="short-payload"),
        pytest.param(
            struct.pack("i", 0) + b"/bin/sh\0A=1\0", [], id="no-arguments"
        ),
        pytest.param(
            struct.pack("i", -1) + b"/bin/sh\0sh\0A=1\0", [], id="negative-argc"
        ),
        pytest.param(
            struct.pack("i", 1) + b"/x\0\0\0\0\0Yx\0A=1\0",
            [],
            id="executable-padding-not-blank",
        ),
        pytest.param(
            struct.pack("i", 1) + b"/bin/sh\0sh\0=a=b\0", [], id="field-with-no-name"
        ),
    ],
)
def test_darwin_procargs_parser_extracts_only_the_environment(
    reader: ModuleType, marker_key: str, payload: bytes, expected: list[bytes]
) -> None:
    key = marker_key.encode() + b"="
    argc_size = struct.calcsize("i")
    if payload[argc_size:].startswith(b"RUN="):
        # The substituted key changes the length of this executable path fixture.
        path, _, rest = payload[argc_size:].partition(b"\0")
        path = path.replace(b"RUN=", key) + b"\0"
        payload = payload[:argc_size] + path + b"\0" * (-len(path) % 8) + rest
    assert reader._procargs_environment(payload.replace(b"RUN=", key)) == [
        field.replace(b"RUN=", key) for field in expected
    ]


@pytest.mark.parametrize(
    "reads, expected",
    [
        pytest.param([[b"a"], [b"b"], [b"b"]], [b"b"], id="second-answer-repeats"),
        pytest.param([[b"a"], [b"b"], [b"c"], [b"d"]], [], id="four-distinct-answers"),
        pytest.param([[b"a"], [b"a"]], [b"a"], id="first-answer-repeats"),
    ],
)
def test_darwin_start_environment_stops_at_the_first_repeat_or_four_reads(
    reads: list[list[bytes]], expected: list[bytes]
) -> None:
    pending = iter(reads)

    asked: list[int] = []

    def read(pid: int) -> list[bytes]:
        asked.append(pid)
        return next(pending)

    assert process_marker._darwin_start_environment(4321, read=read) == expected
    assert list(pending) == []
    assert asked == [4321] * len(reads)


def test_a_read_cut_short_loses_only_its_last_field(tmp_path: Path) -> None:
    entry = tmp_path / "4242"
    entry.mkdir()
    (entry / "environ").write_bytes(b"A=1\0B=2\0C=3\0D=pa")

    assert process_marker._linux_start_environment(4242, tmp_path) == [b"A=1", b"B=2", b"C=3"]


def test_a_lone_empty_field_is_no_environment() -> None:
    assert process_marker._shows_in([b""], "mark-one") is None
    assert process_marker._shows_in([], "mark-one") is None


def test_the_linux_reader_splits_the_environ_file_at_each_nul(tmp_path: Path) -> None:
    entry = tmp_path / "4242"
    entry.mkdir()
    (entry / "environ").write_bytes(b"FIRST=1\0SECOND=2 words\0")

    assert process_marker._linux_start_environment(4242, tmp_path) == [
        b"FIRST=1",
        b"SECOND=2 words",
        b"",
    ]
    assert process_marker._linux_start_environment(9999, tmp_path) == []


def test_the_reaper_linux_reader_requires_a_nul_after_the_marker(tmp_path: Path) -> None:
    entry = tmp_path / "4242"
    entry.mkdir()
    environ = entry / "environ"
    marker = f"{process_marker.MARKER_VARIABLE}=mark-last".encode()
    environ.write_bytes(b"FIRST=1\0" + marker)

    assert process_marker._linux_start_environment(4242, tmp_path) == [b"FIRST=1"]
    environ.write_bytes(environ.read_bytes() + b"\0")
    assert marker in process_marker._linux_start_environment(4242, tmp_path)


def test_one_read_returns_the_whole_file_and_asks_again_when_the_room_was_filled(
    tmp_path: Path,
) -> None:
    longer = tmp_path / "longer"
    longer.write_bytes(bytes(range(100)))
    exact = tmp_path / "exact"
    exact.write_bytes(b"x" * 16)

    # A read that fills its room may have stopped short of the end.
    assert process_marker._read_in_one_call(longer, 16) == bytes(range(100))
    assert process_marker._read_in_one_call(exact, 16) == b"x" * 16
    assert process_marker._read_in_one_call(exact, 17) == b"x" * 16
    assert process_marker._read_in_one_call(longer) == bytes(range(100))
    # The test run's guard keeps a copy of this reader.
    assert signal_guard._read_in_one_call(longer, 16) == bytes(range(100))


def test_each_read_that_fills_its_room_is_followed_by_one_with_twice_the_room(
    tmp_path: Path,
) -> None:
    longer = tmp_path / "longer"
    longer.write_bytes(bytes(range(100)))
    rooms: list[int] = []

    def read(descriptor: int, room: int) -> bytes:
        rooms.append(room)
        return os.read(descriptor, room)

    assert process_marker._read_in_one_call(longer, 16, read=read) == bytes(range(100))
    assert rooms == [16, 32, 64, 128]


def test_one_read_leaves_no_descriptor_open(tmp_path: Path) -> None:
    present = tmp_path / "present"
    present.write_bytes(b"x" * 100)
    before = sorted(os.listdir("/dev/fd"))

    process_marker._read_in_one_call(present, 16)

    assert sorted(os.listdir("/dev/fd")) == before


def test_one_read_of_a_process_that_is_not_there_says_so(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        process_marker._read_in_one_call(tmp_path / "9999" / "environ")


@pytest.mark.skipif(
    os.geteuid() == 0
    or not Path("/proc/1/environ").exists()
    or os.stat("/proc/1").st_uid == os.geteuid(),
    reason="needs another user's process under /proc",
)
def test_another_users_process_shows_no_environment() -> None:
    with pytest.raises(PermissionError):
        process_marker._read_in_one_call(Path("/proc/1/environ"))
    assert process_marker._linux_start_environment(1) == []
    assert process_marker.carries_marker(1, "mark-one") is False


def test_the_room_for_a_read_holds_the_largest_environment_a_host_allows() -> None:
    assert process_marker._first_room(2_097_152) == 2_097_152
    # No limit reported, and one too small to trust.
    assert process_marker._first_room(-1) == 131_072
    assert process_marker._first_room(131_071) == 131_072
    assert process_marker._first_room(131_073) == 131_073
    # An unlimited stack reports a limit no buffer can be given.
    assert process_marker._first_room(2**62) == 8_388_608
    assert process_marker._first_room(8_388_609) == 8_388_608
    assert process_marker._first_room(8_388_607) == 8_388_607


def test_the_limit_on_an_environment_is_asked_of_the_host() -> None:
    assert process_marker._argument_limit() == os.sysconf("SC_ARG_MAX")
    assert process_marker._argument_limit("SC_NO_SUCH_LIMIT") == -1


@pytest.mark.skipif(not Path("/proc/self/environ").exists(), reason="reads /proc")
def test_a_mark_past_the_second_page_of_the_environment_is_read() -> None:
    ahead = {"PAGES_AHEAD_OF_THE_MARK": "x" * 10_000}
    with marked_leader("mark-last", ahead) as process:
        environment = process_marker._linux_start_environment(process.pid)

        assert environment[-2:] == [b"MCP_BROKER_UPSTREAM_MARKER=mark-last", b""]
        assert b"PAGES_AHEAD_OF_THE_MARK=" + b"x" * 10_000 in environment
        assert process_marker.carries_marker(process.pid, "mark-last") is True


@pytest.mark.skipif(not Path("/proc/self/environ").exists(), reason="reads /proc")
def test_a_marked_leader_carries_none_of_the_sessions_variables() -> None:
    # A test that fails while comparing a child's environment prints all of it,
    # so the child holds only what it needs: no credential of the session.
    os.environ["SESSION_ONLY_TOKEN"] = "never-in-a-child"
    try:
        with marked_leader("mark-alone", {"AHEAD": "1"}) as process:
            environment = process_marker._linux_start_environment(process.pid)
    finally:
        del os.environ["SESSION_ONLY_TOKEN"]
    names = {field.partition(b"=")[0] for field in environment if field}
    needed = {signal_guard.MARKER_NAME.encode(), b"AHEAD", process_marker.MARKER_VARIABLE.encode()}

    assert b"SESSION_ONLY_TOKEN" not in names
    assert names <= needed | {b"PATH"}
    assert needed <= names


@pytest.mark.skipif(not Path("/proc/self/environ").exists(), reason="reads /proc")
def test_marked_leader_places_an_inherited_marker_last() -> None:
    key = process_marker.MARKER_VARIABLE
    original = os.environ.get(key)
    os.environ[key] = "inherited"
    try:
        with marked_leader("new-mark", {"BEFORE_THE_MARK": "value"}) as process:
            environment = process_marker._linux_start_environment(process.pid)
    finally:
        if original is None:
            del os.environ[key]
        else:
            os.environ[key] = original

    assert environment[-3:] == [b"BEFORE_THE_MARK=value", f"{key}=new-mark".encode(), b""]

"""Which process carries an upstream's mark, read from real processes."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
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


def test_each_supported_platform_has_its_own_reader() -> None:
    assert process_marker._ENVIRONMENT_READERS == {
        "darwin": process_marker._darwin_start_environment,
        "linux": process_marker._linux_start_environment,
    }


def test_a_platform_with_no_reader_shows_no_environment() -> None:
    assert process_marker._start_environment(os.getpid(), "freebsd14") == []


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

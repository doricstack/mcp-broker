"""The reaper's decisions when a group's members cannot yet be proven."""

from __future__ import annotations

import time

import pytest

from mcp_broker.runtime_reaper import _proven_members, LISTING_TIMEOUT_SECONDS


pytestmark = [pytest.mark.unit, pytest.mark.error_simulation]

GROUP_ID = 101
MEMBERS = (101,)
MARKER = "upstream-mark"


@pytest.mark.parametrize(
    "answers, expected",
    [
        pytest.param([None, None, True], MEMBERS, id="unreadable-twice-then-marked"),
        pytest.param([False, False], None, id="refused-twice"),
        pytest.param([False, True], MEMBERS, id="refused-then-marked"),
    ],
)
def test_proven_members_relists_after_unreadable_or_first_refused_marker(
    answers: list[bool | None], expected: tuple[int, ...] | None
) -> None:
    listings = []
    pending = iter(answers)

    def list_members(group_id: int, _timeout: float) -> tuple[int, ...]:
        listings.append(group_id)
        return MEMBERS

    def shows(pid: int, marker: str) -> bool | None:
        assert (pid, marker) == (MEMBERS[0], MARKER)
        return next(pending)

    started = time.monotonic()
    assert _proven_members(GROUP_ID, MARKER, list_members=list_members, shows=shows) == expected
    assert time.monotonic() - started < 0.45
    assert listings == [GROUP_ID] * len(answers)
    assert list(pending) == []


def test_proven_members_gives_up_after_waiting_for_an_unreadable_marker() -> None:
    started = time.monotonic()

    assert _proven_members(
        GROUP_ID, MARKER, list_members=lambda _group, _timeout: MEMBERS, shows=lambda _pid, _mark: None
    ) is None
    assert 0.5 <= time.monotonic() - started < 1.5


def test_proven_members_does_not_relist_after_a_refusal_uses_the_budget() -> None:
    listings = []

    def list_members(group_id: int, _timeout: float) -> tuple[int, ...]:
        listings.append(group_id)
        return MEMBERS

    times = iter([0.0, 0.5])
    assert _proven_members(
        GROUP_ID, MARKER, list_members=list_members, shows=lambda _pid, _mark: False,
        clock=lambda: next(times),
    ) is None
    assert listings == [GROUP_ID]


def test_proven_members_caps_each_listing_at_the_remaining_budget() -> None:
    timeouts = []

    def list_members(_group_id: int, timeout: float) -> tuple[int, ...]:
        timeouts.append(timeout)
        return MEMBERS

    times = iter([0.0, 0.125, 0.25])
    assert _proven_members(
        GROUP_ID, MARKER, list_members=list_members, shows=lambda _pid, _mark: False,
        clock=lambda: next(times),
    ) is None
    # The first listing has the whole of ps's time: the wait for an exec is
    # counted from its answer, so a slow first ps cannot use it up.
    assert timeouts == [LISTING_TIMEOUT_SECONDS, 0.375]


def test_proven_members_stops_at_once_when_the_listing_fails() -> None:
    listings = []

    def list_members(group_id: int, _timeout: float) -> None:
        listings.append(group_id)
        return None

    def shows(_pid: int, _marker: str) -> bool:
        pytest.fail("a failed listing has no member to check")

    started = time.monotonic()
    assert _proven_members(GROUP_ID, MARKER, list_members=list_members, shows=shows) is None
    assert time.monotonic() - started < 0.45
    assert listings == [GROUP_ID]


@pytest.mark.parametrize(
    ("times", "slept"),
    [
        pytest.param([0.0, 0.496, 0.5], [0.004], id="sleeps-only-what-is-left"),
        pytest.param([0.0, 0.25, 0.5], [0.01], id="sleeps-a-hundredth"),
        pytest.param([0.0, 0.5, 0.5], [], id="nothing-left"),
    ],
)
def test_proven_members_sleeps_between_listings_no_longer_than_the_wait_has_left(
    times: list[float], slept: list[float]
) -> None:
    clock = iter(times)
    sleeps: list[float] = []

    assert _proven_members(
        GROUP_ID,
        MARKER,
        list_members=lambda _group, _timeout: MEMBERS,
        shows=lambda _pid, _mark: None,
        clock=lambda: next(clock),
        sleep=sleeps.append,
    ) is None
    assert sleeps == pytest.approx(slept)
    assert list(clock) == []

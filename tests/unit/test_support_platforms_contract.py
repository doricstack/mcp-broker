"""The platform conditions the test tiers skip on."""

from __future__ import annotations

import pytest

from tests.support.platforms import (
    HARNESS_POSIX_ONLY,
    only_on_linux,
    skip_module_without_posix_harness,
    skip_when_root,
)

pytestmark = pytest.mark.unit


def test_the_harness_modules_skip_on_windows() -> None:
    with pytest.raises(pytest.skip.Exception) as skipped:
        skip_module_without_posix_harness(platform="win32")

    assert skipped.value.msg == HARNESS_POSIX_ONLY


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_the_harness_modules_run_on_posix(platform: str) -> None:
    assert skip_module_without_posix_harness(platform=platform) is None


@pytest.mark.parametrize(("platform", "skipped"), [("linux", False), ("darwin", True)])
def test_only_on_linux_skips_everywhere_else_with_its_reason(platform: str, skipped: bool) -> None:
    mark = only_on_linux("a Linux-only reason", platform=platform).mark

    assert mark.name == "skipif"
    assert mark.args == (skipped,)
    assert mark.kwargs == {"reason": "a Linux-only reason"}


def test_a_root_process_skips_the_denial_it_cannot_produce() -> None:
    """A mode change denies nothing to root, so the Linux mutation container
    skips the permission tests instead of failing them."""
    with pytest.raises(pytest.skip.Exception) as skipped:
        skip_when_root("root may delete inside a directory it cannot write", euid=0)

    assert skipped.value.msg == "root may delete inside a directory it cannot write"


def test_a_non_root_process_runs_the_denial() -> None:
    assert skip_when_root("a reason", euid=1000) is None

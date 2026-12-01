"""`make deps` must not repoint a venv whose install another checkout owns."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "check_venv_owner.py"


def _venv(directory: Path, owner: Path | None, *, editable: bool = True) -> Path:
    """A venv as pip leaves it: an interpreter and, maybe, an install record."""
    venv = directory / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "python").symlink_to(sys.executable)
    site = venv / "lib" / "python3.14" / "site-packages"
    site.mkdir(parents=True)
    if owner is not None:
        info = site / "mcp_broker-1.0.0.dist-info"
        info.mkdir()
        record = {"url": owner.as_uri(), "dir_info": {"editable": editable}}
        (info / "direct_url.json").write_text(json.dumps(record), encoding="utf-8")
    return venv


def _check(venv: Path, root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--venv", str(venv), "--root", str(root)],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def _checkout(directory: Path, name: str) -> Path:
    checkout = directory / name
    checkout.mkdir()
    return checkout


def test_a_venv_installed_from_another_checkout_is_refused(tmp_path: Path) -> None:
    owner = _checkout(tmp_path, "owner checkout")
    here = _checkout(tmp_path, "here")

    result = _check(_venv(tmp_path, owner), here)

    assert result.returncode == 1
    assert str(owner) in result.stderr
    assert "VENV_DIR" in result.stderr


@pytest.mark.parametrize("through_a_link", [False, True], ids=["direct", "linked"])
def test_a_venv_this_checkout_installed_is_accepted(
    tmp_path: Path, through_a_link: bool
) -> None:
    here = _checkout(tmp_path, "here")
    root = here
    if through_a_link:
        root = tmp_path / "link"
        root.symlink_to(here)

    result = _check(_venv(tmp_path, here), root)

    assert (result.returncode, result.stderr) == (0, "")


def test_a_venv_whose_owner_is_gone_is_accepted(tmp_path: Path) -> None:
    here = _checkout(tmp_path, "here")

    result = _check(_venv(tmp_path, tmp_path / "removed worktree"), here)

    assert (result.returncode, result.stderr) == (0, "")


@pytest.mark.parametrize("installed", [False, True], ids=["no-record", "not-editable"])
def test_a_venv_without_an_editable_install_is_accepted(
    tmp_path: Path, installed: bool
) -> None:
    here = _checkout(tmp_path, "here")
    owner = _checkout(tmp_path, "owner") if installed else None

    result = _check(_venv(tmp_path, owner, editable=False), here)

    assert (result.returncode, result.stderr) == (0, "")


def test_an_install_record_that_cannot_be_read_is_refused(tmp_path: Path) -> None:
    here = _checkout(tmp_path, "here")
    venv = _venv(tmp_path, here)
    record = next(venv.rglob("direct_url.json"))
    record.write_text("not json", encoding="utf-8")

    result = _check(venv, here)

    assert result.returncode == 1
    assert str(record) in result.stderr


def test_make_deps_refuses_before_it_touches_another_checkouts_venv(
    tmp_path: Path,
) -> None:
    owner = _checkout(tmp_path, "owner")
    venv = _venv(tmp_path, owner)
    record = next(venv.rglob("direct_url.json"))
    log = tmp_path / "pip.log"
    pip = tmp_path / "pip"
    pip.write_text(f'#!/bin/sh\necho "$@" >> "{log}"\n', encoding="utf-8")
    pip.chmod(0o755)

    result = subprocess.run(
        ["make", "-C", str(ROOT), "deps", f"VENV_DIR={venv}", f"PIP={pip}"],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
        env={key: value for key, value in os.environ.items() if not key.startswith("MAKE")},
    )

    assert result.returncode != 0
    assert str(owner) in result.stderr
    assert not log.exists()
    assert record.is_file()
    assert not (venv / ".deps.stamp").exists()

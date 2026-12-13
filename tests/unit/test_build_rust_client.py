"""Contract tests for idempotent `make build-rust-client` and `make setup` wiring."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
BOOTSTRAP_MK = ROOT / "mk" / "bootstrap.mk"


def _make_env(extra: dict[str, str]) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("MAKE")}
    env.update(extra)
    return env


def _real_rustc() -> Path | None:
    found = shutil.which("rustc")
    if found:
        return Path(found)
    candidate = Path.home() / ".cargo" / "bin" / "rustc"
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return candidate
    return None


def test_setup_target_includes_build_rust_client_and_no_modify_path_rustup() -> None:
    text = BOOTSTRAP_MK.read_text(encoding="utf-8")
    setup_line = next(line for line in text.splitlines() if line.startswith("setup:"))
    prereqs = setup_line.split("##", 1)[0].split(":", 1)[1].split()
    assert prereqs == ["config-init", "venv", "deps", "build-rust-client", "doctor"]
    assert "https://sh.rustup.rs" in text
    assert "--profile minimal" in text
    assert "--default-toolchain stable" in text
    assert "--no-modify-path" in text


def test_build_rust_client_is_idempotent_and_rebuilds_when_source_is_newer(
    tmp_path: Path,
) -> None:
    rustc = _real_rustc()
    if rustc is None:
        pytest.skip("rustc not installed in test environment")

    src = tmp_path / "main.rs"
    src.write_text("fn main() {}\n", encoding="utf-8")
    target_bin = tmp_path / "bin" / "mcp-broker-client"

    # Strip ~/.cargo/bin from PATH so resolution through $HOME/.cargo/bin/rustc
    # (or CARGO_HOME) is exercised when rustc lives in the standard cargo bin dir.
    env = _make_env({"PATH": "/usr/bin:/bin"})
    if rustc.parent != Path.home() / ".cargo" / "bin":
        env["PATH"] = f"{rustc.parent}:/usr/bin:/bin"

    cmd = [
        "make",
        "-C",
        str(ROOT),
        "--no-print-directory",
        "build-rust-client",
        f"RUST_CLIENT_SRC={src}",
        f"RUST_CLIENT_BIN={target_bin}",
    ]

    # 1. Missing binary -> compiles with real rustc.
    first = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False, timeout=60)
    assert first.returncode == 0, first.stderr + first.stdout
    assert target_bin.is_file() and os.access(target_bin, os.X_OK)
    assert "Built Rust client" in first.stdout
    first_mtime_ns = target_bin.stat().st_mtime_ns

    # 2. Binary up to date -> skips rebuild without touching binary mtime.
    second = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False, timeout=60)
    assert second.returncode == 0, second.stderr + second.stdout
    assert "up to date" in second.stdout
    assert target_bin.stat().st_mtime_ns == first_mtime_ns

    # 3. Source newer than binary -> rebuilds binary.
    bin_mtime = target_bin.stat().st_mtime
    os.utime(src, (bin_mtime + 10, bin_mtime + 10))
    third = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False, timeout=60)
    assert third.returncode == 0, third.stderr + third.stdout
    assert "Built Rust client" in third.stdout
    assert target_bin.stat().st_mtime_ns != first_mtime_ns


def test_build_rust_client_skips_only_when_explicitly_requested(tmp_path: Path) -> None:
    target_bin = tmp_path / "bin" / "mcp-broker-client"
    fake_home = tmp_path / "empty-home"
    fake_home.mkdir()
    env = _make_env({"HOME": str(fake_home), "PATH": "/usr/bin:/bin"})
    env.pop("CARGO_HOME", None)

    result = subprocess.run(
        [
            "make",
            "-C",
            str(ROOT),
            "--no-print-directory",
            "build-rust-client",
            "SKIP_RUST_CLIENT=1",
            f"RUST_CLIENT_BIN={target_bin}",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert "SKIP_RUST_CLIENT=1" in result.stdout
    assert not target_bin.exists()


def test_build_rust_client_fails_clearly_when_rustc_missing_and_rustup_fails(
    tmp_path: Path,
) -> None:
    src = tmp_path / "main.rs"
    src.write_text("fn main() {}\n", encoding="utf-8")
    target_bin = tmp_path / "bin" / "mcp-broker-client"
    fake_home = tmp_path / "empty-home"
    fake_home.mkdir()
    env = _make_env({"HOME": str(fake_home), "PATH": "/usr/bin:/bin"})
    env.pop("CARGO_HOME", None)

    failed = subprocess.run(
        [
            "make",
            "-C",
            str(ROOT),
            "--no-print-directory",
            "build-rust-client",
            f"RUST_CLIENT_SRC={src}",
            f"RUST_CLIENT_BIN={target_bin}",
            "RUSTUP_INIT_URL=https://127.0.0.1:1/rustup.sh",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert failed.returncode != 0
    assert "Failed to install minimal Rust toolchain" in failed.stderr
    assert not target_bin.exists()

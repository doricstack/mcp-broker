"""Deleted and renamed paths through the affected-test selector.

Every case is a real git repository in ``tmp_path`` and a real run of the
selector script, so the changed paths are the ones git itself reports.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
SELECTOR = ROOT / "scripts" / "select_affected_tests.py"
pytestmark = pytest.mark.unit


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True)


def _committed_fixture(repo: Path, files: dict[str, str]) -> None:
    for relative, text in files.items():
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "fixture")


def _run_selector(
    repo: Path,
    *,
    changed: list[str] | None = None,
    tier: str = "commit",
    base: str = "origin/main",
) -> subprocess.CompletedProcess[str]:
    env = {key: value for key, value in os.environ.items() if key != "CITS_CHANGED_FILES"}
    if changed is not None:
        env["CITS_CHANGED_FILES"] = "\n".join(changed)
    completed = subprocess.run(
        [sys.executable, str(SELECTOR), "--root", str(repo), "--tier", tier, "--base", base],
        check=False,
        capture_output=True,
        env=env,
        # A selector that blocks on a special file must fail here rather than
        # hold the suite; the FIFO case is exactly that.
        timeout=25,
    )
    # Decoded by hand: text mode translates newlines, and a name holding a
    # carriage return would arrive split in two.
    return subprocess.CompletedProcess(
        completed.args,
        completed.returncode,
        completed.stdout.decode("utf-8", "surrogateescape"),
        completed.stderr.decode("utf-8", "surrogateescape"),
    )


WIDGET = {
    "src/mcp_broker/widget.py": "VALUE = 1\n",
    "tests/unit/test_widget_contract.py": "from mcp_broker import widget\n",
}


def _touch_widget(repo: Path) -> None:
    """A second change that selects a test, so a silent pass is possible."""
    (repo / "src/mcp_broker/widget.py").write_text("VALUE = 2\n", encoding="utf-8")


def test_a_deleted_non_python_file_with_no_mapping_still_refuses(tmp_path: Path) -> None:
    """A test reads the Dockerfile by path, so deleting it can break that test;
    with no declared mapping the selector cannot know which, and refuses."""
    _committed_fixture(tmp_path, WIDGET | {
        "Dockerfile": "FROM python:3\n",
        "tests/journey/test_image_contract.py": 'IMAGE = ROOT / "Dockerfile"\n',
    })
    _git(tmp_path, "rm", "-q", "Dockerfile")
    _touch_widget(tmp_path)

    result = _run_selector(tmp_path)

    assert result.returncode == 2, result.stdout
    assert "no affected tests: Dockerfile" in result.stderr.splitlines()


def test_a_deleted_support_file_read_by_path_still_refuses(tmp_path: Path) -> None:
    _committed_fixture(tmp_path, WIDGET | {
        "tests/support/sample_mcp_server.py": "VALUE = 1\n",
        "tests/e2e/test_shim_contract.py": 'SERVER = "tests/support/sample_mcp_server.py"\n',
    })
    _git(tmp_path, "rm", "-q", "tests/support/sample_mcp_server.py")
    _touch_widget(tmp_path)

    result = _run_selector(tmp_path)

    assert result.returncode == 2, result.stdout
    assert "no affected tests: tests/support/sample_mcp_server.py" in result.stderr.splitlines()


@pytest.mark.parametrize(
    ("reader_path", "reader_text"),
    [
        ("src/mcp_broker/runner.py", 'ARGS = ["-m", "mcp_broker.old_worker"]\n'),
        ("src/mcp_broker/runner.py", "from mcp_broker import old_worker\n"),
        ("src/mcp_broker/runner.py", "from . import old_worker\n"),
        ("config/launch.yaml", "entry: src/mcp_broker/old_worker.py\n"),
        ("scripts/run.sh", "exec python old_worker.py\n"),
    ],
    ids=["dotted-string", "import-from", "relative-import", "path", "basename"],
)
def test_a_module_deleted_with_its_tests_that_the_tree_still_names_refuses(
    tmp_path: Path, reader_path: str, reader_text: str
) -> None:
    """The deleted tests were not the module's only readers: something left in
    the tree still names it, by dotted name, import, path or file name."""
    _committed_fixture(tmp_path, WIDGET | {
        "src/mcp_broker/old_worker.py": "VALUE = 1\n",
        "tests/unit/test_old_worker_contract.py": "from mcp_broker import old_worker\n",
        reader_path: reader_text,
    })
    _git(tmp_path, "rm", "-q", "src/mcp_broker/old_worker.py",
         "tests/unit/test_old_worker_contract.py")
    _touch_widget(tmp_path)

    result = _run_selector(tmp_path)

    assert result.returncode == 2, result.stdout
    assert "no affected tests: src/mcp_broker/old_worker.py" in result.stderr.splitlines()


def test_a_deleted_test_file_the_tree_still_names_refuses(tmp_path: Path) -> None:
    _committed_fixture(tmp_path, WIDGET | {
        "tests/unit/test_old_contract.py": "pass\n",
        ".test-impact.json": json.dumps({"version": 1, "map": [
            {"changed": "docs/**", "runTests": ["tests/unit/test_old_contract.py"]},
        ]}),
    })
    _git(tmp_path, "rm", "-q", "tests/unit/test_old_contract.py")
    _touch_widget(tmp_path)

    result = _run_selector(tmp_path)

    assert result.returncode == 2, result.stdout
    assert "no affected tests: tests/unit/test_old_contract.py" in result.stderr.splitlines()


def test_a_module_and_its_tests_deleted_unnamed_with_an_unstaged_delete(
    tmp_path: Path,
) -> None:
    """An unstaged delete is still listed by git; the file itself is gone and
    is not a reader of anything."""
    _committed_fixture(tmp_path, WIDGET | {
        "src/mcp_broker/old_worker.py": "VALUE = 1\n",
        "tests/unit/test_old_worker_contract.py": "from mcp_broker import old_worker\n",
    })
    (tmp_path / "src/mcp_broker/old_worker.py").unlink()
    (tmp_path / "tests/unit/test_old_worker_contract.py").unlink()
    _touch_widget(tmp_path)

    result = _run_selector(tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["tests/unit/test_widget_contract.py"]


def test_a_deleted_path_with_a_space_is_its_own_name_not_quoting(tmp_path: Path) -> None:
    """git quotes a name it cannot write plainly. Read as text, that name is no
    path in the tree and matches no file, so a module whose readers are all gone
    would look unnamed for the wrong reason, and one whose readers remain could
    slip through."""
    _committed_fixture(tmp_path, WIDGET | {
        "src/mcp_broker/old worker.py": "VALUE = 1\n",
        "tests/unit/test_old_worker_contract.py": "from mcp_broker import old_worker\n",
    })
    _git(tmp_path, "rm", "-q", "src/mcp_broker/old worker.py",
         "tests/unit/test_old_worker_contract.py")
    _touch_widget(tmp_path)

    result = _run_selector(tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["tests/unit/test_widget_contract.py"]


def test_a_named_deleted_path_with_a_space_still_refuses(tmp_path: Path) -> None:
    _committed_fixture(tmp_path, WIDGET | {
        "src/mcp_broker/old worker.py": "VALUE = 1\n",
        "tests/unit/test_old_worker_contract.py": "from mcp_broker import old_worker\n",
        "config/launch.yaml": "entry: src/mcp_broker/old worker.py\n",
    })
    _git(tmp_path, "rm", "-q", "src/mcp_broker/old worker.py",
         "tests/unit/test_old_worker_contract.py")
    _touch_widget(tmp_path)

    result = _run_selector(tmp_path)

    assert result.returncode == 2, result.stdout
    assert "no affected tests: src/mcp_broker/old worker.py" in result.stderr.splitlines()


def test_a_module_deleted_with_its_tests_outside_git_is_exempt(tmp_path: Path) -> None:
    """With no git repository the tree is walked instead of listed."""
    for relative, text in WIDGET.items():
        (tmp_path / relative).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / relative).write_text(text, encoding="utf-8")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git/stale").write_text("mcp_broker.gone\n", encoding="utf-8")

    result = _run_selector(
        tmp_path,
        changed=["src/mcp_broker/gone.py", "tests/unit/test_gone_contract.py",
                 "src/mcp_broker/widget.py"],
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["tests/unit/test_widget_contract.py"]


def test_a_module_deleted_outside_git_that_a_file_names_refuses(tmp_path: Path) -> None:
    files = WIDGET | {"src/mcp_broker/widget.py": 'ARGS = ["-m", "mcp_broker.gone"]\n'}
    for relative, text in files.items():
        (tmp_path / relative).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / relative).write_text(text, encoding="utf-8")

    result = _run_selector(
        tmp_path,
        changed=["src/mcp_broker/gone.py", "tests/unit/test_gone_contract.py",
                 "src/mcp_broker/widget.py"],
    )

    assert result.returncode == 2, result.stdout
    assert "no affected tests: src/mcp_broker/gone.py" in result.stderr.splitlines()


def test_a_symlink_to_a_fifo_is_never_read_and_means_no_exemption(
    tmp_path: Path,
) -> None:
    """Reading through the link would block with no writer ever coming, so the
    tree cannot be searched whole and the deletion is not exempt."""
    for relative, text in WIDGET.items():
        (tmp_path / relative).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / relative).write_text(text, encoding="utf-8")
    (tmp_path / "hold").touch()
    (tmp_path / "hold").unlink()
    os.mkfifo(tmp_path / "hold")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "blocker").symlink_to("../hold")

    result = _run_selector(
        tmp_path,
        changed=["src/mcp_broker/gone.py", "tests/unit/test_gone_contract.py",
                 "src/mcp_broker/widget.py"],
    )

    assert result.returncode == 2, result.stdout
    assert "no affected tests: src/mcp_broker/gone.py" in result.stderr.splitlines()


def test_a_src_module_outside_the_broker_namespace_still_refuses(
    tmp_path: Path,
) -> None:
    """A console script can name a module the import graph cannot see.

    ``src/tools/emit.py`` has no dotted name under either searched namespace,
    so the deletion check cannot search for its readers. It stays unmapped.
    """
    _committed_fixture(tmp_path, WIDGET | {"src/tools/emit.py": "def main():\n    return 0\n"})
    (tmp_path / "src/tools/emit.py").unlink()
    _touch_widget(tmp_path)

    result = _run_selector(tmp_path)

    assert result.returncode == 2, result.stdout
    assert "no affected tests: src/tools/emit.py" in result.stderr.splitlines()


def test_a_symlink_to_a_deleted_module_means_no_exemption(tmp_path: Path) -> None:
    """A tracked link names its target, and deleting the target breaks it."""
    _committed_fixture(tmp_path, WIDGET | {
        "src/mcp_broker/old_worker.py": "VALUE = 1\n",
        "tests/unit/test_old_worker_contract.py": "from mcp_broker import old_worker\n",
    })
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "run.py").symlink_to("../src/mcp_broker/old_worker.py")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "link")
    _git(tmp_path, "rm", "-q", "src/mcp_broker/old_worker.py",
         "tests/unit/test_old_worker_contract.py")
    _touch_widget(tmp_path)

    result = _run_selector(tmp_path)

    assert result.returncode == 2, result.stdout
    assert "no affected tests: src/mcp_broker/old_worker.py" in result.stderr.splitlines()


def test_a_utf16_reader_of_a_deleted_module_is_found(tmp_path: Path) -> None:
    """A Windows script is UTF-16; its bytes do not hold the name's UTF-8 form."""
    _committed_fixture(tmp_path, WIDGET | {
        "src/mcp_broker/old_worker.py": "VALUE = 1\n",
        "tests/unit/test_old_worker_contract.py": "pass\n",
    })
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "run.ps1").write_bytes(
        "python -m mcp_broker.old_worker\r\n".encode("utf-16")
    )
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "windows script")
    _git(tmp_path, "rm", "-q", "src/mcp_broker/old_worker.py",
         "tests/unit/test_old_worker_contract.py")
    _touch_widget(tmp_path)

    result = _run_selector(tmp_path)

    assert result.returncode == 2, result.stdout
    assert "no affected tests: src/mcp_broker/old_worker.py" in result.stderr.splitlines()


@pytest.mark.parametrize("bad_char", ["\n", "\r"], ids=["newline", "carriage-return"])
def test_a_changed_path_holding_a_newline_or_carriage_return_is_rejected(
    tmp_path: Path, bad_char: str
) -> None:
    """Line-oriented callers split stdout on newlines/carriage returns, so a
    path containing either must be rejected rather than silently split."""
    bad_path = f"tests/unit/test_bad{bad_char}name_contract.py"
    _committed_fixture(tmp_path, WIDGET | {bad_path: "pass\n"})
    (tmp_path / bad_path).write_text("pass  # changed\n", encoding="utf-8")

    result = _run_selector(tmp_path)

    assert result.returncode == 2, result.stdout
    assert result.stdout == ""
    assert "unsupported newline or carriage return" in result.stderr


def test_an_unstaged_test_deletion_cannot_hide_a_staged_import_of_a_deleted_module(
    tmp_path: Path,
) -> None:
    """Split staging: deleting a module in the index while only unlinking its
    test in the working tree still leaves the test importing the module in the
    commit being built. During --tier commit the index must be checked."""
    _committed_fixture(tmp_path, WIDGET | {
        "src/mcp_broker/old_worker.py": "VALUE = 1\n",
        "tests/unit/test_old_worker_contract.py": "from mcp_broker import old_worker\n",
    })
    _git(tmp_path, "rm", "-q", "src/mcp_broker/old_worker.py")
    (tmp_path / "tests/unit/test_old_worker_contract.py").unlink()
    _touch_widget(tmp_path)
    _git(tmp_path, "add", "src/mcp_broker/widget.py")

    result = _run_selector(tmp_path, tier="commit")

    assert result.returncode == 2, result.stdout
    assert "no affected tests: src/mcp_broker/old_worker.py" in result.stderr.splitlines()


def test_an_unstaged_test_edit_cannot_hide_a_staged_import_of_a_deleted_module(
    tmp_path: Path,
) -> None:
    """Split staging: removing an import only in the working tree still leaves
    the staged test file importing the deleted module in the Git index."""
    _committed_fixture(tmp_path, WIDGET | {
        "src/mcp_broker/old_worker.py": "VALUE = 1\n",
        "tests/unit/test_consumer_contract.py": "from mcp_broker import old_worker\n",
    })
    _git(tmp_path, "rm", "-q", "src/mcp_broker/old_worker.py")
    (tmp_path / "tests/unit/test_consumer_contract.py").write_text(
        "pass\n", encoding="utf-8"
    )
    _touch_widget(tmp_path)
    _git(tmp_path, "add", "src/mcp_broker/widget.py")

    result = _run_selector(tmp_path, tier="commit")

    assert result.returncode == 2, result.stdout
    assert "no affected tests: src/mcp_broker/old_worker.py" in result.stderr.splitlines()


@pytest.mark.parametrize(
    ("loader_source",),
    [
        ("import importlib\n\ndef load(name: str):\n    return importlib.import_module(name)\n",),
        ("def load(name: str):\n    return __import__(name)\n",),
        ("from importlib import import_module as dyn\n\ndef load(name: str):\n    return dyn(name)\n",),
    ],
    ids=["importlib-import-module", "dunder-import", "aliased-import-module"],
)
def test_a_dynamic_import_in_remaining_code_refuses_readerless_deletion(
    tmp_path: Path, loader_source: str
) -> None:
    """Non-literal dynamic imports can load any module at runtime, so the
    selector must refuse to exempt a deleted module as readerless."""
    _committed_fixture(tmp_path, WIDGET | {
        "src/mcp_broker/old_worker.py": "VALUE = 1\n",
        "tests/unit/test_old_worker_contract.py": "from mcp_broker import old_worker\n",
        "src/mcp_broker/loader.py": loader_source,
    })
    _git(tmp_path, "rm", "-q", "src/mcp_broker/old_worker.py",
         "tests/unit/test_old_worker_contract.py")
    _touch_widget(tmp_path)

    result = _run_selector(tmp_path)

    assert result.returncode == 2, result.stdout
    assert "no affected tests: src/mcp_broker/old_worker.py" in result.stderr.splitlines()


def test_a_literal_import_module_call_for_another_module_allows_safe_deletion(
    tmp_path: Path,
) -> None:
    """A static literal importlib.import_module call for a different module
    does not hide readers of the deleted module."""
    _committed_fixture(tmp_path, WIDGET | {
        "src/mcp_broker/old_worker.py": "VALUE = 1\n",
        "tests/unit/test_old_worker_contract.py": "from mcp_broker import old_worker\n",
        "src/mcp_broker/loader.py": (
            'import importlib\n\n'
            'def load_widget():\n'
            '    return importlib.import_module("mcp_broker.widget")\n'
        ),
    })
    _git(tmp_path, "rm", "-q", "src/mcp_broker/old_worker.py",
         "tests/unit/test_old_worker_contract.py")
    _touch_widget(tmp_path)

    result = _run_selector(tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["tests/unit/test_widget_contract.py"]


def test_a_file_too_large_to_search_means_no_exemption(tmp_path: Path) -> None:
    """Silence is evidence only when everything was read.

    A tree holding a file too large to search could be holding the reader, so
    the exemption is refused rather than granted on a partial scan.
    """
    _committed_fixture(tmp_path, WIDGET | {"src/mcp_broker/old_worker.py": "VALUE = 1\n"})
    (tmp_path / "src/mcp_broker/old_worker.py").unlink()
    _touch_widget(tmp_path)
    (tmp_path / "large-untracked.bin").write_bytes(b"0" * (4 * 1024 * 1024 + 1))

    result = _run_selector(tmp_path)

    assert result.returncode == 2, result.stdout
    assert "no affected tests: src/mcp_broker/old_worker.py" in result.stderr.splitlines()


RENAME_FIXTURE = {
    "src/mcp_broker/alpha.py": "VALUE = 1\n",
    "tests/unit/test_omega_contract.py": "pass\n",
    "tests/unit/test_reader_contract.py": "from mcp_broker.alpha import VALUE\n",
}


def test_a_staged_rename_reports_the_old_path_so_its_readers_are_selected(
    tmp_path: Path,
) -> None:
    """With rename detection git names only the new path, and the test still
    importing the old module would be missed."""
    _committed_fixture(tmp_path, RENAME_FIXTURE)
    _git(tmp_path, "mv", "src/mcp_broker/alpha.py", "src/mcp_broker/omega.py")

    result = _run_selector(tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "tests/unit/test_omega_contract.py",
        "tests/unit/test_reader_contract.py",
    ]


def test_a_committed_rename_reports_the_old_path_on_the_push_tier(tmp_path: Path) -> None:
    _committed_fixture(tmp_path, RENAME_FIXTURE)
    _git(tmp_path, "branch", "base")
    _git(tmp_path, "mv", "src/mcp_broker/alpha.py", "src/mcp_broker/omega.py")
    _git(tmp_path, "commit", "-q", "-m", "rename")

    result = _run_selector(tmp_path, tier="push", base="base")

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "tests/unit/test_omega_contract.py",
        "tests/unit/test_reader_contract.py",
    ]

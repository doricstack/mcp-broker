from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from tests.support.mutant_workspace import in_mutant_workspace


ROOT = Path(__file__).resolve().parents[2]
SELECTOR = ROOT / "scripts" / "select_affected_tests.py"
pytestmark = pytest.mark.unit


def _run_checkout_selector(paths: list[str]) -> subprocess.CompletedProcess[str]:
    """Run the selector against this checkout, which needs a git base.

    The mutation workspace is an unpacked copy with .git excluded and no
    origin/main to diff against, so the selector exits instead of routing
    anything. That is a missing prerequisite rather than a routing defect.
    """
    if in_mutant_workspace():
        pytest.skip("the mutation workspace has no git base to diff against")
    return _run_selector(ROOT, paths)


def test_mutation_registry_change_selects_source_bound_contracts() -> None:
    result = _run_checkout_selector(["docs/mutation-carveouts.md"])
    assert result.returncode == 0, result.stderr
    assert "tests/unit/test_linux_mutation_script_contract.py" in result.stdout.splitlines()
    assert "tests/unit/test_mutation_scope_contract.py" in result.stdout.splitlines()


def test_commit_selection_preserves_alternate_staged_index(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def git(*args: str, env: dict[str, str] | None = None, content: str | None = None) -> str:
        result = subprocess.run(["git", *args], cwd=tmp_path, env=env, input=content,
                                text=True, capture_output=True, check=True)
        return result.stdout.strip()

    git("init", "-b", "main")
    (tmp_path / "src/mcp_broker").mkdir(parents=True)
    (tmp_path / "tests/unit").mkdir(parents=True)
    for name in ("alpha", "beta"):
        (tmp_path / f"src/mcp_broker/{name}.py").write_text("VALUE = 1\n")
        (tmp_path / f"tests/unit/test_{name}.py").write_text(f"from mcp_broker.{name} import VALUE\n")
    git("add", "src", "tests")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "Fixture")
    alternate = tmp_path / ".git/alternate-index"
    alternate_env = {**os.environ, "GIT_INDEX_FILE": str(alternate)}
    git("read-tree", "HEAD", env=alternate_env)
    blob = git("hash-object", "-w", "--stdin", content="VALUE = 2\n")
    git("update-index", "--cacheinfo", f"100644,{blob},src/mcp_broker/alpha.py", env=alternate_env)
    git("update-index", "--cacheinfo", f"100644,{blob},src/mcp_broker/beta.py")
    monkeypatch.setenv("GIT_INDEX_FILE", str(alternate))
    result = _run_selector(tmp_path, None, tier="commit")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["tests/unit/test_alpha.py"]
    assert git("diff", "--cached", "--name-only", env={key: value for key, value in os.environ.items() if key != "GIT_INDEX_FILE"}) == "src/mcp_broker/beta.py"


def _run_selector(
    repo: Path,
    changed: list[str] | None,
    *,
    tier: str = "push",
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    if changed is None:
        env.pop("CITS_CHANGED_FILES", None)
    else:
        env["CITS_CHANGED_FILES"] = "\n".join(changed)
    return subprocess.run(
        [
            sys.executable,
            str(SELECTOR),
            "--root",
            str(repo),
            "--tier",
            tier,
            "--base",
            "origin/main",
        ],
        check=False,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )


def test_selector_maps_source_module_to_named_and_importing_tests(tmp_path: Path) -> None:
    (tmp_path / "src/mcp_broker").mkdir(parents=True)
    (tmp_path / "tests/unit").mkdir(parents=True)
    (tmp_path / "src/mcp_broker/widget.py").write_text("VALUE = 1\n", encoding="utf-8")
    (tmp_path / "tests/unit/test_widget_contract.py").write_text("pass\n", encoding="utf-8")
    (tmp_path / "tests/unit/test_consumer.py").write_text(
        "from mcp_broker.widget import VALUE\n",
        encoding="utf-8",
    )

    result = _run_selector(tmp_path, ["src/mcp_broker/widget.py"])

    assert result.returncode == 0
    assert result.stdout.splitlines() == [
        "tests/unit/test_consumer.py",
        "tests/unit/test_widget_contract.py",
    ]


def test_selector_maps_transitive_source_consumers_to_their_tests(tmp_path: Path) -> None:
    (tmp_path / "src/mcp_broker").mkdir(parents=True)
    (tmp_path / "tests/unit").mkdir(parents=True)
    (tmp_path / "src/mcp_broker/runtime_launcher.py").write_text(
        "VALUE = 1\n", encoding="utf-8"
    )
    (tmp_path / "src/mcp_broker/daemon.py").write_text(
        "from mcp_broker.runtime_launcher import VALUE\n", encoding="utf-8"
    )
    (tmp_path / "tests/unit/test_runtime_launcher.py").write_text(
        "from mcp_broker.runtime_launcher import VALUE\n", encoding="utf-8"
    )
    (tmp_path / "tests/unit/test_daemon.py").write_text(
        "from mcp_broker.daemon import VALUE\n", encoding="utf-8"
    )

    result = _run_selector(tmp_path, ["src/mcp_broker/runtime_launcher.py"])

    assert result.returncode == 0
    assert result.stdout.splitlines() == [
        "tests/unit/test_daemon.py",
        "tests/unit/test_runtime_launcher.py",
    ]


def test_selector_applies_declared_non_code_mapping(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "tests/journey").mkdir(parents=True)
    (tmp_path / "docs/release.md").write_text("release\n", encoding="utf-8")
    (tmp_path / "tests/journey/test_release.py").write_text("pass\n", encoding="utf-8")
    (tmp_path / ".test-impact.json").write_text(
        json.dumps(
            {
                "version": 1,
                "map": [
                    {
                        "changed": "docs/**",
                        "runTests": ["tests/journey/test_release.py"],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    result = _run_selector(tmp_path, ["docs/release.md"])

    assert result.returncode == 0
    assert result.stdout.splitlines() == ["tests/journey/test_release.py"]


def test_selector_maps_root_docs_to_release_coordinate_contracts() -> None:
    result = _run_checkout_selector(["TODO.md"])

    assert result.returncode == 0
    selected = result.stdout.splitlines()
    assert "tests/journey/test_distribution_contract_part01.py" in selected
    assert "tests/journey/test_distribution_contract_part02.py" in selected


def test_selector_fails_when_changed_file_has_no_test_mapping(tmp_path: Path) -> None:
    (tmp_path / "src/mcp_broker").mkdir(parents=True)
    (tmp_path / "src/mcp_broker/orphan.py").write_text("VALUE = 1\n", encoding="utf-8")

    result = _run_selector(tmp_path, ["src/mcp_broker/orphan.py"])

    assert result.returncode == 2
    assert "no affected tests: src/mcp_broker/orphan.py" in result.stderr


def test_selector_maps_distribution_make_fragment_to_npm_contract() -> None:
    result = _run_checkout_selector(["mk/distribution.mk"])

    assert result.returncode == 0
    assert "tests/journey/test_npm_distribution_contract.py" in result.stdout.splitlines()


def test_selector_maps_profiles_module_to_profile_config_contract() -> None:
    result = _run_checkout_selector(["src/mcp_broker/profiles.py"])

    assert result.returncode == 0
    assert "tests/unit/test_profile_config_contract.py" in result.stdout.splitlines()


def test_selector_maps_config_modes_to_config_owner_contracts() -> None:
    result = _run_checkout_selector(["src/mcp_broker/config_modes.py"])

    assert result.returncode == 0
    assert "tests/unit/test_config_contract_part02.py" in result.stdout.splitlines()
    assert "tests/unit/test_config_validate_contract.py" in result.stdout.splitlines()
    assert "tests/unit/test_schema_contract.py" in result.stdout.splitlines()


def test_selector_maps_daemon_errors_to_daemon_owner_contracts() -> None:
    result = _run_checkout_selector(["src/mcp_broker/daemon_errors.py"])

    assert result.returncode == 0
    assert "tests/unit/test_daemon_jsonrpc_contract_part04.py" in result.stdout.splitlines()
    assert "tests/unit/test_daemon_upstreams_contract.py" in result.stdout.splitlines()


def test_selector_maps_support_module_to_importing_tests_only(tmp_path: Path) -> None:
    (tmp_path / "tests/support").mkdir(parents=True)
    (tmp_path / "tests/unit").mkdir(parents=True)
    (tmp_path / "tests/support/helpers.py").write_text("VALUE = 1\n", encoding="utf-8")
    (tmp_path / "tests/unit/test_consumer.py").write_text(
        "from tests.support.helpers import VALUE\n",
        encoding="utf-8",
    )
    (tmp_path / "tests/unit/test_unrelated.py").write_text("pass\n", encoding="utf-8")

    result = _run_selector(tmp_path, ["tests/support/helpers.py"])

    assert result.returncode == 0
    assert result.stdout.splitlines() == ["tests/unit/test_consumer.py"]


def test_selector_maps_deleted_source_to_its_tests(tmp_path: Path) -> None:
    (tmp_path / "src/mcp_broker").mkdir(parents=True)
    (tmp_path / "tests/unit").mkdir(parents=True)
    source = tmp_path / "src/mcp_broker/widget.py"
    source.write_text("VALUE = 1\n", encoding="utf-8")
    (tmp_path / "tests/unit/test_widget_contract.py").write_text("pass\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "src", "tests"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "fixture"], cwd=tmp_path, check=True)
    source.unlink()

    result = _run_selector(tmp_path, None, tier="commit")

    assert result.returncode == 0
    assert result.stdout.splitlines() == ["tests/unit/test_widget_contract.py"]


def test_selector_maps_ci_workflow_to_the_contract_that_asserts_it() -> None:
    """A workflow change must select the test that reads that workflow.

    test_distribution_contract_part01 asserts the CI job list, its permissions
    and the floor-interpreter step, so editing the workflow can break it. With
    no mapping the selector returned nothing for the file and the commit hook
    failed closed, which stops the commit without ever naming a test to run.
    """
    result = _run_checkout_selector([".github/workflows/ci.yml"])
    assert result.returncode == 0, result.stderr
    selected = result.stdout.splitlines()
    assert "tests/journey/test_distribution_contract_part01.py" in selected


def test_selector_ignores_deleted_test_file_when_other_affected_tests_exist(tmp_path: Path) -> None:
    (tmp_path / "tests/unit").mkdir(parents=True)
    kept = tmp_path / "tests/unit/test_kept.py"
    kept.write_text("pass\n", encoding="utf-8")

    result = _run_selector(tmp_path, ["tests/unit/test_removed.py", "tests/unit/test_kept.py"])

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["tests/unit/test_kept.py"]


def test_selector_refuses_when_only_a_deleted_test_file_changed(tmp_path: Path) -> None:
    (tmp_path / "tests/unit").mkdir(parents=True)

    result = _run_selector(tmp_path, ["tests/unit/test_removed.py"])

    assert result.returncode == 2
    assert "affected test selection returned zero tests" in result.stderr

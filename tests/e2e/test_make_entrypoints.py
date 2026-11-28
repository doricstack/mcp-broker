import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from tests.support.makefiles import read_combined_makefiles
from tests.support.mutant_workspace import in_mutant_workspace
from tests.support.bundles import write_signed_bundle
from tests.support.repo_paths import make_command

pytestmark = pytest.mark.e2e

ROOT = Path(__file__).resolve().parents[2]


def test_make_help_exposes_broker_entrypoints() -> None:
    result = subprocess.run(
        ["make", "help"],
        cwd=ROOT,
        check=True,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    for target in [
        "setup",
        "test",
        "test-unit",
        "test-journey",
        "test-live",
        "test-e2e",
        "broker-start",
        "broker-stop",
        "broker-status",
        "broker-wait",
        "broker-reap",
        "broker-smoke",
        "tools-count",
        "facade-smoke",
        "codex-facade-smoke",
        "claude-facade-smoke",
        "agy-facade-smoke",
        "discovery-parity",
        "codex-claude-discovery-parity",
        "launchagent-install",
        "service-plan",
        "launchagent-load",
        "launchagent-uninstall",
        "launchagent-unload",
        "systemd-install",
        "systemd-load",
        "systemd-uninstall",
        "systemd-unload",
        "windows-install",
        "windows-load",
        "windows-uninstall",
        "windows-unload",
        "linux-container-smoke",
        "linux-release-gate",
        "windows-powershell-smoke",
        "release-smoke",
        "package-install-smoke",
        "docker-build",
        "docker-smoke",
        "docker-buildx",
        "docker-mcp-catalog-smoke",
        "directory-submission-check",
        "mcpb-pack",
        "mcpb-stdio-smoke",
        "mcpb-smoke",
        "mcpb-validate",
        "smithery-payload-check",
        "smithery-publish",
        "config-init",
        "bundle-validate",
        "deployment-stage",
        "deployment-rollback",
        "deployment-recover",
        "governance-pull",
        "governance-apply",
        "governance-rollback",
        "fleet-status-collect",
        "plugin-install",
        "plugin-status",
        "plugin-render",
        "plugin-apply",
        "plugin-rollback",
        "plugin-bootstrap-preflight",
        "plugin-bootstrap-plan",
        "plugin-bootstrap-apply",
        "plugin-bootstrap-status",
        "plugin-bootstrap-rollback",
        "plugin-bootstrap-uninstall",
        "config-backup",
        "codex-app-policy",
        "config-render",
        "config-rollback",
        "profile-snippet",
        "mutation",
        "mutation-linux",
        "precommit",
        "quality-gate",
        "release-check",
        "release-gate",
        "release",
    ]:
        assert target in result.stdout

    for maintainer_only_target in [
        "codex-deferred-acceptance",
        "public-export",
        "public-export-check",
        "public-release-dry-run",
        "violations",
        "grade-quality",
        "maintainer-violations",
        "maintainer-grade-quality",
        "maintainer-precommit",
        "maintainer-quality-gate",
        "maintainer-release-gate",
    ]:
        assert maintainer_only_target not in result.stdout


def test_makefile_is_split_by_command_family() -> None:
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    expected_includes = [
        "include $(ROOT)/mk/config.mk",
        "include $(ROOT)/mk/logging.mk",
        "include $(ROOT)/mk/bootstrap.mk",
        "include $(ROOT)/mk/tests.mk",
        "include $(ROOT)/mk/runtime.mk",
        "include $(ROOT)/mk/plugin.mk",
        "include $(ROOT)/mk/distribution.mk",
        "include $(ROOT)/mk/maintainer.mk",
        "include $(ROOT)/mk/release.mk",
    ]

    for include in expected_includes:
        assert include in makefile

    include_positions = [makefile.index(include) for include in expected_includes]
    assert include_positions == sorted(include_positions)
    assert "-include $(ROOT)/local.mk" in makefile
    assert makefile.index("include $(ROOT)/mk/release.mk") < makefile.index("-include $(ROOT)/local.mk")
    assert len(makefile.splitlines()) < 80

    for path in [
        ROOT / "mk" / "config.mk",
        ROOT / "mk" / "logging.mk",
        ROOT / "mk" / "bootstrap.mk",
        ROOT / "mk" / "tests.mk",
        ROOT / "mk" / "runtime.mk",
        ROOT / "mk" / "plugin.mk",
        ROOT / "mk" / "distribution.mk",
        ROOT / "mk" / "maintainer.mk",
        ROOT / "mk" / "release.mk",
    ]:
        assert path.exists()


@pytest.mark.parametrize(
    ("tier", "expected_command"),
    [
        ("commit", "make test-full PYTEST_ARGS="),
        ("push", "make test-full PYTEST_ARGS="),
        ("ci", "make quality-gate"),
    ],
)
def test_cits_repo_override_keeps_test_execution_make_backed(
    tier: str,
    expected_command: str,
) -> None:
    override = ROOT / ".cits" / "test-impact.sh"

    assert override.is_file()
    assert override.stat().st_mode & 0o111

    # The override resolves changed files against a git base, and the mutation
    # workspace is an unpacked copy with .git excluded. The base cannot resolve
    # there and the script exits rather than routing anything. That is a missing
    # prerequisite, not a routing defect, so state it and step aside instead of
    # reporting a failure the test cannot speak to.
    if in_mutant_workspace():
        pytest.skip("the mutation workspace has no git base to diff against")

    env = os.environ.copy()
    env["CITS_CHANGED_FILES"] = ".test-impact.json"
    result = subprocess.run(
        [
            str(override),
            "--tier",
            tier,
            "--repo",
            str(ROOT),
            "--base",
            "origin/main",
            "--dry-run",
        ],
        cwd=ROOT,
        check=True,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )

    assert expected_command in result.stdout
    assert "python3 -m pytest" not in result.stdout
    if tier != "ci":
        assert "affected pytest files selected" in result.stdout
        assert "Make-backed full suite" not in result.stdout


@pytest.mark.parametrize(
    ("changed", "expected", "absent"),
    [
        ("tests/unit/test_schema_contract.py", "make test-full PYTEST_ARGS=", "make test-live-targeted"),
        ("tests/live/test_broker_daemon_socket.py", "make test-live-targeted PYTEST_ARGS=", "make test-full PYTEST_ARGS="),
    ],
)
def test_cits_repo_override_handles_single_tier_selection(
    changed: str,
    expected: str,
    absent: str,
) -> None:
    env = os.environ.copy()
    env["CITS_CHANGED_FILES"] = changed

    result = subprocess.run(
        [
            str(ROOT / ".cits" / "test-impact.sh"),
            "--tier",
            "push",
            "--repo",
            str(ROOT),
            "--base",
            "origin/main",
            "--dry-run",
        ],
        cwd=ROOT,
        check=False,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )

    assert result.returncode == 0, result.stderr
    assert expected in result.stdout
    assert absent not in result.stdout


def _run_override(tier: str, changed: str | None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    if changed is None:
        env.pop("CITS_CHANGED_FILES", None)
    else:
        env["CITS_CHANGED_FILES"] = changed
    return subprocess.run(
        [
            str(ROOT / ".cits" / "test-impact.sh"),
            "--tier", tier,
            "--repo", str(ROOT),
            "--base", "origin/main",
            "--dry-run",
        ],
        cwd=ROOT,
        check=False,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )


def test_cits_repo_override_leaves_an_unchanged_tree_green() -> None:
    """An empty change set runs nothing and passes; only a missed change fails."""
    result = _run_override("push", "")

    assert result.returncode == 0, result.stderr
    assert "nothing affected -> no tests to run" in result.stdout


def test_cits_repo_override_summarizes_selected_paths() -> None:
    env = os.environ.copy()
    env["CITS_CHANGED_FILES"] = "src/mcp_broker/daemon.py"

    result = subprocess.run(
        [
            str(ROOT / ".cits" / "test-impact.sh"),
            "--tier",
            "push",
            "--repo",
            str(ROOT),
            "--base",
            "origin/main",
            "--dry-run",
        ],
        cwd=ROOT,
        check=False,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )

    assert result.returncode == 0, result.stderr
    assert "make test-full PYTEST_ARGS=<" in result.stdout
    assert "tests/unit/test_daemon" not in result.stdout


@pytest.mark.parametrize("tier", ["commit", "push", "ci"])
def test_cits_repo_override_emits_the_plan_header_the_controller_reads(
    tier: str,
) -> None:
    """The controller reads a trial's selection from this header alone.

    The shared selector execs this override, so the override owns the whole
    output contract, header included. changectl trial parses the plan from
    `--- plan ---` and refuses the change when the header is absent, which
    blocks every merge in the repository rather than the one trial.
    """
    env = os.environ.copy()
    env["CITS_CHANGED_FILES"] = "src/mcp_broker/daemon.py"

    result = subprocess.run(
        [
            str(ROOT / ".cits" / "test-impact.sh"),
            "--tier",
            tier,
            "--repo",
            str(ROOT),
            "--base",
            "origin/main",
            "--dry-run",
        ],
        cwd=ROOT,
        check=False,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )

    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert "--- plan ---" in lines, result.stdout
    header = lines.index("--- plan ---")
    commands = [line for line in lines[header + 1 :] if line.startswith("  $ ")]
    assert commands, result.stdout
    assert [line for line in lines[:header] if line.startswith("  $ ")] == []


@pytest.mark.parametrize(
    "target",
    [
        "test",
        "test-unit",
        "test-journey",
        "test-live",
        "test-live-targeted",
        "test-e2e",
        "test-quick",
        "test-cov",
        "precommit",
        "xdist-benchmark",
        "_test-targeted",
    ],
)
def test_test_targets_provision_the_interpreter_they_run(target: str) -> None:
    """A trial runs the plan in a worktree nobody set up.

    The change controller merges a change onto origin/main in a detached
    worktree and runs the selection there. That tree has no venv, so a target
    that calls the venv interpreter without depending on `deps` dies with
    errno 127 and the trial writes no receipt, which stops the change at NEW.
    """
    makefile_text = read_combined_makefiles(ROOT)
    line = next(
        (
            candidate
            for candidate in makefile_text.splitlines()
            if candidate.startswith(f"{target}:")
        ),
        None,
    )

    assert line is not None, target
    prerequisites = line.split("##", 1)[0].split(":", 1)[1].split()
    assert "$(TEST_DEPS)" in prerequisites, line
    # The prerequisite is conditional because a hook-contract fixture is a
    # minimal checkout with no requirements file, and a hard `deps` there stops
    # make before the hook can run.
    assert "TEST_DEPS ?= $(if $(wildcard $(REQUIREMENTS)),deps,)" in makefile_text


def test_make_profile_snippet_keeps_home_placeholder_public_safe() -> None:
    result = subprocess.run(
        make_command(
            "profile-snippet",
            "NEW_PROFILE=sample-client",
            "NEW_CLIENT_FORMAT=mcp-settings-json",
        ),
        cwd=ROOT,
        check=True,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    assert "config_path: $HOME/.sample-client/settings.json" in result.stdout
    assert "mcp_allowed_servers:" in result.stdout
    assert "      - mcp-broker" in result.stdout
    assert "/Users/" not in result.stdout
    assert "make config-render CLIENT=sample-client CONFIG_RENDER_APPLY=0" in result.stdout


def test_make_bundle_validate_validates_local_bundle_without_runtime_writes(tmp_path: Path) -> None:
    bundle_path = tmp_path / "bundle.json"
    write_signed_bundle(bundle_path)

    result = subprocess.run(
        make_command("bundle-validate", f"BUNDLE={bundle_path}", f"RUNTIME_ROOT={tmp_path / 'runtime'}"),
        cwd=ROOT,
        check=True,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    assert "bundle validated:" in result.stdout
    assert str(bundle_path) in result.stdout
    assert not (tmp_path / "runtime").exists()


def test_mutation_target_uses_venv_console_script() -> None:
    makefile = read_combined_makefiles(ROOT)

    mutation_section = makefile.split("mutation: $(VENV_DIR)/.deps.stamp", maxsplit=1)[1].split(
        "release-gate:",
        maxsplit=1,
    )[0]
    assert "$(MUTMUT) run" in mutation_section
    assert "python -m mutmut" not in mutation_section
    assert 'MCP_BROKER_REPO_ROOT="$(ROOT)"' not in mutation_section
    assert 'PYTHONPATH="$(PYTHONPATH)" $(MUTMUT)' not in mutation_section
    assert "scripts/check_mutation_stats.py" in mutation_section
    assert '$(if $(MUTATION_ARGS),--include-mutants $(MUTATION_ARGS),)' in mutation_section
    assert 'if [[ -z "$(MUTATION_ARGS)" ]]; then $(MUTMUT) results; fi' in mutation_section
    assert '$(MUTMUT) run --max-children $(MUTATION_MAX_CHILDREN) $(MUTATION_ARGS) > "$(MUTATION_RUN_LOG)" 2>&1' in mutation_section
    assert 'mutation selectors: $(words $(MUTATION_ARGS))' in mutation_section
    assert "MUTATION_RUN_LOG ?= $(QUALITY_DIR)/mutmut-run.log" in makefile
    assert "CPU_COUNT ?=" in makefile
    assert "LOCAL_CPU_BUDGET ?= $(if $(filter Darwin,$(UNAME_S)),2,4)" in makefile
    assert "MUTATION_QOS_PREFIX ?= $(if $(filter Darwin,$(UNAME_S)),taskpolicy -b,)" in makefile
    assert "$(MUTATION_QOS_PREFIX) $(MUTMUT) run" in mutation_section
    mutation_children_default = re.search(r"^MUTATION_MAX_CHILDREN \?= (.+)$", makefile, re.M)
    assert mutation_children_default is not None
    assert mutation_children_default.group(1) == "$(if $(filter Darwin,$(UNAME_S)),1,$(LOCAL_CPU_BUDGET))"
    release_mutation_children_default = re.search(
        r"^MUTATION_RELEASE_CHILDREN \?= (.+)$", makefile, re.M
    )
    assert release_mutation_children_default is not None
    assert "$(if $(filter Darwin,$(UNAME_S)),1," in release_mutation_children_default.group(1)
    assert 'int("$(LOCAL_CPU_BUDGET)") // int("$(RELEASE_GATE_JOBS)")' in (
        release_mutation_children_default.group(1)
    )
    assert 'MUTATION_MAX_CHILDREN="$(MUTATION_RELEASE_CHILDREN)" $(RELEASE_MUTATION_TARGET)' in (
        makefile
    )
    assert "mutation-linux:" in makefile
    assert "scripts/linux-mutation.sh" in makefile
    assert "MUTATION_LOG ?= $(QUALITY_DIR)/mutation-linux.log" in makefile
    assert "MUTATION_MUTANTS_DIR ?= $(QUALITY_DIR)/mutants-linux" in makefile
    assert 'MCP_BROKER_MUTATION_LOG="$(MUTATION_LOG)"' in makefile
    assert 'MCP_BROKER_MUTATION_MUTANTS_DIR="$(MUTATION_MUTANTS_DIR)"' in makefile
    assert 'MCP_BROKER_MUTATION_PATHS_TO_MUTATE="$$paths"' in makefile
    assert "RELEASE_MUTATION_TARGET ?= mutation-linux" in makefile
    assert "MUTATION_DIFF_BASE ?= origin/main" in makefile
    assert "MUTATION_CHANGED_PATHS ?=" in makefile
    assert "MUTATE_FILE ?=" in makefile
    assert "MUTATION_TESTS_TO_RUN ?=" in makefile
    assert "MUTATION_PATH_SELECTOR ?= $(ROOT)/scripts/changed_mutation_paths.py" in makefile
    assert "MUTATION_TEST_SELECTOR ?= $(ROOT)/scripts/select_affected_tests.py" in makefile
    assert "MUTATION_TEST_TIER ?= push" in makefile
    assert "scripts/changed_mutation_paths.py" in makefile
    assert "_release-gate-mutation-run" in makefile
    assert "mutation-linux: resolve changed paths" in makefile
    assert "refusing unscoped mutation" in makefile
    assert 'MUTATION_TESTS_TO_RUN="$$tests"' in makefile
    assert "paths=\"$$(PYTHONPATH=\"$(PYTHONPATH)\"" in makefile
    assert "--diff-base \"$(MUTATION_DIFF_BASE)\" --format make)" in makefile
    assert 'MUTATION_PATHS_TO_MUTATE="$$paths"' in makefile
    assert 'MCP_BROKER_MUTATION_TESTS_TO_RUN="$$tests"' in makefile
    assert "mutate-file: ## Run one source-and-affected-tests mutation slice" in makefile
    assert 'test -n "$(MUTATE_FILE)"' in makefile
    assert 'test -n "$(MUTATION_TESTS_TO_RUN)"' in makefile
    assert 'test -n "$(MUTATION_ARGS)"' in makefile
    assert 'MUTATION_PATHS_TO_MUTATE="$(MUTATE_FILE)"' in makefile
    assert 'MUTATION_STATS_JSON ?= $(QUALITY_DIR)/mutation_stats.json' in makefile
    assert (
        "MUTATION_FAIL_STATUSES ?= survived no_tests skipped suspicious timeout "
        "check_was_interrupted_by_user segfault not_checked"
    ) in makefile


def test_mutation_release_gate_contract() -> None:
    makefile = read_combined_makefiles(ROOT)

    assert "RELEASE_GATE_JOBS ?= $(if $(filter Darwin,$(UNAME_S)),1,2)" in makefile
    assert "RELEASE_GATE_PARALLEL ?= $(if $(filter Darwin,$(UNAME_S)),0,1)" in makefile
    assert "release-gate: ## Run release gates with resource-bounded mutation" in makefile
    assert '$(call timed_make,"release-gate: deps",deps)' in makefile
    assert "doctor: deps runtime-layout broker-reap ## Verify runtime directories and report broker-owned leftovers" in makefile
    assert "broker-reap: deps runtime-layout ## Reap stale broker-owned pidfiles, sockets, and orphaned process groups" in makefile
    assert '$(call timed_make,"release-gate: parallel children",$(call parallel_make_args,$(RELEASE_GATE_JOBS)) _release-gate-quality _release-gate-package _release-gate-smoke _release-gate-mutation)' in makefile

    assert '$(call timed_make,"release-gate: sequential quality-gate",_release-gate-quality)' in makefile
    assert '$(call timed_make,"release-gate: sequential package-check",_release-gate-package)' in makefile
    assert '$(call timed_make,"release-gate: sequential release-smoke",_release-gate-smoke)' in makefile
    assert '$(call timed_make,"release-gate: sequential mutation",_release-gate-mutation)' in makefile
    assert "RELEASE_GATE_LOG_DIR ?= $(QUALITY_DIR)/release-gate" in makefile
    assert '"$(RELEASE_GATE_LOG_DIR)/quality-gate.log"' in makefile
    assert '"$(RELEASE_GATE_LOG_DIR)/package-check.log"' in makefile
    assert '"$(RELEASE_GATE_LOG_DIR)/release-smoke.log"' in makefile
    assert '"$(RELEASE_GATE_LOG_DIR)/$(RELEASE_MUTATION_TARGET).log"' in makefile
    assert 'tail -n 80 "$$log" >&2' in makefile


def test_mutation_linux_copy_contract() -> None:
    if in_mutant_workspace():
        pytest.skip("the harness rewrites setup.cfg in the mutation workspace")

    setup_cfg = (ROOT / "setup.cfg").read_text(encoding="utf-8")

    assert "paths_to_mutate=src/mcp_broker" in setup_cfg
    also_copy = setup_cfg.split("also_copy=\n", maxsplit=1)[1].split("tests_dir=", maxsplit=1)[0]
    copied_paths = {line.strip() for line in also_copy.splitlines() if line.strip()}
    assert {
        "brand",
        "config",
        "docs",
        "docker",
        "mk",
        "mcpb",
        "npm",
        "public-export",
        "registry",
        "scripts",
        ".github",
        ".codex-plugin",
        ".well-known",
        ".dockerignore",
        "CHANGELOG.md",
        "CONTRIBUTING.md",
        "glama.json",
        "LICENSE",
        "ROADMAP.md",
        "SECURITY.md",
        "Dockerfile",
        "Makefile",
        "pyproject.toml",
        "pytest.ini",
        "README.md",
        "requirements.txt",
    } <= copied_paths
    assert "    AGENTS.md" not in setup_cfg
    assert "    TODO.md" not in setup_cfg
    assert "tests_dir=\n    tests/unit\n    tests/journey" in setup_cfg
    assert "pytest_add_cli_args=\n    --timeout=30\n    -m\n    not private_contract" in setup_cfg
    assert "mutate_only_covered_lines=true" in setup_cfg


def test_native_mutation_rejects_scoped_inputs_it_cannot_honor() -> None:
    completed = subprocess.run(
        [
            "make",
            "--no-print-directory",
            "_mutation-impl",
            "MUTATION_PATHS_TO_MUTATE=src/mcp_broker/daemon.py",
            "MUTATION_TESTS_TO_RUN=tests/unit/test_daemon.py",
            "MUTATION_ARGS=",
            "MUTMUT=false",
        ],
        cwd=ROOT,
        check=False,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )

    assert completed.returncode == 2
    assert "native mutation cannot honor scoped paths and tests" in completed.stdout


@pytest.mark.parametrize("target", ["_mutation-linux-impl", "_release-gate-mutation-run"])
def test_mutation_entrypoints_fail_closed_before_runner_on_empty_selection(
    tmp_path: Path, target: str
) -> None:
    empty_selector = tmp_path / "empty_selector.py"
    empty_selector.write_text("", encoding="utf-8")
    base = [
        "make",
        "--no-print-directory",
        target,
        f"PYTHON={sys.executable}",
        f"MUTATION_PATH_SELECTOR={empty_selector}",
        f"MUTATION_TEST_SELECTOR={empty_selector}",
        "MUTATION_DIFF_BASE=HEAD",
    ]

    no_paths = subprocess.run(
        base,
        cwd=ROOT,
        check=False,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    assert no_paths.returncode == 2
    # The message now names the base it selected against, so an operator can tell a
    # release cut apart from a broken selector. Match the two halves rather than the
    # whole sentence, which would re-pin the wording this change deliberately opened.
    assert "selected zero changed source files" in no_paths.stdout
    assert "refusing unscoped mutation" in no_paths.stdout

    no_tests = subprocess.run(
        [*base, "MUTATION_PATHS_TO_MUTATE=src/mcp_broker/daemon.py"],
        cwd=ROOT,
        check=False,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    assert no_tests.returncode == 2
    assert "selected zero affected tests; refusing unscoped mutation" in no_tests.stdout

def test_make_test_gates_use_parallel_workers_and_fanout() -> None:
    makefile = read_combined_makefiles(ROOT)

    assert "export MCP_BROKER_LIVE_CONFIG_PATH := $(LIVE_CONFIG_PATH)" in makefile
    assert "CPU_COUNT ?=" in makefile
    assert "LOCAL_CPU_BUDGET ?= $(if $(filter Darwin,$(UNAME_S)),2,4)" in makefile
    assert "PYTEST_WORKERS ?= $(LOCAL_CPU_BUDGET)" in makefile
    assert "PYTEST_TARGETED_WORKERS ?= 0" in makefile
    assert "PYTEST_FANOUT_WORKERS ?=" in makefile
    assert "PYTEST_PRECOMMIT_WORKERS ?=" in makefile
    assert "PYTEST_RELEASE_WORKERS ?=" in makefile
    assert "PUBLIC_RELEASE_PYTEST_MARKER_EXPRESSION ?= not private_contract" in makefile
    assert (
        "PYTEST_MARKER_EXPRESSION ?= "
        "$(if $(wildcard $(ROOT)/local.mk),,$(PUBLIC_RELEASE_PYTEST_MARKER_EXPRESSION))"
    ) in makefile
    assert (
        "RELEASE_GATE_PYTEST_MARKER_EXPRESSION ?= "
        "$(if $(strip $(PYTEST_MARKER_EXPRESSION)),$(PYTEST_MARKER_EXPRESSION),$(PUBLIC_RELEASE_PYTEST_MARKER_EXPRESSION))"
    ) in makefile
    assert "QUALITY_GATE_PYTEST_MARKER_EXPRESSION ?= $(RELEASE_GATE_PYTEST_MARKER_EXPRESSION)" in makefile
    assert 'PYTEST_MARKER_ARGS ?= $(if $(strip $(PYTEST_MARKER_EXPRESSION)),-m "$(PYTEST_MARKER_EXPRESSION)",)' in makefile
    assert 'PYTEST_COV_MARKER_ARGS ?= $(if $(strip $(QUALITY_GATE_PYTEST_MARKER_EXPRESSION)),-m "$(QUALITY_GATE_PYTEST_MARKER_EXPRESSION)",)' in makefile
    assert "$(PYTEST_MARKER_ARGS) $(PYTEST_XDIST_ARGS)" in makefile
    assert "$(PYTEST_MARKER_ARGS) $(PYTEST_TARGETED_XDIST_ARGS)" in makefile
    assert "$(PYTEST_COV_MARKER_ARGS) $(PYTEST_XDIST_ARGS)" in makefile
    assert 'int("$(LOCAL_CPU_BUDGET)") // int("$(TEST_JOBS)")' in makefile
    assert 'int("$(LOCAL_CPU_BUDGET)") // int("$(PRECOMMIT_JOBS)")' in makefile
    assert 'int("$(LOCAL_CPU_BUDGET)") // int("$(RELEASE_GATE_JOBS)")' in makefile
    assert "PYTEST_XDIST_DIST ?= loadfile" in makefile
    assert (
        "PYTEST_XDIST_ARGS ?= $(if $(filter 0,$(PYTEST_WORKERS)),"
        ",-n $(PYTEST_WORKERS) --dist $(PYTEST_XDIST_DIST))"
    ) in makefile
    assert (
        "PYTEST_TARGETED_XDIST_ARGS ?= $(if $(filter 0,$(PYTEST_TARGETED_WORKERS)),"
        ",-n $(PYTEST_TARGETED_WORKERS) --dist $(PYTEST_XDIST_DIST))"
    ) in makefile
    assert "$(PYTEST_XDIST_ARGS)" in makefile
    assert "$(PYTEST_TARGETED_XDIST_ARGS)" in makefile
    assert "PYTEST_TARGETED_COMMON ?=" in makefile
    assert "TEST_JOBS ?= 4" in makefile
    assert "PRECOMMIT_JOBS ?= 2" in makefile
    assert (
        "parallel_make_args = $(if $(findstring jobserver,$(MAKEFLAGS)),,-j $(1))"
        in makefile
    )
    assert "RELEASE_GATE_JOBS ?= $(if $(filter Darwin,$(UNAME_S)),1,2)" in makefile
    assert "RELEASE_GATE_PARALLEL ?= $(if $(filter Darwin,$(UNAME_S)),0,1)" in makefile
    mutation_children_default = re.search(r"^MUTATION_MAX_CHILDREN \?= (.+)$", makefile, re.M)
    assert mutation_children_default is not None
    assert mutation_children_default.group(1) == "$(if $(filter Darwin,$(UNAME_S)),1,$(LOCAL_CPU_BUDGET))"
    release_mutation_children_default = re.search(
        r"^MUTATION_RELEASE_CHILDREN \?= (.+)$", makefile, re.M
    )
    assert release_mutation_children_default is not None
    assert "$(if $(filter Darwin,$(UNAME_S)),1," in release_mutation_children_default.group(1)
    assert 'int("$(LOCAL_CPU_BUDGET)") // int("$(RELEASE_GATE_JOBS)")' in (
        release_mutation_children_default.group(1)
    )
    assert 'MUTATION_MAX_CHILDREN="$(MUTATION_RELEASE_CHILDREN)" $(RELEASE_MUTATION_TARGET)' in (
        makefile
    )
    assert "XDIST_BENCHMARK_TARGETS ?= $(PY_UNIT_DIR) $(PY_JOURNEY_DIR)" in makefile
    assert "xdist-benchmark:" in makefile
    assert "PYTEST_XDIST_DIST=load" in makefile
    assert "PYTEST_XDIST_DIST=loadfile" in makefile
    assert "TEST_RUNTIME_ROOT ?= $(ROOT)/var/test-runtime" in makefile

    test_section = makefile.split("test-full: $(TEST_DEPS) ## Run all test tiers in parallel (the whole suite)", maxsplit=1)[1].split(
        "_test-targeted:",
        maxsplit=1,
    )[0]
    precommit_section = makefile.split("precommit: $(TEST_DEPS) ## Public commit gate", maxsplit=1)[1].split(
        "quality-gate:",
        maxsplit=1,
    )[0]

    assert '$(call timed_make,"test: all tiers",$(call parallel_make_args,$(TEST_JOBS)) _test-unit-fanout _test-journey-fanout _test-live-fanout _test-e2e-fanout)' in test_section
    assert 'RUNTIME_ROOT="$(TEST_RUNTIME_ROOT)/unit"' in makefile
    assert 'RUNTIME_ROOT="$(TEST_RUNTIME_ROOT)/journey"' in makefile
    assert 'RUNTIME_ROOT="$(TEST_RUNTIME_ROOT)/live"' in makefile
    assert 'RUNTIME_ROOT="$(TEST_RUNTIME_ROOT)/e2e"' in makefile
    for tier in ("unit", "journey", "live", "e2e"):
        assert (
            f'RUNTIME_ROOT="$(TEST_RUNTIME_ROOT)/{tier}" '
            'LIVE_CONFIG_PATH="$(LIVE_CONFIG_PATH)"'
        ) in makefile
    assert '$(call timed_make,"precommit: unit and journey",$(call parallel_make_args,$(PRECOMMIT_JOBS)) _precommit-unit-fanout _precommit-journey-fanout)' in precommit_section
    assert '$(call timed_make,"precommit: targeted tests",_test-targeted)' in precommit_section
    assert 'PYTEST_WORKERS="$(PYTEST_PRECOMMIT_WORKERS)"' in precommit_section
    for tier in ("unit", "journey"):
        assert (
            f'RUNTIME_ROOT="$(TEST_RUNTIME_ROOT)/precommit-{tier}" '
            'LIVE_CONFIG_PATH="$(LIVE_CONFIG_PATH)"'
        ) in precommit_section

    for job_variable in [
        "TEST_JOBS",
        "PRECOMMIT_JOBS",
        "RELEASE_GATE_JOBS",
        "PUBLISH_CHECK_JOBS",
    ]:
        assert f"-j $({job_variable})" not in makefile


def test_targeted_test_gate_labels_and_summarizes_only_selected_tests() -> None:
    makefile = read_combined_makefiles(ROOT)
    test_section = makefile.split("test-full: $(TEST_DEPS) ## Run all test tiers in parallel (the whole suite)", maxsplit=1)[1].split(
        "_test-targeted:", maxsplit=1
    )[0]

    assert "PYTEST_TARGETED_LOG ?= $(TEST_LOG_DIR)/targeted.log" in makefile
    assert 'ifneq ($(strip $(PYTEST_ARGS)),)' in test_section
    targeted_test_section = test_section.split(
        'ifneq ($(strip $(PYTEST_ARGS)),)', maxsplit=1
    )[1].split("else", maxsplit=1)[0]
    assert '$(call log_step,"Targeted test selection")' in targeted_test_section
    assert '$(call log_success,"Targeted test selection passed")' in targeted_test_section
    assert "All test tiers" not in targeted_test_section
    assert '$(call timed_make,"test: targeted tests",_test-targeted)' in test_section

    targeted_runner = makefile.split("_test-targeted:", maxsplit=1)[1].split(
        "_test-unit-fanout:", maxsplit=1
    )[0]
    assert '> "$(PYTEST_TARGETED_LOG)" 2>&1' in targeted_runner
    assert "tr '\\r' '\\n' < \"$(PYTEST_TARGETED_LOG)\"" in targeted_runner
    assert "awk '/^Results / {show=1} show'" in targeted_runner
    assert 'tail -n 6 "$(PYTEST_TARGETED_LOG)"' in targeted_runner
    assert 'cat "$(PYTEST_TARGETED_LOG)" >&2' in targeted_runner


def test_targeted_live_gate_summarizes_selected_tests() -> None:
    makefile = read_combined_makefiles(ROOT)
    live_runner = makefile.split("test-live-targeted:", maxsplit=1)[1].split(
        "test-e2e:", maxsplit=1
    )[0]

    assert "PYTEST_LIVE_TARGETED_LOG ?= $(TEST_LOG_DIR)/targeted-live.log" in makefile
    assert '> "$(PYTEST_LIVE_TARGETED_LOG)" 2>&1' in live_runner
    assert "tr '\\r' '\\n' < \"$(PYTEST_LIVE_TARGETED_LOG)\"" in live_runner
    assert "awk '/^Results / {show=1} show'" in live_runner
    assert 'tail -n 6 "$(PYTEST_LIVE_TARGETED_LOG)"' in live_runner
    assert 'cat "$(PYTEST_LIVE_TARGETED_LOG)" >&2' in live_runner


def test_mutate_file_rejects_a_whole_file_run_without_exact_mutants() -> None:
    result = subprocess.run(
        make_command(
            "mutate-file",
            "MUTATE_FILE=src/mcp_broker/config.py",
            "MUTATION_TESTS_TO_RUN=tests/unit/test_config_contract_part02.py",
        ),
        cwd=ROOT,
        check=False,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    assert result.returncode == 2
    assert "MUTATION_ARGS is required for exact changed-callable scope" in result.stderr


def test_make_parallel_gates_report_child_and_total_elapsed_time() -> None:
    makefile = read_combined_makefiles(ROOT)

    assert "define timed_make" in makefile
    assert "date +\"%Y-%m-%d %H:%M:%S %Z\"" in makefile
    assert "[TIME]" in makefile
    assert "start %s at %s" in makefile
    assert "elapsed_human=$$(printf" in makefile
    assert "end %s at %s elapsed=%s elapsed_seconds=%s status=%s" in makefile

    for label in [
        "test-full: total",
        "test: targeted tests",
        "test: all tiers",
        "test child: unit",
        "test child: journey",
        "test child: live",
        "test child: e2e",
        "precommit: total",
        "precommit: targeted tests",
        "precommit: unit and journey",
        "precommit child: unit",
        "precommit child: journey",
        "mutation: total",
        "mutation-linux: total",
        "release-check: total",
        "release-check: version",
        "release-check: publish preflight",
        "release-check: directory and bundle metadata",
        "release: total",
        "release: preflight",
        "release: publish",
        "release-gate: total",
        "release-gate: deps",
        "release-gate: parallel children",
        "release-gate: sequential quality-gate",
        "release-gate: sequential package-check",
        "release-gate: sequential release-smoke",
        "release-gate: sequential mutation",
        "publish-everywhere-check: total",
        "publish-everywhere-check: version check",
        "publish-everywhere-check: release gate",
        "publish-everywhere-check: package smoke children",
        "publish-everywhere: total",
        "publish-everywhere: preflight checks",
        "publish-everywhere: auth preflight",
        "publish-everywhere: pypi",
        "publish-everywhere: registry fanout",
        "publish-everywhere: live registry verification",
        "publish-everywhere: github release",
        "publish-everywhere: github release verification",
    ]:
        assert f'$(call timed_make,"{label}",' in makefile

    assert '$(call timed_make,"release-gate child: quality-gate",' in makefile
    assert '$(call timed_make,"release-gate child: package-check",' in makefile
    assert '$(call timed_make,"release-gate child: release-smoke",' in makefile
    assert '$(call timed_make,"release-gate child: $(RELEASE_MUTATION_TARGET)",' in makefile
    assert '$(call timed_make,"publish check child: docker-smoke",' in makefile
    assert '$(call timed_make,"publish check child: docker-buildx",' in makefile
    assert '$(call timed_make,"publish child: docker-publish-check",' in makefile


def test_release_smoke_copies_nonignored_git_files_not_live_cache_tree() -> None:
    script = (ROOT / "scripts" / "release-smoke.sh").read_text(encoding="utf-8")

    assert "git ls-files -co --exclude-standard -z" in script
    assert '--null \\' in script
    assert '-T "$SOURCE_LIST_PATH" \\' in script
    assert '-C "$ROOT" -cf - .' not in script


def test_hidden_maintainer_violations_target_is_public_safe() -> None:
    makefile = read_combined_makefiles(ROOT)

    assert "maintainer-violations:" in makefile
    assert "maintainer-grade-quality:" in makefile
    assert "require-violations-tool:" in makefile
    assert "require-grade-quality-tool:" in makefile
    assert "CHECK_VIOLATIONS ?= $(SHARED_SCRIPTS_DIR)/check-violations.sh" in makefile
    assert "GRADE_QUALITY    ?= $(SHARED_SCRIPTS_DIR)/grade_quality.sh" in makefile
    assert "GRADE_REPORT_JSON ?= $(QUALITY_DIR)/grade_quality_report.json" in makefile
    assert "VIOLATIONS_JSON   ?= $(QUALITY_DIR)/violations.json" in makefile
    assert "VIOLATIONS_LOG    ?= $(QUALITY_DIR)/violations.log" in makefile
    assert "VIOLATIONS_FLAGS  ?= --no-cache" in makefile
    assert "$(VIOLATIONS_FLAGS) \\" in makefile
    assert '--log-file "$(VIOLATIONS_LOG)"' in makefile
    assert '--json-file "$(VIOLATIONS_JSON)"' in makefile
    assert '--violations-json "$(VIOLATIONS_JSON)"' in makefile
    assert '--output-json "$(GRADE_REPORT_JSON)"' in makefile
    assert "~/.llm-shared" not in makefile


@pytest.mark.private_contract
def test_public_export_verify_targets_fail_fast() -> None:
    local_makefile = ROOT / "local.mk"
    if not local_makefile.exists():
        pytest.skip("local.mk is private maintainer wiring")
    makefile = local_makefile.read_text(encoding="utf-8")

    assert "PUBLIC_EXPORT_PYTEST_MARKER_EXPRESSION ?= not private_contract" in makefile

    public_export_section = makefile.split(
        "public-export-check: public-export",
        maxsplit=1,
    )[1].split("public-export-full-check:", maxsplit=1)[0]

    assert (
        '$(MAKE) --no-print-directory -C "$(PUBLIC_REPO)" "$$target" '
        'PYTEST_MARKER_EXPRESSION="$(PUBLIC_EXPORT_PYTEST_MARKER_EXPRESSION)" '
        'CONFIG_PRIVATE_PATH="$(PUBLIC_EXPORT_CONFIG_PATH)" '
        'CONFIG_PATH="$(PUBLIC_EXPORT_CONFIG_PATH)" '
        "|| exit $$?"
    ) in public_export_section


def test_live_tests_use_timeout_budget_that_can_cover_configured_upstreams() -> None:
    makefile = read_combined_makefiles(ROOT)
    live_section = makefile.split("test-live:", maxsplit=1)[1].split(
        "test-e2e:",
        maxsplit=1,
    )[0]
    coverage_section = makefile.split("test-cov:", maxsplit=1)[1].split(
        "runtime-layout:",
        maxsplit=1,
    )[0]
    live_timeout = re.search(r"^PYTEST_LIVE_TIMEOUT \?= (?P<seconds>\d+)$", makefile, re.MULTILINE)
    coverage_timeout = re.search(
        r"^PYTEST_COV_TIMEOUT \?= \$\(PYTEST_LIVE_TIMEOUT\)$",
        makefile,
        re.MULTILINE,
    )

    assert live_timeout is not None
    assert int(live_timeout.group("seconds")) >= 300
    assert coverage_timeout is not None
    assert re.search(
        r"^LIVE_CONFIG_PATH\s+\?= \$\(CONFIG_PRIVATE_PATH\)$",
        makefile,
        re.MULTILINE,
    )
    assert 'MCP_BROKER_LIVE_CONFIG_PATH="$(LIVE_CONFIG_PATH)"' in live_section
    assert int(live_timeout.group("seconds")) > 60
    assert "PYTEST_LIVE_COMMON" in makefile
    assert "PYTEST_COV_COMMON" in makefile
    assert "$(PYTEST_LIVE_COMMON) $(PYTEST_LIVE_TARGETS)" in live_section
    assert "$(PYTEST_COMMON) $(PYTEST_LIVE_TARGETS)" not in live_section
    assert "test-live-targeted:" in makefile
    assert "$(PYTEST_LIVE_COMMON) $(PYTEST_ARGS)" in makefile
    assert "$(PYTEST_COV_COMMON)" in coverage_section
    assert "$(PYTEST_COMMON)" not in coverage_section
    assert "$(PYTEST_MARKER_ARGS)" not in coverage_section
    assert "$(PYTEST_COV_MARKER_ARGS)" in makefile


def test_deps_installs_public_example_for_editable_cli() -> None:
    makefile = read_combined_makefiles(ROOT)

    deps_section = makefile.split("$(VENV_DIR)/.deps.stamp: $(VENV_DIR)/bin/python $(REQUIREMENTS) pyproject.toml", maxsplit=1)[1].split(
        "config-init:",
        maxsplit=1,
    )[0]
    assert "deps: $(VENV_DIR)/.deps.stamp" in makefile
    assert "package-build: $(VENV_DIR)/.deps.stamp" in makefile
    assert "mutation: $(VENV_DIR)/.deps.stamp" in makefile
    assert "$(VENV_DIR)/share/mcp-broker/config" in deps_section
    assert 'cp "$(CONFIG_TEMPLATE_PATH)" "$(VENV_DIR)/share/mcp-broker/config/broker.example.yaml"' in deps_section

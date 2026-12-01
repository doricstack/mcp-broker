from pathlib import Path
import json
import os
import re
import subprocess

import pytest

from tests.support.mutant_workspace import MUTATION_WORKSPACE_ENV, in_mutant_workspace
from tests.support.repo_root import repo_root_for


# Mutation collects this file from mutmut's partial copy, which carries scripts/
# but not the repo-root entries the archive contract names, so a parent count
# would describe that copy and fail inside the very run this file describes.
ROOT = repo_root_for(Path(__file__))
pytestmark = pytest.mark.unit

# Named by hand in public-export/allowlist.txt, and excluded by glob from the
# mutation archive until this contract was written.
ALLOWLIST_ENTRIES_THE_ARCHIVE_MUST_CARRY = (
    ".test-impact.json",
    "var/.gitkeep",
    "var/coverage/.gitkeep",
    "var/quality/.gitkeep",
    "var/test-logs/.gitkeep",
)


def _build_archive(root: Path, archive: Path) -> set[str]:
    helper = ROOT / "scripts" / "mutation_source_archive.sh"
    assert helper.is_file(), "the sourceable archive builder is missing"
    subprocess.run(
        ["bash", "-c", 'set -euo pipefail; source "$1"; '
         'mutation_source_archive_build "$ROOT" "$ARCHIVE_PATH"', "bash", str(helper)],
        env={**os.environ, "ROOT": str(root), "ARCHIVE_PATH": str(archive)},
        check=True,
    )
    members = subprocess.run(
        ["tar", "-tf", str(archive)], capture_output=True, text=True, check=True,
    ).stdout.splitlines()
    return {line.removeprefix("./") for line in members}


def test_mutation_archive_carries_the_files_the_export_allowlist_names(tmp_path: Path) -> None:
    """The container runs the export contract, so it must receive its files.

    The archive drops var/coverage, var/quality and var/test-logs by glob, which
    also removed the .gitkeep placeholders the allowlist names by hand. Inside the
    container the contract then reported those files missing from a repo that has
    them. This runs the script's archive builder, so dropping the restore step
    fails here too. The public checkout holds only var/.gitkeep, so this contract
    is strongest in the maintainer tree.
    """
    script = (ROOT / "scripts" / "linux-mutation.sh").read_text(encoding="utf-8")
    assert 'source "$(dirname "${BASH_SOURCE[0]}")/mutation_source_archive.sh"' in script
    assert 'mutation_source_archive_build "$ROOT" "$ARCHIVE_PATH"' in script
    entries = [entry for entry in ALLOWLIST_ENTRIES_THE_ARCHIVE_MUST_CARRY
               if (ROOT / entry).is_file()]
    assert entries, "no archive contract entries exist in this checkout"
    normalized = _build_archive(ROOT, tmp_path / "source.tar")
    missing = [entry for entry in entries if entry not in normalized]
    assert missing == [], f"the mutation archive drops allowlisted files: {missing}"


def test_mutation_archive_builds_where_the_nested_placeholders_are_absent(tmp_path: Path) -> None:
    """The export denylists var/coverage, var/quality and var/test-logs by glob.

    A public checkout therefore holds var/.gitkeep and none of the three nested
    placeholders. The archive has to build there, not abort on the first missing
    file, and carry the entries that checkout does have.
    """
    root = tmp_path / "public checkout"
    for entry in ALLOWLIST_ENTRIES_THE_ARCHIVE_MUST_CARRY[:2]:
        path = root / entry
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()

    members = _build_archive(root, tmp_path / "source archive.tar")

    assert set(ALLOWLIST_ENTRIES_THE_ARCHIVE_MUST_CARRY[:2]) <= members
    assert not set(ALLOWLIST_ENTRIES_THE_ARCHIVE_MUST_CARRY[2:]) & members


def test_mutation_archive_helper_has_no_source_time_actions(tmp_path: Path) -> None:
    helper = ROOT / "scripts" / "mutation_source_archive.sh"
    assert helper.is_file(), "the sourceable archive builder is missing"
    result = subprocess.run(
        ["/bin/bash", "-c", 'set -euo pipefail; source "$1"; '
         'declare -F mutation_source_archive_build tar_option_supported >/dev/null',
         "bash", str(helper)],
        cwd=tmp_path, env={"PATH": str(tmp_path)}, capture_output=True, text=True,
        check=True,
    )
    assert result.stdout == result.stderr == ""
    assert list(tmp_path.iterdir()) == []


def test_linux_mutation_script_streams_container_output_to_host_log() -> None:
    script = (ROOT / "scripts" / "linux-mutation.sh").read_text(encoding="utf-8")

    assert 'LOG_PATH="${MCP_BROKER_MUTATION_LOG:-$ROOT/var/quality/mutation-linux.log}"' in script
    assert 'mkdir -p "$(dirname "$LOG_PATH")"' in script
    assert 'rm -f "$LOG_PATH"' in script
    assert '2>&1 | if [[ -n "$MUTATION_ARGS_VALUE" ]]; then' in script
    assert 'else\n    tee "$LOG_PATH"' in script
    assert 'printf "linux_mutation=true image=%s stats=%s log=%s\\n"' in script


def test_linux_mutation_script_suppresses_exact_slice_chatter() -> None:
    script = (ROOT / "scripts" / "linux-mutation.sh").read_text(encoding="utf-8")

    assert 'if [[ -n "$MUTATION_ARGS_VALUE" ]]; then' in script
    assert 'tee "$LOG_PATH" >/dev/null' in script
    assert 'pipeline_status=("${PIPESTATUS[@]}")' in script
    assert 'container_status=${pipeline_status[0]}' in script
    assert 'tail -n 80 "$LOG_PATH" >&2' in script


def test_linux_mutation_script_uses_mac_safe_default_and_background_qos() -> None:
    script = (ROOT / "scripts" / "linux-mutation.sh").read_text(encoding="utf-8")

    assert "DEFAULT_MAX_CHILDREN=4" in script
    assert 'if [[ "$(uname -s)" == "Darwin" ]]; then' in script
    assert "  DEFAULT_MAX_CHILDREN=1" in script
    assert 'MAX_CHILDREN="${MCP_BROKER_MUTATION_MAX_CHILDREN:-$DEFAULT_MAX_CHILDREN}"' in script
    assert "QOS_PREFIX=()" in script
    assert "QOS_PREFIX=(taskpolicy -b)" in script
    assert '"${QOS_PREFIX[@]}" docker run --rm' in script


def test_linux_mutation_script_preserves_caller_supplied_work_dir() -> None:
    script = (ROOT / "scripts" / "linux-mutation.sh").read_text(encoding="utf-8")

    assert "WORK_DIR_CREATED=0" in script
    assert 'WORK_DIR_CREATED=1' in script
    assert 'if [[ "$WORK_DIR_CREATED" == "1" ]]; then' in script
    assert 'rm -rf "$WORK_DIR"' in script


def test_linux_mutation_script_exports_container_mutants_for_debugging() -> None:
    script = (ROOT / "scripts" / "linux-mutation.sh").read_text(encoding="utf-8")

    assert (
        'MUTANTS_EXPORT_DIR="${MCP_BROKER_MUTATION_MUTANTS_DIR:-$ROOT/var/quality/mutants-linux}"'
        in script
    )
    assert 'rm -rf "$MUTANTS_EXPORT_DIR"' in script
    assert 'mkdir -p "$MUTANTS_EXPORT_DIR"' in script
    assert '-v "$MUTANTS_EXPORT_DIR:/mutants-output"' in script
    assert 'copy_mutants()' in script
    assert 'trap copy_mutants EXIT' in script
    assert "mkdir -p /mutants-output" in script
    assert 'cp -a /workspace/mutants/. /mutants-output/' in script


def test_linux_mutation_script_can_restrict_paths_to_mutate_inside_container() -> None:
    script = (ROOT / "scripts" / "linux-mutation.sh").read_text(encoding="utf-8")

    assert 'MUTATION_PATHS_TO_MUTATE="${MCP_BROKER_MUTATION_PATHS_TO_MUTATE:-}"' in script
    assert '-e MCP_BROKER_MUTATION_PATHS_TO_MUTATE="$MUTATION_PATHS_TO_MUTATE"' in script
    assert 'rewrite_mutation_scope()' in script
    assert 'paths = os.environ.get("MCP_BROKER_MUTATION_PATHS_TO_MUTATE", "").split()' in script
    assert "parser.set(\"mutmut\", \"paths_to_mutate\", value)" in script
    assert "also_copy.append(\"src\")" in script
    assert "parser.set(\"mutmut\", \"also_copy\", also_copy_value)" in script
    assert "rewrite_mutation_scope" in script


def test_linux_mutation_script_can_restrict_affected_tests_inside_container() -> None:
    script = (ROOT / "scripts" / "linux-mutation.sh").read_text(encoding="utf-8")

    assert 'MUTATION_TESTS_TO_RUN="${MCP_BROKER_MUTATION_TESTS_TO_RUN:-}"' in script
    assert '-e MCP_BROKER_MUTATION_TESTS_TO_RUN="$MUTATION_TESTS_TO_RUN"' in script
    assert 'tests = os.environ.get("MCP_BROKER_MUTATION_TESTS_TO_RUN", "").split()' in script
    assert "parser.set(\"mutmut\", \"tests_dir\", tests_value)" in script


def test_linux_mutation_debug_output_is_opt_in() -> None:
    script = (ROOT / "scripts" / "linux-mutation.sh").read_text(encoding="utf-8")
    config = (ROOT / "mk" / "config.mk").read_text(encoding="utf-8")
    release = (ROOT / "mk" / "release.mk").read_text(encoding="utf-8")

    assert "MUTATION_DEBUG   ?= false" in config
    assert 'MCP_BROKER_MUTATION_DEBUG="$(MUTATION_DEBUG)"' in release
    assert 'MUTATION_DEBUG="${MCP_BROKER_MUTATION_DEBUG:?MCP_BROKER_MUTATION_DEBUG is required}"' in script
    assert '-e MCP_BROKER_MUTATION_DEBUG="$MUTATION_DEBUG"' in script
    assert 'debug = os.environ["MCP_BROKER_MUTATION_DEBUG"]' in script
    assert 'parser.set("mutmut", "debug", debug)' in script


def test_mutmut_copies_public_listing_metadata_into_mutant_workspaces() -> None:
    setup_cfg = (ROOT / "setup.cfg").read_text(encoding="utf-8")

    assert "    brand" in setup_cfg
    assert "glama.json" in setup_cfg


def test_the_container_marks_the_workspace_its_tests_run_in() -> None:
    """Tests that assert the repository's wiring skip themselves on this marker.

    The container runs the selected tests against an unpacked copy whose
    configuration has been rewritten. A test asserting the shipped setup.cfg or
    a git base cannot hold there, and without the marker it fails on a
    prerequisite instead of stepping aside.
    """
    script = (ROOT / "scripts" / "linux-mutation.sh").read_text(encoding="utf-8")

    assert f"{MUTATION_WORKSPACE_ENV}=1" in script


def _paths_a_journey_fixture_borrows() -> tuple[str, ...]:
    """The repo-root paths tests/journey/test_git_hook_contract.py copies out.

    Read from the fixture rather than listed here, so adding a path to the
    fixture cannot leave this contract behind.
    """
    source = (ROOT / "tests" / "journey" / "test_git_hook_contract.py").read_text(
        encoding="utf-8"
    )
    match = re.search(r"for path in \(([^)]*)\)", source)
    assert match, "the journey fixture no longer lists the paths it copies"
    return tuple(
        name.strip().strip('"') for name in match.group(1).split(",") if name.strip()
    )


def test_mutmut_copies_every_path_a_fixture_borrows_from_the_repo_root() -> None:
    """A fixture that borrows a repo-root path cannot run without it.

    The mutation workspace is built from also_copy, so a path the suite borrows
    but the copy omits makes those tests fail on a missing prerequisite instead
    of on a mutant, and the leg reports a defect that is not in the code under
    mutation. .cits and .githooks were each found that way.
    """
    if in_mutant_workspace():
        pytest.skip("the harness rewrites setup.cfg in the mutation workspace")

    setup_cfg = (ROOT / "setup.cfg").read_text(encoding="utf-8")
    also_copy = re.split(r"also_copy\s*=", setup_cfg, maxsplit=1)[1]
    copied_paths = {
        line.strip()
        for line in re.split(r"tests_dir\s*=", also_copy, maxsplit=1)[0].splitlines()
        if line.strip()
    }

    assert (ROOT / ".cits" / "test-impact.sh").is_file()
    assert (ROOT / ".githooks" / "pre-commit").is_file()
    missing = [path for path in _paths_a_journey_fixture_borrows() if path not in copied_paths]
    assert missing == [], f"also_copy omits paths the journey fixture borrows: {missing}"
    # The carve-out registry contract reads the gate's own scope from the root.
    # Without it the baseline fails and the module under mutation goes unmeasured.
    assert ".mutation-gate.json" in copied_paths


def test_mutation_carveout_registry_records_config_keys_tool_incompatibility() -> None:
    registry = (ROOT / "docs" / "mutation-carveouts.md").read_text(encoding="utf-8")

    assert "src/mcp_broker/config_keys.py" in registry
    assert "whole file" in registry
    assert "tool-incompatible" in registry
    assert "mutmut 3.5" in registry
    assert "a7c2123bb44ca89ff1ec84a75eabcb4fea05eab72f2c9816f1dc74197aedc218" in registry
    assert "Approved 2026-09-05" in registry


def test_the_active_carveouts_are_the_only_exclusions_from_the_mutation_scope() -> None:
    """The registry's own parser is what the gate and the Makefile both read."""
    from mcp_broker.mutation_scope import load_whole_file_carveouts

    carveouts = load_whole_file_carveouts(
        ROOT / "docs" / "mutation-carveouts.md", repo_root=ROOT
    )

    assert carveouts == {
        Path("src/mcp_broker/config_keys.py"),
        Path("src/mcp_broker/upstream_protocols.py"),
    }, (
        "another whole-file exemption means another engine limitation; each one "
        "needs its own evidence and review"
    )


def test_the_real_contract_and_registry_name_the_same_exempt_files() -> None:
    """Two consumers read this pair and neither reads the other, so this pins both."""
    from mcp_broker.mutation_scope import (
        check_contract_agreement,
        load_mutation_roots,
        load_whole_file_carveouts,
        select_all_mutation_paths,
    )

    carveouts = load_whole_file_carveouts(
        ROOT / "docs" / "mutation-carveouts.md", repo_root=ROOT
    )
    roots = load_mutation_roots(ROOT / "setup.cfg")
    universe = {
        path.as_posix()
        for path in select_all_mutation_paths(ROOT, mutation_roots=roots)
    }

    check_contract_agreement(ROOT, carveouts, universe=universe)
    contract = json.loads((ROOT / ".mutation-gate.json").read_text(encoding="utf-8"))
    assert contract["scope"]["exclude"] == [
        "src/mcp_broker/config_keys.py",
        "src/mcp_broker/upstream_protocols.py",
    ]


def test_mutation_carveout_registry_records_daemon_class_method_limit() -> None:
    registry = (ROOT / "docs" / "mutation-carveouts.md").read_text(encoding="utf-8")

    assert "`BrokerDaemon._handle_connection`" in registry
    assert "`BrokerDaemon._read_request`" in registry
    assert "`BrokerDaemon._send_response`" in registry
    assert "`BrokerDaemon._reap_idle_upstreams`" in registry
    daemon_rows = [line for line in registry.splitlines() if "| `src/mcp_broker/daemon.py` |" in line]
    assert daemon_rows
    assert all(row.startswith("> |") for row in daemon_rows)
    assert "source or mutmut version drift invalidates this approval" in registry


def test_mutation_carveout_registry_records_typing_only_protocol_limit() -> None:
    registry = (ROOT / "docs" / "mutation-carveouts.md").read_text(encoding="utf-8")

    assert "src/mcp_broker/upstream_protocols.py" in registry
    assert "whole file, lines 1-48" in registry
    assert "typing-only Protocol declarations" in registry
    assert "64c4b31d980c40e7dde4603bdc4213851f32ef4e32706d2555e3919b5a9129ec" in registry


def test_incremental_and_release_mutation_use_affected_file_selectors() -> None:
    release = (ROOT / "mk" / "release.mk").read_text(encoding="utf-8")
    incremental_block = release.split("_mutation-linux-impl:", maxsplit=1)[1].split(
        "release-gate:", maxsplit=1
    )[0]
    release_block = release.split("_release-gate-mutation-run:", maxsplit=1)[1]

    assert "--diff-base \"$(MUTATION_DIFF_BASE)\" --format make" in incremental_block
    assert "--all" not in incremental_block
    assert "--all" not in release_block
    # The release path takes its own base. origin/main answers "what is unmerged",
    # which is the right question for the incremental path and the wrong one for a
    # release cut, where the branch already IS main and the answer is always empty.
    assert '--diff-base "$(RELEASE_MUTATION_DIFF_BASE)" --format make' in release_block
    for block in (incremental_block, release_block):
        assert "refusing unscoped mutation" in block
        assert '"$(MUTATION_PATH_SELECTOR)"' in block
        assert '"$(MUTATION_TEST_SELECTOR)"' in block
        assert '--tier "$(MUTATION_TEST_TIER)"' in block
        assert 'MUTATION_TESTS_TO_RUN="$$tests"' in block
    config = (ROOT / "mk" / "config.mk").read_text(encoding="utf-8")
    assert "MUTATION_PATH_SELECTOR ?=" in config
    assert "MUTATION_TEST_SELECTOR ?=" in config


@pytest.mark.private_contract
def test_maintainer_release_mutation_uses_scoped_release_target() -> None:
    maintainer_path = ROOT / "local.mk"
    if not maintainer_path.exists():
        pytest.skip("local.mk is private maintainer wiring")
    maintainer = maintainer_path.read_text(encoding="utf-8")
    maintainer_block = maintainer.split(
        "_maintainer-release-gate-mutation:", maxsplit=1
    )[1]
    assert "_release-gate-mutation-run" in maintainer_block

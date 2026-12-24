"""The empty-slice decision, judged from mutmut's metadata, its log and the source.

Each case writes real ``.meta`` files, a real source tree and a real log, and
runs the shipped script as a process, because the container reads its exit
status: zero means the slice generated no mutant and may be recorded empty,
anything else keeps the run's failure.

mutmut mutates functions and methods only, and it generates a mutant for one
only when the selected tests execute it. Its metadata cannot tell a module that
declares an unexercised function from a docstring-only module, so the source
decides: a declared function with no mutant is a slice that was not measured,
either because the tests do not execute it or because nothing in it is mutable.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "empty_mutant_slice.py"
pytestmark = pytest.mark.unit

STOPPED_LOG = (
    "1 passed in 0.00s\n"
    "Stopping early, because we could not find any test case for any mutant. "
    "It seems that the selected tests do not cover any code that we mutated.\n"
)
FAILED_STATS_LOG = "failed to collect stats. runner returned 1\n"
SKIPPED_LOG = (
    "1 passed, 3 skipped in 0.00s\n"
    "=========================== short test summary info ============================\n"
    "SKIPPED [3] tests/unit/test_probe.py:12: needs a Linux-only fixture\n"
    "Stopping early, because we could not find any test case for any mutant. "
    "It seems that the selected tests do not cover any code that we mutated.\n"
)


def _run(
    arguments: list[str], *, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *arguments],
        capture_output=True,
        text=True,
        env=env,
    )


def _meta(path: Path, keys: dict, hashes: dict | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {"exit_code_by_key": keys, "hash_by_function_name": hashes or {}}
        ),
        encoding="utf-8",
    )


def _source(tmp_path: Path, relative: str, text: str) -> None:
    path = tmp_path / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _log(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "run.log"
    path.write_text(text, encoding="utf-8")
    return path


def _decided(tmp_path: Path, log_text: str = STOPPED_LOG) -> int:
    return _run(
        [
            str(tmp_path / "mutants"),
            "--workspace",
            str(tmp_path),
            "--run-log",
            str(_log(tmp_path, log_text)),
        ]
    ).returncode


def test_a_module_with_nothing_to_mutate_is_empty(tmp_path: Path) -> None:
    _meta(tmp_path / "mutants/src/probe/__init__.py.meta", {})
    _source(tmp_path, "src/probe/__init__.py", '"""Package."""\n')

    assert _decided(tmp_path) == 0


def test_module_level_code_alone_is_empty_because_mutmut_mutates_functions_only(
    tmp_path: Path,
) -> None:
    _meta(tmp_path / "mutants/src/probe/constants.py.meta", {})
    _source(
        tmp_path,
        "src/probe/constants.py",
        "import os\n\nVALUE = len(os.sep)\n\n\nclass Point:\n    x = 1\n",
    )

    assert _decided(tmp_path) == 0


def test_a_function_no_test_executes_is_not_empty(tmp_path: Path) -> None:
    """The metadata looks exactly like a docstring-only module; the source does not."""
    _meta(tmp_path / "mutants/src/probe/uncov.py.meta", {})
    _source(
        tmp_path,
        "src/probe/uncov.py",
        "def untested(value):\n    return value + 1\n",
    )

    result = _run(
        [
            str(tmp_path / "mutants"),
            "--workspace",
            str(tmp_path),
            "--run-log",
            str(_log(tmp_path, STOPPED_LOG)),
        ]
    )

    assert result.returncode == 3
    assert "nothing in it is mutable" in result.stderr


def test_a_method_no_test_executes_is_not_empty(tmp_path: Path) -> None:
    _meta(tmp_path / "mutants/src/probe/klass.py.meta", {})
    _source(
        tmp_path,
        "src/probe/klass.py",
        "class Holder:\n    async def hold(self):\n        return 1\n",
    )

    assert _decided(tmp_path) == 3


def test_one_unexercised_function_among_empty_modules_is_not_empty(
    tmp_path: Path,
) -> None:
    _meta(tmp_path / "mutants/src/a.py.meta", {})
    _meta(tmp_path / "mutants/src/b.py.meta", {})
    _source(tmp_path, "src/a.py", '"""Only a docstring."""\n')
    _source(tmp_path, "src/b.py", "def run():\n    return 1\n")

    assert _decided(tmp_path) == 3


def test_one_generated_mutant_is_not_empty(tmp_path: Path) -> None:
    _meta(tmp_path / "mutants/src/probe/__init__.py.meta", {})
    _meta(
        tmp_path / "mutants/src/other.py.meta",
        {"src__other__py__mutmut_1": 1},
        {"x_other": "hash"},
    )
    _source(tmp_path, "src/probe/__init__.py", '"""Package."""\n')

    assert _decided(tmp_path) == 1


def test_empty_maps_without_the_stopping_message_are_unmeasured(tmp_path: Path) -> None:
    """mutmut fills the maps before it runs the tests, so a failed stats run leaves them empty."""
    _meta(tmp_path / "mutants/src/probe/__init__.py.meta", {})
    _source(tmp_path, "src/probe/__init__.py", '"""Package."""\n')

    assert _decided(tmp_path, FAILED_STATS_LOG) == 2


def test_empty_maps_without_a_log_are_unmeasured(tmp_path: Path) -> None:
    """The maps alone do not settle it; the run's own output has to say so."""
    _meta(tmp_path / "mutants/src/probe/__init__.py.meta", {})
    _source(tmp_path, "src/probe/__init__.py", '"""Package."""\n')

    result = _run(
        [str(tmp_path / "mutants"), "--workspace", str(tmp_path)]
    )

    assert result.returncode == 2


def test_without_the_workspace_the_source_cannot_be_checked(tmp_path: Path) -> None:
    """Empty cannot be proved from the metadata alone."""
    _meta(tmp_path / "mutants/src/probe/__init__.py.meta", {})
    _source(tmp_path, "src/probe/__init__.py", '"""Package."""\n')

    result = _run(
        [str(tmp_path / "mutants"), "--run-log", str(_log(tmp_path, STOPPED_LOG))]
    )

    assert result.returncode == 2


def test_only_empty_maps_across_several_modules_is_empty(tmp_path: Path) -> None:
    _meta(tmp_path / "mutants/src/a.py.meta", {})
    _meta(tmp_path / "mutants/src/b.py.meta", {})
    _source(tmp_path, "src/a.py", '"""A."""\n')
    _source(tmp_path, "src/b.py", '"""B."""\n')

    assert _decided(tmp_path) == 0


def test_no_metadata_at_all_is_unmeasured(tmp_path: Path) -> None:
    """A failed export leaves the same empty directory; it is not evidence of an empty slice."""
    (tmp_path / "mutants/src").mkdir(parents=True)
    (tmp_path / "mutants/src/probe.py").write_text("VALUE = 1\n", encoding="utf-8")

    assert _decided(tmp_path) == 2


def test_a_missing_directory_is_unmeasured(tmp_path: Path) -> None:
    result = _run(
        [
            str(tmp_path / "absent"),
            "--workspace",
            str(tmp_path),
            "--run-log",
            str(_log(tmp_path, STOPPED_LOG)),
        ]
    )

    assert result.returncode == 2


def test_unreadable_metadata_is_unmeasured(tmp_path: Path) -> None:
    broken = tmp_path / "mutants/src/a.py.meta"
    broken.parent.mkdir(parents=True)
    broken.write_text("{not json", encoding="utf-8")
    _source(tmp_path, "src/a.py", '"""A."""\n')

    assert _decided(tmp_path) == 2


def test_metadata_without_the_key_map_is_unmeasured(tmp_path: Path) -> None:
    path = tmp_path / "mutants/src/a.py.meta"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"hash_by_function_name": {}}), encoding="utf-8")
    _source(tmp_path, "src/a.py", '"""A."""\n')

    assert _decided(tmp_path) == 2


def test_metadata_without_the_hash_map_is_unmeasured(tmp_path: Path) -> None:
    """A format change that moves one map is a measurement this script cannot judge."""
    path = tmp_path / "mutants/src/a.py.meta"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"exit_code_by_key": {}}), encoding="utf-8")
    _source(tmp_path, "src/a.py", '"""A."""\n')

    assert _decided(tmp_path) == 2


def test_metadata_that_is_not_an_object_is_unmeasured(tmp_path: Path) -> None:
    path = tmp_path / "mutants/src/a.py.meta"
    path.parent.mkdir(parents=True)
    path.write_text("[]", encoding="utf-8")
    _source(tmp_path, "src/a.py", '"""A."""\n')

    assert _decided(tmp_path) == 2


def test_a_missing_source_is_unmeasured(tmp_path: Path) -> None:
    """A module whose source cannot be read cannot be cleared as having nothing to mutate."""
    _meta(tmp_path / "mutants/src/a.py.meta", {})

    assert _decided(tmp_path) == 2


def test_a_source_that_does_not_parse_is_unmeasured(tmp_path: Path) -> None:
    _meta(tmp_path / "mutants/src/a.py.meta", {})
    _source(tmp_path, "src/a.py", "def broken(:\n")

    assert _decided(tmp_path) == 2


def test_the_script_refuses_a_missing_argument() -> None:
    result = _run([])

    assert result.returncode == 2
    assert "usage" in result.stderr


def _settle(
    tmp_path: Path,
    *,
    run_status: int = 1,
    selector: str = "",
    log_text: str | None = STOPPED_LOG,
    declared_sources: str | None = None,
) -> subprocess.CompletedProcess[str]:
    arguments = [
        "settle",
        "--mutants", str(tmp_path / "mutants"),
        "--workspace", str(tmp_path),
        "--run-status", str(run_status),
        "--stats-out", str(tmp_path / "quality" / "mutation_stats.json"),
        "--selector", selector,
    ]
    if log_text is not None:
        arguments += ["--run-log", str(_log(tmp_path, log_text))]
    env = None
    if declared_sources is not None:
        env = dict(os.environ, MCP_BROKER_MUTATION_PATHS_TO_MUTATE=declared_sources)
    return _run(arguments, env=env)


def _stats(tmp_path: Path) -> Path:
    return tmp_path / "quality" / "mutation_stats.json"


def test_the_container_writes_the_zero_report_from_the_settle(tmp_path: Path) -> None:
    _meta(tmp_path / "mutants/src/probe/__init__.py.meta", {})
    _source(tmp_path, "src/probe/__init__.py", '"""Package."""\n')

    result = _settle(tmp_path, declared_sources="src/probe")

    assert result.returncode == 0
    assert json.loads(_stats(tmp_path).read_text(encoding="utf-8")) == {"total": 0}
    assert "no mutant was generated: recording the slice as empty" in result.stdout


def test_a_settle_that_names_no_source_cannot_settle_as_empty(tmp_path: Path) -> None:
    """The wrapper names the modules the run asked for; an unset list measured nothing.

    Every other check in the settle asks what the run was told to mutate. With
    no source named, the per-module guard had nothing to compare against and a
    run that named three modules while mutmut prepared two certified empty.
    """
    _meta(tmp_path / "mutants/src/probe/__init__.py.meta", {})
    _source(tmp_path, "src/probe/__init__.py", '"""Package."""\n')

    result = _settle(tmp_path, declared_sources="")

    assert result.returncode == 1
    assert "nothing was measured" in result.stderr
    assert not _stats(tmp_path).exists()


def test_a_log_without_a_readable_summary_cannot_certify_an_empty_slice(
    tmp_path: Path,
) -> None:
    """The stopping line follows pytest's summary, and mutmut prints it either way.

    A skipped count the reader cannot parse was read as no skip at all: a log
    cut before the summary, or one whose summary neither pattern knows, settled
    as an empty slice. The verdict needs a summary that names a pass.
    """
    _meta(tmp_path / "mutants/src/probe/__init__.py.meta", {})
    _source(tmp_path, "src/probe/__init__.py", '"""Package."""\n')
    truncated_log = (
        "3 skipped\n"
        "Stopping early, because we could not find any test case for any mutant. "
        "It seems that the selected tests do not cover any code that we mutated.\n"
    )

    result = _settle(tmp_path, log_text=truncated_log, declared_sources="src/probe")

    assert result.returncode == 1
    assert not _stats(tmp_path).exists()


def test_a_failing_test_run_cannot_pass_as_an_empty_slice(tmp_path: Path) -> None:
    """The selected tests can print the stopping text; a failure in the same log refutes it."""
    _meta(tmp_path / "mutants/src/probe/__init__.py.meta", {})
    _source(tmp_path, "src/probe/__init__.py", '"""Package."""\n')
    failed_log = (
        "1 passed in 0.00s\n"
        "=================== short test summary info ====================\n"
        "FAILED tests/unit/test_probe.py::test_it_stops - AssertionError: "
        "Stopping early, because we could not find any test case for any mutant.\n"
        "Stopping early, because we could not find any test case for any mutant. "
        "It seems that the selected tests do not cover any code that we mutated.\n"
    )

    result = _settle(tmp_path, log_text=failed_log, declared_sources="src/probe")

    assert result.returncode == 1
    assert not _stats(tmp_path).exists()


def test_the_stopping_text_has_to_be_its_own_line(tmp_path: Path) -> None:
    """A message quoted inside another line is not mutmut saying it stopped."""
    _meta(tmp_path / "mutants/src/probe/__init__.py.meta", {})
    _source(tmp_path, "src/probe/__init__.py", '"""Package."""\n')
    quoted_log = (
        "1 passed in 0.00s\n"
        "E   AssertionError: log is missing: "
        "Stopping early, because we could not find any test case for any mutant.\n"
    )

    result = _settle(tmp_path, log_text=quoted_log, declared_sources="src/probe")

    assert result.returncode == 1
    assert not _stats(tmp_path).exists()


def test_an_indented_copy_of_the_stopping_text_is_not_mutmut_saying_it(
    tmp_path: Path,
) -> None:
    """Captured output arrives indented under its test's header.

    mutmut writes the sentence at the start of a line, so an indented copy is
    a test quoting it. Accepting one would let a run killed after that print
    settle as an empty slice.
    """
    _meta(tmp_path / "mutants/src/probe/__init__.py.meta", {})
    _source(tmp_path, "src/probe/__init__.py", '"""Package."""\n')
    indented_log = (
        "1 passed in 0.00s\n"
        "    Captured stdout call\n"
        "        Stopping early, because we could not find any test case for any mutant. "
        "It seems that the selected tests do not cover any code that we mutated.\n"
    )

    result = _settle(tmp_path, log_text=indented_log, declared_sources="src/probe")

    assert result.returncode == 1
    assert not _stats(tmp_path).exists()


def test_an_indented_passing_summary_does_not_replace_the_run_counts(
    tmp_path: Path,
) -> None:
    """Captured test output can spell a passing summary; the run passed nothing.

    A log whose own summary is all-skipped and whose captured output quotes
    "1 passed" certified the slice empty before the summary was read at the
    column pytest writes it in (review, pass 10).
    """
    _meta(tmp_path / "mutants/src/probe/__init__.py.meta", {})
    _source(tmp_path, "src/probe/__init__.py", '"""Package."""\n')
    indented_log = (
        "4 skipped in 0.00s\n"
        "    1 passed in 2s\n"
        "Stopping early, because we could not find any test case for any mutant. "
        "It seems that the selected tests do not cover any code that we mutated.\n"
    )

    result = _settle(tmp_path, log_text=indented_log, declared_sources="src/probe")

    assert result.returncode == 1
    assert not _stats(tmp_path).exists()


def test_a_later_no_tests_ran_summary_replaces_the_passing_one(
    tmp_path: Path,
) -> None:
    """pytest's last summary is the run's counts, and "no tests ran" names no pass.

    Reading the earlier passing summary instead certifies the slice empty with
    nothing measured; the reader's "no tests ran" alternative is what keeps the
    last summary in the verdict (review, pass 10).
    """
    _meta(tmp_path / "mutants/src/probe/__init__.py.meta", {})
    _source(tmp_path, "src/probe/__init__.py", '"""Package."""\n')
    log = (
        "1 passed in 0.00s\n"
        "no tests ran in 0.00s\n"
        "Stopping early, because we could not find any test case for any mutant. "
        "It seems that the selected tests do not cover any code that we mutated.\n"
    )

    result = _settle(tmp_path, log_text=log, declared_sources="src/probe")

    assert result.returncode == 1
    assert not _stats(tmp_path).exists()


def test_a_skipped_test_summary_is_not_a_failure(tmp_path: Path) -> None:
    """pytest prints its short summary banner for skips alone; a skip is not a red test.

    A slice whose selected tests pass with skips generated no mutant and stays
    empty; reading the banner as a failure would fail a run that is fine.
    """
    _meta(tmp_path / "mutants/src/probe/__init__.py.meta", {})
    _source(tmp_path, "src/probe/__init__.py", '"""Package."""\n')

    result = _settle(tmp_path, log_text=SKIPPED_LOG, declared_sources="src/probe")

    assert result.returncode == 0
    assert json.loads(_stats(tmp_path).read_text(encoding="utf-8")) == {"total": 0}


@pytest.mark.parametrize(
    "message",
    [
        "failed to collect stats. runner returned 1",
        "failed to collect stats, no active tests found",
    ],
)
def test_a_stats_failure_beside_the_stopping_line_refutes_it(
    tmp_path: Path, message: str
) -> None:
    """mutmut says the coverage run failed; the slice was never measured.

    The stopping line can follow it, and a test can print the stopping text, so
    mutmut's own diagnostic has to refute an empty verdict on its own.
    """
    _meta(tmp_path / "mutants/src/probe/__init__.py.meta", {})
    _source(tmp_path, "src/probe/__init__.py", '"""Package."""\n')

    result = _settle(
        tmp_path, log_text=message + "\n" + STOPPED_LOG, declared_sources="src/probe"
    )

    assert result.returncode == 1
    assert not _stats(tmp_path).exists()


def test_an_explicit_selector_never_settles_as_empty(tmp_path: Path) -> None:
    """make mutate-file names the mutant it wants; nothing generated means the selector missed."""
    _meta(tmp_path / "mutants/src/probe/__init__.py.meta", {})
    _source(tmp_path, "src/probe/__init__.py", '"""Package."""\n')

    result = _settle(
        tmp_path,
        run_status=2,
        selector="src__probe__init____mutmut_1",
        declared_sources="src/probe",
    )

    assert result.returncode == 2
    assert "usage" not in result.stderr, "the settle ran and kept the run's own status"
    assert not _stats(tmp_path).exists()


def test_a_run_that_did_not_fail_is_not_settled(tmp_path: Path) -> None:
    """The container calls the settle only after a failure; a zero status settles nothing."""
    _meta(tmp_path / "mutants/src/probe/__init__.py.meta", {})
    _source(tmp_path, "src/probe/__init__.py", '"""Package."""\n')

    result = _settle(tmp_path, run_status=0, declared_sources="src/probe")

    assert result.returncode == 0
    assert not _stats(tmp_path).exists()


def test_a_settle_whose_evidence_is_unmeasured_keeps_the_runs_failure(tmp_path: Path) -> None:
    (tmp_path / "mutants/src").mkdir(parents=True)
    _source(tmp_path, "src/probe/__init__.py", '"""Package."""\n')

    result = _settle(tmp_path, run_status=2, declared_sources="src/probe")

    assert result.returncode == 2
    assert "usage" not in result.stderr, "the settle ran and kept the run's own status"
    assert not _stats(tmp_path).exists()


def test_a_settle_that_cannot_write_the_report_keeps_the_runs_failure(tmp_path: Path) -> None:
    """A report that cannot be written must not turn the failure into a pass."""
    _meta(tmp_path / "mutants/src/probe/__init__.py.meta", {})
    _source(tmp_path, "src/probe/__init__.py", '"""Package."""\n')
    (_stats(tmp_path).parent).parent.mkdir(parents=True, exist_ok=True)
    (_stats(tmp_path).parent).write_text("a file where the report's directory goes\n")

    result = _settle(tmp_path, run_status=2, declared_sources="src/probe")

    assert result.returncode == 2
    assert "could not write" in result.stderr
    assert not _stats(tmp_path).exists()


def test_the_settle_refuses_a_missing_selector_argument(tmp_path: Path) -> None:
    """Only the missing selector is omitted; every other flag is present."""
    result = _run(
        [
            "settle",
            "--mutants", str(tmp_path / "mutants"),
            "--workspace", str(tmp_path),
            "--run-log", str(_log(tmp_path, STOPPED_LOG)),
            "--run-status", "1",
            "--stats-out", str(_stats(tmp_path)),
        ]
    )

    assert result.returncode == 2
    assert "--selector" in result.stderr


def test_a_hash_map_that_names_functions_is_not_an_empty_module(tmp_path: Path) -> None:
    """mutmut saw functions and generated nothing for them; that is unmeasured.

    The mutant map is empty either way, so reading it alone calls a module
    mutmut named functions in the same thing as a docstring-only one.
    """
    _meta(tmp_path / "mutants/src/probe/probe.py.meta", {}, hashes={"probe": "stub"})
    _source(tmp_path, "src/probe/probe.py", '"""Package."""\n')

    assert _decided(tmp_path) == 3


def test_an_all_skipped_summary_refutes_the_stopping_line(tmp_path: Path) -> None:
    """A run in which every test skipped passed nothing, so it proves nothing."""
    _meta(tmp_path / "mutants/src/probe/__init__.py.meta", {})
    _source(tmp_path, "src/probe/__init__.py", '"""Package."""\n')
    all_skipped = (
        "=================== 4 skipped in 0.00s ===================\n"
        "Stopping early, because we could not find any test case for any mutant. "
        "It seems that the selected tests do not cover any code that we mutated.\n"
    )

    result = _settle(tmp_path, log_text=all_skipped, declared_sources="src/probe")

    assert result.returncode == 1
    assert not _stats(tmp_path).exists()


def test_a_quiet_all_skipped_summary_refutes_the_stopping_line(tmp_path: Path) -> None:
    """A quiet run prints its counts without the banner; the skip still refutes."""
    _meta(tmp_path / "mutants/src/probe/__init__.py.meta", {})
    _source(tmp_path, "src/probe/__init__.py", '"""Package."""\n')
    all_skipped = (
        "4 skipped in 0.00s\n"
        "Stopping early, because we could not find any test case for any mutant. "
        "It seems that the selected tests do not cover any code that we mutated.\n"
    )

    result = _settle(tmp_path, log_text=all_skipped, declared_sources="src/probe")

    assert result.returncode == 1
    assert not _stats(tmp_path).exists()


def test_a_quiet_passing_summary_still_settles_empty(tmp_path: Path) -> None:
    _meta(tmp_path / "mutants/src/probe/__init__.py.meta", {})
    _source(tmp_path, "src/probe/__init__.py", '"""Package."""\n')
    passed = (
        "1 passed in 0.00s\n"
        "Stopping early, because we could not find any test case for any mutant. "
        "It seems that the selected tests do not cover any code that we mutated.\n"
    )

    result = _settle(tmp_path, log_text=passed, declared_sources="src/probe")

    assert result.returncode == 0, result.stderr
    assert _stats(tmp_path).exists()


def test_a_minute_long_summary_still_settles_empty(tmp_path: Path) -> None:
    """pytest appends " (0:01:01)" once a quiet run passes a minute.

    The container's own stats run can cross a minute, and the pattern that
    required the line to end at "s" left the summary unread: a real empty
    slice kept the run's failure. A plugin's count word ("subtests passed")
    is not enumerated either, because an unknown word must not decide the
    verdict.
    """
    _meta(tmp_path / "mutants/src/probe/__init__.py.meta", {})
    _source(tmp_path, "src/probe/__init__.py", '"""Package."""\n')
    slow = (
        "1 passed, 1 skipped, 4 subtests passed in 61.01s (0:01:01)\n"
        "Stopping early, because we could not find any test case for any mutant. "
        "It seems that the selected tests do not cover any code that we mutated.\n"
    )

    result = _settle(tmp_path, log_text=slow, declared_sources="src/probe")

    assert result.returncode == 0, result.stderr
    assert json.loads(_stats(tmp_path).read_text(encoding="utf-8")) == {"total": 0}


@pytest.mark.parametrize(
    "summary",
    [
        "1 passed in 0.12s",
        "1 passed in 61.01s (0:01:01)",
    ],
)
def test_a_banner_wrapped_passing_summary_still_settles_empty(
    summary: str, tmp_path: Path
) -> None:
    """A verbose run wraps its summary in "=" characters, and both forms are read.

    Only the refusal's banner form was tested, and it is refused by the
    no-summary rule as well: deleting the banner strip left every test green.
    """
    _meta(tmp_path / "mutants/src/probe/__init__.py.meta", {})
    _source(tmp_path, "src/probe/__init__.py", '"""Package."""\n')
    log = (
        "=============== %s ===============\n" % summary
        + "Stopping early, because we could not find any test case for any mutant. "
        "It seems that the selected tests do not cover any code that we mutated.\n"
    )

    result = _settle(tmp_path, log_text=log, declared_sources="src/probe")

    assert result.returncode == 0, result.stderr
    assert json.loads(_stats(tmp_path).read_text(encoding="utf-8")) == {"total": 0}


def test_a_line_that_only_ends_like_a_summary_is_not_the_summary(tmp_path: Path) -> None:
    """pytest's summary opens with a count; a log line that ends "in 2s" is not one.

    The tail alone is not the shape. Without the opening count, a decoy line
    after the summary replaced it: an all-skipped run settled as empty, and a
    passing run kept the failure because a later line had no " passed" in it.
    """
    _meta(tmp_path / "mutants/src/probe/__init__.py.meta", {})
    _source(tmp_path, "src/probe/__init__.py", '"""Package."""\n')
    all_skipped_then_decoy = (
        "4 skipped in 0.00s\n"
        "probe warmup passed in 2s\n"
        "Stopping early, because we could not find any test case for any mutant. "
        "It seems that the selected tests do not cover any code that we mutated.\n"
    )
    passing_then_decoy = (
        "1 passed in 0.00s\n"
        "Stopping early, because we could not find any test case for any mutant. "
        "It seems that the selected tests do not cover any code that we mutated.\n"
        "broker drained in 2s\n"
    )

    refused = _settle(
        tmp_path, log_text=all_skipped_then_decoy, declared_sources="src/probe"
    )
    assert refused.returncode == 1
    assert not _stats(tmp_path).exists()

    settled = _settle(tmp_path, log_text=passing_then_decoy, declared_sources="src/probe")
    assert settled.returncode == 0, settled.stderr
    assert _stats(tmp_path).exists()


def test_a_skipped_test_with_passing_subtests_is_not_a_pass(tmp_path: Path) -> None:
    """pytest 9.1.1 prints "1 skipped, 3 subtests passed" for a skip after passing subtests.

    The pass check is a whole count, not a substring: the plugin word supplied
    " passed" while every test count was a skip, which the module docstring
    says refutes the stopping line.
    """
    _meta(tmp_path / "mutants/src/probe/__init__.py.meta", {})
    _source(tmp_path, "src/probe/__init__.py", '"""Package."""\n')
    log = (
        "1 skipped, 3 subtests passed in 0.00s\n"
        "Stopping early, because we could not find any test case for any mutant. "
        "It seems that the selected tests do not cover any code that we mutated.\n"
    )

    result = _settle(tmp_path, log_text=log, declared_sources="src/probe")

    assert result.returncode == 1
    assert not _stats(tmp_path).exists()


def test_a_declared_module_without_a_map_is_unmeasured(tmp_path: Path) -> None:
    """mutmut writes a map per module it prepared: a missing one is a gap, not silence."""
    _meta(tmp_path / "mutants/src/probe/__init__.py.meta", {})
    _source(tmp_path, "src/probe/__init__.py", '"""Package."""\n')
    _source(tmp_path, "src/probe/other.py", '"""Also empty."""\n')

    result = _settle(tmp_path, declared_sources="src/probe")

    assert result.returncode == 1
    assert "other.py" in result.stderr
    assert not _stats(tmp_path).exists()


def test_every_declared_module_with_a_map_still_settles_empty(tmp_path: Path) -> None:
    _meta(tmp_path / "mutants/src/probe/__init__.py.meta", {})
    _meta(tmp_path / "mutants/src/probe/other.py.meta", {})
    _source(tmp_path, "src/probe/__init__.py", '"""Package."""\n')
    _source(tmp_path, "src/probe/other.py", '"""Also empty."""\n')

    result = _settle(tmp_path, declared_sources="src/probe")

    assert result.returncode == 0
    assert json.loads(_stats(tmp_path).read_text(encoding="utf-8")) == {"total": 0}


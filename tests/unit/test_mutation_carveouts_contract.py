"""The mutation gate honors the carve-out registry, and only where it should.

The gate fails on any surviving mutant, and the registry records survivors a
cross-model review adjudicated as behaviorally equivalent. Until now the two did
not speak: every carved-out survivor still failed the gate, so a release could
never pass its own mutation leg and the recorded judgment bought nothing.

Honoring the registry is only safe if it fails closed. Every test here exists
because the obvious implementation would excuse too much:

  - a row must be bound to the file's CURRENT hash, or an edit silently inherits
    the previous file's excuse
  - only a row whose reason is equivalence may excuse a survivor; a
    tool-incompatible row describes mutants that were never generated, so a
    survivor matching one is a contradiction and must not be waved through
  - a row excuses only the mutants it names, not the whole file or callable
  - the excused count is always reported, never folded into the pass
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

from mcp_broker.mutation_carveouts import (
    Carveout,
    _block_starts,
    _cells,
    _fence_opener,
    _is_approved,
    _is_delimiter_row,
    _signoff,
    _tables,
    callable_of_mutant,
    excusable_survivors,
    markup_the_reader_refuses,
    mutant_key,
    parse_registry,
    pending_rows,
)


REGISTRY_HEADER = """# Mutation carve-outs

| ID | File and lines | Reason class | Exact candidate and explanation | Advisor sign-off |
|---|---|---|---|---|
"""


def _row(path: str, cells: str) -> str:
    return f"| `{path}` | {cells} |\n"


def _write_text(path: Path, body: str) -> None:
    path.write_bytes(body.encode())


def _write_source(root: Path, rel: str, body: str) -> str:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    _write_text(target, body)
    return hashlib.sha256(target.read_bytes()).hexdigest()


class CallableExtraction:
    """Documented separately because the mangling is not obvious."""


def test_callable_of_mutant_strips_the_engine_prefix_and_ordinal():
    assert callable_of_mutant("src.mcp_broker.catalog.x_send_message__mutmut_4") == "send_message"


def test_callable_of_mutant_keeps_a_leading_underscore_in_the_real_name():
    # `_read_json` is mangled to `x__read_json`, so a naive lstrip of "x_"
    # would yield `read_json` and silently fail to match the registry row.
    assert callable_of_mutant("src.mcp_broker.break_glass.x__read_json__mutmut_7") == "_read_json"


def test_callable_of_mutant_returns_none_for_an_unrecognised_shape():
    assert callable_of_mutant("not-a-mutant-name") is None


def test_callable_of_mutant_keeps_a_class_methods_class():
    # A method is exported as xǁClassǁmethod, so the engine's separator, not an
    # underscore, follows the x. The class stays on the name: a row written for
    # one class's method must not excuse a same-named method in another.
    assert (
        callable_of_mutant(
            "mcp_broker.testing.daemon_script.xǁScriptedDaemonǁ_answers__mutmut_4"
        )
        == "ScriptedDaemon._answers"
    )


def test_callable_of_mutant_reads_a_dunder_method_as_its_class_and_name():
    assert (
        callable_of_mutant(
            "mcp_broker.testing.daemon_script.xǁScriptedDaemonǁ__init____mutmut_16"
        )
        == "ScriptedDaemon.__init__"
    )


def test_mutant_key_rejects_malformed_identifiers_and_non_mutants():
    assert mutant_key("not-a-mutant") is None
    assert mutant_key("foo..bar__mutmut_1") is None
    assert mutant_key("_read_json__mutmut_7") == ("_read_json", 7)
    assert mutant_key("src.mcp_broker.x__read_json__mutmut_7") == ("_read_json", 7)
    assert _signoff([]) == ""


def test_a_class_method_survivor_is_excused_only_by_the_row_naming_its_class(
    tmp_path: Path,
) -> None:
    """Two classes, one method name: only the class the row names is excused."""
    source = "src/mcp_broker/daemon_script.py"
    digest = _write_source(
        tmp_path,
        source,
        "class D:\n    def _answers(self):\n        return True\n\n"
        "class E:\n    def _answers(self):\n        return True\n",
    )
    registry = tmp_path / "registry.md"
    _write_text(
        registry,
        REGISTRY_HEADER
        + _row(
            source,
            f"`D._answers`, `D._answers__mutmut_4`: the probe | equivalent "
            f"| mutmut 3.7.0; SHA-256 `{digest}` | Signed off by Navin B. Agrawal, 2026-11-25",
        ),
    )
    results = [
        (source, "mcp_broker.daemon_script.xǁDǁ_answers__mutmut_4", "survived"),
        (source, "mcp_broker.daemon_script.xǁEǁ_answers__mutmut_7", "survived"),
        (source, "mcp_broker.daemon_script.xǁDǁ_join__mutmut_9", "survived"),
    ]
    excused, invalid = excusable_survivors(results, parse_registry(registry), repo_root=tmp_path)
    assert invalid == []
    assert excused == {"mcp_broker.daemon_script.xǁDǁ_answers__mutmut_4"}


def test_parse_registry_reads_utf8_independently_of_default_encoding(
    tmp_path: Path,
) -> None:
    """A process whose default encoding is ASCII still parses a UTF-8 registry.

    Run in a real interpreter with the locale forced, not by patching
    `Path.open`: a patched default proves something about the patch, while
    an ASCII-default process proves the reader decodes UTF-8 unconditionally.
    """
    registry = tmp_path / "registry.md"
    registry.write_bytes(
        (
            REGISTRY_HEADER
            + _row(
                "src/mcp_broker/sample.py",
                "`parse` | equivalent | caf\u00e9; SHA-256 `" + "a" * 64 + "` | signed",
            )
        ).encode()
    )
    root = Path(__file__).resolve().parents[2]
    script = (
        "import sys\n"
        "from pathlib import Path\n"
        "from mcp_broker.mutation_carveouts import parse_registry\n"
        "rows = parse_registry(Path(sys.argv[1]))\n"
        "print(len(rows), rows[0].source_path if rows else '')\n"
    )
    environment = dict(
        os.environ,
        LC_ALL="C",
        LANG="C",
        PYTHONUTF8="0",
        PYTHONPATH=str(root / "src"),
    )
    completed = subprocess.run(
        [sys.executable, "-c", script, str(registry)],
        cwd=str(root),
        env=environment,
        text=True,
        capture_output=True,
        timeout=60,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.splitlines()[0] == "1 src/mcp_broker/sample.py"


def test_parse_registry_reports_invalid_utf8_without_rewriting(tmp_path: Path) -> None:
    registry = tmp_path / "registry.md"
    payload = b"# Invalid encoding: \xff\n"
    registry.write_bytes(payload)

    # A registry the reader cannot decode is reported as one unusable row, so
    # the gate refuses rather than ending in a traceback that names neither the
    # registry nor the row. The bytes are never rewritten to force a decode.
    rows = parse_registry(registry)

    assert rows == [
        Carveout(
            source_path=str(registry),
            sha256="",
            reason_class="",
            callables=frozenset(),
            mutants=frozenset(),
            approved=False,
            problem="the registry could not be read (UnicodeDecodeError)",
        )
    ]
    assert registry.read_bytes() == payload


def test_parse_registry_reads_path_hash_callables_and_reason(tmp_path: Path):
    registry = tmp_path / "carveouts.md"
    _write_text(
        registry,
        REGISTRY_HEADER
        + _row(
            "src/mcp_broker/break_glass.py",
            "`_read_json` line 202, `_write_json_atomic` line 212, `foo..bar__mutmut_1`: "
            'the `"ascii"` literals '
            "| equivalent | mutmut 3.7.0; "
            "SHA-256 `aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa` "
            "| Signed off by Navin B. Agrawal, 2026-11-25",
        ),
    )

    rows = parse_registry(registry)

    assert len(rows) == 1
    row = rows[0]
    assert row.source_path == "src/mcp_broker/break_glass.py"
    assert row.sha256 == "a" * 64
    assert row.reason_class == "equivalent"
    # Quoted literals and malformed mutant ids are not valid callables or mutants.
    assert row.callables == frozenset({"_read_json", "_write_json_atomic"})
    assert row.mutants == frozenset()


def test_parse_registry_ignores_prose_lines_and_non_source_rows(tmp_path: Path):
    registry = tmp_path / "carveouts.md"
    _write_text(
        registry,
        REGISTRY_HEADER
        + "Some prose about the registry.\n"
        + _row(
            "docs/not-source.md",
            "`x` | equivalent | SHA-256 `bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb` | signed",
        ),
    )
    assert parse_registry(registry) == []


def test_a_matching_equivalent_row_excuses_only_the_mutants_it_names(tmp_path: Path):
    digest = _write_source(tmp_path, "src/mcp_broker/break_glass.py", "x = 1\n")
    rows = [
        Carveout(
            source_path="src/mcp_broker/break_glass.py",
            sha256=digest,
            reason_class="equivalent",
            callables=frozenset({"_read_json"}),
            mutants=frozenset({("_read_json", 7)}),
            approved=True,
        )
    ]
    results = [
        ("src/mcp_broker/break_glass.py", "src.mcp_broker.break_glass.x__read_json__mutmut_7", "survived"),
        ("src/mcp_broker/break_glass.py", "src.mcp_broker.break_glass.x__read_json__mutmut_8", "survived"),
        ("src/mcp_broker/break_glass.py", "src.mcp_broker.break_glass.x_other__mutmut_1", "survived"),
    ]

    excused, invalid = excusable_survivors(results, rows, repo_root=tmp_path)

    assert excused == {"src.mcp_broker.break_glass.x__read_json__mutmut_7"}
    assert invalid == []


def test_a_stale_hash_excuses_nothing_and_is_reported(tmp_path: Path):
    _write_source(tmp_path, "src/mcp_broker/break_glass.py", "x = 1\n")
    rows = [
        Carveout(
            source_path="src/mcp_broker/break_glass.py",
            sha256="0" * 64,
            reason_class="equivalent",
            callables=frozenset({"_read_json"}),
            mutants=frozenset({("_read_json", 7)}),
            approved=True,
        )
    ]
    results = [
        ("src/mcp_broker/break_glass.py", "src.mcp_broker.break_glass.x__read_json__mutmut_7", "survived"),
    ]

    excused, invalid = excusable_survivors(results, rows, repo_root=tmp_path)

    assert excused == set()
    assert len(invalid) == 1
    assert "break_glass.py" in invalid[0]
    assert "hash" in invalid[0].lower()


def test_a_missing_source_file_excuses_nothing_and_is_reported(tmp_path: Path):
    rows = [
        Carveout(
            source_path="src/mcp_broker/gone.py",
            sha256="0" * 64,
            reason_class="equivalent",
            callables=frozenset({"anything"}),
            mutants=frozenset({("anything", 1)}),
            approved=True,
        )
    ]
    results = [("src/mcp_broker/gone.py", "src.mcp_broker.gone.x_anything__mutmut_1", "survived")]

    excused, invalid = excusable_survivors(results, rows, repo_root=tmp_path)

    assert excused == set()
    assert len(invalid) == 1
    assert "gone.py" in invalid[0]


def test_a_tool_incompatible_row_never_excuses_a_survivor(tmp_path: Path):
    """A survivor under a not-generated claim is a contradiction, not an excuse.

    The row asserts the engine produces no mutants there. If one survived, the
    row's premise is false and the right outcome is a failure that makes someone
    look, not a silent pass.
    """
    digest = _write_source(tmp_path, "src/mcp_broker/daemon.py", "y = 2\n")
    rows = [
        Carveout(
            source_path="src/mcp_broker/daemon.py",
            sha256=digest,
            reason_class="tool-incompatible",
            callables=frozenset({"serve"}),
            mutants=frozenset({("serve", 1)}),
            approved=True,
        )
    ]
    results = [("src/mcp_broker/daemon.py", "src.mcp_broker.daemon.x_serve__mutmut_1", "survived")]

    excused, invalid = excusable_survivors(results, rows, repo_root=tmp_path)

    assert excused == set()
    assert invalid == []


def test_only_survivors_are_excusable_never_a_timeout(tmp_path: Path):
    """A timeout is an unmeasured mutant, not an equivalent one.

    Equivalence is a claim about behaviour under a mutant that RAN. A timeout
    means the suite never reached a verdict, so excusing it would report a
    judgment nobody made.
    """
    digest = _write_source(tmp_path, "src/mcp_broker/break_glass.py", "x = 1\n")
    rows = [
        Carveout(
            source_path="src/mcp_broker/break_glass.py",
            sha256=digest,
            reason_class="equivalent",
            callables=frozenset({"_read_json"}),
            mutants=frozenset({("_read_json", 7)}),
            approved=True,
        )
    ]
    results = [
        ("src/mcp_broker/break_glass.py", "src.mcp_broker.break_glass.x__read_json__mutmut_7", "timeout"),
    ]

    excused, invalid = excusable_survivors(results, rows, repo_root=tmp_path)

    assert excused == set()
    assert invalid == []


def test_a_pending_row_excuses_nothing_and_is_reported(tmp_path: Path):
    """A row that records itself as pending has had no independent review.

    The document's own rule is that an exemption needs independent review before
    it becomes an active row. A pending row that still excused would turn an
    unreviewed self-signed claim into a green slice.
    """
    digest = _write_source(tmp_path, "src/mcp_broker/break_glass.py", "x = 1\n")
    registry = tmp_path / "carveouts.md"
    _write_text(
        registry,
        REGISTRY_HEADER
        + _row(
            "src/mcp_broker/break_glass.py",
            f"`_read_json`, `_read_json__mutmut_7` | equivalent | mutmut 3.7.0; "
            f"SHA-256 `{digest}` | PENDING independent mutation review; recorded by the author",
        ),
    )
    results = [
        (
            "src/mcp_broker/break_glass.py",
            "src.mcp_broker.break_glass.x__read_json__mutmut_7",
            "survived",
        ),
    ]

    rows = parse_registry(registry)
    excused, invalid = excusable_survivors(results, rows, repo_root=tmp_path)

    assert len(rows) == 1
    assert rows[0].approved is False
    assert rows[0].mutants == frozenset({("_read_json", 7)})
    # The row excuses nothing, and it is not a stale binding either: its hash
    # is only checked once a review has approved it.
    assert excused == set()
    assert invalid == []
    # It fails the slice through the survivor it would have excused, and it is
    # still reported so the registry's pending state is visible.
    assert pending_rows(rows) == [
        "src/mcp_broker/break_glass.py: 1 carve-out row(s) are pending independent "
        "review and excuse nothing"
    ]


def test_pending_rows_ignores_non_equivalence_rows(tmp_path: Path) -> None:
    """Whole-file tool-incompatible rows are not survivor carve-outs and are
    never flagged as pending equivalence rows."""
    digest = _write_source(tmp_path, "src/mcp_broker/config_keys.py", "X = 1\n")
    registry = tmp_path / "carveouts.md"
    _write_text(
        registry,
        "| file | line range | reason class | tool signature | explanation | advisor sign-off |\n"
        "|---|---|---|---|---|---|\n"
        f"| `src/mcp_broker/config_keys.py` | whole file "
        f"| tool-incompatible, module-scope constants with no callable "
        f"| mutmut 3.7.0; SHA-256 `{digest}` | no callables "
        "| Approved 2026-11-28 by independent mutation review |\n",
    )

    rows = parse_registry(registry)

    assert len(rows) == 1
    assert rows[0].is_equivalence is False
    assert rows[0].problem == ""
    assert pending_rows(rows) == []


def test_an_unsigned_row_excuses_nothing_and_is_pending(tmp_path: Path):
    """A blank sign-off column is not a signature.

    Reading the last non-empty cell made the explanation text stand in for the
    signature, so every unsigned row was approved by its own prose.
    """
    digest = _write_source(tmp_path, "src/mcp_broker/break_glass.py", "x = 1\n")
    registry = tmp_path / "carveouts.md"
    _write_text(
        registry,
        REGISTRY_HEADER
        + _row(
            "src/mcp_broker/break_glass.py",
            f"`_read_json`, `_read_json__mutmut_7` | equivalent | mutmut 3.7.0; "
            f"SHA-256 `{digest}` |   ",
        ),
    )
    results = [
        (
            "src/mcp_broker/break_glass.py",
            "src.mcp_broker.break_glass.x__read_json__mutmut_7",
            "survived",
        ),
    ]

    rows = parse_registry(registry)
    excused, invalid = excusable_survivors(results, rows, repo_root=tmp_path)

    assert len(rows) == 1
    assert rows[0].approved is False
    assert excused == set()
    assert invalid == []
    assert len(pending_rows(rows)) == 1


def test_a_withdrawn_row_is_not_approved(tmp_path: Path):
    digest = _write_source(tmp_path, "src/mcp_broker/break_glass.py", "x = 1\n")
    registry = tmp_path / "carveouts.md"
    _write_text(
        registry,
        REGISTRY_HEADER
        + _row(
            "src/mcp_broker/break_glass.py",
            f"`_read_json`, `_read_json__mutmut_7` | equivalent | mutmut 3.7.0; "
            f"SHA-256 `{digest}` | WITHDRAWN: the premise no longer holds",
        ),
    )
    results = [
        (
            "src/mcp_broker/break_glass.py",
            "src.mcp_broker.break_glass.x__read_json__mutmut_7",
            "survived",
        ),
    ]

    rows = parse_registry(registry)
    excused, _invalid = excusable_survivors(results, rows, repo_root=tmp_path)

    assert rows[0].approved is False
    assert excused == set()


def test_an_id_named_only_in_the_explanation_excuses_nothing(tmp_path: Path):
    """An id mentioned in prose may be one the prose says is NOT excused."""
    digest = _write_source(tmp_path, "src/mcp_broker/break_glass.py", "x = 1\n")
    registry = tmp_path / "carveouts.md"
    _write_text(
        registry,
        "| file | line range | reason class | tool signature | explanation | "
        "advisor sign-off |\n|---|---|---|---|---|---|\n"
        f"| `src/mcp_broker/break_glass.py` | `_read_json` | equivalent | "
        f"mutmut 3.7.0; SHA-256 `{digest}` | "
        f"`_read_json__mutmut_7` is NOT excused: the suite kills it | Signed off by Navin B. Agrawal, 2026-11-25 |\n",
    )
    results = [
        (
            "src/mcp_broker/break_glass.py",
            "src.mcp_broker.break_glass.x__read_json__mutmut_7",
            "survived",
        ),
    ]

    rows = parse_registry(registry)
    excused, invalid = excusable_survivors(results, rows, repo_root=tmp_path)

    assert rows[0].approved is True
    assert rows[0].mutants == frozenset()
    assert excused == set()
    assert invalid == []


def test_a_mutant_id_qualified_by_its_module_matches_the_registry_row(tmp_path: Path):
    """The registry names a mutant by callable and ordinal; the report qualifies it."""
    digest = _write_source(tmp_path, "src/mcp_broker/client_relay.py", "x = 1\n")
    registry = tmp_path / "carveouts.md"
    _write_text(
        registry,
        REGISTRY_HEADER
        + _row(
            "src/mcp_broker/client_relay.py",
            f"`_read_frame`, `_read_frame__mutmut_11` | equivalent | mutmut 3.7.0; "
            f"SHA-256 `{digest}` | Approved by Navin B. Agrawal, 2026-11-25",
        ),
    )
    results = [
        (
            "src/mcp_broker/client_relay.py",
            "mcp_broker.client_relay.x__read_frame__mutmut_11",
            "survived",
        ),
        (
            "src/mcp_broker/client_relay.py",
            "mcp_broker.client_relay.x__read_frame__mutmut_19",
            "survived",
        ),
    ]

    excused, invalid = excusable_survivors(
        results, parse_registry(registry), repo_root=tmp_path
    )

    assert excused == {"mcp_broker.client_relay.x__read_frame__mutmut_11"}
    assert invalid == []


def test_parse_registry_returns_nothing_when_the_registry_is_absent(tmp_path: Path):
    """A missing registry excuses nothing, and says so by returning nothing.

    Raising here would surface as a mutation-gate failure, which reads as
    mutants misbehaving rather than as a registry that is not there. Excusing
    nothing is the same answer either way, and the gate reports it as such.
    """
    assert parse_registry(tmp_path / "absent.md") == []


def test_parse_registry_reports_rows_when_table_header_is_missing(tmp_path: Path):
    """A source row with no table header is reported rather than silently dropped."""
    registry = tmp_path / "carveouts.md"
    _write_text(
        registry,
        "# Mutation carve-outs\n\n"
        "Prose line with no header.\n"
        + _row(
            "src/mcp_broker/break_glass.py",
            f"`_read_json` | equivalent | mutmut 3.7.0; SHA-256 `{'a' * 64}` "
            "| Signed off by Navin B. Agrawal, 2026-11-25",
        ),
    )

    rows = parse_registry(registry)

    assert rows == [
        Carveout(
            source_path="src/mcp_broker/break_glass.py",
            sha256="",
            reason_class="",
            callables=frozenset(),
            mutants=frozenset(),
            approved=False,
            problem="the table's header row was not found, so its columns cannot be read",
        )
    ]


def test_parse_registry_reports_a_truncated_row_as_unusable(tmp_path: Path):
    """A row too short to carry a reason class and a sign-off cannot be applied.

    Reading whatever cells happen to be present would let a half-written row
    contribute a callable set with no recorded judgment behind it. It must not
    vanish either: a registry that is malformed would then read as an empty one.
    """
    registry = tmp_path / "carveouts.md"
    _write_text(
        registry,
        REGISTRY_HEADER + "| `src/mcp_broker/break_glass.py` | `_read_json` only |\n",
    )

    rows = parse_registry(registry)

    assert rows == [
        Carveout(
            source_path="src/mcp_broker/break_glass.py",
            sha256="",
            reason_class="",
            callables=frozenset(),
            mutants=frozenset(),
            approved=False,
            problem="its 2 cells do not match the table's 5, so its sign-off cannot be read",
        )
    ]
    excused, invalid = excusable_survivors([], rows, repo_root=tmp_path)
    assert excused == set()
    assert len(invalid) == 1 and "unusable" in invalid[0]
    assert pending_rows(rows) == []


def test_parse_registry_reports_a_source_row_without_a_sha256(tmp_path: Path):
    """An unbound row cannot be verified, so it must not be able to excuse.

    The digest is what ties a judgment to the code it was made about. Without
    it the row would inherit an old verdict onto source that may have moved, so
    it is reported rather than silently skipped.
    """
    registry = tmp_path / "carveouts.md"
    _write_text(
        registry,
        REGISTRY_HEADER
        + _row(
            "src/mcp_broker/break_glass.py",
            "`_read_json` | equivalent | no digest recorded here | Signed off by Navin B. Agrawal, 2026-11-25",
        ),
    )

    rows = parse_registry(registry)

    assert rows == [
        Carveout(
            source_path="src/mcp_broker/break_glass.py",
            sha256="",
            reason_class="equivalent",
            callables=frozenset(),
            mutants=frozenset(),
            approved=False,
            problem="it records no 64-character SHA-256, so it cannot be bound",
        )
    ]
    assert pending_rows(rows) == []


def test_parse_registry_reports_missing_signature_column_in_narrow_table(tmp_path: Path):
    """A table with only three columns has no signature cell to carry a digest."""
    registry = tmp_path / "carveouts.md"
    _write_text(
        registry,
        "| file | line range | reason class |\n"
        "|---|---|---|\n"
        "| `src/mcp_broker/break_glass.py` | `_read_json` | equivalent |\n",
    )

    rows = parse_registry(registry)

    assert rows == [
        Carveout(
            source_path="src/mcp_broker/break_glass.py",
            sha256="",
            reason_class="equivalent",
            callables=frozenset(),
            mutants=frozenset(),
            approved=False,
            problem="it records no 64-character SHA-256, so it cannot be bound",
        )
    ]


def test_an_escaped_pipe_stays_inside_its_cell(tmp_path: Path):
    """A `\\|` in an explanation must not add a column or move the signature.

    Splitting on every pipe let `str \\| None` turn a row missing its sign-off
    into a full-width row whose explanation tail was read as the signature.
    """
    digest = _write_source(tmp_path, "src/mcp_broker/break_glass.py", "x = 1\n")
    registry = tmp_path / "carveouts.md"
    _write_text(
        registry,
        REGISTRY_HEADER
        + _row(
            "src/mcp_broker/break_glass.py",
            f"`_read_json`, `_read_json__mutmut_7` | equivalent | mutmut 3.7.0; "
            f"SHA-256 `{digest}`; an annotation `str \\| None` in the prose | Signed off by Navin B. Agrawal, 2026-11-25",
        )
        + _row(
            "src/mcp_broker/break_glass.py",
            f"`_read_json` | equivalent | mutmut 3.7.0; "
            f"SHA-256 `{digest}`; an annotation `str \\| None` and no signature |   ",
        ).rstrip("\n"),
    )

    rows = parse_registry(registry)

    assert len(rows) == 2
    assert rows[0].approved is True
    assert rows[0].mutants == frozenset({("_read_json", 7)})
    assert rows[1].problem == ""
    assert rows[1].approved is False
    assert pending_rows(rows) == [
        "src/mcp_broker/break_glass.py: 1 carve-out row(s) are pending independent "
        "review and excuse nothing"
    ]


def test_a_rejection_is_not_a_signature(tmp_path: Path):
    """A marker inside a negating sentence approves nothing.

    'Not signed off', 'PENDING: to be signed off', 'WITHDRAWN: no longer signed
    off' and 'Approved? No, rejected' each contain or open with an approval
    phrase, and each was measured as an approval by a substring rule. The rest
    open with an approval and then take it back.
    """
    digest = _write_source(tmp_path, "src/mcp_broker/break_glass.py", "x = 1\n")
    for signoff in (
        "Rejected by reviewer: premise false",
        "VOID",
        "TBD",
        "Not approved",
        "Not signed off",
        "PENDING: to be signed off by an independent reviewer",
        "WITHDRAWN: no longer signed off",
        "Approved? No, rejected",
        "Approved, later revoked",
        "Signed off; superseded by row 4",
        "Approved by nobody",
        "approved: never",
        "Approved? Declined",
        "Approved -- unapproved after drift",
        # A name does not rescue a cell that goes on to take the approval back,
        # and a placeholder in the name slot signs nothing.
        "Approved by Navin, later revoked",
        "Signed off by Navin; superseded by row 4",
        "Approved by Navin, retracted 2026-11-25",
        "Approved by Navin, declined after drift",
        "Approved by Navin, 2026-11-25, retracted 2026-11-26",
        "Approved by ???",
        "Approved by -",
        "Approved by Navin on 2026-11-25",
        "Approved by Navin, 2026-13-45",
        # No comma and no date: the name slot does not run on into prose.
        "Approved by Navin later revoked",
        "Approved by Navin revoked",
        "Signed off by Navin then retracted",
        "Approved by Navin superseded by row four",
        "Approved by Navin - revoked",
        "Approved by Navin -- unapproved after drift",
        "Approved by Navin retired, 2026-11-25",
        "Approved by Navin, 2026-11-25 retired",
        "Approved by Navin, 2026-11-25, superseded",
        # The date is what ends the cell, so a cell without one is unsigned.
        "Approved by Navin Agrawal",
        # Five name words is more than a name.
        "Approved by One Two Three Four Five, 2026-11-25",
        # A revocation or placeholder written in title or upper case is still
        # one: the negating words match in any case.
        "Approved by Navin Revoked, 2026-11-25",
        "Approved by Navin Later Revoked, 2026-11-25",
        "Approved by Navin Retracted Superseded Declined, 2026-11-25",
        "Approved by REVOKED, 2026-11-25",
        "Approved by Unapproved, 2026-11-25",
        "Approved by None, 2026-11-25",
        "Approved by Never, 2026-11-25",
        "Approved by Unknown, 2026-11-25",
        "Approved by TBA, 2026-11-25",
        "Approved by N.A., 2026-11-25",
        # A name word carries at least two letters: an initial and a dash is a
        # placeholder, not a signer.
        "Approved by N-, 2026-11-25",
        "Approved by X'.-, 2026-11-25",
        # A dated cell whose date is not a date signs nothing.
        "Approved by Navin, 2026-02-31",
        "Approved by Navin, 0000-01-01",
        "Approved by Navin, 2026-11-25, 2026-11-26",
        # The words without the shape name nobody, so they are not a signature.
        "signed off",
        "Approved",
    ):
        registry = tmp_path / "carveouts.md"
        _write_text(
            registry,
            REGISTRY_HEADER
            + _row(
                "src/mcp_broker/break_glass.py",
                f"`_read_json`, `_read_json__mutmut_7` | equivalent | mutmut 3.7.0; "
                f"SHA-256 `{digest}` | {signoff}",
            ),
        )

        rows = parse_registry(registry)

        assert rows[0].approved is False, signoff
        assert len(pending_rows(rows)) == 1, signoff
        excused, _invalid = excusable_survivors(
            [
                (
                    "src/mcp_broker/break_glass.py",
                    "src.mcp_broker.break_glass.x__read_json__mutmut_7",
                    "survived",
                )
            ],
            rows,
            repo_root=tmp_path,
        )
        assert excused == set(), signoff


def test_only_a_registered_reviewer_signs(tmp_path: Path) -> None:
    """A name slot that took any capitalized words signed anything.

    ``Approved by TODO``, ``Approved by N. A.`` and ``Approved by Navin
    Rescinded`` each excused a survivor. The slot now holds the name of a person
    registered in ``SIGNERS``, so a reviewer joins under review rather than by
    writing a row. A fixture name is not registered: signing with one signs
    nothing, so a row any author could approve with it cannot excuse a survivor.
    """
    digest = _write_source(tmp_path, "src/mcp_broker/break_glass.py", "x = 1\n")
    registry = tmp_path / "carveouts.md"
    _write_text(
        registry,
        REGISTRY_HEADER
        + _row(
            "src/mcp_broker/break_glass.py",
            f"`_read_json`, `_read_json__mutmut_7` | equivalent "
            f"| mutmut 3.7.0; SHA-256 `{digest}` "
            "| Signed off by Navin B. Agrawal, 2026-11-25",
        ),
    )
    [row] = [
        carved
        for carved in parse_registry(registry)
        if carved.source_path == "src/mcp_broker/break_glass.py"
    ]
    assert row.approved is True, row
    for signoff in (
        "Signed off by Ada Reviewer, 2026-11-25",
        "Approved by J. Smith, 2026-11-25",
        "Approved by Ana-Maria O'Neill, 2026-11-25",
        "Approved by TODO, 2026-11-25",
        "Approved by N. A., 2026-11-25",
        "Approved by Navin Rescinded, 2026-11-25",
        "Approved by Navin B. Agrawal Jr, 2026-11-25",
        "Approved by navin b. agrawal, 2026-11-25",
    ):
        assert _is_approved(signoff) is False, signoff


def test_a_survivor_the_engine_did_not_name_is_never_excused(tmp_path: Path):
    """A result line with no mutant ordinal has no callable to attribute.

    Only a name the engine mangled identifies which callable a survivor came
    from. Anything else cannot be matched against a row's callables, and
    guessing at one would excuse a result the registry never judged.
    """
    digest = _write_source(tmp_path, "src/mcp_broker/break_glass.py", "x = 1\n")
    rows = [
        Carveout(
            source_path="src/mcp_broker/break_glass.py",
            sha256=digest,
            reason_class="equivalent",
            callables=frozenset({"_read_json"}),
            mutants=frozenset({("_read_json", 7)}),
            approved=True,
        )
    ]
    results = [("src/mcp_broker/break_glass.py", "not-a-mutant-name", "survived")]

    excused, invalid = excusable_survivors(results, rows, repo_root=tmp_path)

    assert excused == set()
    assert invalid == []


def test_the_real_registry_parses_and_binds_to_real_files():
    """Historical and pending evidence must not excuse current mutants."""
    from mcp_broker.mutation_scope import load_whole_file_carveouts

    root = Path(__file__).resolve().parents[2]
    registry = root / "docs" / "mutation-carveouts.md"
    text = registry.read_bytes().decode()
    assert "> | `src/mcp_broker/daemon.py` |" in text
    rows = parse_registry(registry)
    # Two active rows: the modules the engine cannot mutate at all. Neither
    # excuses a survivor (neither is an equivalence claim), neither is flagged
    # as pending, and each leaves the expected set only while its digest holds.
    modules = ["src/mcp_broker/config_keys.py", "src/mcp_broker/upstream_protocols.py"]
    assert [row.source_path for row in rows] == modules
    assert [row.is_equivalence for row in rows] == [False, False]
    assert [row.problem for row in rows] == ["", ""]
    assert pending_rows(rows) == []
    assert excusable_survivors([], rows, repo_root=root) == (set(), [])
    whole_files = {Path(module) for module in modules}
    assert load_whole_file_carveouts(registry, repo_root=root) == whole_files
    # The planner reads scope.exclude, so a row it does not name still blocks.
    contract = json.loads((root / ".mutation-gate.json").read_bytes().decode())
    assert sorted(contract["scope"]["exclude"]) == modules


def test_parse_registry_accepts_a_row_without_a_trailing_pipe(tmp_path: Path):
    """The closing pipe is optional; the sign-off column is not.

    Read by the header's width: a row that stops short of the sign-off column
    is unusable and reported, because otherwise its explanation would be read
    as the signature and the row approved by its own prose.
    """
    registry = tmp_path / "carveouts.md"
    _write_text(
        registry,
        REGISTRY_HEADER
        + "| `src/mcp_broker/sample.py` | `func`: the encoding literal | equivalent "
        + f"| mutmut 3.7.0; SHA-256 `{'a' * 64}` | Signed off by Navin B. Agrawal, 2026-11-25\n"
        + "| `src/mcp_broker/sample.py` | `func`: the literal, no signature | equivalent "
        + f"| mutmut 3.7.0; SHA-256 `{'a' * 64}` |\n",
    )

    rows = parse_registry(registry)

    assert len(rows) == 2
    assert rows[0].source_path == "src/mcp_broker/sample.py"
    assert rows[0].callables == frozenset({"func"})
    assert rows[0].approved is True
    assert "do not match the table's" in rows[1].problem
    assert rows[1].approved is False


def test_parse_registry_keeps_reading_after_a_prose_line(tmp_path: Path):
    """A line that is not a source row is skipped, not a reason to stop."""
    registry = tmp_path / "carveouts.md"
    _write_text(
        registry,
        REGISTRY_HEADER
        + "Prose between the header and the rows.\n"
        + _row(
            "src/mcp_broker/sample.py",
            f"`func` | equivalent | mutmut 3.7.0; SHA-256 `{'a' * 64}` | signed",
        ),
    )

    rows = parse_registry(registry)

    assert [row.source_path for row in rows] == ["src/mcp_broker/sample.py"]


def test_parse_registry_keeps_reading_after_a_row_without_a_sha256(tmp_path: Path):
    """An unbound row is reported; the rows below it are still rows."""
    registry = tmp_path / "carveouts.md"
    _write_text(
        registry,
        REGISTRY_HEADER
        + _row(
            "src/mcp_broker/unbound.py",
            "`func` | equivalent | no digest recorded here | Signed off by Navin B. Agrawal, 2026-11-25",
        )
        + _row(
            "src/mcp_broker/sample.py",
            f"`func` | equivalent | mutmut 3.7.0; SHA-256 `{'a' * 64}` | signed",
        ),
    )

    rows = parse_registry(registry)

    assert [(row.source_path, bool(row.problem)) for row in rows] == [
        ("src/mcp_broker/unbound.py", True),
        ("src/mcp_broker/sample.py", False),
    ]


def test_parse_registry_keeps_reading_after_a_truncated_row(tmp_path: Path):
    """A row too short to carry a reason is reported, not a reason to stop."""
    registry = tmp_path / "carveouts.md"
    _write_text(
        registry,
        REGISTRY_HEADER
        + "| `src/mcp_broker/truncated.py` | only two cells\n"
        + _row(
            "src/mcp_broker/sample.py",
            f"`func` | equivalent | mutmut 3.7.0; SHA-256 `{'a' * 64}` | signed",
        ),
    )

    rows = parse_registry(registry)

    assert [(row.source_path, bool(row.problem)) for row in rows] == [
        ("src/mcp_broker/truncated.py", True),
        ("src/mcp_broker/sample.py", False),
    ]


def test_a_missing_source_does_not_stop_the_other_rows_being_verified(tmp_path: Path):
    """One unusable row is reported; it does not abandon the rows after it."""
    digest = _write_source(tmp_path, "src/mcp_broker/sample.py", "x = 1\n")
    rows = [
        Carveout(
            "src/mcp_broker/absent.py",
            "0" * 64,
            "equivalent",
            frozenset({"func"}),
            frozenset({("func", 1)}),
            True,
        ),
        Carveout(
            "src/mcp_broker/sample.py",
            digest,
            "equivalent",
            frozenset({"func"}),
            frozenset({("func", 1)}),
            True,
        ),
    ]
    results = [
        (
            "src/mcp_broker/sample.py",
            "src.mcp_broker.sample.x_func__mutmut_1",
            "survived",
        )
    ]

    excused, invalid = excusable_survivors(results, rows, repo_root=tmp_path)

    assert excused == {"src.mcp_broker.sample.x_func__mutmut_1"}
    assert len(invalid) == 1
    assert "absent.py" in invalid[0]


def test_a_killed_mutant_does_not_stop_a_later_survivor_being_excused(tmp_path: Path):
    """Killed mutants are not excusable, but they are not the end of the list."""
    digest = _write_source(tmp_path, "src/mcp_broker/sample.py", "x = 1\n")
    rows = [
        Carveout(
            "src/mcp_broker/sample.py",
            digest,
            "equivalent",
            frozenset({"func"}),
            frozenset({("func", 2)}),
            True,
        )
    ]
    results = [
        ("src/mcp_broker/sample.py", "src.mcp_broker.sample.x_func__mutmut_1", "killed"),
        ("src/mcp_broker/sample.py", "src.mcp_broker.sample.x_func__mutmut_2", "survived"),
    ]

    excused, _ = excusable_survivors(results, rows, repo_root=tmp_path)

    assert excused == {"src.mcp_broker.sample.x_func__mutmut_2"}


def test_a_result_for_an_unverified_source_does_not_stop_a_later_one(tmp_path: Path):
    """A source with no verified rows excuses nothing and blocks nothing."""
    digest = _write_source(tmp_path, "src/mcp_broker/sample.py", "x = 1\n")
    rows = [
        Carveout(
            "src/mcp_broker/sample.py",
            digest,
            "equivalent",
            frozenset({"func"}),
            frozenset({("func", 2)}),
            True,
        )
    ]
    results = [
        ("src/mcp_broker/other.py", "src.mcp_broker.other.x_func__mutmut_1", "survived"),
        (
            "src/mcp_broker/sample.py",
            "src.mcp_broker.sample.x_func__mutmut_2",
            "survived",
        ),
    ]

    excused, _ = excusable_survivors(results, rows, repo_root=tmp_path)

    assert excused == {"src.mcp_broker.sample.x_func__mutmut_2"}


def test_a_name_the_engine_did_not_generate_does_not_stop_a_later_survivor(
    tmp_path: Path,
):
    """An unrecognised mutant name is skipped; the next result still counts."""
    digest = _write_source(tmp_path, "src/mcp_broker/sample.py", "x = 1\n")
    rows = [
        Carveout(
            "src/mcp_broker/sample.py",
            digest,
            "equivalent",
            frozenset({"func"}),
            frozenset({("func", 2)}),
            True,
        )
    ]
    results = [
        ("src/mcp_broker/sample.py", "not-a-mutant-name", "survived"),
        (
            "src/mcp_broker/sample.py",
            "src.mcp_broker.sample.x_func__mutmut_2",
            "survived",
        ),
    ]

    excused, _ = excusable_survivors(results, rows, repo_root=tmp_path)

    assert excused == {"src.mcp_broker.sample.x_func__mutmut_2"}


def test_a_stale_row_reports_the_short_current_hash(tmp_path: Path):
    """The problem names a short prefix of the current hash, not a nearby one."""
    digest = _write_source(tmp_path, "src/mcp_broker/sample.py", "x = 1\n")
    rows = [
        Carveout(
            "src/mcp_broker/sample.py",
            "0" * 64,
            "equivalent",
            frozenset({"func"}),
            frozenset({("func", 1)}),
            True,
        )
    ]

    _, invalid = excusable_survivors([], rows, repo_root=tmp_path)

    assert len(invalid) == 1
    assert f"current {digest[:12]};" in invalid[0]
    assert digest[:13] not in invalid[0]


def test_a_date_with_the_shape_of_a_date_is_not_a_date(tmp_path: Path) -> None:
    """Confirm 8: the date slot checked shape only, and ``\\d`` read any digit.

    ``2026-02-31`` and ``0000-01-01`` have a date's shape and are not dates,
    and a year in Arabic-Indic or fullwidth digits passed the ``\\d`` check.
    """
    digest = _write_source(tmp_path, "src/mcp_broker/break_glass.py", "x = 1\n")
    for signoff in (
        "Approved by Navin, 2026-02-31",
        "Approved by Navin, 0000-01-01",
        "Approved by Navin B. Agrawal, 2026-02-31",
        "Approved by Navin B. Agrawal, 0000-01-01",
        "Approved by Navin, \u0662\u0660\u0662\u0666-11-25",
        "Approved by Navin, \uff12\uff10\uff12\uff16-11-25",
    ):
        registry = tmp_path / "carveouts.md"
        _write_text(
            registry,
            REGISTRY_HEADER
            + _row(
                "src/mcp_broker/break_glass.py",
                f"`_read_json` | equivalent | mutmut 3.7.0; SHA-256 `{digest}` | {signoff}",
            ),
        )

        rows = parse_registry(registry)

        assert rows[0].approved is False, signoff

    # A real date in ASCII digits still signs.
    registry = tmp_path / "carveouts.md"
    _write_text(
        registry,
        REGISTRY_HEADER
        + _row(
            "src/mcp_broker/break_glass.py",
            f"`_read_json` | equivalent | mutmut 3.7.0; SHA-256 `{digest}` "
            "| Signed off by Navin B. Agrawal, 2026-02-28",
        ),
    )

    assert parse_registry(registry)[0].approved is True


def test_the_digest_is_read_from_the_signature_cell_only(tmp_path: Path) -> None:
    """Confirm 8: the first digest anywhere in the line was the binding.

    An explanation naming the current hash bound a row whose signature cell
    held none, and a stale digest in an explanation was never reported.
    """
    digest = _write_source(tmp_path, "src/mcp_broker/break_glass.py", "x = 1\n")
    stale = "b" * 64
    registry = tmp_path / "carveouts.md"
    # The explanation names the current digest; the signature cell names none.
    _write_text(
        registry,
        REGISTRY_HEADER
        + _row(
            "src/mcp_broker/break_glass.py",
            f"`_read_json`: bound to SHA-256 `{digest}` | equivalent "
            "| mutmut 3.7.0 | Signed off by Navin B. Agrawal, 2026-11-25",
        ),
    )

    rows = parse_registry(registry)

    assert rows[0].problem == "it records no 64-character SHA-256, so it cannot be bound"

    # The signature cell holds the current digest and the explanation a stale
    # one: the row binds to the signature cell and reports nothing stale.
    _write_text(
        registry,
        REGISTRY_HEADER
        + _row(
            "src/mcp_broker/break_glass.py",
            f"`_read_json`, `_read_json__mutmut_7`; bound then to SHA-256 `{stale}` | equivalent "
            f"| mutmut 3.7.0; SHA-256 `{digest}` "
            "| Signed off by Navin B. Agrawal, 2026-11-25",
        ),
    )

    rows = parse_registry(registry)
    excused, invalid = excusable_survivors(
        [
            (
                "src/mcp_broker/break_glass.py",
                "src.mcp_broker.break_glass.x__read_json__mutmut_7",
                "survived",
            )
        ],
        rows,
        repo_root=tmp_path,
    )

    assert rows[0].sha256 == digest
    assert excused == {"src.mcp_broker.break_glass.x__read_json__mutmut_7"}
    assert invalid == []


def test_a_row_indented_as_gfm_renders_it_is_read(tmp_path: Path) -> None:
    """Confirm 8: a row indented by up to three spaces was dropped silently."""
    digest = _write_source(tmp_path, "src/mcp_broker/break_glass.py", "x = 1\n")
    row = _row(
        "src/mcp_broker/break_glass.py",
        f"`_read_json`, `_read_json__mutmut_7` | equivalent | mutmut 3.7.0; "
        f"SHA-256 `{digest}` | Signed off by Navin B. Agrawal, 2026-11-25",
    )
    for indent in ("   ", " "):
        registry = tmp_path / "carveouts.md"
        _write_text(
            registry,
            "".join(indent + line + "\n" for line in REGISTRY_HEADER.splitlines())
            + indent
            + row,
        )

        rows = parse_registry(registry)

        assert len(rows) == 1, indent
        assert rows[0].approved is True, indent
        assert rows[0].sha256 == digest, indent


def test_an_unreadable_registry_or_source_is_reported_not_raised(tmp_path: Path) -> None:
    """Confirm 8: a directory in either place raised out of the gate."""
    directory = tmp_path / "carveouts.md"
    directory.mkdir()

    rows = parse_registry(directory)

    assert len(rows) == 1
    assert "could not be read (IsADirectoryError)" in rows[0].problem
    assert rows[0].approved is False

    # A source path that is a directory cannot be hashed; the row is reported.
    digest = "a" * 64
    target = tmp_path / "src/mcp_broker/break_glass.py"
    target.mkdir(parents=True)
    registry = tmp_path / "registry.md"
    _write_text(
        registry,
        REGISTRY_HEADER
        + _row(
            "src/mcp_broker/break_glass.py",
            f"`_read_json` | equivalent | mutmut 3.7.0; SHA-256 `{digest}` "
            "| Signed off by Navin B. Agrawal, 2026-11-25",
        ),
    )

    rows = parse_registry(registry)
    excused, invalid = excusable_survivors([], rows, repo_root=tmp_path)

    assert excused == set()
    assert len(invalid) == 1
    assert "could not be read (IsADirectoryError)" in invalid[0]


def test_only_a_bare_equivalence_claim_excuses_a_survivor(tmp_path: Path) -> None:
    """Confirm 8: ``equivalently wrong`` and ``equivalent? disputed`` counted."""
    for reason in (
        "equivalently wrong",
        "equivalent? disputed",
        "not equivalent",
        "equivocal",
        "equivalent: single call",
        "equivalent - same bytes",
        "equivalent (unconfirmed)",
        "equivalent-ish",
        "equivalent_ish",
    ):
        row = Carveout(
            source_path="src/mcp_broker/x.py",
            sha256="a" * 64,
            reason_class=reason,
            callables=frozenset(),
            mutants=frozenset({("_read_json", 7)}),
            approved=True,
        )
        assert row.is_equivalence is False, reason
    for reason in ("equivalent", "Equivalent", "  equivalent  "):
        row = Carveout(
            source_path="src/mcp_broker/x.py",
            sha256="a" * 64,
            reason_class=reason,
            callables=frozenset(),
            mutants=frozenset({("_read_json", 7)}),
            approved=True,
        )
        assert row.is_equivalence is True, reason

    # End to end, a disputed claim excuses nothing.
    digest = _write_source(tmp_path, "src/mcp_broker/break_glass.py", "x = 1\n")
    registry = tmp_path / "carveouts.md"
    _write_text(
        registry,
        REGISTRY_HEADER
        + _row(
            "src/mcp_broker/break_glass.py",
            f"`_read_json`, `_read_json__mutmut_7` | equivalently wrong "
            f"| mutmut 3.7.0; SHA-256 `{digest}` "
            "| Signed off by Navin B. Agrawal, 2026-11-25",
        ),
    )

    rows = parse_registry(registry)
    excused, _invalid = excusable_survivors(
        [
            (
                "src/mcp_broker/break_glass.py",
                "src.mcp_broker.break_glass.x__read_json__mutmut_7",
                "survived",
            )
        ],
        rows,
        repo_root=tmp_path,
    )

    assert rows[0].approved is True
    assert excused == set()


def test_a_fenced_row_is_not_read(tmp_path: Path) -> None:
    """A row copied into a fenced example still looks like a row to a line
    matcher, and once excused its survivor though the page shows no such row."""
    digest = "a" * 64
    live = _row(
        "src/mcp_broker/break_glass.py",
        f"`_read_json` | equivalent | mutmut 3.7.0; SHA-256 `{digest}` "
        "| Signed off by Navin B. Agrawal, 2026-11-25",
    )
    registry = tmp_path / "carveouts.md"
    _write_text(
        registry,
        REGISTRY_HEADER + "```\n" + live + "```\n" + "~~~\n" + live + "~~~\n",
    )

    assert parse_registry(registry) == []


def test_a_document_holding_raw_html_or_a_comment_is_refused(tmp_path: Path) -> None:
    """The renderer decides what raw HTML and comments hide, and a reader that
    modelled some of it was wrong in a new way each round.

    Each miss let a row the page shows as raw HTML excuse a survivor, so a
    document holding any of these is refused whole and reported. A `<` inside a
    cell is text, so the row beside it still reads.
    """
    digest = "a" * 64
    live = _row(
        "src/mcp_broker/break_glass.py",
        f"`_read_json` | equivalent | mutmut 3.7.0; SHA-256 `{digest}` "
        "| Signed off by Navin B. Agrawal, 2026-11-25",
    )
    registry = tmp_path / "carveouts.md"

    for shape in (
        "<details>\n" + REGISTRY_HEADER + live,
        "<pre>\n" + REGISTRY_HEADER + live,
        "<div/> folded\n" + REGISTRY_HEADER + live,
        "<?php\n" + REGISTRY_HEADER + live,
        "<!DOCTYPE html>\n" + REGISTRY_HEADER + live,
        "<![CDATA[\n" + REGISTRY_HEADER + live,
        '<span title="a>b">\n' + REGISTRY_HEADER + live,
        "  <custom-tag>\n" + REGISTRY_HEADER + live,
        "<!-- withdrawn -->\n" + REGISTRY_HEADER + live,
        "Prose <!-- checked -->\n" + REGISTRY_HEADER + live,
        "1. Rows\n\n    ```\n" + live + "    ```\n" + REGISTRY_HEADER + live,
        "- <details>\n" + REGISTRY_HEADER + live,
        "* <pre>\n" + REGISTRY_HEADER + live,
        "> <div>\n" + REGISTRY_HEADER + live,
        "- ```\n" + live + "- ```\n" + REGISTRY_HEADER + live,
        "1. ```\n" + live + "1. ```\n" + REGISTRY_HEADER + live,
        # Confirm 15: the renderer's spacechar set is wider than space and tab.
        "<details\f>\n" + REGISTRY_HEADER + live,
        "<custom-tag\f>\n" + REGISTRY_HEADER + live,
        "<pre\v>\n" + REGISTRY_HEADER + live,
        "- <details\f>\n" + REGISTRY_HEADER + live,
        # Confirm 15: a tab expands into a list item and opens a block there.
        "- note\n\n\t<details>\n" + REGISTRY_HEADER + live,
        "- note\n\n \t<div>\n" + REGISTRY_HEADER + live,
        "- note\n\n\t```\n" + live + "\t```\n" + REGISTRY_HEADER + live,
        # Confirm 15: a list item's fence ends with its container, so a closer at
        # the margin opens a new fence over the table.
        "- note\n\n  ```\n  x\n```\n" + REGISTRY_HEADER + live,
        # Confirm 19: a GitHub footnote definition is a container too.
        "[^1]: a note\n" + REGISTRY_HEADER + live,
        "Prose\n\n   [^note]: folded\n" + REGISTRY_HEADER + live,
    ):
        _write_text(registry, shape)
        rows = parse_registry(registry)
        assert len(rows) == 1, shape
        assert "cannot be read" in rows[0].problem, shape
        assert rows[0].approved is False, shape
        excused, invalid = excusable_survivors(
            [
                (
                    "src/mcp_broker/break_glass.py",
                    "src.mcp_broker.break_glass.x__read_json__mutmut_7",
                    "survived",
                )
            ],
            rows,
            repo_root=tmp_path,
        )
        assert excused == set(), shape
        assert len(invalid) == 1, shape

    # A `<` inside a cell is text, and the row still reads.
    _write_text(
        registry,
        REGISTRY_HEADER + live.replace("mutmut 3.7.0", "mutmut 3.7.0 <b>pinned</b>"),
    )
    rows = parse_registry(registry)
    assert len(rows) == 1
    assert rows[0].problem == ""

    # An autolink, a `<=`, a backtick span with a backtick in its info string,
    # and a tag whose name ends at a NBSP start no block the renderer applies.
    for prose in (
        "Upstream notes:\n<https://github.com/boxed/mutmut/issues/1>",
        "A row may excuse\n<= 3 survivors.",
        "``` code ``` here",
        "- ``` code ``` here",
        "\u0661. <div> text",
        "<x\u00a0note>",
    ):
        _write_text(registry, prose + "\n\n" + REGISTRY_HEADER + live)
        rows = parse_registry(registry)
        assert len(rows) == 1, prose
        assert rows[0].problem == "", prose


def test_is_delimiter_row_rejects_deep_indent_tabs_and_empty_whitespace() -> None:
    assert _is_delimiter_row("    ---") is False
    assert _is_delimiter_row("\t---") is False
    assert _is_delimiter_row("\v\f") is False


def test_a_table_that_lazy_continuation_folds_into_a_paragraph_is_not_read(
    tmp_path: Path,
) -> None:
    """Confirms 16 and 17: a header inside an open container is that paragraph.

    CommonMark makes a line that continues an open paragraph a lazy
    continuation. The renderer still starts a table that interrupts a plain
    paragraph at the margin, but not one inside a list item or block quote, so
    only the container case is reported. A line that is not blank to the
    renderer is not blank to the reader either: only spaces and tabs end the
    paragraph, not a no-break space or a form feed.
    """
    digest = "a" * 64
    live = _row(
        "src/mcp_broker/break_glass.py",
        f"`_read_json` | equivalent | mutmut 3.7.0; SHA-256 `{digest}` "
        "| Signed off by Navin B. Agrawal, 2026-11-25",
    )
    registry = tmp_path / "carveouts.md"
    # The header with nothing above it: the document's own heading and blank
    # line would end the paragraph and let the page render the table.
    bare_header = "\n".join(REGISTRY_HEADER.splitlines()[2:]) + "\n"

    inside_a_container = (
        "- x\n",
        "1. x\n",
        "> x\n",
        "> - x\n",
        ">x\n",
        ">>x\n",
        ">- x\n",
        "   >x\n",
        "- a\n  - b\n",
        "- x\nmore words\n",
        "- item\n\n  para two\n",
        "1. item\n\n   para two\n",
        "- item\n\n  | not a row\n",
        "1. item\n\n   | note\n",
    )
    for lead in inside_a_container:
        _write_text(registry, lead + bare_header + live)
        rows = parse_registry(registry)
        assert len(rows) == 1, lead
        assert rows[0].problem, lead
        assert rows[0].approved is False, lead

    # Only spaces and tabs are blank to the renderer.
    for lead in ("- x\n\u00a0\n", "> x\n\f\n", "- x\n\v\n", "> x\n\u3000\n"):
        _write_text(registry, lead + bare_header + live)
        rows = parse_registry(registry)
        assert len(rows) == 1, lead
        assert rows[0].problem, lead
        assert rows[0].approved is False, lead

    # A pipe table directly above the header takes it as a body row; with a
    # blank line between them the page renders the registry table.
    note_table = "| Note | V |\n|---|---|\n| 1 | x |\n"
    _write_text(registry, note_table + bare_header + live)
    rows = parse_registry(registry)
    assert len(rows) == 1
    assert rows[0].problem
    assert rows[0].approved is False
    _write_text(registry, note_table + "\n" + bare_header + live)
    rows = parse_registry(registry)
    assert len(rows) == 1
    assert rows[0].problem == ""
    assert rows[0].approved is True

    # Confirm 20: the renderer does not require the outer pipes, so a note
    # table written without them above the header hides the row the same way.
    for note_table in (
        "| Note | V |\n--- | ---\n| 1 | x |\n",
        "Note | V\n--- | ---\n1 | x\n",
        "Note | V\n :-- | --:\n",
        "| Note\n--- |\n",
    ):
        _write_text(registry, note_table + bare_header + live)
        rows = parse_registry(registry)
        assert len(rows) == 1, note_table
        assert rows[0].problem, note_table
        assert rows[0].approved is False, note_table

    # Confirm 21: a one-column delimiter row whose cell carries an alignment
    # colon delimits a table with no pipe in it at all.
    for note_table in (
        "Prose\n:---\n",
        "Note\n:---\n",
        "| Note |\n:---\n",
        "| Note |\n:--:\n",
        "| Note |\n---:\n",
        "Note\n---:\n",
        "|Note|\n:-\n",
    ):
        _write_text(registry, note_table + bare_header + live)
        rows = parse_registry(registry)
        assert len(rows) == 1, note_table
        assert rows[0].problem, note_table
        assert rows[0].approved is False, note_table

    # Confirm 22: only a bare run of hyphens with nothing but trailing spaces
    # or tabs is a setext underline. A vertical tab or form feed beside the
    # hyphens is a character the scanner accepts in a cell, so the line is a
    # one-cell delimiter row and the page shows the header as its body row.
    # The run's first line has no header above it, so it is paragraph text and
    # the table below it renders; that control is in the reads below.
    for note_table in (
        "Note\n-\v\n",
        "| Note |\n-\f\n",
        "Note\n---\v\n",
        "Intro\n\v-\n",
    ):
        _write_text(registry, note_table + bare_header + live)
        rows = parse_registry(registry)
        assert len(rows) == 1, note_table
        assert rows[0].problem, note_table
        assert rows[0].approved is False, note_table

    # A list or quote below the table starts a block of its own and leaves the
    # table above it rendered, so the row reads.
    for tail in ("- after\n", "> after\n", "1. after\n"):
        _write_text(registry, "Intro\n" + bare_header + live + tail)
        rows = parse_registry(registry)
        assert len(rows) == 1, tail
        assert rows[0].problem == "", tail
        assert rows[0].approved is True, tail

    # A bare run of hyphens is a setext underline, so the page shows a heading
    # and the registry table below it renders.
    _write_text(registry, "| Note |\n---\n" + bare_header + live)
    rows = parse_registry(registry)
    assert len(rows) == 1
    assert rows[0].problem == ""
    assert rows[0].approved is True

    # A table may interrupt a paragraph at the margin, and a blank line ends
    # it, so these read. A bare `---` is a setext underline, not a delimiter
    # row, and the heading it makes ends the paragraph too.
    for lead in (
        "- x\n\n",
        "> x\n\n",
        "Prose line\n\n",
        "Prose line\n",
        "# Title\n",
        "Prose\n---\n",
        "\v-\n",
        "\f---\n",
        "- x\n \n",
        "- item\n\n  para two\n\n",
    ):
        _write_text(registry, lead + bare_header + live)
        rows = parse_registry(registry)
        assert len(rows) == 1, lead
        assert rows[0].problem == "", lead
        assert rows[0].approved is True, lead


def test_whitespace_the_table_scanner_rejects_is_not_trimmed_away(
    tmp_path: Path,
) -> None:
    """Confirm 17: str.strip() erased Unicode space the renderer keeps.

    The scanner accepts only space, tab, vertical tab and form feed around a
    cell, and text after the header's last pipe is another cell. A no-break
    space or an em space in the header or delimiter makes the pair a paragraph.
    """
    digest = "a" * 64
    live = _row(
        "src/mcp_broker/break_glass.py",
        f"`_read_json` | equivalent | mutmut 3.7.0; SHA-256 `{digest}` "
        "| Signed off by Navin B. Agrawal, 2026-11-25",
    )
    registry = tmp_path / "carveouts.md"
    header = REGISTRY_HEADER.splitlines()[2]
    delimiter = REGISTRY_HEADER.splitlines()[3]

    shapes = (
        header + "\n" + delimiter.replace("|---", "|\u00a0---", 1) + "\n",
        header + "\n" + delimiter.replace("|---", "|\u2003---", 1) + "\n",
        header + "\u00a0\n" + delimiter + "\n",
        header + "\u0085\n" + delimiter + "\n",
        header + "\n" + delimiter + "\u3000\n",
    )
    for shape in shapes:
        _write_text(registry, shape + live)
        rows = parse_registry(registry)
        assert len(rows) == 1, repr(shape[-12:])
        assert rows[0].problem, repr(shape[-12:])
        assert rows[0].approved is False, repr(shape[-12:])

    # Form feed and vertical tab are in the scanner's set, so this still reads.
    _write_text(
        registry,
        header + "\n" + delimiter.replace("|---", "|\f---\v", 1) + "\n" + live,
    )
    rows = parse_registry(registry)
    assert len(rows) == 1
    assert rows[0].problem == ""
    assert rows[0].approved is True

    # A no-break space inside a header cell's text is cell text, not a
    # separator, and the scanner keeps it, so the table still renders.
    _write_text(
        registry,
        header.replace("Reason class", "Reason\u00a0class") + "\n" + delimiter + "\n" + live,
    )
    rows = parse_registry(registry)
    assert len(rows) == 1
    assert rows[0].problem == ""
    assert rows[0].approved is True


def test_a_byte_order_mark_does_not_hide_the_first_line(tmp_path: Path) -> None:
    """Confirm 16: the renderer drops a leading BOM; the reader kept it.

    With the mark on line 1, every anchored rule missed it, so a fenced or
    raw-HTML first line left the row excusable while the page hid it.
    """
    digest = "a" * 64
    live = _row(
        "src/mcp_broker/break_glass.py",
        f"`_read_json` | equivalent | mutmut 3.7.0; SHA-256 `{digest}` "
        "| Signed off by Navin B. Agrawal, 2026-11-25",
    )
    registry = tmp_path / "carveouts.md"
    mark = b"\xef\xbb\xbf"

    # A fence behind the mark hides the row, so the page renders no row.
    registry.write_bytes(
        mark + b"```\n" + live.encode() + b"```\n" + REGISTRY_HEADER.encode()
    )
    assert parse_registry(registry) == []

    refused = (
        mark + b"<div>\n" + REGISTRY_HEADER.encode() + live.encode(),
        mark + b"- <details>\n" + REGISTRY_HEADER.encode() + live.encode(),
    )
    for document in refused:
        registry.write_bytes(document)
        rows = parse_registry(registry)
        assert len(rows) == 1, document[:20]
        assert "cannot be read" in rows[0].problem, document[:20]
        assert rows[0].approved is False, document[:20]

    # A mark directly before the header is dropped too, so the row still reads.
    registry.write_bytes(mark + (REGISTRY_HEADER + live).encode())
    rows = parse_registry(registry)
    assert len(rows) == 1
    assert rows[0].problem == ""
    assert rows[0].approved is True


def test_a_row_after_a_fenced_example_is_not_the_tables_body(tmp_path: Path) -> None:
    """Confirm 11: deleting a hidden line left the row below it in the body.

    With the fenced lines removed, the visible row after a fence became
    adjacent to the table's last row and was read as its body, so it excused its
    survivor. A fenced line now leaves a boundary, and the row after it is
    reported as a paragraph instead.
    """
    digest = "a" * 64
    live = _row(
        "src/mcp_broker/break_glass.py",
        f"`_read_json` | equivalent | mutmut 3.7.0; SHA-256 `{digest}` "
        "| Signed off by Navin B. Agrawal, 2026-11-25",
    )
    registry = tmp_path / "carveouts.md"

    _write_text(registry, REGISTRY_HEADER + live + "```\nexample\n```\n" + live)
    rows = parse_registry(registry)
    assert len(rows) == 2
    assert rows[0].problem == ""
    assert "not in a table body" in rows[1].problem
    assert rows[1].approved is False


def test_only_the_rows_gfm_renders_are_read(tmp_path: Path) -> None:
    """Confirm 10: a closer with an info string and a four-space closer each
    left a hidden row readable.

    GFM closes a fence only on its own character at up to three spaces of
    indent and with no info string, a comment line refuses the whole document,
    and a row after a blank line is a paragraph because the table ended there.
    """
    digest = "a" * 64
    live = _row(
        "src/mcp_broker/break_glass.py",
        f"`_read_json` | equivalent | mutmut 3.7.0; SHA-256 `{digest}` "
        "| Signed off by Navin B. Agrawal, 2026-11-25",
    )
    registry = tmp_path / "carveouts.md"

    for hidden in (
        "```\n" + live + "```python\n" + live + "```\n",
        "```\n" + live + "    ```\n" + live + "```\n",
        "Prose line " + live,
    ):
        _write_text(registry, REGISTRY_HEADER + hidden)
        assert parse_registry(registry) == [], hidden

    # A blank line ends the table, so the row below it is a paragraph.
    _write_text(registry, REGISTRY_HEADER + live + "\n" + live)
    rows = parse_registry(registry)
    assert len(rows) == 2
    assert rows[0].problem == ""
    assert "not in a table body" in rows[1].problem
    assert rows[1].approved is False


def test_a_registry_path_with_a_null_byte_is_reported(tmp_path: Path) -> None:
    """Confirm 11: a null byte raises ValueError, which ended the gate in a
    traceback instead of reporting the registry unusable."""
    rows = parse_registry(tmp_path / "carve\u0000outs.md")
    assert len(rows) == 1
    assert "could not be read" in rows[0].problem
    assert rows[0].approved is False


@pytest.mark.skipif(os.geteuid() == 0, reason="root is denied nothing by chmod")
def test_a_source_path_that_cannot_be_read_is_reported(tmp_path: Path) -> None:
    """Confirm 9: `exists()` re-raised a stat error where the read did not.

    Python 3.11 to 3.13 re-raise any stat error but a missing file, so a
    directory the gate cannot search ended it in a traceback. The one read now
    decides both facts: a file behind an unsearchable directory is reported as
    unreadable, and a name too long for the filesystem is reported rather than
    raised on every version. The mode change denies nothing to root, and the
    Linux mutation container runs as root.
    """
    locked = tmp_path / "src" / "locked"
    locked.mkdir(parents=True)
    _write_text(locked / "x.py", "x = 1\n")
    locked.chmod(0o000)
    try:
        row = Carveout(
            source_path="src/locked/x.py",
            sha256="a" * 64,
            reason_class="equivalent",
            callables=frozenset(),
            mutants=frozenset({("_read_json", 7)}),
            approved=True,
        )
        excused, invalid = excusable_survivors(
            [("src/locked/x.py", "src.mcp_broker.x__read_json__mutmut_7", "survived")],
            [row],
            repo_root=tmp_path,
        )
    finally:
        locked.chmod(0o755)

    assert excused == set()
    assert len(invalid) == 1
    assert "could not be read" in invalid[0], invalid

    # A name too long for the filesystem is reported, not raised; the Python
    # version decides which of the two reports it gets.
    long_name = "src/" + "a" * 300 + ".py"
    long_row = Carveout(
        source_path=long_name,
        sha256="a" * 64,
        reason_class="equivalent",
        callables=frozenset(),
        mutants=frozenset({("_read_json", 7)}),
        approved=True,
    )
    excused, invalid = excusable_survivors(
        [(long_name, "src.mcp_broker.x__read_json__mutmut_7", "survived")],
        [long_row],
        repo_root=tmp_path,
    )
    assert excused == set()
    assert len(invalid) == 1
    assert "carve-out" in invalid[0], invalid


def test_a_source_path_with_a_null_byte_is_reported_not_raised(tmp_path: Path) -> None:
    """Confirm 11: the source read catches OSError, but a null byte in the row's
    path raises ValueError and ended the gate in a traceback."""
    digest = "a" * 64
    row = _row(
        "src/mcp_broker/bad\u0000name.py",
        f"`_read_json` | equivalent | mutmut 3.7.0; SHA-256 `{digest}` "
        "| Signed off by Navin B. Agrawal, 2026-11-25",
    )
    registry = tmp_path / "carveouts.md"
    _write_text(registry, REGISTRY_HEADER + row)

    excused, invalid = excusable_survivors(
        [("src/mcp_broker/bad\u0000name.py", "bad.x__read_json__mutmut_7", "survived")],
        parse_registry(registry),
        repo_root=tmp_path,
    )
    assert excused == set()
    assert len(invalid) == 1
    assert "could not be read" in invalid[0]


def test_a_missing_source_file_is_reported(tmp_path: Path) -> None:
    """A row whose source is gone is reported as naming a file that is not there."""
    row = Carveout(
        source_path="src/mcp_broker/gone.py",
        sha256="a" * 64,
        reason_class="equivalent",
        callables=frozenset(),
        mutants=frozenset({("_read_json", 7)}),
        approved=True,
    )

    excused, invalid = excusable_survivors(
        [("src/mcp_broker/gone.py", "src.mcp_broker.gone.x__read_json__mutmut_7", "survived")],
        [row],
        repo_root=tmp_path,
    )

    assert excused == set()
    assert invalid == ["src/mcp_broker/gone.py: carve-out names a file that does not exist"]


def test_parse_registry_handles_two_column_narrow_table_without_crashing(tmp_path: Path) -> None:
    registry = tmp_path / "carveouts.md"
    _write_text(
        registry,
        "| File | Line range |\n"
        "|---|---|\n"
        "| `src/mcp_broker/break_glass.py` | `_read_json__mutmut_7` |\n",
    )

    rows = parse_registry(registry)

    assert rows == [
        Carveout(
            source_path="src/mcp_broker/break_glass.py",
            sha256="",
            reason_class="",
            callables=frozenset(),
            mutants=frozenset(),
            approved=False,
            problem="it records no 64-character SHA-256, so it cannot be bound",
        )
    ]


def test_mutant_key_reads_bare_engine_prefix_and_checks_module_qualifier(tmp_path: Path) -> None:
    assert mutant_key("x_read_frame__mutmut_11") == ("read_frame", 11)
    assert mutant_key("x__read_frame__mutmut_11") == ("_read_frame", 11)
    assert mutant_key("mcp_broker.x_init__mutmut_1", source_path="src/mcp_broker/__init__.py") == ("init", 1)
    assert (
        mutant_key("wrong.module.x_read_frame__mutmut_11", source_path="src/mcp_broker/client_relay.py")
        is None
    )
    assert (
        mutant_key("mcp_broker.client_relay.x_read_frame__mutmut_11", source_path="src/mcp_broker/client_relay.py")
        == ("read_frame", 11)
    )

    digest = _write_source(tmp_path, "src/mcp_broker/client_relay.py", "def read_frame():\n    return 1\n")
    registry = tmp_path / "carveouts.md"
    _write_text(
        registry,
        REGISTRY_HEADER
        + _row(
            "src/mcp_broker/client_relay.py",
            f"`wrong.module.x_read_frame__mutmut_11` | equivalent | mutmut 3.7.0; SHA-256 `{digest}` "
            "| Signed off by Navin B. Agrawal, 2026-11-25",
        ),
    )
    rows = parse_registry(registry)
    assert rows[0].mutants == frozenset()
    excused, invalid = excusable_survivors(
        [("src/mcp_broker/client_relay.py", "mcp_broker.client_relay.x_read_frame__mutmut_11", "survived")],
        rows,
        repo_root=tmp_path,
    )
    assert excused == set()
    assert invalid == []

    approved_row = Carveout(
        source_path="src/mcp_broker/client_relay.py",
        sha256=digest,
        reason_class="equivalent",
        callables=frozenset(),
        mutants=frozenset({("read_frame", 11)}),
        approved=True,
    )
    excused2, invalid2 = excusable_survivors(
        [("src/mcp_broker/client_relay.py", "wrong.module.x_read_frame__mutmut_11", "survived")],
        [approved_row],
        repo_root=tmp_path,
    )
    assert excused2 == set()
    assert invalid2 == []


def test_cells_delimiter_and_block_starts_edge_boundaries() -> None:
    """Exact boundary contracts for cell trimming, delimiter rows, and block starts."""
    # Only GFM whitespace is stripped around cells, never literal characters like X.
    assert _cells("| XalphaX | X |") == ["XalphaX", "X"]

    # Up to three spaces of indent is valid for a delimiter row; four is not.
    assert _is_delimiter_row("   --- | ---") is True
    assert _is_delimiter_row("   :---") is True
    assert _is_delimiter_row("    --- | ---") is False
    # Non-GFM whitespace (NBSP) and literal characters around hyphens are not delimiters.
    assert _is_delimiter_row("\u00a0--- | ---") is False
    assert _is_delimiter_row(":---\u00a0") is False
    assert _is_delimiter_row("X--- | ---") is False
    assert _is_delimiter_row("X:---X") is False
    # Pipe rows with non-delimiter cells and plain prose are not delimiter rows.
    assert _is_delimiter_row("| foo | bar |") is False
    assert _is_delimiter_row("|") is False
    assert _is_delimiter_row("plain prose") is False
    assert _is_delimiter_row("---") is False

    # _block_starts returns exact booleans (never None) and blocks tab-indented runs.
    assert _block_starts([""]) == [True]
    assert _block_starts([""])[0] is True
    tab_starts = _block_starts(["\tpara", "| File | Desc |"])
    assert tab_starts == [True, False]
    assert tab_starts[1] is False
    after_blank = _block_starts(["- item", "", "  indented", "next"])
    assert after_blank == [True, True, True, False]
    assert after_blank[3] is False
    assert _block_starts(["Intro", ":---", "row"]) == [True, True, False]
    assert _block_starts(["\v-", "next"]) == [True, True]

    # A header+delimiter table at EOF with zero body rows is still recognized.
    assert _tables(["| File | Desc |", "|---|---|"]) == [(2, [])]


def test_markup_refusal_reports_exact_line_numbers_and_fence_boundaries(tmp_path: Path) -> None:
    """Refusal checks resume after a closed fence and respect backtick vs tilde info rules."""
    assert _fence_opener("```") == ("`", 3)
    assert _fence_opener("~~~") == ("~", 3)
    # Content lines like XXX inside either fence kind never close the fence prematurely.
    assert markup_the_reader_refuses(["```", "XXX", "<div>", "```"]) is None
    assert markup_the_reader_refuses(["~~~", "XXX", "<div>", "~~~"]) is None

    assert markup_the_reader_refuses(["  ```"]) == (
        "line 1 opens an indented fence, which may sit inside a list item "
        "whose extent the page decides and this reader does not model, so the "
        "registry cannot be read"
    )
    assert markup_the_reader_refuses(["Intro", "[^1]: note"]) == (
        "line 2 defines a footnote, which GitHub renders as a container "
        "whose extent this reader does not model, so the registry cannot be read"
    )
    assert markup_the_reader_refuses(["- ```"]) == (
        "line 1 opens a fence after a list marker or block quote, which "
        "the page renders and this reader does not model, so the registry cannot "
        "be read"
    )
    assert markup_the_reader_refuses(["```", "<div>", "```", "<div>"]) == (
        "line 4 starts with raw HTML, whose block rules the page applies "
        "and this reader does not model, so the registry cannot be read"
    )
    assert markup_the_reader_refuses(["~~~", "<div>", "~~~", "Prose <!-- note -->"]) == (
        "line 4 holds an HTML comment, whose extent the page decides "
        "and this reader does not model, so the registry cannot be read"
    )
    # A four-backtick fence is not closed by three backticks; HTML after the four-backtick closer is refused.
    assert markup_the_reader_refuses(["````", "```", "<div>", "````", "<div>"]) == (
        "line 5 starts with raw HTML, whose block rules the page applies "
        "and this reader does not model, so the registry cannot be read"
    )
    # Backtick fence with backtick in info string is prose, so HTML on line 2 is refused.
    assert markup_the_reader_refuses(["``` code ```", "<div>"]) == (
        "line 2 starts with raw HTML, whose block rules the page applies "
        "and this reader does not model, so the registry cannot be read"
    )
    # Tilde fence may carry a backtick in its info string, so HTML inside it is code.
    assert markup_the_reader_refuses(["~~~ `code`", "<div>", "~~~"]) is None

    registry = tmp_path / "carveouts.md"
    _write_text(registry, "Intro\n\n<div>\n" + REGISTRY_HEADER)
    assert parse_registry(registry) == [
        Carveout(
            source_path=str(registry),
            sha256="",
            reason_class="",
            callables=frozenset(),
            mutants=frozenset(),
            approved=False,
            problem=(
                "line 3 starts with raw HTML, whose block rules the page applies "
                "and this reader does not model, so the registry cannot be read"
            ),
        )
    ]


def test_parse_registry_reads_four_column_table_and_multiple_tables_with_orphan_row(
    tmp_path: Path,
) -> None:
    """Four-column tables bind SHA-256 from column 4, and orphan rows do not halt later tables."""
    digest = "a" * 64
    four_col = tmp_path / "four.md"
    _write_text(
        four_col,
        "| File | Line range | Reason class | Tool signature |\n"
        "|---|---|---|---|\n"
        f"| `src/mcp_broker/sample.py` | `func`, `func__mutmut_1` | equivalent | SHA-256 `{digest}` |\n",
    )
    four_rows = parse_registry(four_col)
    assert four_rows == [
        Carveout(
            source_path="src/mcp_broker/sample.py",
            sha256=digest,
            reason_class="equivalent",
            callables=frozenset({"func"}),
            mutants=frozenset({("func", 1)}),
            approved=False,
            problem="",
        )
    ]

    multi = tmp_path / "multi.md"
    _write_text(
        multi,
        REGISTRY_HEADER
        + _row(
            "src/mcp_broker/first.py",
            f"`f1`, `f1__mutmut_1` | equivalent | SHA-256 `{digest}` | Signed off by Navin B. Agrawal, 2026-11-25",
        )
        + "\n"
        + _row(
            "src/mcp_broker/orphan.py",
            f"`f2` | equivalent | SHA-256 `{digest}` | Signed off by Navin B. Agrawal, 2026-11-25",
        )
        + "\n"
        + REGISTRY_HEADER
        + _row(
            "src/mcp_broker/second.py",
            f"`f3`, `f3__mutmut_3` | equivalent | SHA-256 `{digest}` | Signed off by Navin B. Agrawal, 2026-11-25",
        ),
    )
    multi_rows = parse_registry(multi)
    assert len(multi_rows) == 3
    assert multi_rows[0].source_path == "src/mcp_broker/first.py"
    assert multi_rows[0].problem == ""
    assert multi_rows[1] == Carveout(
        source_path="src/mcp_broker/orphan.py",
        sha256="",
        reason_class="",
        callables=frozenset(),
        mutants=frozenset(),
        approved=False,
        problem="it is not in a table body, so the page does not render it as a row",
    )
    assert multi_rows[2].source_path == "src/mcp_broker/second.py"
    assert multi_rows[2].problem == ""
    assert multi_rows[2].approved is True


def test_excusable_survivors_continues_past_unusable_and_unreadable_entries_and_counts_multiple_pending(
    tmp_path: Path,
) -> None:
    """An unusable row or unreadable source never stops later valid rows from excusing survivors."""
    # Directory sorts before b_ok.py so the OSError branch runs before the valid file.
    (tmp_path / "src/mcp_broker/a_dir.py").mkdir(parents=True)
    digest = _write_source(tmp_path, "src/mcp_broker/b_ok.py", "def ok():\n    return 1\n")

    unusable = Carveout(
        source_path="src/mcp_broker/broken.py",
        sha256="",
        reason_class="",
        callables=frozenset(),
        mutants=frozenset(),
        approved=False,
        problem="broken row",
    )
    dir_row = Carveout(
        source_path="src/mcp_broker/a_dir.py",
        sha256=digest,
        reason_class="equivalent",
        callables=frozenset(),
        mutants=frozenset({("ok", 1)}),
        approved=True,
    )
    ok_row = Carveout(
        source_path="src/mcp_broker/b_ok.py",
        sha256=digest,
        reason_class="equivalent",
        callables=frozenset({"ok"}),
        mutants=frozenset({("ok", 1)}),
        approved=True,
    )
    excused, invalid = excusable_survivors(
        [("src/mcp_broker/b_ok.py", "mcp_broker.b_ok.x_ok__mutmut_1", "survived")],
        [unusable, dir_row, ok_row],
        repo_root=tmp_path,
    )
    assert excused == {"mcp_broker.b_ok.x_ok__mutmut_1"}
    assert len(invalid) == 2
    assert "broken.py: carve-out row is unusable: broken row" in invalid[0]
    assert "a_dir.py: the source file could not be read (IsADirectoryError)" in invalid[1]

    pending_one = Carveout(
        source_path="src/mcp_broker/b_ok.py",
        sha256=digest,
        reason_class="equivalent",
        callables=frozenset(),
        mutants=frozenset({("ok", 1)}),
        approved=False,
    )
    pending_two = Carveout(
        source_path="src/mcp_broker/b_ok.py",
        sha256=digest,
        reason_class="equivalent",
        callables=frozenset(),
        mutants=frozenset({("ok", 2)}),
        approved=False,
    )
    assert pending_rows([pending_one, pending_two]) == [
        "src/mcp_broker/b_ok.py: 2 carve-out row(s) are pending independent review and excuse nothing"
    ]

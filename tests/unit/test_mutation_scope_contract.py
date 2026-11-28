from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
import hashlib
import json
import locale
import re
import subprocess
import time

import pytest

from mcp_broker.mutation_scope import (
    _glob_spellings,
    build_parser,
    changed_paths_from_git,
    check_contract_agreement,
    load_contract_scope_excludes,
    load_whole_file_carveouts,
    load_mutation_roots,
    main,
    select_all_mutation_paths,
    select_changed_mutation_paths,
)


pytestmark = pytest.mark.unit


def test_load_mutation_roots_reads_setup_cfg_source_of_truth(tmp_path: Path) -> None:
    setup_cfg = tmp_path / "setup.cfg"
    setup_cfg.write_text(
        "[mutmut]\n"
        "paths_to_mutate=\n"
        "    src/mcp_broker\n"
        "    scripts\n",
        encoding="utf-8",
    )

    assert load_mutation_roots(setup_cfg) == [
        Path("src/mcp_broker"),
        Path("scripts"),
    ]


def test_load_mutation_roots_rejects_noncanonical_option_case(tmp_path: Path) -> None:
    setup_cfg = tmp_path / "setup.cfg"
    setup_cfg.write_text(
        "[mutmut]\nPATHS_TO_MUTATE=src/mcp_broker\n",
        encoding="utf-8",
    )

    with pytest.raises(
        ValueError,
        match=r"setup\.cfg has no mutmut paths_to_mutate$",
    ):
        load_mutation_roots(setup_cfg)


def _write_source_with_digest(tmp_path: Path, relative: str, content: str = "x = 1\n") -> str:
    """Create the file a row would name, and return the digest cell for its row."""
    path = tmp_path / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return "SHA-256 `%s`" % hashlib.sha256(path.read_bytes()).hexdigest()


def test_load_whole_file_carveouts_reads_only_whole_file_registry_rows(
    tmp_path: Path,
) -> None:
    keys_digest = _write_source_with_digest(tmp_path, "src/mcp_broker/config_keys.py")
    protocols_digest = _write_source_with_digest(tmp_path, "src/mcp_broker/upstream_protocols.py")
    daemon_digest = _write_source_with_digest(tmp_path, "src/mcp_broker/daemon.py")
    registry = tmp_path / "mutation-carveouts.md"
    registry.write_text(
        "| file | line range | reason class | tool signature |\n"
        "|---|---|---|---|\n"
        f"| `src/mcp_broker/config_keys.py` | whole file | tool-incompatible | mutmut 3.7.0; {keys_digest} |\n"
        f"| `src/mcp_broker/upstream_protocols.py` | whole file, lines 1-48 | typing-only | mutmut 3.7.0; {protocols_digest} |\n"
        f"| `src/mcp_broker/daemon.py` | lines 10-20 | tool-incompatible | mutmut 3.7.0; {daemon_digest} |\n"
        f"| `src/mcp_broker/daemon.py` | lines 10-20 | whole file | mutmut 3.7.0; {daemon_digest} |\n",
        encoding="utf-8",
    )

    # A row naming a line range is a narrower claim: reading it as whole file
    # would stop the lines after the range being mutated.
    assert load_whole_file_carveouts(registry, repo_root=tmp_path) == {
        Path("src/mcp_broker/config_keys.py"),
    }


def test_a_whole_file_row_naming_a_path_outside_the_checkout_excludes_nothing(
    tmp_path: Path,
) -> None:
    """An absolute or parent-relative cell is refused as written, before it is read.

    The first three rows point outside the checkout and only the containment
    check refuses them. The last two resolve *inside* it, so containment passes
    and only the lexical guard on the cell itself can refuse them.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "outside.py"
    outside.write_text("OUTSIDE = 1\n", encoding="utf-8")
    digest = hashlib.sha256(outside.read_bytes()).hexdigest()
    package = repo / "src" / "mcp_broker"
    package.mkdir(parents=True)
    (repo / "sub").mkdir()
    inside = package / "carved.py"
    inside.write_text("INSIDE = 1\n", encoding="utf-8")
    inside_digest = hashlib.sha256(inside.read_bytes()).hexdigest()
    registry = repo / "mutation-carveouts.md"
    registry.write_text(
        "| file | line range | reason class | tool signature |\n"
        "|---|---|---|---|\n"
        f"| `{outside.as_posix()}` | whole file | tool-incompatible | mutmut 3.7.0; SHA-256 `{digest}` |\n"
        f"| `../outside.py` | whole file | tool-incompatible | mutmut 3.7.0; SHA-256 `{digest}` |\n"
        f"| `sub/../../outside.py` | whole file | tool-incompatible | mutmut 3.7.0; SHA-256 `{digest}` |\n"
        f"| `{inside.as_posix()}` | whole file | tool-incompatible | mutmut 3.7.0; SHA-256 `{inside_digest}` |\n"
        f"| `sub/../src/mcp_broker/carved.py` | whole file | tool-incompatible | mutmut 3.7.0; SHA-256 `{inside_digest}` |\n",
        encoding="utf-8",
    )

    assert load_whole_file_carveouts(registry, repo_root=repo) == set()


def test_a_whole_file_row_for_a_symlink_leaving_the_checkout_excludes_nothing(
    tmp_path: Path,
) -> None:
    """A link inside the tree is a path outside it once resolved."""
    repo = tmp_path / "repo"
    package = repo / "src" / "mcp_broker"
    package.mkdir(parents=True)
    outside = tmp_path / "outside.py"
    outside.write_text("OUTSIDE = 1\n", encoding="utf-8")
    (package / "link.py").symlink_to(outside)
    digest = hashlib.sha256(outside.read_bytes()).hexdigest()
    registry = repo / "mutation-carveouts.md"
    registry.write_text(
        "| file | line range | reason class | tool signature |\n"
        "|---|---|---|---|\n"
        f"| `src/mcp_broker/link.py` | whole file | tool-incompatible | mutmut 3.7.0; SHA-256 `{digest}` |\n",
        encoding="utf-8",
    )

    assert load_whole_file_carveouts(registry, repo_root=repo) == set()


@pytest.mark.parametrize(
    "pin_line",
    [
        "mutmut==3.8.0  # bumped\n",
        "mutmut == 3.8.0\n",
        "mutmut==3.8.0   \n",
        'mutmut==3.8.0 ; python_version >= "3.10"\n',
        'mutmut==3.8.0;python_version>="3.10"\n',
        'mutmut==3.8.0;(os_name=="posix")\n',
        "mutmut[extra]==3.8.0\n",
        "Mutmut==3.8.0\n",
        "MUTMUT==3.8.0\n",
        "mutmut==3.8.0 --hash=sha256:" + "0" * 64 + "\n",
        "mutmut==3.8.0 --hash sha256:" + "0" * 64 + "\n",
        "mutmut==3.8.0 --config-settings=key=value\n",
        "mutmut==3.8.0 --hash=sha256:a --hash=sha256:b\n",
        "mutmut==3.8.0 \\\n    --hash=sha256:" + "0" * 64 + "\n",
        "mutmut==3.8.\\\n0\n",
        "mutmut===3.8.0\n",
        "mutmut (==3.8.0)\n",
        "mutmut (==V3.8.0)\n",
        "mutmut ( == 3.8.0 )\n",
        "mutmut==v3.8.0\n",
        "mutmut==V3.8.0\n",
        "mutmut==3.8.0+local1\n",
        "mutmut==1!3.8.0\n",
        "mutmut==3.8.0_1\n",
        'mutmut==3.8.0 ; python_version >= "3.10" # pinned\n',
        'mutmut==3.8.0 ; python_version >= "3.10"  # pinned by hand\n',
        "mutmut==3.8.0 \\\n    --hash=sha256:" + "0" * 64 + " \\\n    # via -r requirements.in\n",
        "mutmut==3.8.0 -C key=value\n",
        "mutmut==3.8.0 -Ckey=value\n",
        'mutmut==3.8.0 --config-settings "k=v w"\n',
        'mutmut==3.8.0 --config-settings=k="v w"\n',
        "mutmut==3.8.0 --config-settings 'k=v w'\n",
        "mutmut==3.8.0 --config-settings k=v\\ w\n",
        'mutmut==3.8.0 --config-settings "k=\\"v w\\""\n',
        'mutmut==3.8.0 --config-settings "k=a\\b"\n',
        'mutmut==3.8.0 ; platform_version != "1#2"\n',
        "mutmut==3.8.0\\\n# note\n",
    ],
)
def test_an_engine_pin_in_any_pip_spelling_still_binds_the_row(
    tmp_path: Path, pin_line: str
) -> None:
    """Each spelling is ordinary requirements syntax; reading no pin skips the guard."""
    digest_cell = _write_source_with_digest(tmp_path, "src/mcp_broker/config_keys.py")
    (tmp_path / "requirements.txt").write_text(pin_line, encoding="utf-8")
    registry = tmp_path / "mutation-carveouts.md"
    registry.write_text(
        f"| `src/mcp_broker/config_keys.py` | whole file | tool-incompatible | mutmut 3.7.0; {digest_cell} |\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="engine drift invalidates the row"):
        load_whole_file_carveouts(registry, repo_root=tmp_path)


def test_a_two_part_pin_binds_the_row_as_written(tmp_path: Path) -> None:
    """The version is compared as written, not padded to three parts."""
    digest_cell = _write_source_with_digest(tmp_path, "src/mcp_broker/config_keys.py")
    (tmp_path / "requirements.txt").write_text("mutmut==3.8\n", encoding="utf-8")
    registry = tmp_path / "mutation-carveouts.md"
    registry.write_text(
        f"| `src/mcp_broker/config_keys.py` | whole file | tool-incompatible | mutmut 3.8; {digest_cell} |\n",
        encoding="utf-8",
    )

    assert load_whole_file_carveouts(registry, repo_root=tmp_path) == {
        Path("src/mcp_broker/config_keys.py")
    }


def test_a_requirements_file_that_never_names_mutmut_pins_nothing(tmp_path: Path) -> None:
    """No mutmut line at all is the one case that is not a pin, so no engine guard."""
    digest_cell = _write_source_with_digest(tmp_path, "src/mcp_broker/config_keys.py")
    (tmp_path / "requirements.txt").write_text("requests==2.31.0\n", encoding="utf-8")
    registry = tmp_path / "mutation-carveouts.md"
    registry.write_text(
        f"| `src/mcp_broker/config_keys.py` | whole file | tool-incompatible | mutmut 3.7.0; {digest_cell} |\n",
        encoding="utf-8",
    )

    assert load_whole_file_carveouts(registry, repo_root=tmp_path) == {
        Path("src/mcp_broker/config_keys.py")
    }


@pytest.mark.parametrize("pin_line", ["mutmut>=3.8.0\n", "Mutmut>=3.8.0\n"])
def test_a_mutmut_line_no_pin_can_be_read_from_raises_instead_of_skipping_the_guard(
    tmp_path: Path, pin_line: str
) -> None:
    """Reading an unparseable pin as "no pin" would silently drop the engine guard."""
    digest_cell = _write_source_with_digest(tmp_path, "src/mcp_broker/config_keys.py")
    (tmp_path / "requirements.txt").write_text(pin_line, encoding="utf-8")
    registry = tmp_path / "mutation-carveouts.md"
    registry.write_text(
        f"| `src/mcp_broker/config_keys.py` | whole file | tool-incompatible | mutmut 3.8.0; {digest_cell} |\n",
        encoding="utf-8",
    )
    expected = (
        "requirements.txt names mutmut on a line the pin cannot be read from: %r; "
        "the engine-drift guard would be skipped" % pin_line.strip()
    )

    with pytest.raises(ValueError) as excinfo:
        load_whole_file_carveouts(registry, repo_root=tmp_path)
    assert str(excinfo.value) == expected


def test_two_pinned_versions_raise_instead_of_binding_the_first(tmp_path: Path) -> None:
    """A marker-split or duplicated pin leaves no single engine the rows belong to."""
    digest_cell = _write_source_with_digest(tmp_path, "src/mcp_broker/config_keys.py")
    (tmp_path / "requirements.txt").write_text(
        "mutmut==3.7.0 ; sys_platform == 'darwin'\n"
        "mutmut==3.8.0 ; sys_platform == 'linux'\n",
        encoding="utf-8",
    )
    registry = tmp_path / "mutation-carveouts.md"
    registry.write_text(
        f"| `src/mcp_broker/config_keys.py` | whole file | tool-incompatible | mutmut 3.7.0; {digest_cell} |\n",
        encoding="utf-8",
    )
    expected = (
        "requirements.txt pins more than one mutmut version (3.7.0, 3.8.0); the "
        "engine-drift guard cannot say which engine the rows belong to"
    )

    with pytest.raises(ValueError) as excinfo:
        load_whole_file_carveouts(registry, repo_root=tmp_path)
    assert str(excinfo.value) == expected


def test_an_unreadable_line_raises_even_beside_a_readable_pin(tmp_path: Path) -> None:
    """One exact pin does not vouch for a second line the guard cannot read."""
    digest_cell = _write_source_with_digest(tmp_path, "src/mcp_broker/config_keys.py")
    (tmp_path / "requirements.txt").write_text(
        "mutmut==3.7.0\nmutmut>=3.8.0\n", encoding="utf-8"
    )
    registry = tmp_path / "mutation-carveouts.md"
    registry.write_text(
        f"| `src/mcp_broker/config_keys.py` | whole file | tool-incompatible | mutmut 3.7.0; {digest_cell} |\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="the pin cannot be read from"):
        load_whole_file_carveouts(registry, repo_root=tmp_path)


@pytest.mark.parametrize(
    "requirements",
    [
        "# see C:\\tools\\\nmutmut==3.8.0\n",
        "requests==2.31.0 \\   \nmutmut==3.8.0\n",
    ],
)
def test_a_line_pip_keeps_separate_does_not_absorb_the_pin(
    tmp_path: Path, requirements: str
) -> None:
    """A comment or a backslash with trailing spaces does not continue in pip."""
    digest_cell = _write_source_with_digest(tmp_path, "src/mcp_broker/config_keys.py")
    (tmp_path / "requirements.txt").write_text(requirements, encoding="utf-8")
    registry = tmp_path / "mutation-carveouts.md"
    registry.write_text(
        f"| `src/mcp_broker/config_keys.py` | whole file | tool-incompatible | mutmut 3.7.0; {digest_cell} |\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="engine drift invalidates the row"):
        load_whole_file_carveouts(registry, repo_root=tmp_path)


def test_a_file_ending_in_a_continuation_still_reads_its_line(tmp_path: Path) -> None:
    """A last line ending in a backslash has no successor; pip keeps the line."""
    digest_cell = _write_source_with_digest(tmp_path, "src/mcp_broker/config_keys.py")
    (tmp_path / "requirements.txt").write_text("mutmut==3.8.0 \\\n", encoding="utf-8")
    registry = tmp_path / "mutation-carveouts.md"
    registry.write_text(
        f"| `src/mcp_broker/config_keys.py` | whole file | tool-incompatible | mutmut 3.7.0; {digest_cell} |\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="engine drift invalidates the row"):
        load_whole_file_carveouts(registry, repo_root=tmp_path)


def test_a_continuation_strips_only_its_backslash(tmp_path: Path) -> None:
    """A trailing character that is not the backslash stays, or pip reads a new token."""
    digest_cell = _write_source_with_digest(tmp_path, "src/mcp_broker/config_keys.py")
    (tmp_path / "requirements.txt").write_text(
        "mutmut==3.8.0 X\\\n; ok\n", encoding="utf-8"
    )
    registry = tmp_path / "mutation-carveouts.md"
    registry.write_text(
        f"| `src/mcp_broker/config_keys.py` | whole file | tool-incompatible | mutmut 3.8.0; {digest_cell} |\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="the pin cannot be read from"):
        load_whole_file_carveouts(registry, repo_root=tmp_path)


def test_two_identical_pins_are_one_version_and_bind_the_row(tmp_path: Path) -> None:
    """A duplicate line is not a conflict: the set, not the count, decides."""
    digest_cell = _write_source_with_digest(tmp_path, "src/mcp_broker/config_keys.py")
    (tmp_path / "requirements.txt").write_text(
        "mutmut==3.8.0\nmutmut==3.8.0\n", encoding="utf-8"
    )
    registry = tmp_path / "mutation-carveouts.md"
    registry.write_text(
        f"| `src/mcp_broker/config_keys.py` | whole file | tool-incompatible | mutmut 3.8.0; {digest_cell} |\n",
        encoding="utf-8",
    )

    assert load_whole_file_carveouts(registry, repo_root=tmp_path) == {
        Path("src/mcp_broker/config_keys.py")
    }


@pytest.mark.parametrize(
    "requirements",
    [
        "mutmut==3.8.0 \\\n# note\n",
        "   # note \\\nmutmut==3.8.0\n",
    ],
)
def test_a_comment_line_never_continues_the_line_before_it(
    tmp_path: Path, requirements: str
) -> None:
    """An indented comment is a comment, and it ends a continuation rather than joining."""
    digest_cell = _write_source_with_digest(tmp_path, "src/mcp_broker/config_keys.py")
    (tmp_path / "requirements.txt").write_text(requirements, encoding="utf-8")
    registry = tmp_path / "mutation-carveouts.md"
    registry.write_text(
        f"| `src/mcp_broker/config_keys.py` | whole file | tool-incompatible | mutmut 3.7.0; {digest_cell} |\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="engine drift invalidates the row"):
        load_whole_file_carveouts(registry, repo_root=tmp_path)


def test_two_spellings_of_one_version_are_one_version(tmp_path: Path) -> None:
    """A `v` prefix names the same release, so two lines are not a conflict."""
    digest_cell = _write_source_with_digest(tmp_path, "src/mcp_broker/config_keys.py")
    (tmp_path / "requirements.txt").write_text(
        "mutmut==v3.8.0\nmutmut==3.8.0\n", encoding="utf-8"
    )
    registry = tmp_path / "mutation-carveouts.md"
    registry.write_text(
        f"| `src/mcp_broker/config_keys.py` | whole file | tool-incompatible | mutmut 3.8.0; {digest_cell} |\n",
        encoding="utf-8",
    )

    assert load_whole_file_carveouts(registry, repo_root=tmp_path) == {
        Path("src/mcp_broker/config_keys.py")
    }


@pytest.mark.parametrize(
    ("pin", "row_version"),
    [
        ("3.8.0+local1", "3.8.0+local1"),
        ("1!3.8.0", "1!3.8.0"),
        ("3.8.0_1", "3.8.0_1"),
        ("v3.8.0", "3.8.0"),
        ("3.8.0", "v3.8.0"),
        ("3.8.0", "V3.8.0"),
        ("v3.8.0", "V3.8.0"),
    ],
)
def test_a_row_stamped_with_the_pinned_version_binds(
    tmp_path: Path, pin: str, row_version: str
) -> None:
    """The row's version is read in full, and its `v` prefix is not a drift."""
    digest_cell = _write_source_with_digest(tmp_path, "src/mcp_broker/config_keys.py")
    (tmp_path / "requirements.txt").write_text(f"mutmut=={pin}\n", encoding="utf-8")
    registry = tmp_path / "mutation-carveouts.md"
    registry.write_text(
        f"| `src/mcp_broker/config_keys.py` | whole file | tool-incompatible | mutmut {row_version}; {digest_cell} |\n",
        encoding="utf-8",
    )

    assert load_whole_file_carveouts(registry, repo_root=tmp_path) == {
        Path("src/mcp_broker/config_keys.py")
    }


@pytest.mark.parametrize(
    "row_version",
    [
        "3.8.0+local1",
        "3.8.0_1",
        "1!3.8.0",
        "3.8.0*",
        "3.8.0~1",
        "3.8.0/patched",
        "3.8.0@abc123",
        "3.8.0:1",
        "3.8.0=1",
        "3.8.0^1",
    ],
)
def test_a_row_version_the_pin_does_not_name_is_drift_not_a_match(
    tmp_path: Path, row_version: str
) -> None:
    """A suffix the row carries and the pin does not is a different release."""
    digest_cell = _write_source_with_digest(tmp_path, "src/mcp_broker/config_keys.py")
    (tmp_path / "requirements.txt").write_text("mutmut==3.8.0\n", encoding="utf-8")
    registry = tmp_path / "mutation-carveouts.md"
    registry.write_text(
        f"| `src/mcp_broker/config_keys.py` | whole file | tool-incompatible | mutmut {row_version}; {digest_cell} |\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="engine drift invalidates the row"):
        load_whole_file_carveouts(registry, repo_root=tmp_path)


def test_the_engine_is_read_from_the_cell_the_digest_is_in(tmp_path: Path) -> None:
    """A version named elsewhere in the row does not vouch for the digest's cell.

    Reading the whole row would let a `mutmut 3.8.0` in the explanation bind a
    row whose own signature cell names an engine this reader cannot read.
    """
    digest_cell = _write_source_with_digest(tmp_path, "src/mcp_broker/config_keys.py")
    (tmp_path / "requirements.txt").write_text("mutmut==3.8.0\n", encoding="utf-8")
    registry = tmp_path / "mutation-carveouts.md"
    registry.write_text(
        "| `src/mcp_broker/config_keys.py` | whole file | tool-incompatible, "
        f"no callable; {digest_cell} | mutmut 3.7.0* | later runs used mutmut 3.8.0 |\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="engine drift invalidates the row"):
        load_whole_file_carveouts(registry, repo_root=tmp_path)


@pytest.mark.parametrize(
    "pin_line",
    [
        "mutmut (==3.8.0\n",
        "mutmut (==3.8.0))\n",
        "mutmut===3.8.0#1\n",
        "mutmut==3.8.0 --hash #comment\n",
        "mutmut==3.8.0 --hash= sha256:abc\n",
        "mutmut==3.8.0 --HASH=sha256:abc\n",
        "mutmut==3.8.0 -c constraints.txt\n",
        "mutmut==3.8.0 ; python_version >= \"3.10\" --hash=sha256:abc\n",
        "mutmut==3.8.0 ; --hash=sha256:abc\n",
        "mutmut==3.8.0 ; -c constraints.txt\n",
        "mutmut==3.8.0 --hash \nrequests==2.31.0\n",
        "mutmut[extra\n]==3.8.0\n",
        "mutmut==3.8.0 ;\nrequests==2.31.0\n",
        "mutmut==3.8.0 ; \nrequests==2.31.0\n",
        'mutmut==3.8.0 --config-settings "abc\\"\n',
        "mutmut==3.8.0 --config-settings 'a\\'b'\n",
        "mutmut==3.8.0 --hash=abc\\ #comment\n",
        'mutmut==3.8.0 --config-settings "k=v\nw"\n',
        "mutmut==3.8.0 --config-settings 'k=v\nw'\n",
    ],
)
def test_a_pin_pip_would_reject_is_refused_not_misread(
    tmp_path: Path, pin_line: str
) -> None:
    """Unbalanced parentheses and a glued `#` are not an exact pin pip accepts."""
    digest_cell = _write_source_with_digest(tmp_path, "src/mcp_broker/config_keys.py")
    (tmp_path / "requirements.txt").write_text(pin_line, encoding="utf-8")
    registry = tmp_path / "mutation-carveouts.md"
    registry.write_text(
        f"| `src/mcp_broker/config_keys.py` | whole file | tool-incompatible | mutmut 3.8.0; {digest_cell} |\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="the pin cannot be read from"):
        load_whole_file_carveouts(registry, repo_root=tmp_path)


def test_a_long_failing_marker_line_is_refused_without_exponential_work(
    tmp_path: Path,
) -> None:
    """A marker the reader cannot follow has to fail fast.

    A nullable separator inside the marker's `+` made a failing marker line
    explore every split of its tokens, so a requirements file could keep the
    gate busy instead of raising. The bound is generous; the guard is that the
    refusal returns at all.
    """
    digest_cell = _write_source_with_digest(tmp_path, "src/mcp_broker/config_keys.py")
    tokens = " ".join("t%d" % index for index in range(24))
    (tmp_path / "requirements.txt").write_text(
        "mutmut==3.8.0 ; %s --hash=sha256:abc\n" % tokens, encoding="utf-8"
    )
    registry = tmp_path / "mutation-carveouts.md"
    registry.write_text(
        f"| `src/mcp_broker/config_keys.py` | whole file | tool-incompatible | mutmut 3.8.0; {digest_cell} |\n",
        encoding="utf-8",
    )

    started = time.monotonic()
    with pytest.raises(ValueError, match="the pin cannot be read from"):
        load_whole_file_carveouts(registry, repo_root=tmp_path)
    assert time.monotonic() - started < 5


def test_an_option_list_no_single_branch_reads_is_refused_without_exponential_work(
    tmp_path: Path,
) -> None:
    """An option spelling that two branches both read makes the repeat ambiguous.

    `-C=a` reached both the `=` form and the glued `-C` form, so a long list of
    them before a token no branch reads explored every split. Each spelling
    matches one branch now, and the refusal returns at all.
    """
    digest_cell = _write_source_with_digest(tmp_path, "src/mcp_broker/config_keys.py")
    options = " ".join(["-C=a"] * 24)
    (tmp_path / "requirements.txt").write_text(
        "mutmut==3.8.0 %s --bad\n" % options, encoding="utf-8"
    )
    registry = tmp_path / "mutation-carveouts.md"
    registry.write_text(
        f"| `src/mcp_broker/config_keys.py` | whole file | tool-incompatible | mutmut 3.8.0; {digest_cell} |\n",
        encoding="utf-8",
    )

    started = time.monotonic()
    with pytest.raises(ValueError, match="the pin cannot be read from"):
        load_whole_file_carveouts(registry, repo_root=tmp_path)
    assert time.monotonic() - started < 5


def test_a_requirements_path_that_is_not_a_file_raises_instead_of_pinning_nothing(
    tmp_path: Path,
) -> None:
    """Only an absent requirements file means no pin; any other read error is loud."""
    digest_cell = _write_source_with_digest(tmp_path, "src/mcp_broker/config_keys.py")
    (tmp_path / "requirements.txt").mkdir()
    registry = tmp_path / "mutation-carveouts.md"
    registry.write_text(
        f"| `src/mcp_broker/config_keys.py` | whole file | tool-incompatible | mutmut 3.7.0; {digest_cell} |\n",
        encoding="utf-8",
    )

    with pytest.raises(IsADirectoryError):
        load_whole_file_carveouts(registry, repo_root=tmp_path)


def test_a_whole_file_row_under_another_engine_raises_instead_of_excluding(
    tmp_path: Path,
) -> None:
    """The row says engine drift invalidates it, so a bumped pin has to be red."""
    digest_cell = _write_source_with_digest(tmp_path, "src/mcp_broker/config_keys.py")
    (tmp_path / "requirements.txt").write_text("mutmut==3.8.0\n", encoding="utf-8")
    registry = tmp_path / "mutation-carveouts.md"
    registry.write_text(
        f"| `src/mcp_broker/config_keys.py` | whole file | tool-incompatible | mutmut 3.7.0; {digest_cell} |\n",
        encoding="utf-8",
    )
    expected = (
        "%s exempts src/mcp_broker/config_keys.py under mutmut 3.7.0 while the repo "
        "pins 3.8.0; engine drift invalidates the row, so its evidence has to be "
        "re-derived" % registry
    )

    with pytest.raises(ValueError) as excinfo:
        load_whole_file_carveouts(registry, repo_root=tmp_path)
    assert str(excinfo.value) == expected

    (tmp_path / "requirements.txt").write_text("mutmut==3.7.0\n", encoding="utf-8")
    assert load_whole_file_carveouts(registry, repo_root=tmp_path) == {
        Path("src/mcp_broker/config_keys.py")
    }


def test_a_row_naming_no_engine_raises_by_name_when_the_repo_pins_one(
    tmp_path: Path,
) -> None:
    """A signature cell with a digest but no engine is still drift, not a match."""
    digest_cell = _write_source_with_digest(tmp_path, "src/mcp_broker/config_keys.py")
    (tmp_path / "requirements.txt").write_text("mutmut==3.7.0\n", encoding="utf-8")
    registry = tmp_path / "mutation-carveouts.md"
    registry.write_text(
        f"| `src/mcp_broker/config_keys.py` | whole file | tool-incompatible | {digest_cell} |\n",
        encoding="utf-8",
    )
    expected = (
        "%s exempts src/mcp_broker/config_keys.py under mutmut no version while the "
        "repo pins 3.7.0; engine drift invalidates the row, so its evidence has to "
        "be re-derived" % registry
    )

    with pytest.raises(ValueError) as excinfo:
        load_whole_file_carveouts(registry, repo_root=tmp_path)
    assert str(excinfo.value) == expected


def _contract(repo_root: Path, excludes: list[str]) -> None:
    (repo_root / ".mutation-gate.json").write_text(
        json.dumps({"schema": 1, "scope": {"include": ["src/**/*.py"], "exclude": excludes}}),
        encoding="utf-8",
    )


def test_the_contract_exclusions_are_read_as_the_store_reads_them(tmp_path: Path) -> None:
    _contract(tmp_path, ["src/mcp_broker/config_keys.py"])

    assert load_contract_scope_excludes(tmp_path) == ["src/mcp_broker/config_keys.py"]


def test_a_repo_without_a_contract_declares_no_exclusions(tmp_path: Path) -> None:
    assert load_contract_scope_excludes(tmp_path) == []


@pytest.mark.parametrize(
    "body",
    ["{}", '{"scope": {"include": ["src/**/*.py"]}}'],
)
def test_a_contract_naming_no_exclusions_declares_none(tmp_path: Path, body: str) -> None:
    (tmp_path / ".mutation-gate.json").write_text(body, encoding="utf-8")

    assert load_contract_scope_excludes(tmp_path) == []


@pytest.mark.parametrize(
    ("body", "template", "end_anchored"),
    [
        ("{not json", "%s cannot be read: ", False),
        ("[]", "%s must be a JSON object", True),
        ('{"scope": []}', "%s: scope must be an object", True),
        ('{"scope": {"exclude": [1]}}', "%s: scope.exclude must be a list of paths", True),
        ('{"scope": {"exclude": "src/x.py"}}', "%s: scope.exclude must be a list of paths", True),
    ],
)
def test_a_malformed_contract_is_refused_rather_than_read_as_no_exclusions(
    tmp_path: Path,
    body: str,
    template: str,
    end_anchored: bool,
) -> None:
    """An unreadable contract that read as empty would fail every run as uncovered."""
    path = tmp_path / ".mutation-gate.json"
    path.write_text(body, encoding="utf-8")
    pattern = "^" + re.escape(template % path) + ("$" if end_anchored else "")

    with pytest.raises(ValueError, match=pattern):
        load_contract_scope_excludes(tmp_path)


def test_a_glob_exclusion_covering_a_registry_row_agrees(tmp_path: Path) -> None:
    """The store documents these as fnmatch globs; comparing spellings refused them."""
    _contract(tmp_path, ["src/mcp_broker/generated/*.py"])

    check_contract_agreement(
        tmp_path,
        {Path("src/mcp_broker/generated/keys.py")},
        universe={"src/mcp_broker/generated/keys.py"},
    )


def test_a_whole_segment_double_star_matches_as_the_store_reads_it(tmp_path: Path) -> None:
    """fnmatch alone would need a directory where the store allows none."""
    _contract(tmp_path, ["src/mcp_broker/**/config_keys.py"])

    check_contract_agreement(
        tmp_path,
        {Path("src/mcp_broker/config_keys.py")},
        universe={"src/mcp_broker/config_keys.py"},
    )


def test_a_leading_whole_segment_double_star_matches_as_the_store_reads_it(
    tmp_path: Path,
) -> None:
    """A whole-segment `**/` may cover zero directories, so it names a root-level file."""
    _contract(tmp_path, ["**/config_keys.py"])

    check_contract_agreement(
        tmp_path,
        {Path("config_keys.py")},
        universe={"config_keys.py"},
    )


def test_a_repeated_double_star_collapses_to_one_spelling(tmp_path: Path) -> None:
    """Dropping either of two identical segments names the same spelling twice."""
    _contract(tmp_path, ["src/mcp_broker/**/**/config_keys.py"])

    check_contract_agreement(
        tmp_path,
        {Path("src/mcp_broker/config_keys.py")},
        universe={"src/mcp_broker/config_keys.py"},
    )


def test_a_double_star_inside_a_segment_is_left_as_written(tmp_path: Path) -> None:
    """Expanding it would exclude a file the store never excludes."""
    _contract(tmp_path, ["src/mcp_broker/x**/y.py"])

    with pytest.raises(ValueError, match="contract-only"):
        check_contract_agreement(
            tmp_path,
            {Path("src/mcp_broker/xy.py")},
            universe={"src/mcp_broker/xy.py"},
        )


@pytest.mark.parametrize(
    ("glob", "spellings"),
    [
        (
            "src/**/a/**/b/c.py",
            (
                "src/**/a/**/b/c.py",
                "src/**/a/b/c.py",
                "src/a/**/b/c.py",
                "src/a/b/c.py",
            ),
        ),
        ("**/config_keys.py", ("**/config_keys.py", "config_keys.py")),
        ("/**/x", ("/**/x", "/x")),
        ("src/x**/a/**/b", ("src/x**/a/**/b", "src/x**/a/b")),
        ("src/x**/y.py", ("src/x**/y.py",)),
        ("src/mcp_broker/**/", ("src/mcp_broker/", "src/mcp_broker/**/")),
    ],
)
def test_a_whole_segment_double_star_expands_and_nothing_else_does(
    glob: str, spellings: tuple[str, ...]
) -> None:
    """Every spelling, exactly: one missed or invented spelling changes the match.

    `_glob_spellings` is the whole expansion, and the exact tuple is the only
    assertion that a spelling was neither skipped nor invented, so it is read
    directly rather than only through the agreement check.
    """
    assert _glob_spellings(glob) == spellings


def test_an_exclusion_covering_a_mutable_file_no_row_names_is_refused(
    tmp_path: Path,
) -> None:
    """One broad glob must not turn one reviewed row into cover for another file."""
    _contract(tmp_path, ["src/mcp_broker/*.py"])

    with pytest.raises(ValueError, match=r"excluded-with-no-row \['src/mcp_broker/other.py'\]"):
        check_contract_agreement(
            tmp_path,
            {Path("src/mcp_broker/config_keys.py")},
            universe={
                "src/mcp_broker/config_keys.py",
                "src/mcp_broker/other.py",
            },
        )


def test_a_registry_row_the_contract_does_not_declare_fails_by_name(
    tmp_path: Path,
) -> None:
    _contract(tmp_path, [])
    expected = (
        ".mutation-gate.json scope.exclude and the registry's active whole-file rows "
        "name different files: contract-only [], registry-only "
        "['src/mcp_broker/config_keys.py'], excluded-with-no-row []; declare an "
        "exemption in both places or in neither"
    )

    with pytest.raises(ValueError) as excinfo:
        check_contract_agreement(
            tmp_path,
            {Path("src/mcp_broker/config_keys.py")},
            universe={"src/mcp_broker/config_keys.py"},
        )
    assert str(excinfo.value) == expected


def test_a_contract_exclusion_no_registry_row_backs_fails_by_name(tmp_path: Path) -> None:
    """The store would excuse the file while the gate measured it, so both must be named."""
    _contract(tmp_path, ["src/mcp_broker/config_keys.py"])

    with pytest.raises(ValueError, match=r"contract-only \['src/mcp_broker/config_keys.py'\]"):
        check_contract_agreement(tmp_path, set(), universe=set())


def test_the_selector_refuses_a_disagreement_instead_of_choosing_a_side(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """main() is what the release gate and the container selector both run."""
    _write_mutation_repo(
        tmp_path,
        source_names=("kept.py",),
        contract_excludes=("src/mcp_broker/config_keys.py",),
    )

    with pytest.raises(ValueError, match="contract-only \\['src/mcp_broker/config_keys.py'\\]"):
        main(["--root", str(tmp_path), "--all", "--format", "make"])
    assert capsys.readouterr().out == ""


def test_main_refuses_an_overbroad_exclusion_against_the_universe_it_enumerates(
    tmp_path: Path,
) -> None:
    """main() must hand the agreement check the mutable set it just enumerated.

    An empty universe would let one glob back a registry row and cover every
    other mutable file with no row at all.
    """
    _write_mutation_repo(
        tmp_path,
        source_names=("kept.py", "other.py"),
        contract_excludes=("src/mcp_broker/*.py",),
    )
    kept = tmp_path / "src" / "mcp_broker" / "kept.py"
    digest = hashlib.sha256(kept.read_bytes()).hexdigest()
    (tmp_path / "docs" / "mutation-carveouts.md").write_text(
        "| file | line range | reason class |\n"
        "|---|---|---|\n"
        "| `src/mcp_broker/kept.py` | whole file | tool-incompatible "
        f"| mutmut 3.7.0; SHA-256 `{digest}` |\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match=r"excluded-with-no-row \['src/mcp_broker/other.py'\]"):
        main(["--root", str(tmp_path), "--all", "--format", "make"])


def test_a_whole_file_row_without_a_digest_excludes_nothing(tmp_path: Path) -> None:
    """The digest is the claim's whole basis: an unbound row cannot exclude."""
    _write_source_with_digest(tmp_path, "src/mcp_broker/minimal.py")
    registry = tmp_path / "mutation-carveouts.md"
    registry.write_text(
        "| `src/mcp_broker/minimal.py` | whole file\n",
        encoding="utf-8",
    )

    assert load_whole_file_carveouts(registry, repo_root=tmp_path) == set()


def test_a_whole_file_row_must_wrap_the_path_in_backticks(tmp_path: Path) -> None:
    """The row is sliced as a backticked cell, so the files it would name are real.

    Without the guard a leading-backtick row reads `src/mcp_broker/leading.p` and
    a trailing-backtick row reads `rc/mcp_broker/trailing.py`. Both exist here
    with the digest the row records, so only the backtick guard refuses them.
    """
    leading = _write_source_with_digest(tmp_path, "src/mcp_broker/leading.p")
    trailing = _write_source_with_digest(tmp_path, "rc/mcp_broker/trailing.py")
    registry = tmp_path / "mutation-carveouts.md"
    registry.write_text(
        f"| `src/mcp_broker/leading.py | whole file | tool-incompatible | mutmut 3.7.0; {leading} |\n"
        f"| src/mcp_broker/trailing.py` | whole file | tool-incompatible | mutmut 3.7.0; {trailing} |\n",
        encoding="utf-8",
    )

    assert load_whole_file_carveouts(registry, repo_root=tmp_path) == set()


def test_a_whole_file_row_stops_excluding_once_the_file_changes(tmp_path: Path) -> None:
    """Drift invalidates the row, and the scope selector has to say so itself."""
    digest_cell = _write_source_with_digest(tmp_path, "src/mcp_broker/config_keys.py")
    registry = tmp_path / "mutation-carveouts.md"
    registry.write_text(
        f"| `src/mcp_broker/config_keys.py` | whole file | tool-incompatible | mutmut 3.7.0; {digest_cell} |\n",
        encoding="utf-8",
    )
    assert load_whole_file_carveouts(registry, repo_root=tmp_path) == {
        Path("src/mcp_broker/config_keys.py")
    }

    (tmp_path / "src/mcp_broker/config_keys.py").write_text("x = 2\n", encoding="utf-8")

    assert load_whole_file_carveouts(registry, repo_root=tmp_path) == set()


def test_a_whole_file_row_for_a_missing_file_excludes_nothing(tmp_path: Path) -> None:
    registry = tmp_path / "mutation-carveouts.md"
    registry.write_text(
        "| `src/mcp_broker/gone.py` | whole file | tool-incompatible | mutmut 3.7.0; SHA-256 `%s` |\n"
        % ("a" * 64),
        encoding="utf-8",
    )

    assert load_whole_file_carveouts(registry, repo_root=tmp_path) == set()


def test_a_three_cell_whole_file_row_still_carries_its_claim(tmp_path: Path) -> None:
    """The digest lives past the file and range cells, so three cells are enough.

    The row ends without a trailing separator, which is what makes it split into
    three cells rather than four.
    """
    digest_cell = _write_source_with_digest(tmp_path, "src/mcp_broker/config_keys.py")
    registry = tmp_path / "mutation-carveouts.md"
    registry.write_text(
        "| file | line range | tool signature\n"
        "|---|---|---\n"
        f"| `src/mcp_broker/config_keys.py` | whole file | mutmut 3.7.0; {digest_cell}\n",
        encoding="utf-8",
    )

    assert load_whole_file_carveouts(registry, repo_root=tmp_path) == {
        Path("src/mcp_broker/config_keys.py")
    }


def test_a_refused_row_never_stops_a_later_row_from_being_read(
    tmp_path: Path,
) -> None:
    """Each refusal is a skipped row, not the end of the registry.

    One row of every refusal class sits before the valid row: an unbackticked
    cell, a row with no digest, an absolute path, a parent-relative path, a
    link resolving outside the checkout and a digest that no longer matches. A
    refusal that stopped the loop would leave only the first class covered and
    this row's claim unread.
    """
    repo = tmp_path / "repo"
    package = repo / "src" / "mcp_broker"
    package.mkdir(parents=True)
    outside = tmp_path / "outside.py"
    outside.write_text("OUTSIDE = 1\n", encoding="utf-8")
    (package / "link.py").symlink_to(outside)
    (package / "stale.py").write_text("STALE = 1\n", encoding="utf-8")
    outside_digest = hashlib.sha256(outside.read_bytes()).hexdigest()
    digest_cell = _write_source_with_digest(repo, "src/mcp_broker/config_keys.py")
    registry = repo / "mutation-carveouts.md"
    registry.write_text(
        "| file | line range | reason class | tool signature |\n"
        "|---|---|---|---|\n"
        f"| src/mcp_broker/config_keys.py | whole file | tool-incompatible | mutmut 3.7.0; {digest_cell} |\n"
        "| `src/mcp_broker/config_keys.py` | whole file | tool-incompatible | mutmut 3.7.0 |\n"
        f"| `{package.as_posix()}/config_keys.py` | whole file | tool-incompatible | mutmut 3.7.0; {digest_cell} |\n"
        f"| `sub/../src/mcp_broker/config_keys.py` | whole file | tool-incompatible | mutmut 3.7.0; {digest_cell} |\n"
        f"| `src/mcp_broker/link.py` | whole file | tool-incompatible | mutmut 3.7.0; SHA-256 `{outside_digest}` |\n"
        f"| `src/mcp_broker/stale.py` | whole file | tool-incompatible | mutmut 3.7.0; SHA-256 `{'b' * 64}` |\n"
        f"| `src/mcp_broker/config_keys.py` | whole file | tool-incompatible | mutmut 3.7.0; {digest_cell} |\n",
        encoding="utf-8",
    )

    assert load_whole_file_carveouts(registry, repo_root=repo) == {
        Path("src/mcp_broker/config_keys.py")
    }


def test_load_whole_file_carveouts_requires_utf8_registry(tmp_path: Path) -> None:
    registry = tmp_path / "mutation-carveouts.md"
    registry.write_bytes(b"\xff")

    with pytest.raises(UnicodeDecodeError):
        load_whole_file_carveouts(registry, repo_root=tmp_path)


@contextmanager
def _ascii_locale() -> Iterator[None]:
    """Run the block under the C locale, then put the process locale back.

    With an explicit `encoding=`, the one place that differs from `encoding=None`
    is the process's default text encoding, so the locale has to change in the
    process that calls the reader. It cannot be a child process: mutmut's stats
    pass records which tests hit a function only from calls in its own process,
    and a test that calls the reader only in a child is never run against that
    reader's mutants. The child would also inherit the engine's own
    `MUTANT_UNDER_TEST=stats`, whose trampoline cannot resolve source paths from
    a temp directory.

    LC_CTYPE is the category `open()` reads, and it is restored in `finally`
    because the setting is process-global.
    """
    saved = locale.setlocale(locale.LC_CTYPE)
    locale.setlocale(locale.LC_CTYPE, "C")
    try:
        yield
    finally:
        locale.setlocale(locale.LC_CTYPE, saved)


def _non_utf8_text() -> str:
    """Text whose UTF-8 bytes fail as ASCII and as cp1252.

    Three defaults can be in force where an explicit encoding is missing: UTF-8,
    where this test cannot tell the two apart and skips; an ASCII locale such as
    the C locale; and cp1252, where a sequence such as 'é' (0xC3 0xA9) still
    decodes. U+0081 is encoded 0xC2 0x81: 0xC2 is outside ASCII and 0x81 is
    undefined in cp1252, so only a UTF-8 read accepts it.
    """
    return "caf\u0081"


def test_the_engine_pin_reads_requirements_as_utf8_under_any_locale(
    tmp_path: Path,
) -> None:
    """The requirements file is UTF-8 by its own declaration, not by the locale."""
    digest_cell = _write_source_with_digest(tmp_path, "src/mcp_broker/config_keys.py")
    (tmp_path / "requirements.txt").write_text(
        "# %s\nmutmut==3.7.0\n" % _non_utf8_text(), encoding="utf-8"
    )
    registry = tmp_path / "mutation-carveouts.md"
    registry.write_text(
        f"| `src/mcp_broker/config_keys.py` | whole file | tool-incompatible | mutmut 3.7.0; {digest_cell} |\n",
        encoding="utf-8",
    )

    with _ascii_locale():
        if locale.getpreferredencoding(False).lower() == "utf-8":
            pytest.skip("this platform keeps UTF-8 as the default text encoding")
        found = load_whole_file_carveouts(registry, repo_root=tmp_path)

    assert sorted(p.as_posix() for p in found) == ["src/mcp_broker/config_keys.py"]


def test_the_contract_reads_as_utf8_under_any_locale(tmp_path: Path) -> None:
    """The contract is JSON and read as UTF-8, whatever the process locale says."""
    (tmp_path / ".mutation-gate.json").write_text(
        '{"note": "%s", "scope": {"exclude": ["src/x.py"]}}' % _non_utf8_text(),
        encoding="utf-8",
    )

    with _ascii_locale():
        if locale.getpreferredencoding(False).lower() == "utf-8":
            pytest.skip("this platform keeps UTF-8 as the default text encoding")
        excludes = load_contract_scope_excludes(tmp_path)

    assert excludes == ["src/x.py"]


def test_load_whole_file_carveouts_fails_closed_when_registry_is_missing(
    tmp_path: Path,
) -> None:
    with pytest.raises(FileNotFoundError):
        load_whole_file_carveouts(tmp_path / "missing.md", repo_root=tmp_path)


def test_select_changed_mutation_paths_keeps_existing_python_under_mutation_roots(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path
    kept = repo_root / "src" / "mcp_broker" / "changed.py"
    ignored_test = repo_root / "tests" / "unit" / "test_changed.py"
    ignored_text = repo_root / "src" / "mcp_broker" / "README.md"
    ignored_deleted = repo_root / "src" / "mcp_broker" / "deleted.py"
    kept.parent.mkdir(parents=True)
    ignored_test.parent.mkdir(parents=True)
    kept.write_text("VALUE = 1\n", encoding="utf-8")
    ignored_test.write_text("def test_value(): pass\n", encoding="utf-8")
    ignored_text.write_text("text\n", encoding="utf-8")

    assert select_changed_mutation_paths(
        repo_root,
        [
            Path("src/mcp_broker/changed.py"),
            Path("src/mcp_broker/README.md"),
            Path("src/mcp_broker/deleted.py"),
            Path("tests/unit/test_changed.py"),
        ],
        mutation_roots=[Path("src/mcp_broker")],
    ) == [kept.relative_to(repo_root)]
    assert not ignored_deleted.exists()


def test_select_changed_mutation_paths_skips_invalid_entries_without_stopping_or_duplicates(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path
    first = repo_root / "src" / "mcp_broker" / "first.py"
    second = repo_root / "src" / "mcp_broker" / "second.py"
    outside = repo_root / "scripts" / "outside.py"
    first.parent.mkdir(parents=True)
    outside.parent.mkdir(parents=True)
    first.write_text("FIRST = 1\n", encoding="utf-8")
    second.write_text("SECOND = 2\n", encoding="utf-8")
    outside.write_text("OUTSIDE = 3\n", encoding="utf-8")

    assert select_changed_mutation_paths(
        repo_root,
        [
            Path("README.md"),
            Path("src/mcp_broker/missing.py"),
            Path("scripts/outside.py"),
            Path("src/mcp_broker/first.py"),
            Path("src/mcp_broker/first.py"),
            Path("src/mcp_broker/second.py"),
        ],
        mutation_roots=[Path("src/mcp_broker")],
    ) == [Path("src/mcp_broker/first.py"), Path("src/mcp_broker/second.py")]


def test_select_changed_mutation_paths_excludes_only_whole_file_carveouts(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path
    carved = repo_root / "src" / "mcp_broker" / "config_keys.py"
    partial = repo_root / "src" / "mcp_broker" / "daemon.py"
    carved.parent.mkdir(parents=True)
    carved.write_text("VALUE = 1\n", encoding="utf-8")
    partial.write_text("VALUE = 2\n", encoding="utf-8")

    assert select_changed_mutation_paths(
        repo_root,
        [carved.relative_to(repo_root), partial.relative_to(repo_root)],
        mutation_roots=[Path("src/mcp_broker")],
        whole_file_carveouts={Path("src/mcp_broker/config_keys.py")},
    ) == [Path("src/mcp_broker/daemon.py")]


def test_select_all_mutation_paths_enumerates_roots_and_excludes_whole_file_carveouts(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path
    package = repo_root / "src" / "mcp_broker"
    nested = package / "alpha"
    scripts = repo_root / "scripts"
    nested.mkdir(parents=True)
    scripts.mkdir()
    (package / "alpha.py").write_text("ALPHA = 1\n", encoding="utf-8")
    (package / "alpha-.py").write_text("ALPHA_DASH = 2\n", encoding="utf-8")
    (nested / "beta.py").write_text("BETA = 2\n", encoding="utf-8")
    (package / "carved.py").write_text("CARVED = 3\n", encoding="utf-8")
    (package / "notes.txt").write_text("not Python\n", encoding="utf-8")
    (scripts / "tool.py").write_text("TOOL = 4\n", encoding="utf-8")

    assert select_all_mutation_paths(
        repo_root,
        mutation_roots=[Path("src/mcp_broker"), Path("scripts")],
        whole_file_carveouts={Path("src/mcp_broker/carved.py")},
    ) == [
        Path("scripts/tool.py"),
        Path("src/mcp_broker/alpha-.py"),
        Path("src/mcp_broker/alpha.py"),
        Path("src/mcp_broker/alpha/beta.py"),
    ]


def test_select_all_mutation_paths_accepts_a_file_root(tmp_path: Path) -> None:
    source = tmp_path / "src" / "single.py"
    source.parent.mkdir()
    source.write_text("VALUE = 1\n", encoding="utf-8")

    assert select_all_mutation_paths(
        tmp_path,
        mutation_roots=[Path("src/single.py")],
    ) == [Path("src/single.py")]


def test_select_all_mutation_paths_accepts_multiple_file_roots(tmp_path: Path) -> None:
    first = tmp_path / "src" / "first.py"
    second = tmp_path / "src" / "second.py"
    first.parent.mkdir()
    first.write_text("FIRST = 1\n", encoding="utf-8")
    second.write_text("SECOND = 2\n", encoding="utf-8")

    assert select_all_mutation_paths(
        tmp_path,
        mutation_roots=[Path("src/first.py"), Path("src/second.py")],
    ) == [Path("src/first.py"), Path("src/second.py")]


def test_mutation_scope_parser_has_exact_public_contract() -> None:
    parser = build_parser()
    assert parser.description == (
        "Resolve mutation paths from the repo's mutmut configuration and git diff."
    )
    actions = {action.dest: action for action in parser._actions}
    assert set(actions) == {"help", "root", "diff_base", "select_all", "format"}
    assert actions["root"].type is Path
    assert actions["root"].default == Path.cwd()
    assert actions["diff_base"].default == "origin/main"
    assert actions["select_all"].default is False
    assert actions["format"].choices == ["lines", "make"]
    assert actions["format"].default == "lines"


def _write_mutation_repo(
    repo_root: Path,
    *,
    source_names: tuple[str, ...],
    contract_excludes: tuple[str, ...] = (),
) -> None:
    package = repo_root / "src" / "mcp_broker"
    package.mkdir(parents=True)
    for source_name in source_names:
        (package / source_name).write_text("VALUE = 1\n", encoding="utf-8")
    (repo_root / "setup.cfg").write_text(
        "[mutmut]\npaths_to_mutate=src/mcp_broker\n",
        encoding="utf-8",
    )
    docs = repo_root / "docs"
    docs.mkdir()
    (docs / "mutation-carveouts.md").write_text(
        "| file | line range | reason class |\n|---|---|---|\n",
        encoding="utf-8",
    )
    (repo_root / ".mutation-gate.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "scope": {
                    "include": ["src/mcp_broker/**/*.py"],
                    "exclude": list(contract_excludes),
                },
            }
        ),
        encoding="utf-8",
    )


def test_main_prints_full_mutable_universe_in_make_format(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_mutation_repo(tmp_path, source_names=("z.py", "a.py"))

    assert main(["--root", str(tmp_path), "--all", "--format", "make"]) == 0
    assert capsys.readouterr().out == (
        "src/mcp_broker/a.py src/mcp_broker/z.py\n"
    )


def test_main_full_universe_applies_registry_carveouts(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_mutation_repo(
        tmp_path,
        source_names=("kept.py", "carved.py"),
        contract_excludes=("src/mcp_broker/carved.py",),
    )
    carved = tmp_path / "src" / "mcp_broker" / "carved.py"
    digest = hashlib.sha256(carved.read_bytes()).hexdigest()
    (tmp_path / "docs" / "mutation-carveouts.md").write_text(
        "| file | line range | reason class |\n"
        "|---|---|---|\n"
        "| `src/mcp_broker/carved.py` | whole file | tool-incompatible "
        f"| mutmut 3.7.0; SHA-256 `{digest}` |\n",
        encoding="utf-8",
    )

    assert main(["--root", str(tmp_path), "--all", "--format", "make"]) == 0
    assert capsys.readouterr().out == "src/mcp_broker/kept.py\n"


def test_main_prints_changed_paths_in_lines_format(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_mutation_repo(
        tmp_path,
        source_names=("changed.py", "second.py", "carved.py"),
        contract_excludes=("src/mcp_broker/carved.py",),
    )
    carved_digest = hashlib.sha256(
        (tmp_path / "src" / "mcp_broker" / "carved.py").read_bytes()
    ).hexdigest()
    (tmp_path / "docs" / "mutation-carveouts.md").write_text(
        "| file | line range | reason class |\n"
        "|---|---|---|\n"
        f"| `src/mcp_broker/carved.py` | whole file | tool-incompatible | mutmut 3.7.0; SHA-256 `{carved_digest}` |\n",
        encoding="utf-8",
    )

    class Result:
        returncode = 0
        stdout = (
            "src/mcp_broker/changed.py\n"
            "src/mcp_broker/carved.py\n"
            "src/mcp_broker/second.py\n"
        )
        stderr = ""

    calls: list[tuple[list[str], dict[str, object]]] = []

    def run(command: list[str], **kwargs: object) -> Result:
        calls.append((command, kwargs))
        return Result()

    monkeypatch.setattr(
        "mcp_broker.mutation_scope.subprocess.run",
        run,
    )

    assert main(["--root", str(tmp_path), "--diff-base", "base"]) == 0
    assert capsys.readouterr().out == (
        "src/mcp_broker/changed.py\n"
        "src/mcp_broker/second.py\n"
    )
    assert calls == [
        (
            ["git", "diff", "--name-only", "--diff-filter=ACMRT", "base", "--"],
            {
                "cwd": tmp_path.resolve(),
                "check": False,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "text": True,
            },
        )
    ]


def test_main_emits_no_newline_for_an_empty_full_universe(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_mutation_repo(tmp_path, source_names=())

    assert main(["--root", str(tmp_path), "--all", "--format", "make"]) == 0
    assert capsys.readouterr().out == ""


@pytest.mark.error_simulation
def test_changed_paths_from_git_parses_stdout_and_rejects_failed_git(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    calls: list[tuple[list[str], dict[str, object]]] = []

    class Result:
        returncode = 0
        stdout = "src/mcp_broker/a.py\nREADME.md\n"
        stderr = ""

    def run(command: list[str], **kwargs: object) -> Result:
        calls.append((command, kwargs))
        return Result()

    monkeypatch.setattr("mcp_broker.mutation_scope.subprocess.run", run)

    assert changed_paths_from_git(tmp_path, "origin/main") == [
        Path("src/mcp_broker/a.py"),
        Path("README.md"),
    ]
    assert calls == [
        (
            [
                "git",
                "diff",
                "--name-only",
                "--diff-filter=ACMRT",
                "origin/main",
                "--",
            ],
            {
                "cwd": tmp_path,
                "check": False,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "text": True,
            },
        )
    ]


@pytest.mark.error_simulation
def test_changed_paths_from_git_fails_closed_on_git_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class Result:
        returncode = 128
        stdout = ""
        stderr = "fatal: bad revision"

    def run(_command: list[str], **_kwargs: object) -> Result:
        return Result()

    monkeypatch.setattr("mcp_broker.mutation_scope.subprocess.run", run)

    with pytest.raises(RuntimeError, match="git diff failed"):
        changed_paths_from_git(tmp_path, "missing")

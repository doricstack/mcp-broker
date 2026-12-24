"""Read the carve-out registry so the mutation gate can honor adjudicated equivalents.

The gate fails on any surviving mutant. The registry records survivors that a
review adjudicated as behaviorally equivalent, each bound to the source file's
SHA-256 at the time of that review. Without this module the two never met, so a
release could not pass its own mutation leg and the recorded judgment bought
nothing.

Every rule here exists to make the excuse narrower than the registry row looks:

- A row excuses nothing unless the file's CURRENT hash equals the recorded one.
  The hash is the whole basis of the claim; once the file changes, the review was
  of different code and inheriting its verdict is how a real defect gets waved
  through.
- Only an equivalence row may excuse a survivor. A tool-incompatible row asserts
  the engine generates no mutants there, so a survivor matching one falsifies the
  row's premise and must fail loudly rather than pass quietly.
- A row excuses only the mutant ids written in its line-range cell, never the
  callables it names and never a "run" mentioned in its explanation. An id named
  in prose that says it is *not* excused must not excuse it.
- Only a survivor is excusable. A timeout is a mutant that never reached a
  verdict, and equivalence is a claim about behaviour under a mutant that ran.
- Only an approved row is read at all. A row that records itself PENDING has
  had no independent review, so it excuses nothing - its survivor is reported as
  a survivor and fails the gate on its own - and it is not treated as a stale
  binding either, because its recorded hash makes no claim yet. Pending
  equivalence rows are counted and reported (`pending_rows`) so the registry's
  state is visible. A row signed PENDING or WITHDRAWN is not approved either.
- Approval is the row's own sign-off column, the last cell of the table. A blank
  sign-off column means the row has no signature, not that its explanation is
  one; reading the last non-empty cell made every unsigned row approved.
- A signature must have an approval's shape. When the cell merely had to carry
  the words "signed off" or open with "Approved", REJECTED, VOID, TBD,
  "PENDING: to be signed off" and "Approved? Declined" all read as signatures.
  The whole cell must now be the opening phrase, one to four capitalized name
  words, a comma and a real YYYY-MM-DD date, with nothing after the date and no
  negating or placeholder word anywhere in it.
- Columns are split on unescaped pipes only, and a row whose width differs from
  the table's, or that carries no digest, is read as unusable and reported. A
  raw `|` inside an explanation once split one row into two widths, which both
  approved an unsigned row and made a signed row vanish without a word.
- A document holding raw HTML, an HTML comment or an indented fence is refused
  whole and reported. The renderer decides what those hide, this reader cannot
  model every rule of it, and a missed rule let a row the page shows as raw
  HTML excuse a survivor. Refusing is the fail-closed direction: the gate
  reports the registry and a human fixes the file.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path


# The engine mangles `def name(...)` into `x_name__mutmut_<ordinal>`, so a
# leading-underscore callable becomes `x__name`. A method is exported as
# `xǁClassǁmethod__mutmut_<ordinal>`, where the separator after the `x` is the
# engine's own, not an underscore. Capture everything between the prefix and the
# ordinal rather than stripping a fixed number of characters, and keep the class
# qualification: two classes in one file can define the same method name, and a
# row written for one must not excuse the other.
MUTANT_NAME_RE = re.compile(
    r"(?:^(?P<module>[A-Za-z_][A-Za-z0-9_.]*)\.)?x[_ǁ](?P<qualified>.+?)__mutmut_\d+$"
)
# An identifier, or a method qualified by its class (`Loader.load`). The
# qualification is what keeps a row from excusing a same-named method in another
# class of the same file. Anything else in a description cell, such as a
# backticked quoted literal, is not a callable name and would widen the excuse.
IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$")
SOURCE_ROW_RE = re.compile(r"^\|\s*`(?P<path>src/[^`]+\.py)`\s*\|")
# GFM renders a table row indented by up to three spaces; a row at three spaces
# was dropped without a word, so a signed row vanished from the gate's report.
ROW_INDENT_RE = re.compile(r"^ {0,3}(?=\|)")
BOM = "\ufeff"
SHA256_RE = re.compile(r"SHA-256\s+`(?P<digest>[0-9a-f]{64})`")
# A row excuses a mutant only when it names that mutant. The id is written the
# way the engine writes it (`_read_frame__mutmut_11`) or qualified by its module
# (`x__read_frame__mutmut_11` for a private callable, `x_read_frame` for a
# public one); both read to the same key.
MUTANT_ID_RE = re.compile(r"`(?P<id>[A-Za-z_][A-Za-z0-9_.ǁ]*__mutmut_\d+)`")
ORDINAL_RE = re.compile(r"__mutmut_(?P<ordinal>\d+)$")
# A cell ends at an unescaped pipe. GFM writes a literal pipe as `\|`, and an
# explanation that uses one must not add a column to its row.
CELL_SPLIT_RE = re.compile(r"(?<!\\)\|")


@dataclass(frozen=True)
class Carveout:
    source_path: str
    sha256: str
    reason_class: str
    callables: frozenset[str]
    mutants: frozenset[tuple[str, int]]
    approved: bool
    # Why the row cannot be applied at all, or "" when it can. An unusable row
    # is kept so the gate reports it: dropping it made a registry that is
    # malformed read as a registry that is empty.
    problem: str = ""

    @property
    def is_equivalence(self) -> bool:
        """Only an equivalence claim can excuse a mutant that ran and survived."""
        return _is_equivalence(self.reason_class)


def callable_of_mutant(mutant_name: str) -> str | None:
    """The callable a mutant belongs to, or None if the name is not a mutant.

    A method keeps its class: `xǁLoaderǁload` is `Loader.load`, not `load`.
    """
    match = MUTANT_NAME_RE.search(mutant_name)
    if match is None:
        return None
    return match.group("qualified").replace("ǁ", ".")


def _allowed_modules_for_source(source_path: str) -> frozenset[str]:
    stem = source_path.removesuffix(".py")
    if stem.endswith("/__init__"):
        stem = stem[: -len("/__init__")]
    full = stem.replace("/", ".")
    short = stem.removeprefix("src/").replace("/", ".")
    return frozenset({full, short})


def mutant_key(name: str, *, source_path: str | None = None) -> tuple[str, int] | None:
    """(callable, ordinal) for a mutant id written either way, or None.

    `_read_frame__mutmut_11` in the registry and
    `mcp_broker.client_relay.x__read_frame__mutmut_11` in the engine's report are
    the same mutant, so both read to `("_read_frame", 11)`. The engine prefix is
    `x_` for a public callable and `x__` for a private one, so a bare
    `x_read_frame__mutmut_11` names `read_frame`, not `_read_frame`. When a
    module qualifier is written alongside `source_path`, it must name that file.
    """
    ordinal = ORDINAL_RE.search(name)
    if ordinal is None:
        return None
    match = MUTANT_NAME_RE.search(name)
    if match is not None:
        module = match.group("module")
        if module is not None and source_path is not None and module not in _allowed_modules_for_source(source_path):
            return None
        qualified = match.group("qualified").replace("ǁ", ".")
    else:
        qualified = name[: ordinal.start()]
    if not IDENTIFIER_RE.match(qualified):
        return None
    return qualified, int(ordinal.group("ordinal"))


# A sign-off approves the row only when the whole cell has one shape: "signed
# off by" or "approved by", a name of one to four capitalized words, a comma,
# and a date, with nothing after the date. Substring matching approved nothing
# once a cell only mentioned a phrase ('PENDING: to be signed off'), and an
# opening phrase alone approved 'Approved, later revoked', 'Signed off;
# superseded by row 4', 'Approved? Declined' and 'Approved -- unapproved after
# drift'. Each looser shape was measured and each let text through: a name slot
# that accepted any words approved 'Approved by Navin later revoked' and
# 'Approved by Navin - revoked', and placeholders approved 'Approved by ???'
# and 'Approved by -'. The date is required so that the cell has an end the
# reader can see, and the name words are capitalized so that trailing prose
# ('Navin retired') is not read as a longer name. A negating word anywhere in
# the cell - not, no, nobody, pending, withdrawn, rejected, void, tbd - keeps
# it unsigned even when the shape holds ('Approved by Nobody, 2026-11-25').
APPROVAL_SHAPE_RE = re.compile(
    r"^(?i:signed off by|approved by)\s+"
    r"(?P<name>[A-Z][A-Za-z.'\-]*(?:\s+[A-Z][A-Za-z.'\-]*){0,3})"
    r",\s*(?P<date>[0-9]{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12][0-9]|3[01]))$",
)
# Words that undo an approval wherever they sit in the cell, in any case: a
# revocation written in title case ('Approved by Navin Revoked') signed a row
# until they were added, and so did placeholders ('None', 'Never', 'TBA').
NEGATIVE_SIGNOFF_RE = re.compile(
    r"\b(not|no|nobody|pending|withdrawn|rejected|void|tbd|revoked|revoke|retracted|retract"
    r"|superseded|supersede|declined|decline|unapproved|none|never|unknown|tba)\b"
    r"|(?<![A-Za-z])n\.?a\.?(?![A-Za-z])",
    re.IGNORECASE,
)
# The people whose sign-off the gate accepts. A name slot that took any one to
# four capitalized words approved 'Approved by TODO', 'Approved by Nil' and
# 'Approved by Navin Rescinded'; no denylist over a free slot closes that, so
# the slot holds a registered name and nothing else. A new reviewer is added
# here under review, the same way any other rule changes. The name must be a
# person who can review the row: a fixture name that any author can type signs
# nothing, so the tests sign with this name and a refusal test names an
# unregistered one.
SIGNERS = frozenset({"Navin B. Agrawal"})
# `equivalently wrong`, `equivalent? disputed` and `equivalent - disputed` all
# opened with the word and excused a survivor; the claim is the bare word, and
# a capital E is the same claim.
EQUIVALENCE_CLAIM_RE = re.compile(r"equivalent", re.IGNORECASE)


def _is_equivalence(reason: str) -> bool:
    """True only when the reason cell is the bare claim, with nothing beside it."""
    return EQUIVALENCE_CLAIM_RE.fullmatch(reason.strip()) is not None


def _is_approved(signoff: str) -> bool:
    """True only for a sign-off column whose whole cell is one unnegated approval.

    The shape is 'Signed off by <Name>, YYYY-MM-DD' or 'Approved by <Name>,
    YYYY-MM-DD', with one to four capitalized name words and nothing after the
    date: trailing text is a qualification or a revocation, and a placeholder
    or a lowercase word in the name slot signs nothing.
    """
    text = signoff.strip()
    match = APPROVAL_SHAPE_RE.match(text)
    if match is None:
        return False
    # The signed name must be one this gate knows. A free name slot let
    # 'Approved by TODO', 'Approved by N. A.' and 'Approved by Navin Rescinded'
    # sign a row, and each of those excused a survivor.
    if " ".join(match.group("name").split()) not in SIGNERS:
        return False
    try:
        date.fromisoformat(match.group("date"))
    except ValueError:
        # `2026-02-31` and `0000-01-01` have the shape of a date and are not
        # dates; the shape alone signed both.
        return False
    return NEGATIVE_SIGNOFF_RE.search(text) is None


def _signoff(cells: list[str]) -> str:
    """The row's sign-off cell: its last column, once the pipes are stripped.

    Deliberately not the last non-empty cell. A row whose sign-off is blank
    would then read its explanation as a signature, and an unsigned row would
    be approved by its own prose.
    """
    return cells[-1] if cells else ""


def _cells(line: str) -> list[str]:
    """The cells between the unescaped pipes, without the empty ends a table row has.

    Cells are trimmed only with the whitespace the renderer's table scanner
    accepts around a cell: space, tab, vertical tab and form feed. Python's
    Unicode-aware strip would also drop a no-break space, which makes a cell the
    scanner keeps as text, and a header or delimiter line then reads as one the
    page renders as a paragraph.
    """
    parts = [cell.strip(" \t\v\f") for cell in CELL_SPLIT_RE.split(line)]
    if parts and not parts[0]:
        parts = parts[1:]
    if parts and not parts[-1]:
        parts = parts[:-1]
    return parts


# A fence is read only at the margin. An indented fence may open inside a list
# item, where the page ends it with its container and the reader cannot, so an
# indented fence is refused outright rather than modelled. A backtick fence's
# info string cannot hold a backtick.
FENCE_OPEN_RE = re.compile(r"^(?P<fence>`{3,}|~{3,})(?P<info>.*)$")
# A GFM fence closes only on its own character, at least as long as the
# opener, at up to three spaces of indent, with no info string. `\`\`\`python`
# and `    ```` are code content inside the block, not closers.
# A tag name ends where the renderer's spacechar set says it does: space, tab,
# vertical tab, form feed or CR, then `/` or `>`, or the end of the line. A
# narrower lookahead read `<details\f>` as prose though the page renders a
# raw-HTML block. An autolink and `<x` followed by a NBSP start no HTML block.
HTML_START_RE = re.compile(r"^[ \t]*</?[A-Za-z][A-Za-z0-9-]*(?=[ \t\v\f\r/>]|$)|^[ \t]*<[!?]")
INDENTED_FENCE_RE = re.compile(r"^[ \t]+(?:`{3,}|~{3,})")
# A line may hide an HTML block or a fence behind a list marker or a block
# quote, and this reader does not model those containers, so the content after
# them is checked as well. Markers may nest, and only ASCII digits count.
CONTAINER_PREFIX_RE = re.compile(
    r"^[ \t]*(?:>[ \t]*)*(?:(?:[-*+]|[0-9]{1,9}[.)])[ \t]+)*"
)
# CommonMark 4.9: a blank line holds only spaces or tabs. Python's strip() also
# removes a no-break space and other Unicode spaces, which are paragraph text.
BLANK_LINE_RE = re.compile(r"[ \t]*")
# A line that opens a list item or a block quote, at any indent, and whose
# paragraph a following table header could lazily continue. The space after a
# block quote marker is optional (`>x` opens a quote); after a list marker it is
# required, or the line is a thematic break or a setext underline.
CONTAINER_START_RE = re.compile(
    r"[ \t]*(?:>|[-*+](?:[ \t]|$)|[0-9]{1,9}[.)](?:[ \t]|$))"
)
# A GFM footnote definition, which github.com renders as a container that a
# following paragraph line lazily continues.
FOOTNOTE_DEFINITION_RE = re.compile(r" {0,3}\[\^[^\]]+\]:")
# A hidden line is left in the output as this boundary rather than deleted.
BLOCK_BOUNDARY = ""


def _closing_fence(line: str, character: str, length: int) -> bool:
    """True when the line is the fence's own closer."""
    stripped = re.fullmatch(r" {0,3}([" + re.escape(character) + r"]+)[ \t]*", line)
    return stripped is not None and len(stripped.group(1)) >= length


def _fence_opener(line: str) -> tuple[str, int] | None:
    """(character, length) when the line opens a margin fence, else None."""
    opening = FENCE_OPEN_RE.match(line)
    if opening is None:
        return None
    fence = opening.group("fence")
    if fence.startswith("`") and "`" in opening.group("info"):
        return None
    return "`" if fence.startswith("`") else "~", len(fence)


def markup_the_reader_refuses(lines: list[str]) -> str | None:
    """Why this document cannot be read, or None when it can.

    CommonMark gives raw HTML seven kinds of block, a block opens inside a list
    item as well as at the margin, the renderer's whitespace set is its own, and
    a fence in a list is indented. Modelling all of that here produced a reader
    that was wrong in a new way each round, and each miss let a row the page
    shows as raw HTML excuse a survivor. The registry is written as plain
    markdown at the margin, so a document with an indented fence (one inside a
    list item ends with its container, which this reader cannot see), a raw-HTML
    block start at any indent, or an HTML comment is refused whole: the gate
    reports it and a human fixes the file, which is the fail-closed direction. A
    `<` inside a cell is text and is allowed, an indented table row still reads,
    and a fenced example's lines are code, so nothing inside a fence is a block.
    """
    open_fence: tuple[str, int] | None = None
    for number, line in enumerate(lines, start=1):
        if open_fence is not None:
            if _closing_fence(line, *open_fence):
                open_fence = None
            continue
        if INDENTED_FENCE_RE.match(line):
            return (
                f"line {number} opens an indented fence, which may sit inside a list item "
                "whose extent the page decides and this reader does not model, so the "
                "registry cannot be read"
            )
        opener = _fence_opener(line)
        if opener is not None:
            open_fence = opener
            continue
        if FOOTNOTE_DEFINITION_RE.match(line):
            return (
                f"line {number} defines a footnote, which GitHub renders as a container "
                "whose extent this reader does not model, so the registry cannot be read"
            )
        content = CONTAINER_PREFIX_RE.sub("", line)
        if HTML_START_RE.match(content):
            return (
                f"line {number} starts with raw HTML, whose block rules the page applies "
                "and this reader does not model, so the registry cannot be read"
            )
        if "<!--" in line:
            return (
                f"line {number} holds an HTML comment, whose extent the page decides "
                "and this reader does not model, so the registry cannot be read"
            )
        if _fence_opener(content) is not None:
            return (
                f"line {number} opens a fence after a list marker or block quote, which "
                "the page renders and this reader does not model, so the registry cannot "
                "be read"
            )
    return None


def rendered_lines(lines: list[str]) -> list[str]:
    """The lines GFM renders as table rows, with every fenced line a boundary.

    A row copied into a ``` example still looks like a row to a line matcher,
    and kept excusing its survivor though the page shows no such row. The
    fence's lines are replaced by a blank boundary rather than dropped, so a
    row written below the fence touches no table and is reported as a
    paragraph instead of joining the table's last body row.
    """
    rendered: list[str] = []
    open_fence: tuple[str, int] | None = None
    for line in lines:
        if open_fence is not None:
            if _closing_fence(line, *open_fence):
                open_fence = None
            rendered.append(BLOCK_BOUNDARY)
            continue
        opener = _fence_opener(line)
        if opener is not None:
            open_fence = opener
            rendered.append(BLOCK_BOUNDARY)
            continue
        rendered.append(line)
    return rendered


# A table's delimiter row: one or more hyphens in a cell, optionally with a
# leading or trailing colon for alignment.
DELIMITER_CELL_RE = re.compile(r"^:?-+:?$")
# A setext heading's underline: a run of hyphens at up to three spaces of indent
# with only spaces or tabs after it. Anything else on the line (a colon, a
# vertical tab, a form feed) is not an underline, and the table scanner reads it
# as a delimiter row instead.
SETEXT_UNDERLINE_RE = re.compile(r" {0,3}-+[ \t]*\Z")


def _row(line: str) -> str:
    """The line as a table row: up to three spaces of indent do not count."""
    return ROW_INDENT_RE.sub("", line)


def _is_delimiter_row(line: str) -> bool:
    """True when the line has the shape of a table's delimiter row.

    The renderer does not require the outer pipes: `--- | ---` and `--- |` both
    delimit a table. Keyed on a leading pipe, this check missed a note table
    written that way above the header, so the header was read as one of its body
    rows and a survivor was excused by a row the page shows without its sign-off.
    A single cell with an alignment colon (`:---`, `---:`, `:--:`) delimits a
    one-column table too, and the page shows the header as its body row. A cell
    is a delimiter row wherever the scanner reads it, so a vertical tab or form
    feed beside the hyphens keeps it one; only a bare run of hyphens with nothing
    but trailing spaces or tabs is a setext underline.
    """
    indent = len(line) - len(line.lstrip(" "))
    if indent > 3 or line[:1] == "\t":
        return False
    text = line.strip(" \t\v\f")
    if not text:
        return False
    if "|" in text:
        cells = _cells(text)
        return bool(cells) and all(DELIMITER_CELL_RE.fullmatch(cell) for cell in cells)
    if DELIMITER_CELL_RE.fullmatch(text) is None:
        return False
    return SETEXT_UNDERLINE_RE.fullmatch(line) is None


def _tables(lines: list[str]) -> list[tuple[int, list[int]]]:
    """(column count, body line indexes) for each table GFM renders.

    GFM renders a table only from a header row, the delimiter row under it, and
    the `|` lines directly after that. A blank line or any other block ends the
    table, and a row-shaped line below it is a paragraph the page shows as
    text: reading it as a row excused a survivor the page does not record. The
    width comes from the header, so a row with a missing sign-off column is
    reported instead of having its explanation read as a signature.
    """
    tables: list[tuple[int, list[int]]] = []
    starts = _block_starts(lines)
    for index in range(len(lines) - 1):
        header_line = _row(lines[index])
        delimiter_line = _row(lines[index + 1])
        # The shape test runs before the start test so a line that cannot begin
        # a table costs two string checks.
        if (
            header_line.startswith("|")
            and delimiter_line.startswith("|")
            and starts[index]
        ):
            header = _cells(header_line)
            delimiter = _cells(delimiter_line)
            if (
                header
                and header[0].lower() in ("file", "id")
                and len(delimiter) == len(header)
                and all(DELIMITER_CELL_RE.fullmatch(cell) for cell in delimiter)
            ):
                body: list[int] = []
                for position in range(index + 2, len(lines)):
                    if not _row(lines[position]).startswith("|"):
                        break
                    body.append(position)
                tables.append((len(header), body))
    return tables


def _block_starts(lines: list[str]) -> list[bool]:
    """For each line, whether it starts a block rather than continuing a paragraph.

    At the margin a table may interrupt a paragraph: the renderer starts it
    where the paragraph would, so `Prose` without a blank line above still
    renders the table. Inside a list item or block quote the same header line is
    a lazy continuation of the open paragraph, and the page renders no table.
    The reader finds that case by the paragraph run, read with its indentation
    intact: a run that opens a list item or block quote is in a container, and so
    is an indented run, because a list item's later paragraph keeps its marker
    above the blank line. A run holding a table's header and delimiter pair is
    that table's body, so a line below is a body row of it. All three are
    reported rather than read.

    Every run is examined once, so a long run costs its own length however many
    lines of it are candidate headers.
    """
    starts: list[bool] = []
    # None = outside a paragraph run; False = open run; True = blocked run.
    blocked: bool | None = None
    for line in lines:
        if BLANK_LINE_RE.fullmatch(line):
            starts.append(True)
            blocked = None
            continue
        starts.append(blocked is not True)
        if blocked is None:
            blocked = bool(line[:1] in (" ", "\t") or CONTAINER_START_RE.match(line))
        elif _is_delimiter_row(line) or CONTAINER_START_RE.match(line):
            blocked = True
    return starts


def _unusable_row(
    source_path: str,
    problem: str,
    *,
    reason_class: str = "",
) -> Carveout:
    """A Carveout recording why a row or registry could not be applied."""
    return Carveout(
        source_path=source_path,
        sha256="",
        reason_class=reason_class,
        callables=frozenset(),
        mutants=frozenset(),
        approved=False,
        problem=problem,
    )


def parse_registry(path: Path) -> list[Carveout]:
    """Rows of the registry that name a source file under src/.

    Anything else in the document is prose or a non-source row and is skipped.
    A row without a 64-character SHA-256, or whose cell count differs from the
    header's, is returned as unusable (`problem`) rather than dropped: an
    unbound row cannot be verified, and a missing sign-off column must not put
    the explanation in its place, but either fact must reach the gate's report
    so a malformed registry is not read as an empty one.
    """
    try:
        # bytes.decode() always uses the default UTF-8 codec independently of
        # the process locale, and stripping a single leading U+FEFF drops a BOM
        # the way the renderer does. Keeping a BOM on line 1 made anchored rules
        # miss a fenced or raw-HTML first line while the page hid its row.
        text = path.read_bytes().decode().removeprefix(BOM)
    except FileNotFoundError:
        return []
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        # A registry that cannot be read is reported as an unusable row rather
        # than raising out of the gate: a traceback names neither the registry
        # nor the row, and the module promises a reported state. A path with a
        # null byte raises ValueError, which is neither OSError nor a decode
        # error, so it ended the gate in a traceback.
        return [
            _unusable_row(
                str(path),
                f"the registry could not be read ({type(exc).__name__})",
            )
        ]
    # CommonMark's line endings only: str.splitlines also splits on U+2028, a
    # form feed and other separators the renderer treats as text inside a cell.
    raw_lines = re.split(r"\r\n|\r|\n", text)
    refusal = markup_the_reader_refuses(raw_lines)
    if refusal is not None:
        return [_unusable_row(str(path), refusal)]
    # The rendered lines keep their indentation: whether a paragraph run is
    # inside a list item is decided by its indent, and stripping it here would
    # hide that. A table row tolerates up to three spaces of indent, so each
    # structural check reads the line through _row.
    lines = rendered_lines(raw_lines)
    tables = _tables(lines)
    if not tables:
        # A source row with no table to read it by is reported rather than
        # dropped: a registry whose header was renamed or lost its leading pipe
        # must not read as an empty registry.
        return [
            _unusable_row(
                match.group("path"),
                "the table's header row was not found, so its columns cannot be read",
            )
            for match in (SOURCE_ROW_RE.match(_row(line)) for line in lines)
            if match is not None
        ]

    body_columns = {index: columns for columns, body in tables for index in body}
    rows: list[Carveout] = []
    for index, line in enumerate(lines):
        row_match = SOURCE_ROW_RE.match(_row(line))
        if row_match is None:
            continue
        source_path = row_match.group("path")
        if index not in body_columns:
            rows.append(
                _unusable_row(
                    source_path,
                    "it is not in a table body, so the page does not render it as a row",
                )
            )
            continue
        columns = body_columns[index]
        cells = _cells(_row(line))
        if len(cells) != columns:
            rows.append(
                _unusable_row(
                    source_path,
                    f"its {len(cells)} cells do not match the table's {columns}, "
                    "so its sign-off cannot be read",
                )
            )
            continue
        description = cells[1]
        reason = cells[2] if len(cells) > 2 else ""
        # The digest is the tool-signature cell's. Any digest in the line was
        # taken, so an explanation naming the current hash bound a row whose
        # signature cell held none, and a stale signature was never reported.
        digest_match = SHA256_RE.search(cells[3]) if len(cells) > 3 else None
        if digest_match is None:
            rows.append(
                _unusable_row(
                    source_path,
                    "it records no 64-character SHA-256, so it cannot be bound",
                    reason_class=reason,
                )
            )
            continue
        # A callable name, not a mutant id: the ids in the same cell name the
        # excuse, and an id is not a function the file defines.
        callables = frozenset(
            token
            for token in re.findall(r"`([^`]+)`", description)
            if IDENTIFIER_RE.match(token) and mutant_key(token) is None
        )
        # The mutants the row names are the whole of its excuse: a callable-wide
        # grant let a row excuse a survivor nobody had reviewed, which is how an
        # unlisted survivor in `client_relay.run` passed for killed. Only the
        # line-range cell counts: an id mentioned in the explanation may be one
        # the prose says is NOT excused.
        mutants = frozenset(
            key
            for key in (
                mutant_key(m.group("id"), source_path=source_path)
                for m in MUTANT_ID_RE.finditer(description)
            )
            if key is not None
        )
        signoff = _signoff(cells)
        rows.append(
            Carveout(
                source_path=row_match.group("path"),
                sha256=digest_match.group("digest"),
                reason_class=reason,
                callables=callables,
                mutants=mutants,
                # The document's own rule: a new exemption needs independent
                # review before it is active, and a row that records itself as
                # pending has not had one. A pending row may be read, but the
                # gate counts none of its survivors as excused.
                approved=_is_approved(signoff),
            )
        )
    return rows


def excusable_survivors(
    results: list[tuple[str, str, str]],
    carveouts: list[Carveout],
    *,
    repo_root: Path,
) -> tuple[set[str], list[str]]:
    """Which surviving mutants the registry excuses, and which rows are unusable.

    Returns the set of excused mutant names and a list of human-readable problems
    with rows that could not be applied. An unusable row excuses nothing; it is
    reported so a stale registry is visible rather than silently permissive.
    """
    # A pending row has no verdict to apply, so its hash is not checked either:
    # the survivor it would have excused is reported and fails on its own.
    by_path: dict[str, list[Carveout]] = {}
    invalid: list[str] = []
    for row in carveouts:
        if row.problem:
            invalid.append(f"{row.source_path}: carve-out row is unusable: {row.problem}")
            continue
        if row.approved:
            by_path.setdefault(row.source_path, []).append(row)

    verified: dict[str, list[Carveout]] = {}
    for source_path, rows in sorted(by_path.items()):
        target = repo_root / source_path
        # One read decides both facts: `exists()` re-raises every stat error
        # but a missing file on Python 3.11 to 3.13, so a name too long or a
        # directory without search permission ended the gate in a traceback.
        try:
            data = target.read_bytes()
        except FileNotFoundError:
            invalid.append(f"{source_path}: carve-out names a file that does not exist")
            continue
        except (OSError, ValueError) as exc:
            # A path with a null byte raises ValueError rather than OSError, and
            # ended the gate in a traceback instead of reporting the row.
            invalid.append(
                f"{source_path}: the source file could not be read "
                f"({type(exc).__name__}), so no carve-out row can be bound to it"
            )
            continue
        current = hashlib.sha256(data).hexdigest()
        matching = [row for row in rows if row.sha256 == current]
        stale = [row for row in rows if row.sha256 != current]
        if stale:
            invalid.append(
                f"{source_path}: {len(stale)} carve-out row(s) bound to a different "
                f"source hash than the file's current {current[:12]}; they excuse nothing"
            )
        if matching:
            verified[source_path] = matching

    excused: set[str] = set()
    for source_path, mutant_name, status in results:
        if status != "survived":
            continue
        rows = verified.get(source_path)
        if not rows:
            continue
        key = mutant_key(mutant_name, source_path=source_path)
        if key is None:
            continue
        for row in rows:
            if row.is_equivalence and key in row.mutants:
                excused.add(mutant_name)
                break
    return excused, invalid


def pending_rows(carveouts: list[Carveout]) -> list[str]:
    """Messages for equivalence rows still awaiting independent review.

    A pending row fails nothing by itself: it excuses no survivor, so a drop in
    coverage it was written for is reported as a survivor. It is counted here so
    a registry that is nothing but pending rows reads as such rather than as an
    empty one. Non-equivalence rows (such as whole-file tool-incompatible
    exclusions) are not survivor carve-outs and are never flagged as pending.
    """
    counts: dict[str, int] = {}
    for row in carveouts:
        if row.is_equivalence and not row.approved and not row.problem:
            counts[row.source_path] = counts.get(row.source_path, 0) + 1
    return [
        f"{source_path}: {count} carve-out row(s) are pending independent review "
        "and excuse nothing"
        for source_path, count in sorted(counts.items())
    ]

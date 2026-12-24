"""The transcript fixtures are the contract the token meter is measured against.

The fixtures are scrubbed excerpts of real sessions: record types, ids
structure, models, timestamps and every usage field are as recorded, and all
free text is a placeholder. The counts in ``expected.json`` were computed by a
separate one-off script, not by this file and not by the meter, and the README
shows the arithmetic. A meter that returns them is right; a meter that
double-counts a shared id, keeps the last record of an id, double-adds the
cache, reads a cumulative counter or counts a zero-usage record as a call is
wrong. This test keeps the fixtures honest; it is not the meter.
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.journey

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "transcripts"


def _records(name: str) -> list[dict]:
    path = FIXTURES / name
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _expected(name: str) -> dict[str, Any]:
    expected = json.loads((FIXTURES / "expected.json").read_text(encoding="utf-8"))
    return {key: value for key, value in expected[name].items() if key != "shape"}


def _claude_prompt(usage: dict) -> int:
    return (
        int(usage.get("input_tokens") or 0)
        + int(usage.get("cache_read_input_tokens") or 0)
        + int(usage.get("cache_creation_input_tokens") or 0)
    )


def _claude_summary(records: list[dict]) -> dict[str, Any]:
    sizes: list[int] = []
    cache_reads = 0
    compactions = 0
    seen: set[str] = set()
    steps: list[dict[str, int]] = []
    for index, record in enumerate(records):
        if record.get("type") == "summary" or record.get("isCompactSummary"):
            compactions += 1
        if record.get("type") != "assistant":
            continue
        message = record.get("message")
        if not isinstance(message, dict):
            continue
        usage = message.get("usage")
        if not isinstance(usage, dict):
            continue
        # The counting rule falls back to position for a record with no id.
        # No real transcript surveyed has one (see the README), so the fallback
        # is kept for parity with the rule, not exercised by these fixtures.
        identity = str(message.get("id") or f"pos-{index}")
        if identity in seen:
            continue
        seen.add(identity)
        size = _claude_prompt(usage)
        if size:
            sizes.append(size)
            cache_reads += int(usage.get("cache_read_input_tokens") or 0)
            steps.append(
                {
                    "input_tokens": int(usage.get("input_tokens") or 0),
                    "cache_read_input_tokens": int(usage.get("cache_read_input_tokens") or 0),
                    "cache_creation_input_tokens": int(
                        usage.get("cache_creation_input_tokens") or 0
                    ),
                    "output_tokens": int(usage.get("output_tokens") or 0),
                }
            )
    return _summary(steps, sizes, cache_reads, compactions)


def _codex_summary(records: list[dict]) -> dict[str, Any]:
    sizes: list[int] = []
    cache_reads = 0
    compactions = 0
    seen: set[str] = set()
    steps: list[dict[str, int]] = []
    for index, record in enumerate(records):
        if record.get("type") == "summary" or record.get("isCompactSummary"):
            compactions += 1
        if record.get("type") != "token_usage_record":
            continue
        payload = record.get("payload")
        if not isinstance(payload, dict):
            continue
        usage = payload.get("usage")
        if not isinstance(usage, dict):
            continue
        identity = str(
            payload.get("response_id") or payload.get("turn_id") or f"pos-{index}"
        )
        if identity in seen:
            continue
        seen.add(identity)
        size = int(usage.get("input_tokens") or 0)
        if size:
            sizes.append(size)
            cache_reads += int(usage.get("cached_input_tokens") or 0)
            steps.append(
                {
                    "input_tokens": int(usage.get("input_tokens") or 0),
                    "cached_input_tokens": int(usage.get("cached_input_tokens") or 0),
                    "output_tokens": int(usage.get("output_tokens") or 0),
                }
            )
    return _summary(steps, sizes, cache_reads, compactions)


def _summary(
    steps: list[dict[str, int]], sizes: list[int], cache_reads: int, compactions: int
) -> dict[str, Any]:
    return {
        "calls": len(steps),
        "total_prompt_tokens": sum(sizes),
        "total_output_tokens": sum(step["output_tokens"] for step in steps),
        "cache_read_tokens": cache_reads,
        "max_prompt_tokens": max(sizes),
        "min_prompt_tokens": min(sizes),
        "compactions": compactions,
        "steps": steps,
    }


def _assistant_messages(records: list[dict]) -> list[dict]:
    return [
        record["message"]
        for record in records
        if record.get("type") == "assistant" and isinstance(record.get("message"), dict)
    ]


def _usage_payloads(records: list[dict]) -> list[dict]:
    return [
        record["payload"]
        for record in records
        if record.get("type") == "token_usage_record" and isinstance(record.get("payload"), dict)
    ]


def test_direct_session_counts_match_the_independent_manifest() -> None:
    measured = _claude_summary(_records("direct_session.jsonl"))

    assert measured == _expected("direct_session.jsonl")


def test_program_session_counts_match_the_independent_manifest() -> None:
    measured = _codex_summary(_records("program_session.jsonl"))

    assert measured == _expected("program_session.jsonl")


def test_the_manifest_pins_the_numbers_the_readme_shows() -> None:
    direct = _expected("direct_session.jsonl")
    program = _expected("program_session.jsonl")

    assert (direct["calls"], direct["total_prompt_tokens"], direct["total_output_tokens"]) == (
        4,
        430413,
        2673,
    )
    assert (direct["cache_read_tokens"], direct["compactions"]) == (273584, 1)
    assert (program["calls"], program["total_prompt_tokens"], program["total_output_tokens"]) == (
        11,
        2990207,
        13920,
    )
    assert (program["cache_read_tokens"], program["compactions"]) == (2731264, 0)


def test_the_direct_fixture_carries_the_traps_the_meter_must_survive() -> None:
    records = _records("direct_session.jsonl")
    messages = _assistant_messages(records)

    ids = Counter(message["id"] for message in messages)
    assert sorted(ids.values(), reverse=True) == [5, 4, 3, 2, 2, 1, 1, 1], (
        "one API response is written as several records sharing message.id"
    )
    assert sum(_claude_prompt(message["usage"]) for message in messages) == 1285803, (
        "a meter that counts every record instead of every id overcounts"
    )

    positions = [index for index, record in enumerate(records)
                 if record.get("type") == "assistant"
                 and record["message"]["id"] == "msg_fixturemes0003"]
    between = {records[index]["type"] for index in range(positions[0], positions[-1])}
    assert "user" in between, (
        "tool results sit between records of one id, so dedup by adjacency double-counts"
    )

    replayed = [message for message in messages if message["id"] == "msg_fixturemes0002"]
    assert _claude_prompt(replayed[0]["usage"]) == 92001
    assert _claude_prompt(replayed[-1]["usage"]) == 0, (
        "a later record of the same id carries zero usage, so the first record counts"
    )
    last_seen: dict[str, dict] = {}
    for message in messages:
        last_seen[message["id"]] = message["usage"]
    billable_last = [usage for usage in last_seen.values() if _claude_prompt(usage)]
    assert len(billable_last) == 3, "keeping the last record of an id loses a real call"
    assert sum(_claude_prompt(usage) for usage in billable_last) == 338412

    all_zero = [identity for identity in ids
                if not any(_claude_prompt(m["usage"]) for m in messages if m["id"] == identity)]
    assert len(all_zero) == 4, "four responses carry zero usage and are not calls"
    assert {m["model"] for m in messages if m["id"] in all_zero} == {
        "<synthetic>",
        "claude-opus-5-5",
    }

    tool_results = [
        record for record in records
        if record.get("type") == "user"
        and isinstance(record["message"].get("content"), list)
        and any(block.get("type") == "tool_result" for block in record["message"]["content"])
    ]
    assert len(tool_results) == 6
    assert all("usage" not in record["message"] for record in tool_results)

    flagged = [record for record in records if record.get("isCompactSummary")]
    assert [record["type"] for record in flagged] == ["user"], (
        "Claude Code marks a compaction with the flag on a user record"
    )
    boundaries = [record for record in records if record.get("subtype") == "compact_boundary"]
    assert len(boundaries) == 1, "the boundary record is the same compaction, not a second one"
    assert _claude_summary(records)["compactions"] == 1


def test_the_direct_fixture_holds_no_case_that_was_not_observed() -> None:
    records = _records("direct_session.jsonl")

    assert not [record for record in records if record.get("type") == "summary"], (
        "no surveyed transcript has a record of type summary; the README says so"
    )
    assert all(message.get("id") for message in _assistant_messages(records)), (
        "no surveyed transcript has an assistant usage record without message.id"
    )


def test_the_program_fixture_carries_the_traps_the_meter_must_survive() -> None:
    records = _records("program_session.jsonl")
    payloads = _usage_payloads(records)
    expected = _expected("program_session.jsonl")

    assert len({payload["response_id"] for payload in payloads}) == len(payloads) == 11
    turns = Counter(payload["turn_id"] for payload in payloads)
    assert sorted(turns.values()) == [3, 8], (
        "one turn_id spans several responses, so a meter preferring turn_id over "
        "response_id collapses eleven calls into two"
    )
    by_turn: dict[str, dict] = {}
    for payload in payloads:
        by_turn.setdefault(payload["turn_id"], payload)
    assert sum(p["usage"]["input_tokens"] for p in by_turn.values()) == 532175

    with_cache = sum(
        p["usage"]["input_tokens"] + p["usage"]["cached_input_tokens"] for p in payloads
    )
    assert with_cache == 5721471, "input_tokens already include the cached part"
    assert expected["total_prompt_tokens"] == 2990207

    assert sum(p["turn_token_usage"]["input_tokens"] for p in payloads) == 11288194
    assert sum(p["thread_token_usage"]["input_tokens"] for p in payloads) == 17762308, (
        "turn and thread usage are running totals; summing them overcounts"
    )
    last = payloads[-1]["thread_token_usage"]
    assert payloads[0]["thread_token_usage"] == payloads[0]["usage"], (
        "the excerpt starts at the thread's first call"
    )
    assert (last["input_tokens"], last["cached_input_tokens"], last["output_tokens"]) == (
        expected["total_prompt_tokens"],
        expected["cache_read_tokens"],
        expected["total_output_tokens"],
    ), "Codex's own running total agrees with the per-response sum"

    token_counts = [
        record["payload"]["info"] for record in records
        if record.get("type") == "event_msg" and record["payload"].get("type") == "token_count"
    ]
    assert len(token_counts) == 11
    assert sum(info["last_token_usage"]["input_tokens"] for info in token_counts) == 2990207, (
        "token_count events repeat each call's usage under another type, so a meter "
        "that reads both types counts every call twice"
    )
    assert _codex_summary(records)["calls"] == 11


def test_every_fixture_is_declared_and_every_recorded_one_names_its_source() -> None:
    """A reader of ``expected.json`` has to be able to tell which numbers came
    from a real session and which were computed. A fixture that PROVENANCE.json
    does not declare, or a recorded one that does not say where it came from,
    leaves that unanswerable."""
    provenance = json.loads((FIXTURES / "PROVENANCE.json").read_text(encoding="utf-8"))
    declared = provenance["files"]

    on_disk = {
        path.name
        for path in FIXTURES.iterdir()
        if path.is_file() and path.name != "PROVENANCE.json"
    }
    assert set(declared) == on_disk, "PROVENANCE.json and the fixture directory disagree"
    for name, entry in declared.items():
        assert entry["kind"] in {"recorded", "synthetic"}, name
        if entry["kind"] == "recorded":
            assert entry.get("source"), f"{name} is recorded and does not say from where"


def test_the_program_fixture_holds_no_case_that_was_not_observed() -> None:
    payloads = _usage_payloads(_records("program_session.jsonl"))

    assert all(payload.get("response_id") for payload in payloads), (
        "no surveyed Codex row lacks response_id, so the turn_id fallback never fires"
    )
    assert all(int(payload["usage"]["input_tokens"]) for payload in payloads), (
        "no surveyed Codex row has zero input tokens"
    )

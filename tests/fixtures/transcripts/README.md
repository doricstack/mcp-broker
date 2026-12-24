# Transcript fixtures

Scrubbed captures of real sessions, for the token meter of the code-execution
surface (task 3.1 of that plan, held in the shared docs directory). Two shapes,
two sets of arithmetic, one question each: what a direct tool-calling session
costs against what a program that makes the same calls costs.

## Where they come from

Captured on 2026-11-22 from local session transcripts:

| File | Source kind | Session date (UTC) | What was kept |
|---|---|---|---|
| `direct_session.jsonl` | a Claude Code CLI session transcript | 2026-11-02 | 29 records: the `user`, `assistant` and `system` records of eight windows of one session, in recorded order |
| `program_session.jsonl` | a Codex CLI rollout | 2026-11-16 | 37 records: every `token_usage_record` of one thread (all 11, from its first call), the `token_count` events, the turn start, context and end events, and the response item written just before each usage row |
| `expected.json` | both | | the exact counts a correct meter returns |

The excerpts are not contiguous: record types the meter never reads
(attachments, titles, mode and setting records, most response items) were left
out. Record types, subtypes, key names, timestamps, model names, stop reasons,
Codex `ordinal` values and every usage and token field are as recorded. Every
id was replaced by a pseudonym that keeps equality, so records that shared an
id still share one, and keeps the `msg_`, `toolu_`, `resp_` and `call_`
prefixes. All free text (prompts, replies, thinking, tool names, tool inputs,
tool results, summaries, cwd, branch) is a neutral placeholder. Both files
passed `redact-local-llm-jsonl.py --dry-run` with zero hits (the same scan
found both secrets planted in a control file), and a scan for personal names,
email addresses, home paths and company or client names found none.

## Counting rules (the shared session-context report's, restated here)

- Claude: one API response is several records sharing `message.id`, so count
  each id once, from the first record seen. Prompt size is `input_tokens` +
  `cache_read_input_tokens` + `cache_creation_input_tokens`. An id whose prompt
  size is zero is not a call.
- Codex: `token_usage_record.payload.usage.input_tokens` already includes the
  cached part, so it is the prompt size on its own; adding
  `cached_input_tokens` double-counts. Identity is `payload.response_id`,
  falling back to `turn_id`.
- A record with `type == "summary"` or `isCompactSummary` is a compaction.

## Cases each file carries

`direct_session.jsonl`, 19 assistant records over 8 ids:

- One response written as 5, 4, 3, 2 and 2 records sharing `message.id`.
  Summing every record gives 1285803 prompt tokens instead of 430413.
- Tool results sitting between records of one id, so dedup by adjacency fails.
- A later replay of an earlier id with zero usage: keeping the last record of
  an id instead of the first gives 3 calls and 338412 tokens.
- Four responses whose every record has zero usage (two `<synthetic>`, two
  `claude-opus-5-5`): not calls.
- Six tool-result records, none carrying usage.
- One compaction: a `system` record with subtype `compact_boundary`, then the
  `user` record with `isCompactSummary`. Only the flag counts, so 1.

`program_session.jsonl`, 11 usage rows over 2 turns:

- One `turn_id` spans 8 responses and another spans 3, each with its own
  `response_id`: a meter that prefers `turn_id` finds 2 calls (532175 tokens).
- Adding `cached_input_tokens` to `input_tokens` gives 5721471 instead of
  2990207.
- `turn_token_usage` and `thread_token_usage` are running totals: summing them
  gives 11288194 and 17762308.
- Each call's usage is repeated in an `event_msg` of type `token_count`, so a
  meter that reads both types counts every call twice.
- Codex's own running total on the last row (`thread_token_usage`) is 2990207
  input, 2731264 cached and 13920 output, matching the per-response sums: an
  independent check on the arithmetic below.

## Not observed

Searched on 2026-11-22: 9601 top-level Claude Code session transcripts, 12822
Claude transcripts counting subagent transcripts and a second profile,
and 3275 `token_usage_record` rows in 241 Codex rollouts. None of these occur,
so no fixture holds them:

- a Claude record with `type == "summary"` (none in 12822);
- a Claude assistant usage record without `message.id` (none in 12822), and so
  no id-less zero-usage record before an id-less billable one;
- a Claude usage block on a record of another type (none in 9601);
- a Codex usage row with a repeated `response_id`;
- a Codex usage row with zero `input_tokens`;
- a Codex usage row without `response_id`, so the `turn_id` fallback never
  fires.

Codex writes compactions as records of type `compacted` (5 seen). The counting
rule does not recognize that type, and this excerpt holds none, so Codex
compactions are not pinned here.

## The arithmetic

Computed by a one-off script that is neither the meter nor the contract test:
it keeps the first usage seen per id, drops zero prompt sizes and sums.

Claude, prompt = input + cache read + cache creation:

| id | prompt | output | cache read |
|---|---|---|---|
| `msg_fixturemes0002` | 2 + 26579 + 65420 = 92001 | 272 | 26579 |
| `msg_fixturemes0003` | 2 + 106928 + 1134 = 108064 | 512 | 106928 |
| `msg_fixturemes0007` | 2 + 26579 + 86919 = 113500 | 97 | 26579 |
| `msg_fixturemes0008` | 2 + 113498 + 3348 = 116848 | 1792 | 113498 |

- calls 4; compactions 1
- total prompt 92001 + 108064 + 113500 + 116848 = 430413
- total output 272 + 512 + 97 + 1792 = 2673
- cache read 26579 + 106928 + 26579 + 113498 = 273584
- max 116848, min 92001

Codex, prompt = `input_tokens`:

| response | prompt | output | cached |
|---|---|---|---|
| `resp_fixtureres0001` | 258308 | 73 | 257024 |
| `resp_fixtureres0002` | 264707 | 5542 | 258176 |
| `resp_fixtureres0003` | 270459 | 86 | 270080 |
| `resp_fixtureres0004` | 272017 | 686 | 270336 |
| `resp_fixtureres0005` | 272749 | 145 | 272512 |
| `resp_fixtureres0006` | 272906 | 311 | 272768 |
| `resp_fixtureres0007` | 273405 | 70 | 273024 |
| `resp_fixtureres0008` | 273487 | 97 | 273280 |
| `resp_fixtureres0009` | 273867 | 65 | 28288 |
| `resp_fixtureres0010` | 276028 | 6099 | 273792 |
| `resp_fixtureres0011` | 282274 | 746 | 281984 |

- calls 11; compactions 0
- total prompt 258308 + 264707 + 270459 + 272017 + 272749 + 272906 + 273405 +
  273487 + 273867 + 276028 + 282274 = 2990207
- total output 73 + 5542 + 86 + 686 + 145 + 311 + 70 + 97 + 65 + 6099 + 746 =
  13920
- cache read 257024 + 258176 + 270080 + 270336 + 272512 + 272768 + 273024 +
  273280 + 28288 + 273792 + 281984 = 2731264
- max 282274, min 258308

## Handing these to the meter

The meter reads a path, not a package. Point it at this directory (or copy the
files into the llm-shared test tree) and assert against `expected.json`.

"""A call guard run as a real process, steered by files in one directory.

``python call_guard_program.py <directory>`` records what it was given in
``calls.jsonl`` and then follows ``rules.json``, which maps a tool name to what
the guard does for it:

| key | effect |
|---|---|
| ``exit`` | the exit code (0 when absent) |
| ``stderr`` | text written to stderr |
| ``refuse_after`` | allow this many calls of the tool, then exit 1 |
| ``wait_for`` | do not answer until this file exists in the directory |
| ``child`` | start a child that ignores SIGTERM and holds stderr, then never answer |

A test asserts on the record, so it sees the process's own view of its input,
environment and arguments.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

STUBBORN_CHILD = (
    "import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);print('up',flush=True);"
    "time.sleep(60)"
)


def main() -> int:
    directory = Path(sys.argv[1])
    request = json.loads(sys.stdin.buffer.read())
    with (directory / "calls.jsonl").open("a", encoding="utf-8") as log:
        log.write(json.dumps({"request": request, "environment": dict(os.environ)}) + "\n")
    rules_path = directory / "rules.json"
    rules = json.loads(rules_path.read_text(encoding="utf-8")) if rules_path.exists() else {}
    rule: dict[str, Any] = rules.get(request["tool"], {})
    if "child" in rule:
        child = subprocess.Popen(
            [sys.executable, "-c", STUBBORN_CHILD], stdout=subprocess.PIPE
        )
        assert child.stdout is not None
        child.stdout.readline()
        (directory / "pids.json").write_text(json.dumps([os.getpid(), child.pid]))
        time.sleep(60)
    while "wait_for" in rule and not (directory / rule["wait_for"]).exists():
        time.sleep(0.01)
    sys.stderr.write(rule.get("stderr", ""))
    if "refuse_after" in rule:
        seen = [call["tool"] for call in recorded_requests(directory)].count(request["tool"])
        return 1 if seen > rule["refuse_after"] else 0
    return int(rule.get("exit", 0))


def guard_command(directory: Path) -> list[str]:
    return [sys.executable, str(Path(__file__).resolve()), str(directory)]


def write_rules(directory: Path, rules: dict[str, dict[str, Any]]) -> None:
    (directory / "rules.json").write_text(json.dumps(rules), encoding="utf-8")


def recorded_calls(directory: Path) -> list[dict[str, Any]]:
    log = directory / "calls.jsonl"
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


def recorded_requests(directory: Path) -> list[dict[str, Any]]:
    return [call["request"] for call in recorded_calls(directory)]


if __name__ == "__main__":
    raise SystemExit(main())

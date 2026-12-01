"""Refuse to install into a venv whose package another checkout installed.

A worktree can reach the primary checkout's venv, and `pip install -e .` there
repoints the running broker at the worktree's source.
"""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname

LOGGER = logging.getLogger(__name__)

RECORDS = "lib/python*/site-packages/mcp_broker-*.dist-info/direct_url.json"


def editable_source(record: Path) -> Path | None:
    """The directory an editable install points at, or None for any other install."""
    data = json.loads(record.read_text(encoding="utf-8"))
    if not data.get("dir_info", {}).get("editable"):
        return None
    return Path(url2pathname(urlsplit(data["url"]).path))


def refusal(venv: Path, root: Path) -> str | None:
    for record in sorted(venv.glob(RECORDS)):
        try:
            source = editable_source(record)
        except (OSError, ValueError, KeyError, AttributeError) as error:
            return f"cannot read the install record {record}: {error}"
        if source is None or not source.is_dir() or source.samefile(root):
            continue
        return (
            f"{venv} is installed from {source}, not {root}. "
            "Run this from that checkout, or pass VENV_DIR for a venv of this one."
        )
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--venv", type=Path, required=True)
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args(argv)
    reason = refusal(args.venv, args.root)
    if reason is None:
        return 0
    LOGGER.error("%s", reason)
    return 1


if __name__ == "__main__":
    logging.basicConfig(format="%(message)s")
    raise SystemExit(main())

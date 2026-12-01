"""Process-group watchdog helpers."""

from __future__ import annotations

from mcp_broker.process_table import group_rows


def sample_process_group_cpu_percent(pgid: int) -> float:
    return _cpu_percent(group_rows(pgid, ("pcpu=",)), 2)


def sample_process_group_memory_mb(pgid: int) -> float | None:
    return _memory_mb(group_rows(pgid, ("rss=",)), 2)


def sample_process_group(pgid: int) -> tuple[float, float | None]:
    """CPU percent and resident MB of the group, from one listing."""
    rows = group_rows(pgid, ("pcpu=", "rss="))
    return _cpu_percent(rows, 2), _memory_mb(rows, 3)


def _cpu_percent(rows: list[list[str]] | None, column: int) -> float:
    return sum((float(fields[column]) for fields in rows or []), 0.0)


def _memory_mb(rows: list[list[str]] | None, column: int) -> float | None:
    if not rows:
        return None
    return sum(float(fields[column]) for fields in rows) / 1024

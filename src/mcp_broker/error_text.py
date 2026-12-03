"""Upstream error text, cut short before it is logged or kept in a status snapshot."""

from __future__ import annotations

# An upstream can answer with a whole page, and its error text can repeat a
# caller's argument back. The log and the snapshot keep this much of it; the
# caller still receives all of it.
ERROR_TEXT_CHARS = 500


def bounded_error_text(error: BaseException | str) -> str:
    # An error that says which part of it the broker wrote keeps only that part.
    log_text = getattr(error, "log_text", None)
    text = log_text if isinstance(log_text, str) else str(error)
    if len(text) <= ERROR_TEXT_CHARS:
        return text
    return f"{text[:ERROR_TEXT_CHARS]}... [{len(text)} chars]"

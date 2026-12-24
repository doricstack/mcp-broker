"""A scriptable MCP server on stdio, run as a real subprocess.

The broker spawns this program exactly as it spawns any upstream. One tool
catalog carries every outcome a caller has to survive:

| tool | behavior |
|---|---|
| ``echo`` | returns the ``message`` argument as text |
| ``big`` | returns ``bytes`` characters (100000 by default) |
| ``hang`` | never answers, so the caller's timeout path runs |
| ``crash`` | exits with ``code`` (1 by default) without answering |
| ``garbage`` | writes one line that is not JSON |

Every request received is appended to ``requests.jsonl`` in the broker's
upstream state directory, so a test asserts what the upstream saw.

``main`` takes its streams and environment as arguments so the same code runs
under a real subprocess and under a test that drives the reader directly. The
defaults are the real stdin, stdout and process environment.
"""

from __future__ import annotations

from copy import deepcopy
import json
import math
import os
from pathlib import Path
import sys
import time
from typing import Any, Mapping, TextIO

from mcp_broker.protocol import SUPPORTED_PROTOCOL_VERSIONS
from mcp_broker.schema import DEFAULT_SOCKET_MAX_REQUEST_BYTES

BIG_DEFAULT_BYTES = 100_000
# The broker's socket ceiling bounds the client's request bytes. What arrives
# here is the broker's re-encoding of the payload (upstream_stdio
# ``_write_request``: ``json.dumps(payload, sort_keys=True)``, so ensure_ascii
# and the default ``", "`` / ``": "`` separators). Three shapes grow:
#
# - a raw DEL (U+007F) is one client byte and ``\u007f`` on the wire, six
#   output characters per input byte, the widest; it is the only character
#   below 0x80 that ensure_ascii escapes and the strict parser accepts. Those
#   below 0x20 re-encode wider per character but cannot arrive raw, because
#   the strict ``json.loads`` refuses an unescaped one. Measured at 11.00 MiB
#   of DEL padding arriving as 66.00 Mi characters;
# - a 2-byte UTF-8 character becomes six ``\uXXXX`` characters and a 4-byte
#   one twelve, three output characters per input byte;
# - a number the client writes in exponent form is parsed as a float and
#   written back expanded: ``1e15`` (four characters, five with its comma)
#   becomes ``1000000000000000.0`` plus the separator's space (twenty
#   characters), four times. ``1e16`` and above already print in exponent
#   form, and no shorter float token expands further. Measured at 13.00 MiB
#   of float-shaped padding arriving as 52.00 Mi characters.
#
# No request the broker accepts can therefore arrive at more than six times
# the ceiling plus the broker's own envelope. Past that the line came from
# something that is not the broker and is refused rather than buffered.
WIRE_EXPANSION = 6
BROKER_ENVELOPE_HEADROOM_CHARS = 64 * 1024
MAX_REQUEST_CHARS = (
    WIRE_EXPANSION * DEFAULT_SOCKET_MAX_REQUEST_BYTES
    + BROKER_ENVELOPE_HEADROOM_CHARS
)
MAX_FILLER_BYTES = 1_048_576
FILLER = "0123456789"
HANG_SECONDS = 3600.0
UNPRINTABLE = "<unprintable>"
# The codec of every line appended to requests.jsonl. A contract test pins the
# exact spelling.
WIRE_ENCODING = "utf-8"
TOOLS: tuple[dict[str, Any], ...] = (
    {
        "name": "echo",
        "description": "Return the message argument.",
        "inputSchema": {
            "type": "object",
            "properties": {"message": {"type": "string"}},
            "required": ["message"],
        },
    },
    {
        "name": "big",
        "description": "Return a text block of the requested size.",
        "inputSchema": {
            "type": "object",
            "properties": {"bytes": {"type": "integer"}},
        },
    },
    {
        "name": "hang",
        "description": "Accept the call and never answer.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "crash",
        "description": "Exit without answering.",
        "inputSchema": {
            "type": "object",
            "properties": {"code": {"type": "integer"}},
        },
    },
    {
        "name": "garbage",
        "description": "Write one line that is not JSON.",
        "inputSchema": {"type": "object", "properties": {}},
    },
)


def main(
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    environ: Mapping[str, str] | None = None,
    *,
    hang_seconds: float = HANG_SECONDS,
) -> int:
    reader = sys.stdin if stdin is None else stdin
    writer = sys.stdout if stdout is None else stdout
    environment = os.environ if environ is None else environ
    state_root = environment.get("MCP_BROKER_UPSTREAM_STATE_DIR")
    if not state_root:
        # The broker always sets this. Refusing beats writing requests.jsonl
        # wherever the process happened to start.
        sys.stderr.write(
            "MCP_BROKER_UPSTREAM_STATE_DIR must name the directory for requests.jsonl\n"
        )
        return 2
    state_dir = Path(state_root)
    state_dir.mkdir(parents=True, exist_ok=True)
    log_path = state_dir / "requests.jsonl"
    while True:
        # A bounded read: readline with no size buffers an unterminated line
        # until the producer stops, which a producer that never writes a
        # newline never does.
        line = reader.readline(MAX_REQUEST_CHARS + 1)
        if not line:
            break
        if len(line) > MAX_REQUEST_CHARS:
            sys.stderr.write(
                f"a request line past {MAX_REQUEST_CHARS} characters was refused\n"
            )
            return 2
        payload = _parse_request(line)
        if payload is None:
            continue
        _record(log_path, payload)
        method = payload.get("method")
        if method == "initialize":
            _write(writer, _initialize_response(payload))
        elif method == "notifications/initialized":
            continue
        elif method == "tools/list":
            _write(writer, _tools_response(payload))
        elif method == "tools/call":
            exit_code = _serve_call(payload, writer, hang_seconds=hang_seconds)
            if exit_code is not None:
                return exit_code
        else:
            # A notification has no id, so a reply to it is an unsolicited
            # extra response on the wire. Only a request is answered.
            if "id" in payload:
                _write(writer, _unknown_method_response(payload))
    return 0


def _parse_request(line: str) -> dict[str, Any] | None:
    try:
        payload = json.loads(line)
    except (ValueError, RecursionError):
        # JSONDecodeError covers a malformed line; a number past the decoder's
        # digit limit raises a bare ValueError from the int conversion, and
        # nesting past its depth raises RecursionError. Each is a line this
        # server skips, not a reason to stop serving.
        return None
    return payload if isinstance(payload, dict) else None


def _serve_call(
    payload: dict[str, Any],
    writer: TextIO,
    *,
    hang_seconds: float,
) -> int | None:
    params = payload.get("params")
    params = params if isinstance(params, dict) else {}
    name = params.get("name")
    arguments = params.get("arguments")
    arguments = arguments if isinstance(arguments, dict) else {}
    if name == "hang":
        time.sleep(hang_seconds)
        return None
    if name == "crash":
        code = arguments.get("code")
        return code if isinstance(code, int) else 1
    if name == "garbage":
        writer.write("not json\n")
        writer.flush()
        return None
    if name == "echo":
        _write(writer, _call_response(payload, describe(arguments.get("message", ""))))
        return None
    if name == "big":
        size = arguments.get("bytes")
        try:
            text = filler(size if isinstance(size, int) else BIG_DEFAULT_BYTES)
        except ValueError as exc:
            _write(writer, _error_response(payload, -32602, str(exc)))
            return None
        _write(writer, _call_response(payload, text))
        return None
    _write(
        writer,
        _error_response(payload, -32602, f"unknown tool: {describe(name)}"),
    )
    return None


def filler(size: int) -> str:
    """``size`` characters of filler, empty for zero or less.

    A size past ``MAX_FILLER_BYTES`` raises, so a caller that asks for more
    than a typed result can hold gets a JSON-RPC error, not a crash.
    """
    if size > MAX_FILLER_BYTES:
        raise ValueError(f"a filler larger than {MAX_FILLER_BYTES} bytes is refused")
    whole, remainder = divmod(max(size, 0), len(FILLER))
    return FILLER * whole + FILLER[:remainder]


def strict_json(value: Any) -> str:
    """The one line this server writes for ``value``, with no non-finite number.

    ``json`` writes NaN and Infinity as bare literals by default. The text is
    parsed back with a constant hook that refuses them, so what is checked is
    the exact text that would go out rather than an encoder flag, which a sweep
    can set to a falsy equivalent. A float used as a mapping key never reaches
    the text as a bare token, because the encoder writes it quoted, so the keys
    are checked on the copy this function writes.
    """
    line = json.dumps(_plain_copy(value), sort_keys=True)
    json.loads(line, parse_constant=_refuse_non_finite)
    return line


def _plain_copy(value: Any) -> Any:
    """One snapshot of ``value``, with every mapping key checked exactly once.

    The copy is what gets written, so a mapping whose ``items()`` answers
    differently the second time cannot put a key on the wire that the check
    never saw. The walk uses an explicit stack, so a reply nested deeper than
    the Python stack still goes out as long as the encoder can write it. A
    container reached twice is copied once, so a shared subtree stays shared
    and a cycle becomes one the encoder refuses, as it always was.
    """
    if not isinstance(value, (dict, list, tuple)):
        return value
    root: Any = {} if isinstance(value, dict) else []
    # The source object is kept beside its copy, so an id cannot be reused by a
    # temporary a stateful items() hands out once and drops.
    copies: dict[int, tuple[Any, Any]] = {id(value): (value, root)}
    pending: list[tuple[Any, Any]] = [(value, root)]
    while pending:
        source, out = pending.pop()
        if isinstance(source, dict):
            for key, item in source.items():
                if isinstance(key, float) and not math.isfinite(key):
                    _refuse_non_finite(json.dumps(key))
                out[key] = _copied(item, copies, pending)
        else:
            for item in source:
                out.append(_copied(item, copies, pending))
    return root


def _copied(
    item: Any, copies: dict[int, tuple[Any, Any]], pending: list[tuple[Any, Any]]
) -> Any:
    """The copy of ``item``, made and queued the first time it is reached."""
    if not isinstance(item, (dict, list, tuple)):
        return item
    entry = copies.get(id(item))
    if entry is None:
        child: Any = {} if isinstance(item, dict) else []
        copies[id(item)] = (item, child)
        pending.append((item, child))
    else:
        child = entry[1]
    return child


def _refuse_non_finite(name: str) -> float:
    """Reject a NaN or infinity token that the encoder wrote."""
    raise ValueError(f"{name} is not a number this server writes")


def _record(log_path: Path, payload: dict[str, Any]) -> None:
    record: dict[str, Any] = {
        "method": payload.get("method"),
        "params": payload.get("params"),
        "has_id": "id" in payload,
        "params_recorded": True,
    }
    try:
        line = strict_json(record)
    except (ValueError, RecursionError):
        # A body deep enough to parse but too deep to write is still a request
        # this server answers. The call is what the log exists to show, so the
        # record stays and only what cannot be written is dropped, marked as
        # dropped. A method deep enough to fail is not a method name at all.
        record["params"] = None
        record["params_recorded"] = False
        if not isinstance(record["method"], str):
            record["method"] = None
        line = json.dumps(record, sort_keys=True)
    # Appended as bytes: the line is JSON with its non-ASCII escaped, so the
    # encoding is fixed at the call site and there is no default-equal keyword
    # argument for a sweep to replace with an equivalent one.
    with log_path.open("ab") as handle:
        handle.write(line.encode(WIRE_ENCODING) + b"\n")


def _unknown_method_response(payload: dict[str, Any]) -> dict[str, Any]:
    """The reply to a method this server does not offer.

    The method is described rather than formatted straight in, because a body
    the decoder accepted can be too deep to print.
    """
    return _error_response(
        payload, -32601, f"unknown method: {describe(payload.get('method'))}"
    )


def describe(value: Any) -> str:
    """Render request data as text, or a placeholder when it cannot be rendered.

    ``str`` recurses on a nested list or dict, so a body the decoder accepted
    can still be too deep to print. A server that died inside a message would
    stop answering everything after it, so the call gets a placeholder instead.
    """
    try:
        return str(value)
    except Exception:
        # Any __str__ that raises is a value this server cannot print, not a
        # reason to stop serving: RecursionError on a deep body is the common
        # one, and a RuntimeError from a custom repr is the same class.
        return UNPRINTABLE


def _write(writer: TextIO, response: dict[str, Any]) -> None:
    try:
        # strict_json refuses Infinity and NaN, which json writes into
        # otherwise: a caller sending 1e400 as an id parses to inf, and a
        # strict client would reject the reply.
        line = strict_json(response)
    except (ValueError, RecursionError):
        # The reply is unencodable, so the client hears an internal error. The
        # id it goes back with is the one the reply carries, which is the
        # request's id at every call site; the value that failed may be that id
        # itself, so it is written strictly and a null id is the last resort.
        error: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": response.get("id"),
            "error": {"code": -32603, "message": "the reply could not be written"},
        }
        try:
            line = strict_json(error)
        except (ValueError, RecursionError):
            error["id"] = None
            line = json.dumps(error, sort_keys=True)
    writer.write(line + "\n")
    writer.flush()


def _initialize_response(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": payload.get("id"),
        "result": {
            "protocolVersion": SUPPORTED_PROTOCOL_VERSIONS[0],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "scripted-upstream", "version": "0.0.1"},
        },
    }


def _tools_response(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": payload.get("id"),
        "result": {"tools": deepcopy(TOOLS)},
    }


def _call_response(payload: dict[str, Any], text: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": payload.get("id"),
        "result": {"content": [{"type": "text", "text": text}]},
    }


def _error_response(payload: dict[str, Any], code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": payload.get("id"),
        "error": {"code": code, "message": message},
    }


if __name__ == "__main__":
    raise SystemExit(main())

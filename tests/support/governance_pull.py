"""Signed bundles, assignment decisions and a loopback bundle source.

The governance pull accepts a file path or a localhost URL, so a real HTTP
server on a loopback port is the production shape of a remote source.
"""

from __future__ import annotations

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
from typing import Any, Iterator

from tests.support.bundles import minimal_bundle, write_signed_bundle


AUTH_REF = "env:GOVERNANCE_FETCH_TOKEN"


def assigned_bundle(
    directory: Path,
    *,
    bundle_id: str = "personal-local",
    version: str = "2026.07.01",
    assignment_id: str = "team-stable-ring",
) -> tuple[Path, dict[str, Any]]:
    """Write a signed bundle and return it with the decision that assigns it."""
    directory.mkdir(parents=True, exist_ok=True)
    bundle = minimal_bundle()
    bundle["bundle_id"] = bundle_id
    bundle["version"] = version
    bundle_path = write_signed_bundle(directory / "bundle.json", bundle)
    loaded = json.loads(bundle_path.read_text(encoding="utf-8"))
    decision = {
        "schema_version": 1,
        "assignment_id": assignment_id,
        "target": {
            "bundle_id": loaded["bundle_id"],
            "version": loaded["version"],
            "channel": loaded["channel"],
            "digest": {
                "algorithm": loaded["checksum"]["algorithm"],
                "value": loaded["checksum"]["value"],
            },
        },
        "changed_runtime_state": False,
    }
    return bundle_path, decision


def approval(decision: dict[str, Any]) -> dict[str, Any]:
    """Return a complete local approval for one assignment decision."""
    return {
        "schema_version": 1,
        "approved": True,
        "approved_by": "release-manager",
        "reason": "approved governance bundle rollout",
        "assignment_id": decision["assignment_id"],
        "target": decision["target"],
    }


def write_json(path: Path, payload: dict[str, Any]) -> Path:
    """Write one JSON document as UTF-8 without escaping non-ASCII text."""
    path.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    return path


def entry_names(directory: Path) -> list[str]:
    """Return the sorted names of everything directly inside a directory."""
    return sorted(entry.name for entry in directory.iterdir())


@contextmanager
def serving(handler: type[BaseHTTPRequestHandler]) -> Iterator[str]:
    """Serve one handler class on a loopback port and yield its base URL."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def bundle_source(
    payload: bytes,
    seen_headers: list[dict[str, str]],
) -> type[BaseHTTPRequestHandler]:
    """Return a handler that answers every GET with the payload.

    Each request's headers are appended to seen_headers, keyed in lower case,
    because HTTP header names carry no case.
    """

    class _BundleSource(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen_headers.append({name.lower(): value for name, value in self.headers.items()})
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            return

    return _BundleSource

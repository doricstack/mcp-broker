"""The client library's contract, pinned where it was only implied.

The shim is the surface every MCP host sees. Two promises it makes had no test:
a session id with a shape and a lifetime, and a socket path a person can write
in a shell. The tests drive the shim's own defaults and the CLI as a real
subprocess against a real Unix socket, and fail when a promise is dropped.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

from mcp_broker.client import ClientShim
from tests.unit.test_client_shim_contract import FakeBrokerSocket, _socket_path


def test_the_default_session_id_is_32_lowercase_hex(tmp_path: Path) -> None:
    """Per-session isolation and session close are keyed on this id."""
    session_id = ClientShim(socket_path=_socket_path(tmp_path)).session_id

    assert len(session_id) == 32
    assert session_id == session_id.lower()
    assert all(character in "0123456789abcdef" for character in session_id)


def test_two_shims_get_different_session_ids(tmp_path: Path) -> None:
    socket_path = _socket_path(tmp_path)

    first = ClientShim(socket_path=socket_path).session_id
    second = ClientShim(socket_path=socket_path).session_id

    assert first != second


def test_the_cli_gives_the_host_a_session_id_of_the_pinned_shape(
    tmp_path: Path,
) -> None:
    """Every host gets its id from the CLI's own default, never from a flag."""
    socket_path = _socket_path(tmp_path)
    response = b'{"jsonrpc":"2.0","id":"call","result":{"content":[]}}\n'

    with FakeBrokerSocket(socket_path, response) as broker:
        completed = subprocess.run(
            [sys.executable, "-m", "mcp_broker.client", "--socket-path", str(socket_path)],
            input=b'{"jsonrpc":"2.0","id":"call","method":"tools/call",'
                  b'"params":{"name":"broker.status"}}\n',
            capture_output=True,
            check=False,
        )

    assert completed.returncode == 0
    sent = json.loads(broker.received.decode("utf-8"))
    session_id = sent["params"]["broker_session_id"]
    assert len(session_id) == 32
    assert session_id == session_id.lower()
    assert all(character in "0123456789abcdef" for character in session_id)


def test_a_tilde_socket_path_expands_at_the_cli(tmp_path: Path) -> None:
    """`docs/add-profile.md` writes the path with a tilde; the CLI must accept it."""
    environment = dict(os.environ)
    environment["HOME"] = str(tmp_path)
    completed = subprocess.run(
        [sys.executable, "-m", "mcp_broker.client", "--socket-path", "~/missing.sock"],
        input=b'{"jsonrpc":"2.0","id":1,"method":"initialize"}\n',
        capture_output=True,
        env=environment,
        check=False,
    )

    stderr = completed.stderr.decode("utf-8")
    assert completed.returncode == 1
    assert str(tmp_path / "missing.sock") in stderr
    assert "~/" not in stderr

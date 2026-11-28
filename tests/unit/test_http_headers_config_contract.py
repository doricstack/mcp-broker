"""`http_headers` in the config: a header mapped onto an env or env_files target.

The value never sits in the config, so the parse is where both halves are
checked: the header name must be a token and the target must exist.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.support.repo_paths import repo_root

pytestmark = pytest.mark.unit


def _write_config(tmp_path: Path, upstream: str) -> Path:
    path = tmp_path / "broker.yaml"
    path.write_text(
        "schema_version: 1\n"
        "runtime:\n"
        f"  root: {tmp_path / 'root'}\n"
        "broker:\n"
        "  identity:\n"
        "    broker_id: unit-test\n"
        "upstreams:\n"
        "  remote:\n"
        f"{upstream}"
    )
    return path


HTTP_UPSTREAM = (
    "    transport: http\n"
    "    command: https://example.invalid/mcp\n"
    "    profiles:\n"
    "      - manual-test\n"
)
HEADER_TARGET_ENV = "    env:\n      ACCESS_CLIENT_ID: UNIT_ACCESS_CLIENT_ID\n"


def test_a_header_maps_to_the_env_target_it_reads(tmp_path: Path) -> None:
    from mcp_broker.config import BrokerConfig

    path = _write_config(
        tmp_path,
        HTTP_UPSTREAM
        + HEADER_TARGET_ENV
        + "    http_headers:\n"
        "      CF-Access-Client-Id: ACCESS_CLIENT_ID\n",
    )

    config = BrokerConfig.from_file(path)

    upstream = config.upstreams["remote"]
    assert upstream.http_headers == {"CF-Access-Client-Id": "ACCESS_CLIENT_ID"}
    assert upstream.resolve_environment({"UNIT_ACCESS_CLIENT_ID": "id.example"}) == {
        "ACCESS_CLIENT_ID": "id.example"
    }


def test_http_headers_require_an_http_transport(tmp_path: Path) -> None:
    from mcp_broker.config import BrokerConfig

    path = _write_config(
        tmp_path,
        "    transport: stdio\n"
        "    command: npx\n"
        "    profiles:\n"
        "      - manual-test\n"
        "    env:\n"
        "      ACCESS_CLIENT_ID: UNIT_ACCESS_CLIENT_ID\n"
        "    http_headers:\n"
        "      CF-Access-Client-Id: ACCESS_CLIENT_ID\n",
    )

    with pytest.raises(ValueError) as caught:
        BrokerConfig.from_file(path)

    assert "http_headers requires an HTTP transport" in str(caught.value)


def test_sse_accepts_headers_because_it_is_the_same_client(tmp_path: Path) -> None:
    """An sse upstream posts through the same HTTP client, so the same headers apply."""
    from mcp_broker.config import BrokerConfig

    path = _write_config(
        tmp_path,
        "    transport: sse\n"
        "    command: https://example.invalid/sse\n"
        "    profiles:\n"
        "      - manual-test\n"
        "    env:\n"
        "      ACCESS_CLIENT_ID: UNIT_ACCESS_CLIENT_ID\n"
        "    http_headers:\n"
        "      CF-Access-Client-Id: ACCESS_CLIENT_ID\n",
    )

    config = BrokerConfig.from_file(path)

    assert config.upstreams["remote"].http_headers == {"CF-Access-Client-Id": "ACCESS_CLIENT_ID"}


def test_a_header_must_name_an_env_or_env_files_target(tmp_path: Path) -> None:
    from mcp_broker.config import BrokerConfig

    path = _write_config(
        tmp_path,
        HTTP_UPSTREAM
        + "    http_headers:\n"
        "      CF-Access-Client-Id: ACCESS_CLIENT_ID\n",
    )

    with pytest.raises(ValueError) as caught:
        BrokerConfig.from_file(path)

    assert "must reference env or env_files" in str(caught.value)


def test_a_header_name_must_be_a_token(tmp_path: Path) -> None:
    from mcp_broker.config import BrokerConfig

    path = _write_config(
        tmp_path,
        HTTP_UPSTREAM
        + HEADER_TARGET_ENV
        + "    http_headers:\n"
        '      "CF Access": ACCESS_CLIENT_ID\n',
    )

    with pytest.raises(ValueError) as caught:
        BrokerConfig.from_file(path)

    assert "must be HTTP header names" in str(caught.value)


def test_a_framing_header_is_refused_because_the_broker_sets_it(tmp_path: Path) -> None:
    """Content-Length and its siblings frame the request; a configured value mis-frames it."""
    from mcp_broker.config import BrokerConfig

    path = _write_config(
        tmp_path,
        HTTP_UPSTREAM
        + HEADER_TARGET_ENV
        + "    http_headers:\n"
        "      content-length: ACCESS_CLIENT_ID\n",
    )

    with pytest.raises(ValueError) as caught:
        BrokerConfig.from_file(path)

    assert "frames the request and is set by the broker" in str(caught.value)


@pytest.mark.parametrize(
    "header_name",
    [
        "Content-Type",
        "Accept",
        "Accept-Encoding",
        "Mcp-Protocol-Version",
        "content-type",
        "ACCEPT",
        "ACCEPT-ENCODING",
        "MCP-PROTOCOL-VERSION",
    ],
)
def test_a_header_the_broker_protocol_requires_is_refused(
    tmp_path: Path, header_name: str
) -> None:
    """These are set on every request, so a configured value silently replaces them.

    A body declared as something other than JSON, an Accept without the event
    stream, or a protocol version the client does not speak would each be sent
    as if the broker had chosen it.
    """
    from mcp_broker.config import BrokerConfig

    path = _write_config(
        tmp_path,
        HTTP_UPSTREAM
        + HEADER_TARGET_ENV
        + "    http_headers:\n"
        f"      {header_name}: ACCESS_CLIENT_ID\n",
    )

    with pytest.raises(ValueError) as caught:
        BrokerConfig.from_file(path)

    assert "frames the request and is set by the broker" in str(caught.value)


def test_the_value_must_name_a_configured_target_not_a_host_variable(tmp_path: Path) -> None:
    """The right-hand side is the upstream's env TARGET, never a host name.

    `env: {TARGET: SOURCE}` names the host variable, and resolving one in place
    of the target would read a variable the upstream never declared.
    """
    from mcp_broker.config import BrokerConfig

    path = _write_config(
        tmp_path,
        HTTP_UPSTREAM
        + HEADER_TARGET_ENV
        + "    http_headers:\n"
        "      CF-Access-Client-Id: UNIT_ACCESS_CLIENT_ID\n",
    )

    with pytest.raises(ValueError) as caught:
        BrokerConfig.from_file(path)

    assert "must reference env or env_files" in str(caught.value)


def test_http_headers_must_be_a_mapping(tmp_path: Path) -> None:
    from mcp_broker.config import BrokerConfig

    path = _write_config(
        tmp_path,
        HTTP_UPSTREAM
        + HEADER_TARGET_ENV
        + "    http_headers:\n"
        "      - CF-Access-Client-Id\n",
    )

    with pytest.raises(ValueError) as caught:
        BrokerConfig.from_file(path)

    assert "http_headers must be a mapping" in str(caught.value)


def test_a_header_value_must_be_an_env_name(tmp_path: Path) -> None:
    from mcp_broker.config import BrokerConfig

    path = _write_config(
        tmp_path,
        HTTP_UPSTREAM
        + HEADER_TARGET_ENV
        + "    http_headers:\n"
        "      CF-Access-Client-Id: 1-access\n",
    )

    with pytest.raises(ValueError) as caught:
        BrokerConfig.from_file(path)

    assert "must name a configured environment variable" in str(caught.value)


def test_the_schema_accepts_headers_and_names_their_shape(tmp_path: Path) -> None:
    import json

    from mcp_broker.config_validate import validate_config_file

    path = _write_config(
        tmp_path,
        HTTP_UPSTREAM
        + HEADER_TARGET_ENV
        + "    http_headers:\n"
        "      CF-Access-Client-Id: ACCESS_CLIENT_ID\n",
    )
    schema = repo_root() / "config" / "broker.schema.json"

    result = validate_config_file(path, schema)

    assert result.ok is True
    definitions: dict[str, Any] = json.loads(schema.read_text(encoding="utf-8"))["$defs"]
    assert definitions["httpHeaderMap"]["additionalProperties"]["pattern"] == "^[A-Za-z_][A-Za-z0-9_]*$"


def test_the_schema_refuses_a_header_name_that_is_not_a_token(tmp_path: Path) -> None:
    """The name pattern is checked by the schema, not only restated by this test."""
    from mcp_broker.config_validate import ConfigValidationError, validate_config_file

    path = _write_config(
        tmp_path,
        "    transport: http\n"
        "    command: https://example.invalid/mcp\n"
        "    profiles:\n"
        "      - manual-test\n"
        "    env:\n"
        "      ACCESS_CLIENT_ID: UNIT_ACCESS_CLIENT_ID\n"
        "    http_headers:\n"
        '      "CF Access": ACCESS_CLIENT_ID\n',
    )
    schema = repo_root() / "config" / "broker.schema.json"

    with pytest.raises(ConfigValidationError) as caught:
        validate_config_file(path, schema)

    assert "CF Access" in str(caught.value)


def test_two_spellings_of_one_header_are_refused(tmp_path: Path) -> None:
    """Header names are case-insensitive, and urllib capitalizes them onto one
    key, so the config would silently send only the last value."""
    from mcp_broker.config import BrokerConfig

    path = _write_config(
        tmp_path,
        HTTP_UPSTREAM
        + HEADER_TARGET_ENV
        + "    http_headers:\n"
        "      CF-Access-Client-Id: ACCESS_CLIENT_ID\n"
        "      cf-access-client-id: ACCESS_CLIENT_ID\n",
    )

    with pytest.raises(ValueError) as caught:
        BrokerConfig.from_file(path)

    # The whole sentence: both spellings, in the order the config lists them.
    # A substring lets a mutant put anything where the first spelling belongs,
    # and a tail check lets it add text after the end.
    assert str(caught.value) == (
        "upstreams.remote.http_headers.cf-access-client-id and "
        "CF-Access-Client-Id differ only in case; one header name cannot be spelled twice"
    )


def test_two_distinct_headers_are_both_kept(tmp_path: Path) -> None:
    """Case folding must not collapse two different names into one.

    The duplicate check keys every header on its lowercase name; a parse whose
    key is anything else reads the second header as a repeat of the first.
    """
    from mcp_broker.config import BrokerConfig

    path = _write_config(
        tmp_path,
        HTTP_UPSTREAM
        + HEADER_TARGET_ENV
        + "    http_headers:\n"
        "      CF-Access-Client-Id: ACCESS_CLIENT_ID\n"
        "      X-Request-Id: ACCESS_CLIENT_ID\n",
    )

    config = BrokerConfig.from_file(path)

    assert config.upstreams["remote"].http_headers == {
        "CF-Access-Client-Id": "ACCESS_CLIENT_ID",
        "X-Request-Id": "ACCESS_CLIENT_ID",
    }


def test_a_framing_header_is_refused_whatever_its_case(tmp_path: Path) -> None:
    """The broker-owned list is lowercase, and header names are case-insensitive."""
    from mcp_broker.config import BrokerConfig

    path = _write_config(
        tmp_path,
        HTTP_UPSTREAM
        + HEADER_TARGET_ENV
        + "    http_headers:\n"
        "      hOsT: ACCESS_CLIENT_ID\n",
    )

    with pytest.raises(ValueError) as caught:
        BrokerConfig.from_file(path)

    assert "frames the request and is set by the broker" in str(caught.value)

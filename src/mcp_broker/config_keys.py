"""Schema key inventories for broker config parsing."""

from __future__ import annotations

import re

ENV_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# RFC 7230 header field name: a token, so no colon, space or control character.
HTTP_HEADER_NAME_PATTERN = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]+$")
# Headers the broker's own client sets to frame or route the request, or to
# declare what the body and the conversation are (content type, accept and the
# protocol version). A configured value for one of these is refused at parse,
# because the client would either trust it (and mis-frame the body) or be
# silently overridden. `accept-encoding` is here because the client asks for an
# identity response and never decompresses one: a configured `gzip` would make
# a compressed upstream body fail to decode.
BROKER_OWNED_HEADER_NAMES = frozenset(
    {
        "content-length",
        "transfer-encoding",
        "connection",
        "content-type",
        "accept",
        "accept-encoding",
        "mcp-protocol-version",
        "host",
        "mcp-session-id",
    }
)
META_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]*$")
SESSION_ENV_SOURCES = frozenset({"client_cwd"})
SESSION_ENV_ALLOWED_MESSAGE = ", ".join(sorted(SESSION_ENV_SOURCES))

TOP_LEVEL_KEYS = frozenset(
    {
        "schema_version",
        "runtime",
        "broker",
        "profiles",
        "clients",
        "upstreams",
    }
)
RUNTIME_KEYS = frozenset({"root", "socket_path", "log_dir", "state_dir", "secrets_dir"})
BROKER_KEYS = frozenset(
    {
        "identity",
        "tool_namespace_separator",
        "idle_timeout_seconds",
        "shared_idle_timeout_seconds",
        "socket_read_timeout_seconds",
        "socket_max_request_bytes",
        "cpu_watchdog_percent",
        "cpu_watchdog_seconds",
        "remote_auth",
    }
)
BROKER_IDENTITY_KEYS = frozenset({"broker_id", "environment", "bundle_version"})
REMOTE_AUTH_KEYS = frozenset({"enabled", "required", "token_env", "token_file"})
PROFILE_KEYS = frozenset(
    {
        "max_tools",
        "compact_tools_enabled",
        "broker_tool_name_style",
        "allow_mutating_upstreams",
        "client_root_match",
        "result_size_chars",
        "result_budget_chars",
    }
)
UPSTREAM_KEYS = frozenset(
    {
        "enabled",
        "mode",
        "transport",
        "purpose",
        "tags",
        "tool_prefix",
        "command",
        "args",
        "working_dir",
        "state_dir",
        "profiles",
        "env",
        "env_files",
        "http_headers",
        "session_env",
        "request_meta",
        "forward_request_meta",
        "relay_elicitation",
        "mutating",
        "serialize_calls",
        "strict_initialization",
        "inject_cwd_project",
        "inject_cwd_project_exclude",
        "startup_timeout_seconds",
        "tool_timeouts",
        "restart",
        "health",
        "resources",
        "auth_repair",
        "auth_probe",
        "call_guard",
        "smoke",
    }
)

# Safety Guide

`mcp-broker` reduces local MCP sprawl, but it does not make unsafe upstreams safe. Treat every upstream as code with access to some combination of local files, credentials, browsers, databases, and remote APIs.

The main broker-mediated risk areas are mutating tools, OAuth state, browser state, filesystem roots, database URLs, and per-profile allowlists.

## Mutating Tools

Mark write-capable upstreams with `mutating: true`.

Profiles must opt in through `allow_mutating_upstreams`. This prevents a write-capable upstream from appearing in a chat-facing profile by accident.

`mutating: false` is the default, so it says nothing about whether a call is safe to send twice. An HTTP upstream's tool call is sent again after a bad gateway (502), a service unavailable (503), a tunnel's 530, a connection lost before the whole answer came, or a 404 that means its session expired (sent once more on a new session), only when the upstream is not `mutating` and is also tagged `stateless`; add that tag only when every tool it serves reads and keeps no state. See the retry rules in `docs/protocol.md`.

Recommended pattern:

```yaml
upstreams:
  example-mutating:
    enabled: false
    mutating: true

profiles:
  codex:
    allow_mutating_upstreams: []
```

Enable write paths only after a safe smoke probe and a human review of the exposed tools.

## Call Guard

An allowlist decides which upstreams a profile can reach. A `call_guard` decides about each call, for rules such as "only write to records we own". The daemon runs it, so it applies to every client and sees the resolved tool and arguments instead of the text a client started from.

```yaml
upstreams:
  example-mutating:
    call_guard:
      command: ["/opt/guards/check-owner", "--strict"]
      timeout_seconds: 10
```

`command` is a program and its arguments. The program path must be absolute, and no shell is involved. `$NAME` and `~` are expanded from the daemon's own environment. The `{runtime...}` values are refused, because another config layer could change one and swap the program. `timeout_seconds` is 1 to 60, 10 by default. The program gets one JSON object on stdin:

```json
{"upstream": "example-mutating", "tool": "update", "qualified_name": "example-mutating.update", "arguments": {"id": 7}, "profile": "codex"}
```

`profile` is `null` when the request names none. The arguments are the ones that will be sent, after any project injection.

Exit code 0 allows the call. Any other exit code, a signal, a timeout, a program that cannot start or an exit status the broker could not read refuses it, and the caller gets a JSON-RPC error with up to 500 characters of the program's stderr. On a timeout the broker kills the program's whole process group. The broker logs neither the arguments nor that text.

What to know before writing one:

- It runs before every `tools/call`, direct or through `broker_call_tool`. An `auth_repair` tool call and the retry after it are each checked, so allow the repair tool if you configure one. The broker's own resend of an HTTP call after a transport failure is the same call and is not checked again.
- Starting an upstream, `initialize`, `tools/list` and health checks are not checked. The broker does not forward resources or prompts.
- It inherits only `PATH`, `HOME` and `LANG`. Read any credential it needs from its own file.
- Request `_meta`, including fields listed in `forward_request_meta`, is not part of its input.
- It adds its run time to each call. Calls run their guards side by side, outside the `serialize_calls` lock; only the checks around an auth repair run inside it. Raise a client's own tool timeout by the guard's timeout.
- With `serialize_calls`, an allowed call can wait in the queue, so whatever the guard looked up may have changed by the time the call is sent. The broker does not ask again after the wait: a second run would hold the lock for up to the guard's timeout on every call, and a smaller gap would remain. If ownership can change that fast, enforce it in the upstream too.
- It covers one upstream entry. A second entry for the same server needs its own guard.

A changed guard applies after the daemon restarts, like the rest of the config.

## OAuth State

OAuth-backed upstreams should store token state under the runtime root, not in the repo.

Default runtime:

```text
$HOME/mcp/mcp-broker/
```

Use file-backed secrets or env var names. Do not store token values in YAML examples, tests, docs, logs, or issue templates.

Passive status probes must not open a browser. Browser auth repair is an explicit configured action triggered by matching auth errors.

## Browser State

Browser automation upstreams should start as `per_session` unless you have tested parallel sessions against the same browser profile.

Use shared browser state only when the upstream documents that concurrent sessions are safe and the profile is meant to share cookies, local storage, downloads, and browser context.

## Filesystem Roots

Filesystem upstreams should use narrow roots. Project-wide roots are safer than home-directory roots. Home-directory roots are safer than full-disk roots.

Never put personal paths in public config. Use placeholders and document the choice:

```yaml
args:
  - "{client.cwd}"
```

## Database URLs

Database upstreams should be protected and profile-limited.

Use read-only credentials for normal profiles. Write credentials need a separate profile and an explicit smoke probe that does not mutate production data.

Never log full database URLs. Redact usernames, passwords, hosts that identify private infrastructure, and query strings that contain tokens.

## Per-Profile Allowlists

Profiles are the broker safety boundary.

Use these defaults:

- Small `max_tools`.
- `compact_tools_enabled: true`.
- No mutating upstream allowlist until reviewed.
- Protected upstreams hidden from default chat profiles.
- Separate maintenance profile for broad inspection tools.

## Status And Auditing

Use `broker_status` to inspect exposed upstreams without starting them. The status response should show enabled state, exposure state, mode, transport, mutation flag, passive auth state, runtime state, PID when running, restart count, and last error.

Runtime logs belong under:

```text
$HOME/mcp/mcp-broker/logs/
```

Repo quality reports belong under:

```text
var/quality/
```

Do not place logs, token dumps, auth JSON, or quality reports in the repo root.

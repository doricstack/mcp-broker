# Changelog

All notable public changes will be recorded here.

## Unreleased

- Add an optional `call_guard` to an upstream: a program the daemon runs before
  each tool call reaches that upstream, on every route and for every client. It
  reads the resolved tool and arguments as JSON on stdin. Exit code 0 allows;
  any other exit, a signal, a timeout or a program that cannot start refuses
  the call. Layered config composition refuses a later layer that would change
  or remove a guard. An upstream without the key behaves as before.
- Fix the status file going back to an older request count when two requests
  finished at nearly the same time.
- A daemon whose socket file was removed or replaced still stops when told to,
  instead of waiting for a client that can no longer reach it. The socket's
  metadata now records its full path.
- A starting daemon replaces an old socket only when a connection to it is
  refused and it is still the same file. It stops with an error on a live
  listener or a file that is no socket.
- Orphan cleanup leaves a daemon socket outside the runtime's own socket folder
  alone and lists it as skipped.
- The Python client, the relay and the Rust client hold to the call's deadline
  while writing as well as reading, and to a size limit on what they read. The
  daemon answers a request that is too large or malformed with an error.
- When a stdio upstream exits, its pipes and process are cleaned up before the
  next call starts a new one. A file descriptor too high for `select()` is
  reported as an error of that call.
- Commands that need no daemon, such as `service plan --platform windows`, no
  longer load POSIX-only modules. The docs say the daemon itself is POSIX only.
- Add `mcp_broker.testing`: a real daemon, a launcher and a scripted upstream
  for tests, with scrubbed transcript fixtures.
- Mutation tooling: a slice with no mutants is settled with evidence, carve-out
  rows are bound to their exact mutant and hashed per slice, and the affected
  test selector builds its import graph once per run.

## 2.3.0 - 2026-12-13

- Add portable `broker.shared_idle_timeout_seconds` (and
  `MCP_BROKER_SHARED_IDLE_TIMEOUT_SECONDS` env fallback) so the daemon retires
  idle shared stdio upstreams without interrupting in-flight calls and
  respawns them transparently on the next request.
- Retire Smithery publication (`scripts/smithery_release.py`,
  `smithery-payload-check`, `smithery-publish`, and `SMITHERY_*` Makefile
  variables) after Arcade acquired Smithery in August 2026 and shut down
  Smithery's publish API, accounts, API keys, and CLI on October 31, 2026.
  Claude Desktop `.mcpb` packaging (`mcpb/manifest.json`, `mcpb-pack`,
  `mcpb-smoke`, `mcpb-stdio-smoke`) remains supported.

## 2.2.0 - 2026-12-13

- Eliminate per-request `ps` storms, cache passive auth probes, and add a
  zero-dependency Rust `mcp-broker-client` shim built idempotently during
  `make setup` (`SKIP_RUST_CLIENT=1` skips the native build).
- Add the `opencode` client profile to `config/broker.example.yaml` and the
  runtime Makefile targets.
- Orphan cleanup rejects unterminated Linux marker fields and ambiguous macOS
  argument layouts. The first process listing keeps its 5 seconds and each
  later one is bounded by the remaining proof time. A Linux read taken while
  bash briefly has a NUL over each `=` is read again instead of counting as a
  refusal.
- Orphan cleanup signals each proven member on its own instead of the whole
  group, so a process that joined after the proof is not reached. On Linux each
  member is held by a pidfd from before its last read, so a reused number is
  not reached either. The group is listed again after the kill, and a marked
  child forked meanwhile is killed too, even one given a dead member's number,
  since members are known by number and start time; a group still gaining members after
  three rounds keeps its record. A member that has exited but is not collected
  counts as ended. A pidfd refused for a descriptor limit is no longer replaced
  by a signal by number, and a number of 0 or below is never signaled.
- A remote upstream behind a Cloudflare tunnel rides out a short outage at its
  origin for every request that is safe to send twice: the handshake,
  `tools/list`, and a tool call to an upstream that is not `mutating` and is
  tagged `stateless`, which is retried after a 502, a 503 or a 530. A tool
  call to any other upstream is sent again only after a 429: not after a 530,
  whatever its body says, since an origin can send the tunnel's status and its
  very body after it acted, so the body is never read; and no longer after a
  503, which a worker timeout can send while the tool runs on. Retries happen only when the upstream's
  `health.http_retry_attempts` is above 0. The status is read from the HTTP
  answer itself, not from the error text.
- Each HTTP request sent again is logged as `upstream.retry` with its status
  and attempt, the resend after an expired session included. A failed HTTP
  `tools/call` or `tools/list` is logged as `upstream.error`; before, only the
  attempt was logged. For an HTTP upstream the log and `last_error` keep the
  broker's own words; the upstream's error message, which can echo a token or
  an argument, goes to the caller only. Error text in the log and in
  `last_error` is cut to 500 characters, for stdio upstreams too. A log that
  cannot be written no longer stops a retry. The caller of a call that times
  out while an expired session is reopened is told so. A retry that runs out of time
  names the status it was retrying, and a retry is logged once its resend
  has been written to a connected socket, so one the time ran out for, or
  whose connection was refused or timed out, is not on record. A refused
  redirect is logged as "redirect refused", without the target it named,
  also when urllib cannot parse that target, and its answer is closed at once.
  A header value the request library cannot write is reported by its error
  kind, never its value, and no longer as a refused redirect. A 530 body is never read, so one that
  is cut off or slow to arrive no longer escapes as an internal error.
- An HTTP connection that closes before the status line, is refused, reset,
  broken, cut short or not HTTP at all, is an upstream error that counts as a
  lost connection, not an internal one. It is sent again like a 502: always for the handshake and
  `tools/list`, and for a tool call only to a `stateless` upstream that is not
  `mutating`. A timeout while an expired session is reopened names status
  404. A governance bundle fetch whose answer is cut short or not HTTP is a
  pull error, not an internal one.
- The resend of a tool call after an auth repair is logged as `upstream.retry`
  with reason `auth_repair`, and the error text of `upstream.stop_error`,
  `upstream.reap_error` and the daemon's own error events is cut the same way.
- An HTTP upstream that answers 200 with something other than JSON, such as a
  sign-in page, is reported as `upstream response is not JSON` instead of an
  internal parse error.
- An HTTP upstream that restarts no longer stays broken until the broker does.
  When a request carrying a session id is answered with 404, the broker opens a
  new session and sends the request once more; a second refusal is reported.
  A tool call to a `mutating` or untagged upstream is not sent again after the
  404: the session is dropped and the caller's next call opens a new one,
  also when another caller held the session at that moment.
  Callers share one handshake, and each waits for it no longer than its own
  timeout. During shutdown a call is refused instead of opening a new HTTP
  client.
- An HTTP upstream call, a session reopen included, spends at most three
  steps in total. A step is one request timeout for each configured attempt
  plus the backoffs between them. The limit is also checked between the pieces of
  a response body, and a body that is cut off is reported as an upstream error.
- A daemon start that fails now closes its socket, removes the socket files and
  releases the instance lock instead of holding them until the process exits.
  This covers a lock file that cannot be written and a thread that cannot start.
- A step that fails while the daemon runs or stops no longer strands what comes
  after it. A connection that gets no thread or cannot be configured is closed
  and serving goes on. One upstream that will not stop leaves the others
  stopped. The socket and the instance lock are released even when a stop step
  fails, the serve loop ending stops the daemon, an interrupted
  `serve_forever` shuts down, and a daemon object can be started again.
- An upstream start that fails after spawning ends the process and reports why
  the start failed, even when ending it fails too. A stop that hits an error
  still sends the last `SIGKILL` to the group the upstream leads, collects the
  leader and closes its pipes. Its record is removed only once the group is
  shown to be empty.
- A refused governance fetch closes the error response.

- Stopping a stdio upstream, or restarting one that exited, no longer hangs when
  a process outside its session still holds its stderr. The thread that reads
  stderr now owns the pipe and closes it at its end. A reader still held open
  after the wait is reported as `upstream.stderr_abandoned` and counted in the
  upstream's health.

- Writing a request to a stdio upstream now ends at the call's timeout. An
  upstream that stopped reading could block the call, and a stop with it, for
  good.

- Add `tool_timeout_sec` to `codex-toml` clients. The render writes it on the
  broker's server table, so Codex waits that many seconds on a broker call
  instead of its default of 60. Unset writes nothing; the largest value is
  86400. The render warns, and still writes, when the value is unset or below the
  longest call timeout among the upstreams the client can reach. The render
  result gains a `warnings` list.

- The startup reaper signals an orphaned group only when every running member
  shows the marker the broker put in that upstream's environment. A group it
  cannot prove is left running, reported, and its record moved to
  `<name>.unproven-<pid>.json`. macOS withholds the environment of Apple platform
  binaries, so a group holding one is always left.

- A host without `ps` no longer fails a stop after `SIGTERM`: the upstream is
  still sent `SIGKILL` and collected. The published image installs `procps`.

- Make every `ps` query answer the same on macOS and Linux. `ps -g` selects by
  process group on macOS and by session on Linux, so on Linux a group that did
  not lead a session read as empty; upstreams the broker spawns lead their own
  session and were found. All lookups now list every process and keep the group
  and the session it leads, through one function. `ps` runs under the C locale
  and UTC, because both change its text: a start time read from a shell with
  another zone could make the reaper kill a live upstream on macOS. Start times
  recorded by an earlier build are trusted on liveness alone. A failed `ps` no
  longer reads as a stopped group. Stop and the startup reaper also signal a
  descendant that took its own group inside an upstream's session.

- Stop the startup reaper from killing a stranger's process group. When the
  recorded upstream pid now belongs to another process, the record is dropped as
  stale and nothing is signaled. This was reachable after a broker crash once
  the system reused the number. When a process holds the number and its start
  time cannot be read, nothing is signaled and the record is kept.

- Pidfiles and socket records now name the boot they were written in, and the
  reaper signals only on a record from the current boot. A record from another
  boot is removed without a signal. A record that names no boot or no marker,
  which includes every record an earlier build wrote, never signals: it stays
  while its own upstream process lives and is removed afterwards, so an orphaned
  group left by an earlier build has to be ended by hand.

- Stop and restart end the whole group of an upstream, including when its
  leading process had already exited. The leader is left uncollected until the
  last signal has gone, so the signal cannot reach a process that has since been
  given the same number. A health snapshot lists the processes once.

- Add `http_headers` to HTTP upstreams. Map a header name to one of the
  upstream's `env` or `env_files` targets, and the broker sends that header on
  every request with the value read from the target. A remote endpoint that
  authorizes on something other than a bearer token, such as a Cloudflare
  Access service token, no longer needs the token in the config or in front of
  the broker. The key works on `http` and `sse`; a value containing a line
  break is refused rather than sent; `Content-Length`, `Transfer-Encoding`,
  `Connection`, `Content-Type`, `Accept`, `Accept-Encoding`,
  `Mcp-Protocol-Version`, `Host` and `Mcp-Session-Id` are the broker's own and
  are refused. A target named in `http_headers` is not used as the bearer token,
  and a configured `Authorization` header replaces the bearer mechanism. Two
  spellings of one header name (case aside) are refused. An HTTP upstream no
  longer follows a redirect: the broker's own redirect handler would strip no
  credentials, so a 3xx is reported instead of carrying the bearer and every
  configured header to whatever host it names. A project `.mcp.json` import
  now carries its non-`Authorization` headers through to `http_headers`
  instead of resolving them into unused env vars; a header the broker cannot
  send is dropped whole rather than leaving its env target to be read as the
  bearer, and a name whose env target would start with a digit is refused.

- Maintainer tooling: `make test` runs only the tests a change affects
  (`make test-full` is the whole suite, `make test-impacted` the branch diff),
  and `make mutation-gate` records a receipt per measured slice so an unchanged
  slice reuses its green result instead of being measured again. Neither
  changes shipped behaviour.

- Add two optional profile settings for result size. `result_size_chars`
  declares `anthropic/maxResultSizeChars` on the `broker_call_tool` entry in
  `tools/list`, so Claude Code keeps text results up to that size inline
  instead of saving them to a file; values above 500,000 are rejected.
  `result_budget_chars` adds `mcp-broker/result_budget_chars` to the `_meta`
  of every `tools/call` forwarded to a stdio or HTTP upstream, so an upstream
  can size its answer for the calling client. Both are off by default, and
  upstreams that ignore `_meta` are unaffected.
- Add `tool_output_token_limits` to `codex-toml` clients. Each entry renders
  `[mcp_servers."<entry>".tools.<tool>]` with `output_token_limit`, so Codex
  keeps a broker tool's result up to that many tokens instead of cutting its
  middle at the model's default budget. Other client formats refuse the key.
- Keep daemon lock ownership on a stable file inode across shutdown and restart,
  and recover stale PID records through kernel lock ownership.
- Reconcile portable runtime and mutation-workspace fixes into the private
  export source. Retain expired mutation evidence as inactive history.

- Relay MCP elicitation requests for opted-in, isolated stdio upstreams. Keep
  approval decisions bound to the originating host while concurrent calls run.
  Invalid responses, disconnects, and timeouts fail closed. Existing client
  connections must restart to negotiate and forward approval capabilities.

## 2.1.2 - 2026-09-07

- Fix an ImportError that made 2.1.1 unusable on Python 3.10. Eight modules
  imported `datetime.UTC`, which does not exist before 3.11, while the package
  declared `requires-python = ">=3.10"`. Every 3.10 install failed at the CLI
  entrypoint. If you are on 3.10, skip 2.1.1 and install this release; 2.1.1
  cannot be replaced on PyPI.
- Exercise the declared dependency floors in CI instead of only declaring them.
  A new job installs the lowest versions `pyproject` permits and runs the suite
  against them, so the range offered to users is the range that is tested. The
  floors themselves are unchanged, and stay deliberately wide.
- Prove the declared Python floor on every change. CI now installs that
  interpreter and imports every shipped module on it, which is the check whose
  absence let the 2.1.1 defect ship.

## 2.1.1 - 2026-09-06

- Synchronize release metadata through the Makefile release path.

## 2.1.0 - 2026-09-05

- Add caller-bound broker session closure so clients can release idle upstream
  processes without affecting another session.
- Read newline-framed broker requests across socket chunks so large Outlook
  attachment payloads reach the upstream intact.
- Keep the apps checkout as the source repository and export runtime files to
  the public checkout named by the active environment.
- Default registry publication to local credentials while repository GitHub
  Actions remain disabled.
- Synchronize release metadata through the Makefile release path.
- Harden plugin runtime bootstrap transactions with fail-closed metadata,
  runtime-path, entrypoint, archive, smoke, rollback, and status validation.
- Harden fleet collection envelopes so local status upload preparation rejects
  unsafe URLs, auth references, retention values, timestamps, collector IDs,
  non-object payload sections, local paths, account identifiers, and secret-like
  values before any collection artifact is produced.
- Add governed changed-file mutation selection for interactive macOS release
  gates, while preserving the full public mutation universe in `setup.cfg`.

## 2.0.0 - 2026-06-27

- BREAKING: the project moved from the personal `NavinAgrawal`/`navinagrawal`
  identity to the Doric Stack LLC org `doricstack`. Install coordinates change:
  npm `@navinagrawal/mcp-broker` becomes `@doricstack/mcp-broker`, the container
  image namespace becomes `doricstack`/`ghcr.io/doricstack`, the Homebrew tap
  becomes `doricstack/tap` (`brew install doricstack/tap/mcp-broker`), and the MCP
  Registry name becomes `io.github.doricstack/mcp-broker`. The PyPI project name
  `mcp-broker` is unchanged. The old `@navinagrawal` package is deprecated and
  points here. The GitHub repo redirects from the old path automatically.
- BREAKING: `broker_search_tools` no longer returns each tool's `inputSchema` in
  search results.
  Search exists to pick a tool, which only needs the name, description, upstream,
  purpose, tags, and mutating flag; the exact schema is the single heaviest field
  and is still returned on demand by `broker_describe_tool` right before a call.
  In a local measurement a 50-result search dropped from roughly 68,000 to 2,500
  bytes (about 96 percent smaller) with no loss of discovery signal, since
  relevance scoring already ran on the full entry before the result was built.
- `broker_call_tool` accepts an optional `projection` argument
  (`{"paths": ["data.items.id"], "max_array_items": 5}`) that trims the upstream
  response server-side before it reaches the client. Dotted paths keep only the
  fields you name (a path that reaches a list is applied to every element) and
  `max_array_items` caps long arrays. Omitting `projection` returns the full,
  unmodified response, so existing callers are unaffected. A verbose 50-item
  response dropped from roughly 19,800 to 200 bytes (about 99 percent smaller) in
  local measurement. Both changes reduce context tokens and end-to-end latency.

## 1.4.1 - 2026-06-10

- Rank `broker_search_tools` results by relevance instead of requiring every
  query token to match. Natural-language queries such as
  `fly app status logs ssh postgres deploy` now return the best-matching
  upstreams ordered by score, weighting name and tag matches over purpose and
  description matches, rather than returning an empty list when no single tool
  contains all tokens.

## 1.4.0 - 2026-06-10

- Add an idle-upstream janitor that periodically reaps stdio upstreams left idle
  past their configured timeout, guarded by a registry lock and an identity
  check so an upstream reused between sweeps is not evicted mid-use.
- Harden open-file-descriptor limits across the macOS LaunchAgent, the Linux
  systemd user service, and the Docker entrypoint, driven by
  `BROKER_MAX_OPEN_FILES` (default 8192), to prevent file-descriptor exhaustion
  under many concurrent client sessions.
- Add structural upstream-client Protocols so the daemon's stdio and HTTP
  upstream registries are statically typed.
- Record source provenance (git SHA and source path) in the `daemon.started`
  structured log event.

## 1.3.1 - 2026-06-07

- Synchronize release metadata through the Makefile release path.

## 1.3.0 - 2026-06-06

- Add the production `mcp-broker` brand asset kit, README header, and branding
  rules contract for public repo surfaces.
- Add client cwd based profile routing so a broker request can route to the
  profile that owns the active project root.
- Add runtime secrets sync before broker startup so LaunchAgent-owned daemons
  can read configured secret files without inheriting shell environment.
- Filter selected broker catalog listing by upstream metadata and tool prefix
  so targeted broker searches avoid listing irrelevant slow upstreams.

## 1.2.0 - 2026-05-29

- Add per-tool upstream call timeouts so long-running brokered tools can get
  more time without loosening the default timeout for every tool on an upstream.

## 1.1.3 - 2026-05-28

- Synchronize release metadata through the Makefile release path.

## 1.1.2 - 2026-05-28

- Add source-backed broker facade tool descriptions and schemas for Glama,
  Smithery, Claude Desktop MCPB, and other directory scanners.
- Add `make release` as the CI release transaction so release publication runs
  one version-aware target before publishing all registry surfaces.
- Add `make release-check RELEASE_VERSION=<semver>` as the local pre-push
  release gate for version alignment, package checks, directory metadata, MCPB,
  and Smithery payload validation.

## 1.1.1 - 2026-05-27

- Fix MCPB and Claude Desktop stdio startup when the broker daemon is already
  running.
- Add a Smithery MCPB release adapter that preserves the valid Claude Desktop
  manifest while publishing Smithery server-card tool schemas.
- Add a configurable MCPB `UVX command path` for GUI environments that cannot
  find `uvx` from shell PATH.

## 1.1.0 - 2026-05-26

- Add the one-shot `make publish-everywhere` CI release path for PyPI, NPM,
  Docker Hub, GHCR, and MCP Registry publication.
- Add the scoped NPM bridge package at `${NPM_PACKAGE_NAME}`.
- Add Docker Hub primary and GHCR mirror publication contracts for the Docker
  image release path.

## 1.0.0 - 2026-05-26

- Promote the public release line from pre-1.0 packages to the first stable
  release.
- Align package, registry, MCPB, server-card, Homebrew, and public release
  documentation on `1.0.0`.
- Keep `0.1.x` entries as pre-1.0 public history instead of deleting published
  artifacts.

## 0.1.2 - 2026-05-26

- Harden mutation-gate coverage for configuration, profile validation, project
  MCP import, daemon helpers, upstream lifecycle, and runtime cleanup paths.
- Remove mutation skip comments and require zero survived, untested, skipped,
  suspicious, timeout, interrupted, segfault, or unchecked mutants for release.
- Keep public export and maintainer release gates green with 100% coverage and
  100% mutation score.

## 0.1.1 - 2026-05-25

- Correct MCP Registry namespace casing in package README, registry metadata,
  and server card so GitHub OIDC ownership validation matches PyPI metadata.

## 0.1.0 - 2026-05-25

- Local MCP broker daemon with a compact MCP facade.
- Stdio client shim for Codex and Claude Code.
- Strict YAML config contract with JSON Schema validation.
- Profile-scoped upstream exposure and mutating-tool allowlists.
- Shared and per-session upstream process management.
- Runtime state under the user's broker runtime root, outside the repo.
- macOS LaunchAgent, Linux systemd user service, and Windows Scheduled Task
  install flows with dry-run defaults.
- Public smoke, quality, release, and export gates.
- Context reduction evidence in `docs/context-reduction-measurement.md`.

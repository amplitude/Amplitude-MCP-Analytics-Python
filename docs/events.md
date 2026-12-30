# Event reference

Every event `amplitude-mcp-analytics` sends to Amplitude, with the exact
conditions under which it fires and every property it can carry. For setup and
API usage, see the [README](../README.md).

Events are delivered through the standard Amplitude Python client (`track()`),
so they land in your project like any other event. All default event names and
all SDK-derived properties carry the `[MCP] ` prefix (including the trailing
space) so they never collide with same-named events or properties sent by other
Amplitude SDKs on the same project.

## Events at a glance

| Event | Fires when | Transports | Toggle |
| -- | -- | -- | -- |
| [`[MCP] Session Initialized`](#mcp-session-initialized) | The `initialize` handshake completes | every transport that handshakes | `autocapture.session_lifecycle` |
| [`[MCP] Session Ended`](#mcp-session-ended) | The run settles (transport close), after an initialized session | stdio, stateful Streamable HTTP (except legacy on `mcp` 2.x), SSE | `autocapture.session_lifecycle` |
| [`[MCP] Tools Listed`](#mcp-tools-listed) | A `tools/list` request is served | all | `autocapture.tools_listed` |
| [`[MCP] Elicitation Completed`](#mcp-elicitation-completed) | An outgoing `elicitation/create` request settles | transports that support server-to-client elicitation | `autocapture.server_events` |
| [`[MCP] Tool Call Response`](#mcp-tool-call-response) | An instrumented tool call settles | all | `autocapture.tool_calls` |
| [`[MCP] Tool Call Rejected`](#mcp-tool-call-rejected) | A `tools/call` request fails before any tool callback runs | all | `autocapture.tool_calls` |
| [`[MCP] Feedback Submitted`](#mcp-feedback-submitted) | The opt-in `submit_feedback` tool is called | all | `register_feedback_tool` (not autocapture) |

(`session_lifecycle` and `tools_listed` default to the umbrella
`autocapture.server_events` value — see the README's
[Choosing what's captured](../README.md#choosing-whats-captured).)

A sessionless Streamable HTTP transport still performs the `initialize`
handshake, so initialization is reported with no session id. It does not emit
an end event because its run lives for only one request and has no meaningful
session duration.
`[MCP] Tools Listed`, `[MCP] Tool Call Response`, `[MCP] Tool Call Rejected`,
and `[MCP] Feedback Submitted` fire on every transport. The feedback event
fires only when the server opted in with `register_feedback_tool`.

The six autocaptured events require `instrument_server(server)` to have been
called before the server runs. `instrument_tool` without a bound server is a
no-op passthrough: the handler runs untouched and nothing is emitted (a
one-time warning is logged). `[MCP] Feedback Submitted` requires both:
`register_feedback_tool` adds the tool, and `instrument_server` is what lets
the call emit. Without `instrument_server` the tool still answers and emits
nothing.

### Emission guarantees

- **Best-effort, never raises.** A failure inside the SDK or the Amplitude
  client is swallowed and logged; it never breaks the handler, the `tools/list`
  response, or the connection. Handler exceptions are re-raised to the MCP SDK
  *after* the failure event is emitted.
- **Aggregate-only floor, with one skip rule.** When no real identity is
  available the SDK emits under a synthetic, anchor-derived identity (see
  [Identity](#identity-on-every-event)). If an event would carry *neither* a
  resolvable identity *nor* a tenant — a fully anonymous request on stateless
  HTTP with no trace context — it is **dropped**, not emitted as noise.
- **`dry_run`** (`MCPAnalyticsConfig`) builds events normally but does not
  deliver them; `debug` logs each emission.

## Identity on every event

Alongside `event_properties`, every event carries the standard Amplitude
identity fields, resolved per request through a fixed fallback chain (first
match wins):

| Order | Source | Identity `resolvedFrom` |
| -- | -- | -- |
| 1 | `analytics.set_identity(user_id=..., ...)` called during the request | `explicit` |
| 2 | `resolve_identity(auth_info)` callback bound to `instrument_server` or `instrument_tool`, returning a non-empty result | `authInfo` |
| 3 | Static identity from `instrument_server(server, user_id=..., device_id=..., tenant=...)` | `explicit` |
| 4 | Correlation anchor available (process / session id / trace) | `anchor` |
| 5 | Anonymous per-request floor | `anonymous` |

- **`user_id`** — the resolved user id. At level 4 it is
  `session-id:<SHA-256 digest>` for a session-id anchor, or
  `<anchor type>:<anchor value>` for a process or trace anchor. At level 5 it
  is `anonymous:<device id>`.
- **`device_id`** — the resolved device id. When you supply a `user_id` without
  a `device_id`, the SDK derives a stable device id from the anchor (a UUIDv5 of
  the anchor key, under this SDK's private namespace) so calls in the same
  session/process/trace correlate. At level 5 it is a random UUID per request.

  > The `process` anchor value is `<pid>-<random hex>`, not a bare pid. Pids are
  > small integers recycled per machine, so a bare pid made two unrelated
  > servers on different hosts resolve to the same `user_id` and `device_id`.
  > The random component is minted once per process and is stable for that
  > process's lifetime, which is the correlation scope this anchor promises.
- **`groups`** — set to `{tenant.group_type: tenant.group_value}` when a
  tenant was provided (via `set_identity`, `resolve_identity`, or
  `instrument_server` options). The tenant is carried on Amplitude `groups`,
  **not** as an event property. Via `resolve_identity` or the
  `instrument_server` options a tenant only takes effect alongside a
  `user_id`/`device_id` from the same source; `set_identity` and manually built
  contexts can set it on its own.

Amplitude silently drops ids shorter than 5 characters; the SDK warns when a
resolved id is that short.

**Skip rule.** An event whose identity resolved to the anonymous floor (level
5) *and* that has no tenant is dropped entirely. In practice this only affects
stateless Streamable HTTP requests with no identity configured and no
`traceparent` propagated.

### Correlation anchor

The anchor is the per-request correlation key the SDK derives from the
transport. It feeds `[MCP] Anchor Type`, `[MCP] Session ID`, and the synthetic
identity floor:

| Transport | Anchor (`[MCP] Anchor Type`) | Anchor value | `[MCP] Session ID` |
| -- | -- | -- | -- |
| stdio | `process` | Server process id | `no-session` |
| Streamable HTTP, session id present (stateful) | `session-id` | The transport session id (`mcp-session-id` header) | SHA-256 digest of the session id |
| SSE | `session-id` | The `session_id` query param | SHA-256 digest of the session id |
| Streamable HTTP, stateless, W3C `traceparent` propagated | `trace` | The 32-hex trace id | `no-session` |
| Streamable HTTP, stateless, no trace context | `anonymous` | Random UUID per request | `no-session` |

Session-id anchors use SHA-256 over the UTF-8 bytes of the session id, encoded
as 64 lowercase hexadecimal characters, for both `[MCP] Session ID` and the
`session-id:` fallback `user_id`. Device IDs are still derived from the
original anchor key.

The trace anchor reads the standard `traceparent` HTTP header first and
`_meta.traceparent` second, so a normally propagated W3C trace context
correlates without the client doing anything MCP-specific. Only a
fully-valid `traceparent` counts (`version-traceid-parentid-flags`, all hex,
no `ff` version or all-zero trace or parent id); a malformed header falls
back to `_meta.traceparent`. Tool-scope events include the resulting lowercase
trace id as `[MCP] Trace ID`, even when an explicit `user_id` or a transport
session id is available.

A session id is never assumed or fabricated — its absence is what selects the
stateless branch. One host escape hatch: a session id bound via
`instrument_server(session_id=...)` fills the session-id slot when the
transport itself carries none (for per-request servers whose session ids live
in the host's own store rather than on the transport).

### Client identity

The SDK checks `instrument_server(resolve_client_info=...)` first for the raw
name, followed by namespaced per-request metadata
(`io.modelcontextprotocol/clientInfo`), the unnamespaced `clientInfo` key,
the live handshake, and bound `client` options. The resolver receives
`ResolveClientInfoInput` with request auth information and HTTP headers.
A valid name from an OAuth claim can be explicitly tagged with
`name_source="oauth"`.

`[MCP] OAuth Client ID` is separate. It comes from `auth_info["client_id"]` or
the resolver and is never inherited from the connection, so it always
describes the request carrying the event. It identifies a registration, not a
product, and is deliberately not used as `[MCP] Client Name`.


A reported name and version come from the same source. If the winning name
has no version, the event omits the version. If no source has a name, an
available version can still be reported on its own. Missing names are emitted
as `unknown`. Matching trims whitespace and ignores case while preserving the
raw emitted values.

The SDK checks the raw Client Name first, then the User-Agent for recognized
products. A User-Agent can supply a surface for a family identified by name
when both signals identify the same family. Automatic events and custom
events built from manual contexts use the same rules.

| Family | Recognized Client Name | Recognized User-Agent | Surface evidence |
| --- | --- | --- | --- |
| `claude` | `Anthropic/ClaudeAI`, `Anthropic/Toolbox`, `local-agent-mode-<key>` | `Claude-User` | `desktop` from `local-agent-mode-<key>` |
| `claude-code` | `claude-code` | `claude-code/<version>` | `cli` from the `(sdk-cli)` User-Agent suffix |
| `chatgpt` | `openai-mcp` | `openai-mcp/<version>` | |
| `codex` | `codex-mcp-client` | `codex-mcp-client/<version>` | |
| `cursor` | `Cursor`, `cursor-vscode` | `Cursor/<version>` | `vscode` from `cursor-vscode` |
| `cline` | `Cline` | | |
| `gemini-cli` | `gemini-cli-mcp-client` | | |
| `opencode` | `opencode` | | |
| `roo-code` | `Roo Code` | | |
| `vscode` | `Visual Studio Code`, `Code - OSS` | | |
| `zed` | `Zed` | | |

The detector recognizes the `(via mcp-remote <version>)` suffix on client
names. When neither signal identifies a recognized family, the SDK emits
`Other` with family source `none`. Generic runtime User-Agents such as
`python-httpx`, `node`, and `undici` do not identify a product. The SDK
omits surface when it cannot determine where the client runs.

## Shared properties

Every default event and custom event emitted through
`track_server_event` / `track_tool_event` — carries these SDK-derived
properties:

| Property | Type | Present | Value |
| -- | -- | -- | -- |
| `[MCP] Session ID` | string | always | The lowercase hexadecimal SHA-256 digest of the UTF-8 session id when the anchor is a session id; the literal `no-session` otherwise |
| `[MCP] Client Name` | string | always | MCP client name from the per-request resolver, namespaced/legacy `_meta`, or handshake; `unknown` when unavailable |
| `[MCP] Client Version` | string | when known | MCP client version, same sources as the name |
| `[MCP] Client Capabilities` | string[] | when non-empty | Sorted, deduplicated capability paths from request metadata or the initialize handshake |
| `[MCP] Client Name Source` | string | always | Origin of the raw name: `host`, `oauth` (explicitly tagged), `request-metadata`, `handshake`, or `none` |
| `[MCP] Client Family` | string | always | A recognized family from the table above, or `Other` |
| `[MCP] Client Surface` | string | when identified | `cli`, `desktop`, or `vscode` |
| `[MCP] Client Family Source` | string | always | `client-name`, `user-agent`, or `none` |
| `[MCP] OAuth Client ID` | string | when authenticated or resolved | OAuth client registration id for this request; never folded into the client name |
| `[MCP] OAuth Scopes` | array of strings | when available | Trimmed, deduplicated, sorted non-empty scopes from a list or whitespace-delimited string |
| `[MCP] OAuth Resource` | string | when available | Trimmed resource identifier; URLs omit credentials, query, and fragment |
| `[MCP] User Agent` | string | when available | Raw HTTP `User-Agent` or a value supplied by the host. Omitted when unavailable |
| `[MCP] Server Name` | string | always | `server_name` from the client options |
| `[MCP] Server Version` | string | when set | `server_version` from the client options (always set when instrumented through `instrument_server`) |
| `[MCP] Server Type` | string | when set | Server classification; only present when set on a manually built context |
| `[MCP] Transport` | string | always | `stdio`, `streamable-http`, or `sse`, auto-detected from the message stream (or the `transport=` override on `instrument_server`). `sse` — the deprecated HTTP+SSE transport — is a **Python-SDK-only addition**; the Node SDK emits only `stdio`/`streamable-http` |
| `[MCP] Anchor Type` | string | always | `session-id`, `trace`, `process`, or `anonymous` — see [Correlation anchor](#correlation-anchor) |
| `[MCP] Protocol Version` | string | when known | `MCP-Protocol-Version` HTTP header, then namespaced request metadata, then compatibility `_meta.protocolVersion`, then the negotiated version from a successful initialize on this connection. An explicit host version is used when no other source is available |
| `[MCP] Auth Type` | string | when available | Explicit `auth_type` on `instrument_server`, otherwise request auth claims (`oauth` when client ID, scopes, or resource is present; otherwise `bearer`), then the HTTP authorization scheme (`bearer` or `basic`), then `x-api-key` presence (`api-key`) |

Inferred authentication and OAuth properties are request-local. Raw access
tokens and credential headers are excluded from telemetry and resolver inputs.

On top of these, any **`extra`** enrichment bags in scope ride along as
event properties: the server-scope bag (`extra=` in `instrument_server`)
on every event, plus the tool-scope bag (`extra=` in `instrument_tool`) on
tool-scope events. See [Property precedence](#property-precedence).

## `[MCP] Session Initialized`

Marks the start of a protocol session.

- **Fires when:** the MCP `initialize` request succeeds. The SDK captures
  `clientInfo` from the request and the negotiated version from the response.
- **Transports:** every transport that performs the handshake, including
  sessionless Streamable HTTP.
- **Toggle:** `autocapture.session_lifecycle` (defaults to
  `autocapture.server_events`).
- **Identity:** resolved at the handshake from the `resolve_identity` callback
  passed to `instrument_server`, then its static identity, then the anchor (the
  transport's session id, or the process on stdio). `set_identity` does not
  apply because no tool handler is in flight.

**Properties:** the [shared properties](#shared-properties) and the
server-scope `extra` bag only; this event has no event-specific properties.

## `[MCP] Session Ended`

Marks the end of a protocol session.

- **Fires when:** the run settles — `run()` returning or raising is the
  transport closing — but only when `[MCP] Session Initialized` was emitted for
  that connection first and the transport outlives one request. Sessionless
  runs and never-initialized connections never emit it.
  On `mcp` 2.x, legacy Streamable HTTP requests bypass `Server.run()`, so
  they emit `[MCP] Session Initialized` but not `[MCP] Session Ended`.
- **Transports / toggle / identity:** persistent transports only; the
  event reuses the raw client name, version, and name source resolved at the
  handshake. The initialize request's HTTP User-Agent is scoped to the start event.

**Event-specific properties:**

| Property | Type | Present | Value |
| -- | -- | -- | -- |
| `[MCP] Session Duration` | number (ms, integer) | when known | Wall-clock time from the `initialize` handshake to the run's teardown, rounded to the nearest millisecond |

## `[MCP] Tools Listed`

Reports each `tools/list` request the server serves, with the live tool set at
call time (tools added or removed after startup are reflected).

- **Fires when:** the server's `tools/list` handler returns **or throws** for a
  client request. The handler's behavior is unchanged — its result or raise
  passes through untouched. Only client-initiated requests count: the Python
  MCP SDK also invokes the handler internally to refresh its tool cache during
  `tools/call` dispatch, and those internal calls never emit.
- **Transports:** all. On stateless HTTP the [skip rule](#emission-guarantees)
  applies per request.
- **Toggle:** `autocapture.tools_listed` (defaults to
  `autocapture.server_events`).
- **Identity:** resolved per request through the fallback chain using the
  `resolve_identity` callback passed to `instrument_server`. `set_identity`
  does not apply because no tool handler is in flight.

**Event-specific properties:**

| Property | Type | Present | Value |
| -- | -- | -- | -- |
| `[MCP] Is Error` | boolean | always | `true` when the `tools/list` handler raised |
| `[MCP] Tool Count` | number | always | Number of tools returned. Always the **true total**, even when the names list is truncated; `0` on failure |
| `[MCP] Tool Names` | string[] | when ≥ 1 tool | The returned tool names, capped at **100** entries |
| `[MCP] Error Fingerprint` | string | on failure, when non-empty | Original structured fingerprint, independent of message sanitization |
| `[MCP] Error Message Normalized` | string | when final message is non-empty | Derived from the capped error message |
| `[MCP] Tool Names Truncated` | boolean | only when capped | `true` when more than 100 names were returned and the list was truncated; absent otherwise |
| `[MCP] Response Duration` | number (ms, integer) | always | Wall-clock duration of the `tools/list` handler |
| `[MCP] Response Size` | number (bytes) | on success, when serializable | Serialized byte size of the full `tools/list` result |
| `[MCP] Error Message` | string | on failure | Message of the classified error, then passed through [built-in PII redaction](#redacting-mcp-error-message) |
| `[MCP] Error Code` | string | on failure, when a specific code is known | Machine-readable error identifier — see [Error classification](#error-classification) |
| `[MCP] Error Type` | string | on failure | Error category — see [Error classification](#error-classification) |

## `[MCP] Elicitation Completed`

One event for each observed server-to-client `elicitation/create` request
that settles. This does not include stateless input-required retries. The
event uses the instrumented tool context active at send time, or the server
scope if no tool context is active. Disable it with
`autocapture={"server_events": False}`.

| Property | Type | Present | Value |
| -- | -- | -- | -- |
| `[MCP] Elicitation Action` | string | when recognized on success | `accept`, `decline`, or `cancel` |
| `[MCP] Elicitation Mode` | string | when explicitly provided | `form` or `url` |
| `[MCP] Response Duration` | number (ms, integer) | always | Round-trip latency |
| `[MCP] Is Error` | boolean | always | Whether the request failed; `decline` and `cancel` are not errors |

Failures carry the standard error type and fingerprint, and the error code
when it is numeric or a recognized transport code. The error message is always
`Elicitation request failed` before [sanitization and redaction](#redacting-mcp-error-message);
the normalized message is derived from the final message when present. The SDK
does not capture the client error text, prompt, URL, requested schema, or response content.

### Capability declarations

The SDK prefers `io.modelcontextprotocol/clientCapabilities` in the request
envelope, then the same key in `_meta`, then `clientCapabilities` in the envelope
and in `_meta`. If none of those values is an object it falls back to the
initialize handshake. An explicit empty object clears inherited capabilities;
empty arrays are never emitted. Only object- and `true`-valued keys contribute
paths, up to three levels deep. Paths longer than 100 UTF-16 code units are
skipped, and only the first 64 sorted paths are kept. The SDK ignores `experimental` at every level,
as well as arrays, false, null, and other scalar values.

## `[MCP] Tool Call Response`

The default tool-execution event — one per call of a handler wrapped with
`instrument_tool`.

- **Fires when:** the wrapped handler settles: returns (sync or async), or
  raises. On failure the event is emitted **before** the error is re-raised
  to the MCP SDK.
- **A call counts as a failure when** the handler raises, **or** it
  returns an in-band error result (`CallToolResult` with `isError: true`).
- **Transports:** all. The stateless-HTTP skip rule applies per request.
- **Toggle:** `autocapture.tool_calls`. When off, the wrapper still builds and
  provides `ctx` (so `set_identity` and custom events keep working) but emits no
  default event.
- **Identity:** resolved per request through the full fallback chain,
  including `set_identity` calls made inside the handler and the
  `resolve_identity` callback passed to `instrument_tool`.

**Event-specific properties** (on top of the shared set):

| Property | Type | Present | Value |
| -- | -- | -- | -- |
| `[MCP] Tool Name` | string | always | `name` from the tool metadata |
| `[MCP] Trace ID` | string | when valid W3C trace context is propagated | The 32-character lowercase hexadecimal trace id |
| `[MCP] Tool Owner` | string | when set | `owner` from the tool metadata |
| `[MCP] Tool Tags` | string[] | when set, non-empty | `tags` from the tool metadata (`meta`) |
| `[MCP] Tool Category` | string | when set, non-empty | `category` from the tool metadata (`meta`) |
| `[MCP] Rationale` | string | when the host called `set_rationale` during the call, unless dropped by [`sanitize_rationale`](#redacting-mcp-rationale) | Why the agent called this tool, as supplied by the host — never sniffed out of tool inputs by the SDK. Truncated to 1000 characters, then passed through [built-in PII redaction](#redacting-mcp-rationale) |
| `[MCP] Is Error` | boolean | always | `true` on a raised exception or an in-band `isError` result |
| `[MCP] Response Duration` | number (ms, integer) | always | Wall-clock handler duration, rounded |
| `[MCP] Request Size` | number (bytes) | when an argument payload is available and serializable | Serialized byte size of the tool's arguments, excluding injected FastMCP `Context` and defaults the caller omitted. For low-level `call_tool(name, arguments)` handlers, measures the `arguments` mapping, not the tool name. An empty arguments mapping measures 2 bytes (`{}`); no argument payload means the property is omitted |
| `[MCP] Response Size` | number (bytes) | when the handler returned, when serializable | Serialized byte size of the returned result. Absent when the handler raised |
| `[MCP] Param Keys` | string[] | argument-taking handlers, unless shape capture is disabled | Sorted top-level identifier-like parameter keys, capped at 32. Globally/tool-excluded keys and names that are not `[A-Za-z0-9_.:\\-/]{1,64}` are omitted. An injected FastMCP `Context` is not a parameter and is omitted |
| `[MCP] Param Count` | number | argument-taking handlers, unless shape capture is disabled | Top-level supplied key count after global/tool exclusions. Includes names omitted from `[MCP] Param Keys` |
| `[MCP] Param Shape` | string | argument-taking handlers, unless shape capture is disabled | Deterministic shallow shape: types, bucketed string lengths, and array/object counts. A nested pydantic model counts as `obj[n]` by field count. Capped at 1,024 characters including the visible `…` marker |
| `[MCP] Param Fingerprint` | string | argument-taking handlers, unless shape capture is disabled | First 12 hexadecimal characters of SHA-256 over the emitted shape |
| `[MCP] Param: <key>` | string, number, or boolean | when the tool declares a valid `param_capture.derive` fact | Tool-authored derived metadata after the SDK's key, value, and count backstops, then passed through [built-in PII redaction](../README.md#privacy-and-redaction) |
| `[MCP] Error Message` | string | on failure | Message of the classified error, then passed through [built-in PII redaction](#redacting-mcp-error-message) |
| `[MCP] Error Code` | string | on failure, when a specific code is known | Machine-readable error identifier — the host's `code` from `analytics.tool_error()`, a raised error's own `code` attribute, or a network code assigned by the classifier. Absent for a bare raised exception with no code |
| `[MCP] Error Type` | string | on failure | Error category — see [Error classification](#error-classification) |
| `[MCP] Error HTTP Status` | number | on failure, when the failure carried one | HTTP status attached to the tool's failure (the tool's, not the transport's) — see [Error classification](#error-classification) |
| `[MCP] Error Fingerprint` | string | when non-empty | Existing structured fingerprint, including caller overrides, even when the message is dropped |
| `[MCP] Error Message Normalized` | string | when final message is non-empty | Derived from the capped error message |
| `[MCP] Model Name` | string | when available | Trimmed model ID |
| `[MCP] Model Source` | string | when model name is present | `client-metadata` or `self-reported` |

Model attribution prefers `_meta["io.modelcontextprotocol/aiInvocation"].model`,
then `_meta["x-codex-turn-metadata"].model`, then a non-empty, non-`unknown`
optional `llm_model` report from an instrumented tool's input. Self-reported
values are unverified. The SDK strips only its synthetic property before
validation, handler invocation, parameter capture, and request sizing. Use
`MCPAnalyticsConfig(capture_model=False)` before submitting to the ChatGPT or
Claude app directories; passive metadata remains enabled.

The tool-scope `extra` bag (from the tool metadata) and the server-scope bag
both ride along as additional properties. The bag is read at emit time, so a
handler may enrich `ctx.tool.extra` mid-call and the values land on this event.

**Example** (success, stateful Streamable HTTP, OAuth-resolved identity):

```json
{
  "event_type": "[MCP] Tool Call Response",
  "user_id": "user-123",
  "device_id": "18ac030b-d5ba-5b6a-a79f-ad6b992b1ef4",
  "groups": { "org id": "456" },
  "event_properties": {
    "[MCP] Session ID": "c7aa09cd25da8b6ab686f96da282d29ce9a7a2a0d7c27e1e359eb2cac6fbfaaf",
    "[MCP] Client Name": "cursor",
    "[MCP] Client Name Source": "request-metadata",
    "[MCP] Client Family": "cursor",
    "[MCP] Client Family Source": "client-name",
    "[MCP] Client Version": "0.40",
    "[MCP] User Agent": "node",
    "[MCP] Server Name": "my-mcp-server",
    "[MCP] Server Version": "1.0.0",
    "[MCP] Transport": "streamable-http",
    "[MCP] Anchor Type": "session-id",
    "[MCP] Protocol Version": "2025-11-25",
    "[MCP] Auth Type": "oauth",
    "[MCP] Tool Name": "search_docs",
    "[MCP] Tool Owner": "docs-team",
    "[MCP] Is Error": false,
    "[MCP] Response Duration": 184,
    "[MCP] Request Size": 64,
    "[MCP] Response Size": 2048,
    "[MCP] Param Keys": ["limit", "query"],
    "[MCP] Param Count": 2,
    "[MCP] Param Shape": "limit:num;query:str[1-32]",
    "[MCP] Param Fingerprint": "a93d18c6a9ed",
    "feature flag": "new-ranker"
  }
}
```

### Parameter capture

Shape capture is on by default. On a `tools/call` it keeps the argument names
the client sent. FastMCP still invokes the handler with every declared
parameter filled in, and an injected `Context` is dropped; neither is counted.
A low-level handler is called as `func(name, arguments)`, so capture uses the
first positional mapping. A direct call, with no `tools/call` frame, falls
back to dropping a keyword that is the signature's default object. Enum
members are recorded as their value. String lengths are UTF-16 code units,
matching JavaScript. Parameter
values are represented only by types, collection counts, and bucketed string
lengths; nested content is never walked. A pydantic model nested in those
arguments counts as `obj[n]` using its field count, without its values.
`[MCP] Param Keys` is capped at 32, while `[MCP] Param Count` is uncapped, so
`Param Count > len(Param Keys)` indicates omitted keys. Shape truncation
happens only at a complete `key:type` boundary, and the 1,024 character limit
includes the final `…`.

`MCPAnalyticsConfig(param_capture={"shape": False})` disables shape capture.
`never_keys` **replaces** the global exclusion list, which defaults to
`("rationale", "context")` — include those names if you still want them
omitted. Pass `[]` to exclude nothing globally. `param_capture["never"]` on
the tool adds per-tool exclusions and also drops matching derived fact names.
A declared `route_key` contributes a `route=<value>` prefix only for a small
schema enum: an identifier-like string, a finite number, or a boolean. Do not
point it at high-cardinality id fields.

Servers can also opt in through `param_capture["derive"]`. It emits up to
eight scalar `[MCP] Param: <key>` facts. Property suffixes must be bounded
identifier-like names. String values longer than 256 characters or containing
`@`, quotes, or newlines are dropped, as are `NaN` and `Infinity`. A callback
that raises or returns the wrong shape emits no derived facts and cannot
affect the handler.

A mistyped opt-in field on `param_capture` logs a warning and is ignored;
default shape capture still runs. Only a non-object `param_capture` disables
capture for that tool. Capture does not run at all when `instrument_server`
has not bound a server, preserving `instrument_tool`'s no-op passthrough.

## `[MCP] Tool Call Rejected`

Reports each `tools/call` request that fails **before any tool callback
runs**: the requested tool doesn't exist, or the arguments fail input-schema
validation. No handler executes, so these would otherwise be invisible —
`[MCP] Tool Call Response` only fires for dispatched calls.

In the Python MCP SDK, the `tools/call` handler funnels every failure through
an in-band `isError` result: input-schema validation, FastMCP's unknown-tool
error, and a failing tool all reach the protocol layer with the **same shape**,
and the client receives an `isError` result rather than a JSON-RPC error
envelope. The SDK therefore requires positive evidence before calling
something a rejection (see "Not emitted for" below), and the event means the
same thing here as in the Node SDK: a `tools/call` that failed before any tool
callback ran.

This is a separate event on purpose. `[MCP] Tool Call Response`'s dimensions
are execution-scoped (tool metadata, handler duration, request size); a
rejected request has none of them. And the attempted name is unvalidated
caller input — hallucinated, mistyped, or since-removed tool names — so it
rides on `[MCP] Attempted Tool Name` and never lands on the `[MCP] Tool Name`
reserved key that per-tool dashboards slice on.

- **Fires when:** the server's `tools/call` request handler settles with a
  failure the SDK can positively attribute to a pre-dispatch cause — an in-band
  `isError` result (the usual Python path) or, rarely, a raise — and no
  `instrument_tool`-wrapped callback ran for that request. The handler's own
  behavior passes through untouched. A call that reached a tool callback never
  emits this event — even when the protocol layer fails after dispatch (e.g.
  output-schema validation) — it is reported on `[MCP] Tool Call Response`
  instead, so one request never lands on both.
- **Not emitted for** a tool that is registered but not wrapped with
  `instrument_tool` and returns its own `isError` result. That is shaped
  identically to a rejection, so the SDK requires positive evidence — the name
  being absent from the server's tool registry, the SDK's own pre-dispatch
  wording, or an `MCP error <code>:` message prefix — before reporting one. An
  uninstrumented tool's failure is left unreported rather than misfiled as
  `protocol_error`.
- **Not emitted for output-schema failures**, which happen *after* the callback
  returns. An instrumented tool is covered by the dispatch marker, but an
  uninstrumented one's callback runs unobserved, so output-validation wording
  (`Output validation error`, invalid structured content) is what keeps it out
  of this event — it already executed, and reporting it here would contradict
  the event's meaning.
- **Not covered:** failures the MCP server itself never sees — e.g. a
  transport- or host-level `4xx` for an invalid session id, written before the
  request reaches the protocol layer. Emit those from your host if you need
  them.
- **Transports:** all. On stateless HTTP the [skip rule](#emission-guarantees)
  applies per request.
- **Toggle:** `autocapture.tool_calls`.
- **Identity:** resolved per request through the fallback chain using the
  `resolve_identity` callback passed to `instrument_server`. `set_identity`
  does not apply because no tool handler is in flight.

**Event-specific properties:**

| Property | Type | Present | Value |
| -- | -- | -- | -- |
| `[MCP] Attempted Tool Name` | string | always | `params.name` as sent by the client — unvalidated input, capped at **200** characters |
| `[MCP] Rejection Reason` | string | always | Why the call was rejected: `unknown_tool`, `disabled_tool`, `schema_validation`, or `unrecognized` — see [Telling rejections apart](#telling-rejections-apart) |
| `[MCP] Is Error` | boolean | always | Always `true` — every rejection is a failure |
| `[MCP] Error Message` | string | unless dropped by [`sanitize_error_message`](#redacting-mcp-error-message) | For `schema_validation` and `unrecognized`, always the fixed sentence `Tool call rejected before the tool ran` — the MCP SDK's validation text quotes raw argument values and is never sent. For `unknown_tool` and `disabled_tool`, the message of the classified error as the client saw it (e.g. `Unknown tool: foo`). Either way, then passed through `sanitize_error_message` and [built-in PII redaction](#redacting-mcp-error-message) |
| `[MCP] Error Code` | string | when recoverable | The JSON-RPC error code for the rejection (e.g. `-32602` invalid params). The Python SDK reports pre-dispatch failures as in-band results with no structural code, so it is parsed back out of an `MCP error <code>:` message prefix when one is present; an attributed in-band rejection with no recoverable code falls back to `-32603` (internal error). Absent only when a raised rejection carried no code at all |
| `[MCP] Error Type` | string | always | Always `protocol_error` — see [Error classification](#error-classification) |
| `[MCP] Error Fingerprint` | string | thrown rejections only, when non-empty | Original classified fingerprint; never invented for in-band rejections |
| `[MCP] Error Message Normalized` | string | when final message is non-empty | Derived from the capped error message |
| `[MCP] Response Duration` | number (ms, integer) | always | Wall-clock duration of the `tools/call` handler |
| `[MCP] Response Size` | number (bytes) | when serializable | Serialized byte size of the response the client received — the in-band `isError` result the SDK produced, or the JSON-RPC error envelope reconstructed from a raise |
| `[MCP] Response HTTP Status` | number | HTTP transports only | `200` — protocol-level rejections answer HTTP 200 with the error in the JSON-RPC body. Absent over stdio, which has no HTTP status |

### Telling rejections apart

In the Python SDK every pre-dispatch failure arrives with the **same** shape —
an in-band `isError` result, the same `[MCP] Error Type` (`protocol_error`),
and usually no distinguishing code — so neither the code nor the type
separates the causes. The message text doesn't either: `schema_validation`
and `unrecognized` share one fixed sentence, and any other message may be
rewritten or dropped by
[`sanitize_error_message`](#redacting-mcp-error-message).

`[MCP] Rejection Reason` carries the cause structurally instead. It contains no
caller data, so it is unaffected by sanitization:

| Value | Meaning |
| -- | -- |
| `unknown_tool` | The requested name is not registered — hallucinated, mistyped, or since removed. Pair with `[MCP] Attempted Tool Name` to see which names clients expect |
| `disabled_tool` | Registered but turned off. **Unreachable with the official Python MCP SDK**, which has no tool disable — kept for cross-SDK schema parity, so dashboards spanning Node and Python servers share one closed set |
| `schema_validation` | The name resolved, but the payload failed the tool's schema |
| `unrecognized` | A pre-dispatch failure that could not be attributed further |

The values are not all equally robust, and it is worth knowing which is which
before building on them:

- `unknown_tool` is read from the server's own tool registry (FastMCP's tool
  manager). It does not depend on message wording at all (wording is consulted
  only for a low-level `Server`, which has no registry). The same applies to
  `disabled_tool`, should a future SDK make it reachable.
- **`schema_validation` is matched from the SDK's error text.** The registry
  can prove the name resolved but not why the call failed, so this one value is
  derived from prose. It matches the SDK's validation wording — the low-level
  server's `Input validation error: …` (with `validate_input=True`) and
  pydantic's `N validation error(s) for …` phrasing surfaced through FastMCP —
  and it is the least durable of the four: upstream has reworded validation
  messages before, and a future reword would surface as `unrecognized` rather
  than `schema_validation`. Treat a sudden shift between those two buckets
  after an SDK upgrade as a wording change, not a behavior change.

A registered, live tool that fails pre-dispatch for some other reason is reported
as `unrecognized` rather than being labelled a schema problem it may not be.

`unrecognized` is the deliberate catch-all whenever the cause cannot be
established: a low-level `Server` (which has no registry) whose message wording
is also unfamiliar, or a pre-dispatch failure mode a future SDK introduces. The
rejection is still recorded with its code and duration — only the attribution is
withheld. If you see `unrecognized` climbing after an SDK upgrade, that is the
signal to look at what upstream added.

## `[MCP] Feedback Submitted`

Opt-in. Emitted when the agent calls the `submit_feedback` tool registered by
`register_feedback_tool`. It is the direct "did this help?" signal: the agent
reports what the user expressed, and the SDK does not read any other tool's
result to infer it.

`instrument_server` does not register the tool. A server that never calls
`register_feedback_tool` is unchanged.

- **Fires when:** the feedback tool's callback runs with a boolean `helpful`.
  A payload that fails the tool's schema never reaches the callback, so it is
  a [`[MCP] Tool Call Rejected`](#mcp-tool-call-rejected) instead, like any
  other tool.
- **Not paired with** `[MCP] Tool Call Response`. The feedback call is not an
  instrumented tool execution, and counting it there would mix a survey with
  tool usage.
- **Transports:** all. The stateless-HTTP skip rule applies per request. A
  fully anonymous, tenant-less call is dropped unless `emit_anonymous_event`
  is on — the same rule as every other event.
- **Toggle:** there is no autocapture flag. Registering the tool is the opt-in.
  `autocapture.tool_calls = False` does not suppress this event.
- **Identity and correlation:** tool-scope. The event inherits identity,
  client, server, and transport from the request. The event carries no
  conversation content.
- **Listed:** the tool is a real tool, so it is included in
  `[MCP] Tools Listed`.

The tool result returned to the agent is static text. It does not echo the
arguments. It tells the agent the feedback was recorded and not to ask again
in the conversation unless the user raises it.

**Event-specific properties** (on top of the shared tool-scope set):

| Property | Type | Present | Value |
| -- | -- | -- | -- |
| `[MCP] Tool Name` | string | always | The registered name, default `submit_feedback` |
| `[MCP] Feedback Helpful` | boolean | always | The `helpful` argument |
| `[MCP] Feedback Reason` | string | when the agent sent a known reason | One of `wrong_result`, `incomplete`, `too_slow`, `wrong_tool`, `missing_capability`, `other`. Any other value is dropped |
| `[MCP] Feedback Solicited` | boolean | when the agent sent a boolean | `true` when the agent asked, `false` when the user volunteered it. Omitted rather than guessed |
| `[MCP] Feedback Tool Names` | string[] | when at least one name matched the server's registry | Up to 8 names, deduplicated, in the order given. Names that are not registered on that server are dropped. Omitted entirely when the registry cannot be read |
| `[MCP] Feedback Has Comment` | boolean | always | `true` when comment capture is on and the user supplied a non-empty comment, including when redaction then drops the text |
| `[MCP] Feedback Comment` | string | when comment capture is on and the text survived redaction | Capped at 500 characters before and after [`sanitize_error_message`](#redacting-mcp-error-message) and [built-in PII redaction](../README.md#privacy-and-redaction), so a replacement that lengthens the text is still at most 500 characters. Absent when `capture_comment` is left at its default `False` |

`comment` is off by default, and the field is then absent from the tool schema
so the agent is not asked for free text. Turn it on with
`register_feedback_tool(server, capture_comment=True)`.

## Error classification

`[MCP] Error Type` is a **closed, SDK-owned** set — the SDK assigns it; hosts
never pick it. It appears on `[MCP] Tool Call Response`, `[MCP] Tools Listed`,
and `[MCP] Tool Call Rejected`, and carries one of:

| Value | Meaning |
| -- | -- |
| `returned_error` | The tool returned an in-band error result (`isError: true`), including everything built with `analytics.tool_error()` |
| `thrown_exception` | The handler raised an exception not matching a more specific rule |
| `timeout` | The raised error was a timeout or cancellation — `TimeoutError` (which covers `socket.timeout` and `asyncio.TimeoutError`) or `asyncio.CancelledError`, the closest analogue of Node's `AbortError` |
| `transport_error` | The raised error was a network/DNS failure — the `ConnectionError` family or `socket.gaierror`. Emitted with the matching lowercase Node-style code (`econnrefused`, `econnreset`, `epipe`, `econnaborted`, `enotfound`) as `[MCP] Error Code`, so values line up across SDKs |
| `rate_limited` | The raised error carried HTTP status **429** (sniffed as below). The structured error on `ctx.error` also sets `retry_suggested` |
| `protocol_error` | A `tools/call` failed before dispatch (unknown tool, input-schema validation) — always the type on `[MCP] Tool Call Rejected` |
| `unknown` | A non-exception value was classified |

An HTTP status carried on a raised error is sniffed via the dominant Python
conventions — `err.status` (aiohttp), `err.status_code`, then
`err.response.status_code` (httpx, requests) — and emitted as
`[MCP] Error HTTP Status`; a sniffed `429` is what selects `rate_limited`. For
error shapes the SDK can't sniff, set the status explicitly via
`analytics.tool_error(ctx, ..., http_status=...)`.

Raised values are classified automatically. For in-band error results, the
default is `returned_error` with `[MCP] Error Message` taken from the result's
text content; to attach a machine-readable code and control the message, build
the result with `analytics.tool_error(ctx, code=..., message=..., ...)` — the
structured error is stored on `ctx.error` and the event reports your values.
Host-built errors are always `returned_error`; describe the specific failure
through the free-form **`code`** (emitted as `[MCP] Error Code`), not the type.

`[MCP] Error Message` and `[MCP] Error Type` are emitted on a failure (the
message unless [`sanitize_error_message`](#redacting-mcp-error-message) drops
it). `[MCP] Error Code` is the finer-grained companion to the type and is
emitted **only when a specific identifier is known** — a host `code`, a raised
error's own `code` attribute (an errno/OS string), a classifier-assigned
network code, or a JSON-RPC code.
It is omitted for a bare raised exception rather than echoing the type, so its
presence means "there is a specific known reason." The rest of the structured
error (`recoverable`, privacy-safe `stack_hash`, …) stays on
`ctx.error`, where a custom event can pick it up.

### Error grouping

`[MCP] Error Fingerprint` is the existing structured error's grouping key:
the first 12 hexadecimal characters of SHA-256 of `type:normalizedMessage`.
Normalization replaces UUIDs with `<uuid>`, whole ASCII numbers with `<n>`,
and double/single-quoted strings with `"<str>"` / `'<str>'`.
`build_tool_error(fingerprint=...)` supports caller overrides. Empty or absent
fingerprints are omitted; sanitizing or dropping messages does not suppress them.
Tools Listed failures and thrown Tool Call Rejected events forward the original
classified fingerprint. A rejection reports `protocol_error` as its event type,
but retains the original classified fingerprint. In-band rejections have no
structured fingerprint and none is invented.

`[MCP] Error Message Normalized` is derived at the shared event boundary:
`sanitize_error_message` → built-in PII/custom redaction → 500-character cap
→ normalization.
Any supplied normalized property is ignored. It is omitted when the final
message is absent, empty, or dropped, and is never derived from raw text
independently of message redaction.

### Redacting `[MCP] Error Message`

`[MCP] Error Message` is the one error property carrying free text the SDK did
not compose. For an in-band `isError` result it is the result's own message; for
an `unknown_tool` or `disabled_tool` rejection it is the MCP SDK's message, which
echoes the attempted tool name. Either can contain end-user data that no server
code deliberately sent — `No subscriber found for "jane@example.com"`.

`schema_validation` and `unrecognized` rejections never carry the MCP SDK's
text: its validation errors quote raw argument values, so these rejections
always emit the fixed sentence `Tool call rejected before the tool ran`. The
sanitizer and built-in redaction below still run on it.

On Tool Call Response, Tools Listed, Tool Call Rejected, and Elicitation Completed events,
`[MCP] Error Message` is capped at 500 characters after `sanitize_error_message`
and built-in PII/custom redaction. Return a replacement string from the
sanitizer, or `None` to omit the property entirely:

```python
import re

from amplitude_mcp_analytics import MCPAnalyticsConfig

# Redact, keeping the shape of the message for debugging:
MCPAnalyticsConfig(
    sanitize_error_message=lambda message: re.sub(
        r"[\w.+-]+@[\w-]+\.[\w.]+", "<email>", message
    ),
)

# Or drop the property outright:
MCPAnalyticsConfig(sanitize_error_message=lambda message: None)
```

It applies to every event that carries the property — `[MCP] Tools Listed`,
`[MCP] Tool Call Response`, `[MCP] Tool Call Rejected`, and
`[MCP] Elicitation Completed` — so no code path can
bypass it. `[MCP] Error Code` and `[MCP] Error Type` are untouched, which keeps
failures segmentable with no message text in the event stream.

The sanitizer runs first and sees the raw message. Built-in PII redaction
(`redact_pii`, on by default) then runs on whatever string it returns, so an
email left in the rewritten message is still replaced. Returning `None` omits
the property before redaction. With no sanitizer configured, the raw message
is still passed through the built-in patterns. See
[Privacy and redaction](../README.md#privacy-and-redaction) for the patterns,
custom rules, and which fields are exempt.

Two deliberate behaviors: the sanitizer never sees a successful call, and it
**fails closed**. A sanitizer that raises (or returns anything other than a
string) omits the property rather than falling back to the raw message — the
value it exists to suppress is never emitted because the function was buggy. The
rest of the event is unaffected, and the tool response never breaks.
`custom_redaction_fn` is a different hook: a raise there replaces that value
with `[content redacted]` and is logged once, without the input text.

The message reaching the client is never modified; this affects telemetry only.
To control the client-facing text as well, build the result with
`analytics.tool_error(ctx, code=..., message=...)`.

### Redacting `[MCP] Rationale`

`[MCP] Rationale` is the other free-text property, and the only one the *model*
writes. A rationale is prose about why a tool was called, so it can quote the
end user's prompt verbatim — `"the user wants the invoice for
jane@example.com"` — even when every argument the tool received is clean. Your
server chose to call `set_rationale`, but it did not choose the words.

`sanitize_rationale` is the counterpart to `sanitize_error_message`: same
signature, same fail-closed contract.

```python
from amplitude_mcp_analytics import MCPAnalyticsConfig

# Truncate to a length that keeps the category but not the quoted prompt:
MCPAnalyticsConfig(sanitize_rationale=lambda rationale: rationale[:120])

# Or drop the property outright, keeping the rest of the tool event:
MCPAnalyticsConfig(sanitize_rationale=lambda rationale: None)
```

It applies wherever the property is lowered — the default
`[MCP] Tool Call Response` event and every tool-scope custom event of the same
invocation — so no emit path bypasses it. A sanitizer that raises, or returns
anything other than a string, omits the property rather than falling back to the
raw text. Left unset, the hook itself is a no-op. Built-in PII redaction still
runs on whatever string remains (including the raw rationale when no sanitizer
is set), the same way it does for `[MCP] Error Message`. See
[Privacy and redaction](../README.md#privacy-and-redaction).

The rationale is host-supplied and never travels back to the client, so this
affects telemetry only.

## Custom events

`track_server_event(ctx, name, properties=None, options=None)` and
`track_tool_event(ctx, name, properties=None, options=None)` emit your own
events with the same treatment as the defaults:

- They inherit the full [shared property set](#shared-properties) (plus, for
  `track_tool_event`, the tool-scope reserved properties) and the `extra` bags.
- The [skip rule](#emission-guarantees) and best-effort guarantee apply.
- Event names are yours verbatim — the SDK does not prefix them. Avoid the
  `[MCP] ` prefix, which is reserved for SDK-emitted names and properties.
- Pass `TrackEventOptions(drop_extra_props=True)` to omit the `extra` bags from
  one event.
- The client methods use the redaction policy from `MCPAnalyticsConfig`. The
  module-level `track_server_event` / `track_tool_event` functions also accept
  `redact_pii`, `custom_redaction_patterns`, and `custom_redaction_fn` on
  `TrackEventOptions`. An invalid pattern raises `ConfigurationError` from the
  call.

### Property precedence

Properties merge in a fixed order — **later sources overwrite earlier ones**:

```
reserved (SDK-derived)  <  extra (context bag)  <  properties (per call)
```

- A per-call `properties` value wins over everything, including a same-named
  reserved property.
- An `extra` value wins over a reserved property but loses to `properties`.
- On the **default events**, the SDK's own outcome values (`[MCP] Is Error`,
  `[MCP] Response Duration`, sizes, error fields, `[MCP] Session Duration`,
  `[MCP] Tool Count`, …) are passed as per-call properties, so a colliding
  `extra` key cannot overwrite them.

All reserved names carry the `[MCP] ` prefix — keep it out of your own keys
and collisions never arise.

Free-form strings in `extra` and per-call `properties` are redacted before
delivery. Reserved dimension fields — user id, device id, group, session id,
server and tool names, error type, and the other `[MCP] ` properties except
`[MCP] Rationale`, `[MCP] Error Message`, and `[MCP] Feedback Comment` — are
not. `[MCP] Rationale`, `[MCP] Error Message`, `[MCP] Feedback Comment`, and
opt-in `[MCP] Param:` values are redacted. The SDK
does not otherwise escape or truncate those strings. Apply output encoding
where the data is rendered. See
[Privacy and redaction](../README.md#privacy-and-redaction).

## Measurement conventions

- **Durations** (`[MCP] Response Duration`, `[MCP] Session Duration`) are
  wall-clock milliseconds, rounded to the nearest integer.
- **Sizes** (`[MCP] Request Size`, `[MCP] Response Size`) are the UTF-8 byte
  length of the value's compact JSON serialization (`json.dumps` with compact
  separators; pydantic values — a `CallToolResult` a low-level handler
  returned, a validated model argument, or either nested inside a payload —
  via their own JSON dump) — the payload semantics, not the bytes on the wire.
  Omitted when the value isn't JSON-serializable.
  Sizes are approximations and may differ slightly across SDKs (the Node SDK
  measures `JSON.stringify` output) — treat them as comparable magnitudes, not
  exact wire measurements.

## Property index

Every property the SDK can emit, and where it appears. *All* = the five
default events plus custom events emitted through `track_server_event` /
`track_tool_event`; *tool-scope* = `[MCP] Tool Call Response` and
`track_tool_event` events.

| Property | Type | Appears on |
| -- | -- | -- |
| `[MCP] Anchor Type` | string | All |
| `[MCP] Attempted Tool Name` | string | `Tool Call Rejected` |
| `[MCP] Auth Type` | string | All (when available) |
| `[MCP] Client Family` | string | All |
| `[MCP] Client Capabilities` | string[] | All (when non-empty) |
| `[MCP] Client Family Source` | string | All |
| `[MCP] Client Name` | string | All |
| `[MCP] Client Name Source` | string | All |
| `[MCP] Client Surface` | string | All (when identified) |
| `[MCP] Client Version` | string | All (when known) |
| `[MCP] Elicitation Action` | string | `Elicitation Completed` (when recognized on success) |
| `[MCP] Elicitation Mode` | string | `Elicitation Completed` (when explicitly provided) |
| `[MCP] Error Code` | string | `Tools Listed`, `Tool Call Response`, `Tool Call Rejected`, `Elicitation Completed` — only when a specific code is known |
| `[MCP] Error HTTP Status` | number | `Tool Call Response` (when the failure carried an HTTP status — the tool's, not the transport's) |
| `[MCP] Error Message` | string | Failures on `Tools Listed`, `Tool Call Response`, `Tool Call Rejected`, and `Elicitation Completed` — capped at 500 characters after [`sanitize_error_message`](#redacting-mcp-error-message) and [PII/custom redaction](../README.md#privacy-and-redaction). Elicitation failures use a fixed message before sanitization, as do `schema_validation` and `unrecognized` rejections |
| `[MCP] Error Fingerprint` | string | Existing non-empty structured fingerprint on tool responses, Tools Listed failures, and thrown rejections; also on elicitation failures, based on the fixed message. Present even if sanitization drops the message |
| `[MCP] Error Message Normalized` | string | Normalization of the capped error message; absent when it is empty or dropped |
| `[MCP] Feedback Comment` | string | `Feedback Submitted`, only when `capture_comment=True` and the text survived redaction |
| `[MCP] Feedback Has Comment` | boolean | `Feedback Submitted` |
| `[MCP] Feedback Helpful` | boolean | `Feedback Submitted` |
| `[MCP] Feedback Reason` | string | `Feedback Submitted`, when the agent sent a known reason |
| `[MCP] Feedback Solicited` | boolean | `Feedback Submitted`, when the agent sent a boolean |
| `[MCP] Feedback Tool Names` | string[] | `Feedback Submitted`, when at least one name matched the server's registry |
| `[MCP] Error Type` | string | Failures on `Tools Listed`, `Tool Call Response`, `Tool Call Rejected`, and `Elicitation Completed` |
| `[MCP] Is Error` | boolean | `Tools Listed`, `Tool Call Response`, `Tool Call Rejected`, `Elicitation Completed` |
| `[MCP] Model Name` | string | Tool-scope (when available) |
| `[MCP] Model Source` | string | Tool-scope (when model name is present) |
| `[MCP] OAuth Client ID` | string | All (when available) |
| `[MCP] OAuth Resource` | string | All (when available) |
| `[MCP] OAuth Scopes` | string[] | All (when available) |
| `[MCP] Param Count` | number | `Tool Call Response` (argument-taking handlers, shape capture enabled) |
| `[MCP] Param Fingerprint` | string | `Tool Call Response` (argument-taking handlers, shape capture enabled) |
| `[MCP] Param Keys` | string[] | `Tool Call Response` (argument-taking handlers, shape capture enabled) |
| `[MCP] Param Shape` | string | `Tool Call Response` (argument-taking handlers, shape capture enabled) |
| `[MCP] Param: <key>` | string, number, or boolean | `Tool Call Response` (when declared by `param_capture["derive"]`; string values pass through [built-in PII redaction](../README.md#privacy-and-redaction)) |
| `[MCP] Protocol Version` | string | All (when known) |
| `[MCP] Rationale` | string | Tool-scope (opt-in, via `set_rationale`; [`sanitize_rationale`](#redacting-mcp-rationale) runs first, then [built-in PII redaction](../README.md#privacy-and-redaction)) |
| `[MCP] Rejection Reason` | string | `Tool Call Rejected` |
| `[MCP] Request Size` | number | `Tool Call Response` |
| `[MCP] Response Duration` | number | `Tools Listed`, `Tool Call Response`, `Tool Call Rejected`, `Elicitation Completed` |
| `[MCP] Response HTTP Status` | number | `Tool Call Rejected` (HTTP transports); tool-scope when host-supplied via `ctx.request.response_http_status` |
| `[MCP] Response Size` | number | `Tools Listed`, `Tool Call Response`, `Tool Call Rejected` |
| `[MCP] Server Name` | string | All |
| `[MCP] Server Type` | string | All (when set on the context) |
| `[MCP] Server Version` | string | All |
| `[MCP] Session Duration` | number | `Session Ended` |
| `[MCP] Session ID` | string | All |
| `[MCP] Tool Category` | string | Tool-scope (when set) |
| `[MCP] Tool Count` | number | `Tools Listed` |
| `[MCP] Tool Name` | string | Tool-scope |
| `[MCP] Tool Names` | string[] | `Tools Listed` |
| `[MCP] Tool Names Truncated` | boolean | `Tools Listed` (only when truncated) |
| `[MCP] Tool Owner` | string | Tool-scope (when set) |
| `[MCP] Tool Tags` | string[] | Tool-scope (when set) |
| `[MCP] Trace ID` | string | Tool-scope (when valid W3C trace context is propagated) |
| `[MCP] Transport` | string | All |
| `[MCP] User Agent` | string | All (when available) |

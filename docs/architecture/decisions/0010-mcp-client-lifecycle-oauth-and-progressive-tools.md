# 0010: MCP Client Session Ownership, OAuth PKCE Flows, Progressive Catalog, and Compaction-Aligned Tool Hiding

- **Status:** Accepted
- **Date:** 2026-12-31
- **Owners:** Monkeybot MCP & Integrations
- **Related docs:** [mcp.md](../../mcp.md), [progressive-mcp-tools.md](../../progressive-mcp-tools.md), [skills.md](../../skills.md)
- **Supersedes:** None

## Context

Monkeybot connects to local stdio and remote Streamable HTTP MCP servers via the official `mcp` Python SDK, exposing tools, resources, prompts, and MCP Skills (SEP-2640) across multiple concurrent sessions sharing one gateway `MCPClient`. Operating MCP reliably at scale introduces five distinct constraints:

- **AnyIO task-affine cancel scopes & HTTP error deadlocks:** AnyIO cancel scopes inside MCP transports must be entered and exited in the same `asyncio` task. On Streamable HTTP 401/403/5xx responses, the transport cancels the session owner via an AnyIO cancel scope rather than raising directly from `initialize()`, risking handshake deadlocks or orphaned stdio child processes during cancellation.
- **Optional dependencies, startup latency & prompt-cache stability:** Core `monkeybot` must remain importable without `mcp`/`httpx`. Eagerly connecting every server in `mcp.json` slows startup and bloats context; non-deterministic JSON schema key ordering across reconnects breaks LLM prompt caches; removing idle MCP tools mid-conversation breaks prompt caches a second time.
- **Remote cloud-browser billing leaks:** Closing a local stdio MCP transport kills the local child process without notifying remote cloud-browser services (such as Browser Use Cloud), leaving paid sessions running.
- **Out-of-band OAuth security & UX:** Remote MCP servers require OAuth authorization-code + PKCE flows without ever writing tokens into `mcp.json` or opening surprise browser windows during background startup. Concurrent 401 responses can trigger refresh storms, and cancelled re-logins must not wipe working credentials.
- **Remote skill integrity:** MCP servers advertising `io.modelcontextprotocol/skills` deliver files via `resources/read` that require deterministic ordering and digest verification.

## Decision

1. **Per-Server Session-Owner Task & Cancellation-Safe Teardown (`core/mcp/mcp_client.py`):**
   - Spawn one dedicated `_hold_session` task per logical MCP server that owns its `AsyncExitStack` for the full connection lifetime; `disconnect()` signals a `stop` event and awaits that owner task.
   - Distinguish AnyIO cancel-scope cancellations (message containing `"Cancelled via cancel scope "`) from caller cancellations so HTTP 401/403/5xx errors surfaced during `stack.aclose()` resolve the ready `Future` cleanly instead of deadlocking.
   - Use `run_cleanup()` to defer pending task cancellation during `disconnect_all()` so stdio child processes are never orphaned, and never swallow `BaseException` subclasses in concurrent connect batches.
2. **Lazy Optional SDK Imports, Canonical Tool Schemas & Progressive Catalog (`core/mcp/mcp_client.py`):**
   - Import `mcp`, `httpx`, and `httpx2` lazily inside connection helpers so importing `monkeybot.core.mcp.mcp_client` succeeds without optional packages installed.
   - Recursively sort JSON-schema object keys in `canonical_schema()` so tool definitions serialize byte-identically across reconnects, and match prefixed `server__tool` names longest-server-name first.
   - Register `mcp.json` entries in a progressive catalog without connecting unless `autoConnect=true` (supporting non-blocking concurrent connect via `wait=False` and diff-based `apply_catalog_diff` that keeps untouched servers connected during reloads). Replace binary resource blobs with MIME/size summaries rather than injecting raw base64 into turns.
3. **Best-Effort `browser_stop` RPC Before Disconnect (`core/mcp/mcp_client.py`):**
   - Before closing any MCP server that advertises an unprefixed `browser_stop` tool, invoke `browser_stop` best-effort under a bounded 10s timeout (`_BROWSER_STOP_TIMEOUT_S`) so remote cloud-browser sessions terminate before `stack.aclose()`.
4. **Out-of-Band Browser OAuth + PKCE & Non-Interactive Background Connect (`core/mcp/oauth_flow.py`):**
   - Persist OAuth tokens and dynamic client registrations outside `mcp.json` in per-URL hashed user-only JSON files. Bypass browser OAuth whenever explicit `client_credentials`/`password` grants or static `Authorization` headers are configured.
   - On background connects, attach `StoredBearerAuth` only when tokens already exist, refreshing once on 401 under a cross-task/cross-process lock with stale-token deduplication; on unsigned 401 failures, probe RFC 9728 metadata (path-specific then origin) and mark status `needs_auth` without opening a browser.
   - Stage interactive login writes in `_StagedTokenStorage` until commit (leaving previous working credentials intact on cancel) and reuse the previous loopback redirect port so existing dynamic client registrations remain valid.
5. **Compaction-Aligned Per-Session Tool Hiding (`core/mcp/session_visibility.py`):**
   - Track idle turn counts and hidden MCP servers per chat session without disconnecting the shared process-wide `MCPClient`.
   - Defer hiding idle servers until a history rewrite/compaction already replaces the cached message prefix; once hidden, keep a server hidden even if the model attempts a remembered tool name until explicitly re-enabled via `enable_mcp` / `record_use`.
6. **MCP Skills Extension (SEP-2640) Integrity (`core/mcp/skills_ext.py`):**
   - Negotiate skills via `server_capabilities.extensions`, sort discovered skill entries deterministically, and verify declared `sha256:<hex>` digests when reading files via `resources/read`, raising `ValueError` on mismatch for diagnostic error reporting.

## Alternatives considered

- **Managing MCP `AsyncExitStack` directly inside request/disconnect tasks:** Rejected because AnyIO raises `RuntimeError` when exiting a cancel scope from a different task than the one that entered it.
- **Disconnecting idle MCP servers globally across the gateway:** Rejected because one idle chat session would drop active tools for other concurrent sessions sharing `MCPClient`.
- **Storing OAuth tokens inside `mcp.json`:** Rejected because `mcp.json` is version-controlled/shared agent config where credentials must never be written.

## Consequences

### Positive

- MCP stdio and Streamable HTTP transports connect, authenticate, reload, and tear down cleanly without cancel-scope crashes, handshake deadlocks, or orphaned child processes.
- Prompt-cache hit rates stay intact across MCP reconnects and per-session idle hiding.
- Remote cloud-browser sessions receive bounded `browser_stop` termination before local transport teardown.

### Negative

- Bridging MCP SDK 1.x/2.x and AnyIO teardown races currently requires string-matched teardown noise filters, 2/3-tuple stream unpacking, and `uncancel()` juggling in `_release_held_session`.
- OAuth sign-in currently mutes the global `'mcp'` logger level briefly rather than using a task-scoped filter.

### Follow-up

- Track removing AnyIO teardown string matching, dropping MCP SDK 1.x tuple compat, replacing global `_quiet_sdk_logs` mutation, and removing test-only `list_skills` duck-typing under **Persistence, Config, MCP & Memory** in [comment-excuses.md](../../comment-excuses.md).

## Validation

- Run `uv run --no-sync pytest tests/unit/core/mcp -q`.
- Run `uv run --no-sync pytest regression/t2/mcp -q`.

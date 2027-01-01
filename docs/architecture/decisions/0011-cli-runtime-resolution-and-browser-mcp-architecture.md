# 0011: Thin CLI Runtime Resolution, Process-Group Lifecycle, and Browser MCP Multi-Chat & Sealed-Login Architecture

- **Status:** Accepted
- **Date:** 2026-12-31
- **Owners:** Monkeybot CLI & Browser MCP
- **Related docs:** [getting-started.md](../../getting-started.md), [browser-mcp.md](../../browser-mcp.md), [browser-mcp-perf-baseline.md](../../browser-mcp-perf-baseline.md), [browser-mcp-performance-plan.md](../../browser-mcp-performance-plan.md), [deploy-aws-agentcore.md](../../deploy-aws-agentcore.md)
- **Supersedes:** None

## Context

`monkeybot-cli` and `integrations/browser-mcp` are companion packages used both standalone and embedded inside Spaces (`monkeyapp`). They operate across process boundaries, desktop restarts, concurrent chats, and remote cloud browser backends:

- **Thin CLI vs. per-agent extras:** Installing every provider/storage extra (`bedrock`, `postgres`, `firestore`, `memory`, `browser-mcp`) into `monkeybot-cli` creates heavy dependency conflicts, yet config-only agents (with only `monkeybot_config/` and no `pyproject.toml`) still expect MemPalace memory, DuckDuckGo web search, and `browser-mcp` to work out of the box without mutating workspace files.
- **Orphaned gateway grandchildren & `!` shell runaway:** Electron sends `SIGTERM` only to the CLI shim; plain `subprocess.run` exits while leaving `uv run` / `uvicorn` grandchildren holding ports. Similarly, OpenSandbox control-plane containers differ from worker `run_command` images, and local `!` shell escapes in `monkeybot chat` can spawn pipe-holding grandchildren or flood stdout.
- **Multi-chat embedded Chromium & stale CDP bridges:** Spaces exposes one embedded Chromium instance to multiple concurrent chats and publishes its live loopback CDP URL/token under `~/.monkeybot/runtime/in-app-cdp-*`, while `mcp.json` often retains a dead port from a prior launch. `browser-harness` misinterprets authenticated 403 responses as Chrome's Allow-debugging popup and embeds tokenized URLs in exception messages returned to the model; `browser-harness 0.1.x` also cannot send SigV4-signed WebSocket headers required by AWS Bedrock AgentCore, and detached daemons keep cloud browsers billing if stdio exits without `browser_stop`.
- **Credential-free sealed login & compact DOM interaction:** Delegating sign-in to Spaces' local HTTP bridge must keep raw credentials out of agent context, resist corporate `HTTP_PROXY` interception, fail closed on origin mismatch, and prevent future bridge fields from leaking secrets; meanwhile screenshot+coordinate clicking is brittle and token-heavy.

## Decision

1. **Thin CLI & 4-Tier Gateway Python Runtime Resolution (`cli/src/monkeybot_cli/runtime_python.py`, `compat.py`):**
   - Keep `monkeybot-cli` depending only on base `monkeybot`. Resolve the gateway interpreter in priority order: (1) `<agent_root>/.venv`, (2) `uv run python` when `pyproject.toml` exists, (3) a deterministic CLI-managed cache venv keyed by `monkeybot` version, Python version, mirrored CLI+YAML extras, and checkout source mtime (provisioned atomically via `--relocatable` staging + `os.replace`, always bundling `memory`, `web-search`, and `monkeybot-browser-mcp`), and (4) `sys.executable`.
   - Validate core/memory compatibility via a stdlib-only PEP 440 probe using `raise` (not `assert`, immune to `python -O`), parsing bounds directly from single-source `COMPATIBLE_CORE_RANGE` (`>=LOWER,<UPPER`). Never rewrite user `pyproject.toml` pins, and refuse to start the gateway on probe failure.
2. **Process-Group Isolation, OpenSandbox Image Separation & Additive Refresh (`commands/run_cmd.py`, `opensandbox_lifecycle.py`, `scaffold.py`, `tests/contracts/test_scaffold_reexports.py`):**
   - Spawn gateways and `!` local shell commands in new sessions (POSIX `start_new_session=True`, Windows `CREATE_NEW_PROCESS_GROUP`). Forward `SIGTERM`/`SIGINT`/`SIGHUP` to the entire process group via `os.killpg`, wait for the whole group to exit, escalate to `SIGKILL`/`taskkill`, map signaled exits to `128+signal`, re-verify `proc.poll()` after `/health` 200, refuse pre-occupied ports before spawn, and cap `!` output during streaming at 100k chars while killing lingering pipe holders.
   - Resolve OpenSandbox's control-plane image strictly from `SANDBOX_SERVER_IMAGE` / `OPENSANDBOX_SERVER_IMAGE` (never falling back to worker `SANDBOX_IMAGE`), abort health waits early on container exit, and pass `docker_wait_secs=2.0` from `monkeybot run`.
   - Keep `monkeybot refresh` strictly additive for live config (never deleting user entries, rewriting `AGENT.md`/`mcp.json`/model settings, or re-adding removed create-only allowlist prefixes) while overwriting reference examples. Verify `monkeybot.scaffold.__all__` via AST parsing before import (T1-OPS-01) so missing re-exports are never masked behind `"CLI not installed"`.
3. **Per-Chat Spaces Daemon Isolation & In-App CDP Redaction (`browser_mcp/chat_context.py`, `in_app_cdp.py`, `app.py`):**
   - Isolate Spaces in-app chats by `(MONKEYBOT_RUN_ID, thread_id)` into per-chat `ChatContext` instances—each owning a named harness daemon launched with its own `chat=`-scoped CDP URL, dedicated `TabRegistry`, and `RLock`—while keeping local Chrome and AgentCore on one shared context. Fence stop/start races via `_stopping_daemons`, keep `ChatContext` objects stable on `drop()`, and sweep idle daemons on a background thread while preserving tab aliases.
   - Prefer `~/.monkeybot/runtime/in-app-cdp-url` over process env (clearing self-set env vars when the file disappears without disturbing operator endpoints); connect daemons directly via tokenized loopback WebSocket URLs (attaching local tokens only to loopback hosts, with URL query token winning over stale token files) to bypass unauthenticated HTTP 403 probes.
   - Wrap every registered tool at registration time via `_public_tool` to rewrite Spaces 403 errors (dropping the cause chain) and redact query tokens before any error reaches the model.
4. **Sealed In-App Login Allowlist & Origin Verification (`browser_mcp/login.py`):**
   - Bypass environment proxies via `ProxyHandler({})` on loopback bridge requests, apply a 150s timeout covering Spaces' 120s approval window, construct tool results strictly by allowlist (fields, error strings, MFA/mode enums), always surface the actual origin acted on, and fail closed when `expected_origin` is provided but no origin is echoed by an older bridge.
5. **Playwright-Backed AgentCore Backend & Mandatory Exit Shutdown Hooks (`browser_mcp/agentcore.py`, `playwright_helpers.py`, `server.py`):**
   - Split AgentCore into a Playwright-agnostic session lifecycle manager (`agentcore.py`) and a `browser_harness.helpers`-compatible Playwright driver (`playwright_helpers.py`) marshaling all calls onto one dedicated `ThreadPoolExecutor` thread and transparently restarting once on ~15-30 min session-TTL connection death. Explicit CDP endpoints always win over `BROWSER_BACKEND=agentcore`.
   - Install idempotent `atexit`, `SIGTERM`, and `SIGINT` handlers in `server.py` that stop all per-chat daemons and always best-effort stop the shared/default daemon even if this process never bound one, exiting `128+signum` on signals.
6. **Text-First DOM Indexing, Tab Focus Semantics & Playbook/Perf Trust Boundaries (`browser_mcp/dom_indexing.py`):**
   - Inject vendored MIT-licensed DOM indexing (`window.__bmcp`, persisted via `Page.addScriptToEvaluateOnNewDocument`) on `get_elements` with indices valid until navigation.
   - Execute reads via cached `session_id` without stealing focus while focusing tabs before actions; detect Spaces' app-wide tab cap via JSON-RPC error `-32010` (`scope="app"`); confine agent-writable playbooks to host-slug filenames under one directory with untrusted YAML flows (no shell/files/JS); forbid logging tool arguments in `BROWSER_MCP_PERF=1` telemetry.

## Alternatives considered

- **Bundling all provider and storage extras directly into `monkeybot-cli`:** Rejected because optional native/cloud dependencies conflict across agent projects and bloat CLI installs.
- **Sharing one `browser-harness` daemon across concurrent Spaces chats:** Rejected because concurrent chats bounced, blocked, and hijacked each other's active browser tabs.
- **Stripping secret keys from `/json/login` responses via denylist:** Rejected because any newly added bridge field would leak credentials by default.
- **Driving AgentCore through `browser-harness 0.1.x`:** Rejected because `browser-harness 0.1.x` cannot attach SigV4-signed WebSocket headers.

## Consequences

### Positive

- Agent projects keep isolated extras while config-only agents work out of the box; CLI teardown reliably cleans gateway and `!` process trees.
- Concurrent Spaces chats operate independently on shared Chromium, bridge auth tokens never leak into agent errors, and orphaned cloud-browser billing is prevented on graceful exit.

### Negative

- Browser MCP currently relies on private `browser_harness._ipc`/`helpers._send` monkey-patching, 24 KiB base64 driver chunking for the 64 KiB IPC line limit, and FastMCP private `_tool_manager` swapping.
- Phase 4.4 `/json/passkey` WebAuthn CDP plumbing has not yet been exercised against a live Electron instance, and CLI ships an `overrides.txt` for `browser-harness`'s Pillow 12 pin.

### Follow-up

- Track `overrides.txt` removal, Textual parser/scroll workarounds, `.retired-*` cache GC, `browser-harness` public routing API, FastMCP async registration, live passkey verification, and operator `BU_CDP_URL` snapshot/restore under **CLI & Browser MCP** in [comment-excuses.md](../../comment-excuses.md).

## Validation

- Run `(cd cli && uv run --no-sync pytest -q)` and `uv run --no-sync pytest tests/contracts/test_scaffold_reexports.py -q`.
- Run `(cd integrations/browser-mcp && uv run --no-sync pytest -q -o addopts=)`.

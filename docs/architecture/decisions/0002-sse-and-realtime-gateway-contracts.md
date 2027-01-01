# 0002: Combined SSE and Realtime Gateway, Session Bus, Turn Admission, and Hot-Reload Boundaries

- **Status:** Accepted
- **Date:** 2026-12-31
- **Owners:** Monkeybot Gateway & Realtime
- **Related docs:** [sse-gateway-ui.md](../../sse-gateway-ui.md), [deploy-pattern-a-container.md](../../deploy-pattern-a-container.md), [deploy-pattern-d-realtime.md](../../deploy-pattern-d-realtime.md), [config.md](../../config.md)
- **Supersedes:** None

## Context

Desktop (Spaces / `monkeyapp`) and CLI deployments serve both turn-based SSE chat (`/reply`, `GET /events`) and duplex realtime voice (`WS /sessions/{id}/realtime`) from one gateway process, alongside scheduled loops and hot-reloaded configuration. Production incidents exposed five tight architectural constraints:

- **Combined lifespan & lazy imports:** Importing the realtime FastAPI app at package import time prevented CLI `--cwd`/`--config` flags from resolving the agent root before initialization. Running separate SSE and realtime startups duplicated SQLite handles and hook managers.
- **SSE replay starvation & cancel races:** High-volume nested subagent events evicted primary-turn frames from a single replay deque. Relying on a 50ms cancel poller let `CancelledError` race ahead of graceful HITL cancellation. Deleting an active session risked tearing down spill directories while transcript writes were still flushing.
- **Concurrent turn, voice, steer, follow-up, and rewrite races:** History edits, regenerations, and forks cannot interleave with active SSE turns or live voice calls; promoted follow-ups ("Send now") can strand on final inner turns or race with concurrent `DELETE /queue/{id}`; orphaned local SQLite turn locks wedge sessions after crashes, whereas shared Postgres/Firestore locks may belong to healthy peer replicas.
- **Hot-reload safety:** Reloading `monkeybot.yaml` and env overlays modifies security allowlists, subprocess `os.environ`, verifier workers, and realtime policy slices. Partial reload failures or missing allowlist files must never widen permissions or leave `os.environ` ahead of the committed config revision.
- **Realtime vs. text loop boundaries:** `realtime_loop.py` must reuse shared tool-batch safety checks without pulling in text-loop-only compaction, steer draining, or doom-loop guards.

## Decision

1. **Combined Realtime + SSE Lifespan & Authoritative Route Surface (`gateway/realtime/app.py`, `tests/contracts/test_route_table.py`, `tests/contracts/test_realtime_divergence.py`):**
   - Keep `create_realtime_app` lazily imported from `gateway.realtime` so CLI `--cwd`/`--config` selection runs before app construction.
   - Treat the combined gateway app (`create_realtime_app`) as the canonical production surface and authoritative source for the committed route snapshot (T1-GW-05).
   - Run SSE `_startup` once inside `_combined_lifespan` so SSE and realtime share `storage`, `memory`, and `hook_manager`, binding `GatewayLoopPort` and goal-tick ports to the serving app.
   - Enforce AST contract T1-RT-01: `realtime_loop.py` shares `loop_ports`, `tool_batch` (truncated-batch rejection, confirmation waits, registry mutation), and `tool_dispatch` (`file_change_events`), and must not import or call `doom_loop`, `turn_loop`, `history_compaction`, `input_admission`, `context_budget`, `_drain_steers`, or `_gate_final_answer`.
2. **Realtime Session Invariants (`gateway/realtime/app.py`, `core/runtime/events.py`):**
   - Serialize voice connects against history rewrites via `claim()` / `begin_rewrite()`.
   - Forbid the `("tool_running", "interrupted")` state transition (Constraint 4); set `state.cancelled` before abandoning HITL futures on interrupt; emit cancel envelopes in `tool_results_out` after Stop so Gemini Live receives answers for pending tool calls.
   - Keep tool schemas fixed at connect time; maintain a voice-private `FileReadLedger` while sharing chat's MCP idle tracker; attach late push-to-talk input transcripts without duplicating history commits; keep spoken assistant text while dropping undispatched tool calls on barge-in.
   - Treat `SubagentDispatchError` as non-fatal on voice sessions while closing the WebSocket on fatal `RealtimeError`s; report per-turn `last_prompt_tokens` separately from cumulative session usage.
3. **Partitioned SSE Replay Lanes, Wire Durability & Ordered Teardown (`gateway/sse/session_bus.py`, `core/runtime/events.py`):**
   - Map Python `AgentEvent.kind` to wire `type`; partition `DURABLE_EVENT_KINDS` (settlement and boundary events) from live-only streaming deltas; restrict parent-forwarded `SubagentEvent.inner` to `SUBAGENT_FORWARD_KINDS` so nested subagents cannot inject parent control frames; treat `ToolCallArgsDelta` as opaque fragments buffered by `call_id`; omit inline base64 when durable workspace paths exist and keep `FileBlock` path-only on SSE.
   - Partition `SessionBus` replay into `primary` and `nested` deques sharing one monotonic `_seq` for `Last-Event-ID` ordering so subagent chatter never evicts primary-turn frames.
   - Set the bound turn cancel `asyncio.Event` synchronously inside `request_cancel()` before cancelling HITL futures.
   - On `remove_async()`, detach the bus, soft-cancel and quiesce the active turn, drain the transcript writer, and only then clean spill directories; run shutdown session removals concurrently via `asyncio.gather`.
4. **Turn Admission, Steer/Follow-Up Queues, History Rewrite Leases & API Contracts (`gateway/sse/routes.py`, `core/runtime/input_admission.py`):**
   - Separate non-preempting `steer` injections from FIFO `follow_up` prompts. Promoting a follow-up checks steer capacity before removal and sets `preempt_event`. In step racing, Stop (`cancelled`) always outranks steer preemption, which outranks `idle_timeout_s`, and `StopAsyncIteration` preserves an already-finished step.
   - Track popped-but-uncommitted follow-ups in `_draining` so concurrent `DELETE /queue/{id}` tombstones prevent requeue or ghost turn starts; restore unconsumed promoted steers to the front of the follow-up FIFO and clear stale preempt signals on turn end or cancel.
   - Wrap history rewrites and `/fork` in `_IdleLease` (durable turn lock + voice-call block), handing the lock atomically to edit/regenerate turns. Retry follow-up draining against busy cross-replica durable locks up to the stale window. Capture `current_request_id` once before awaits in `POST /steer`.
   - Sweep orphaned `session_turn_locks` at startup **only** for local SQLite (never shared Postgres/Firestore). Persist pre-`run_loop` failed prompts so user messages are not lost; keep `DELETE /sessions/{id}` and `DELETE /api/chat-history/{id}` idempotent (`409` while busy for chat history); return `title: null` on `/api/chat-title` failure instead of `500`; reject malformed `since` query parameters loudly.
5. **Hot-Reload Trust Boundaries & Staging Rollback (`gateway/sse/reload.py`):**
   - Enforce **both** loopback host check and optional bearer token unconditionally on `/admin/config/*`.
   - Serialize reloads under `_reload_lock` at turn boundaries (bounded by `IDLE_TURN_WAIT_SEC`), stage env patches with rollback on any failure, rebuild live slices on a staging copy (`_RESTART_ONLY_ATTRS` derived dynamically), install `PythonScreenInspector` first, and load command-tier allowlists with `fail_closed=True` so missing/malformed allowlist files keep the last known-good policy instead of widening to allow-all.
   - Close outgoing verifier workers only after commit; sync `LivePolicySlices` into `RealtimeDependencies` while keeping open realtime WebSockets pinned to their connect-time `ctx.config`.
6. **Standalone Scheduler Storage Scoping (`scheduler/worker.py`):**
   - Keep `scheduler.enabled` strictly YAML-only (ignoring `MONKEYBOT_SCHEDULER_ENABLED`) and intentionally omit `agent_scope` when opening `StorageBackend` in the standalone scheduler worker because it only accesses `.scheduled_loops()` and delegates all history operations to the gateway's already-scoped HTTP endpoints.

## Alternatives considered

- **Single shared replay deque for primary and nested events:** Rejected because chatty subagents evicted primary-turn settlement events needed by reconnecting clients.
- **Polling cancel flags at 50ms intervals:** Rejected because cancelling HITL futures raced with the poller and turned graceful Stops into unhandled `CancelledError`s.
- **Sweeping orphaned turn locks on all storage backends at startup:** Rejected because on shared Postgres/Firestore a live peer replica may legitimately hold a lock during a rolling restart.
- **In-place mutation of live gateway slices during hot reload:** Rejected because mid-reload failures left `os.environ`, verifier workers, and policy inspectors half-applied.

## Consequences

### Positive

- Reconnecting SSE clients reliably recover primary frames; Stop-during-HITL and session deletion settle deterministically without corrupting transcripts or spills.
- Failed hot reloads leave live policy, env vars, and verifier workers intact; allowlists cannot silently fail open on reload.
- Concurrent steer, follow-up, voice, rewrite, and multi-replica lock operations preserve conversation history integrity.

### Negative

- `SessionRegistry`, follow-up/steer queues, and `RealtimeSessionManager` remain process-local, requiring sticky routing for multi-replica deployments unless replaced by a distributed pub/sub backend.
- `_IdleLease` and `_combined_lifespan` couple SSE and realtime lifecycle coordination inside one gateway process.

### Follow-up

- Track atomic `LivePolicySlices` swap, `ConfigDiff`-gated realtime provider rebind, explicit prewarm synchronization, and removal of `GatewaySessionBusyChecker` under **Providers & Gateway** in [comment-excuses.md](../../comment-excuses.md).

## Validation

- Run `uv run --no-sync pytest tests/contracts/test_route_table.py tests/contracts/test_realtime_divergence.py tests/unit/gateway -q`.
- Run `uv run --no-sync pytest regression/t2/gateway regression/t2/realtime -q`.

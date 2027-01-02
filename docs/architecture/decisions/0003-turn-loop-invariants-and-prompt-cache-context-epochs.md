# 0003: Turn-Loop Wire Invariants, Context Epochs, Prompt-Cache Tail Boundaries, and Retry/Recovery Semantics

- **Status:** Accepted
- **Date:** 2026-12-31
- **Owners:** Monkeybot Core Runtime & Context
- **Related docs:** [features.md](../../features.md), [harness-improvement-findings.md](../../harness-improvement-findings.md), [spill-dynamic-design.md](../../spill-dynamic-design.md), [progressive-loop-tools.md](../../progressive-loop-tools.md)
- **Supersedes:** None

## Context

The agent turn loop orchestrates streaming LLM calls, tool batches, lifecycle hooks, coding-mode guards, and todo reminders inside a single gateway event loop. Several hard runtime constraints shape its structure:

- **Prompt-cache stability:** Updating the system message with per-turn volatile state (current date, memory recall, skills, todo list, git status, one-shot hook/recovery notices) or removing idle MCP tool schemas mid-turn busts vendor prompt caches on every inner turn. Re-ordering JSON keys in tool schemas likewise invalidates prefixes.
- **Strict provider wire validation:** Anthropic and Gemini reject consecutive same-role messages, require exact tool-call/result pairing (Gemini returns HTTP 400 if `functionResponse` count differs from `functionCall` count), verify exact signed bytes on `Thinking` blocks, and rely on `functionCall` insertion order for `thought_signature` attachment. Persisted history also stores UI-only blocks (`AttachmentDescriptor`, `ToolConfirmationRequest`) that must survive reload without leaking to providers.
- **Non-blocking event loop & hook isolation:** Long pure-Python passes hold the GIL (so threads do not relieve loop stalls), `asyncio.sleep(0)` resumes ahead of already-due timers, and misbehaving hooks or slow linters must never crash turns, deadlock recursively, or race between parent and subagents.
- **Runaway loops, silent cutoffs, and unverified coding answers:** Agents can enter identical-call, same-file edit-failure, or 2-3-call cyclic doom loops; cut off mid-thinking or mid-text; fabricate file citations; or finish coding tasks after running exit-masking commands like `pytest || true`.

## Decision

1. **Import-Free Headings Leaf & Context Epochs (`core/prompts/headings.py`, `core/context/epoch.py`, `core/context/project_context.py`):**
   - Centralize all prompt section headings in the import-free `core.prompts.headings` leaf module, matching boundaries on title lines only via `heading_marker()` and enforcing section caps via deterministic character budgets (avoiding provider round-trip token counts).
   - Keep the system prefix byte-identical for the lifetime of a context epoch (`AGENT.md`, harness, coding project instructions/repo overview, attachments, `## Skills`; re-reading `AGENTS.md` opens a new epoch only on actual content change). Deliver all volatile sections and one-shot hook/recovery notes in a send-time user-role tail (`## System context update`) on every call, folding it into any trailing user message rather than appending a second user row. Never persist the tail into history, strip it from transcript deltas, and use non-mutating `ContextEpochTracker.peek()` for out-of-band recounts.
   - Keep coding-mode project context deterministic and byte-identical (sorted, no timestamps, no git state, fixed well-known root entries only), demote `## Skills` headings inside project instructions so the cache splitter cannot misclassify them, reject newline/NUL names, skip symlink loops or escapes fail-soft, treat blank leading windows on oversized instruction files as matched, and load `AGENT.md`/skills in one worker-thread hop.
2. **Compaction-Aligned Idle MCP Hiding & Key-Ordered Tool Hashing (`core/runtime/turn_loop.py`):**
   - Track idle calls per visible MCP server (skipping recovery calls where tools are suppressed), but defer actual hiding until a history rewrite/compaction already replaces the cached prefix. Deliver hidden-server notices inside the next tool result rather than a new user message, drop progressive MCP meta-tools when all connected servers are hidden, and hash tool schemas preserving JSON key order for accurate cache-break attribution.
3. **View-Only Message Normalization Order (`core/messages/transform_context.py`):**
   - Keep all outbound message transforms strictly view-only (never mutating stored history). Execute `transform_context` in strict order: (1) strip UI-only blocks and non-`ToolRequest` assistant `Thinking`, (2) coalesce adjacent same-role messages, (3) repair tool request/response pairing, (4) coalesce again—ensuring interior UI rows never trigger duplicate synthetic `ToolResponse`s.
4. **Turn-Loop Wire Invariants & Abort Settlement (`core/runtime/turn_loop.py`, `core/runtime/tool_dispatch.py`, `core/loop_yield.py`):**
   - Persist `Thinking` text verbatim (unstripped) while testing emptiness with `.strip()`; preserve stream insertion order of tool calls; model text and thinking blocks as mutually exclusive re-enterable LIFO spans for OpenAI-compatible adapters.
   - Hold assistant text events while background jobs are running or `PRE_FINAL_ANSWER` hooks may refuse the final answer. Drive pressure shaping from current request tokens (never peak) and skip reshaping at moderate pressure so speculative background summarization can run without busting the cache prefix.
   - On mid-stream or post-stream abort, persist shown output plus cancel envelopes for finalized tool calls and `break` (rather than `return`) so tail attachment freezing still runs; fire-and-forget only the final assistant write and await it before attachment freeze; settle fire-and-forget hooks once in `run()`'s `finally`.
   - Append all `ToolResponse` blocks for a provider tool batch as **one** user `Message` across all execution chunks (synthesizing cancel envelopes for unrecorded `call_id`s on Stop/confirm-abort, while re-raising on session DELETE/WebSocket teardown). Partition batches into maximal runs of consecutive `task` calls (capped) and consecutive `parallel_safe` calls (never mixed), executing mutating tools serially and snapshotting `parallel_safe` once per batch. Reject truncated or all-`parse_error` batches without executing tools; surface individual `parse_error` calls as tool errors; resolve paths against `workspace_root` only for workspace tools; never fall back to request peak on post-tool recount failure.
   - Yield cooperatively during heavy pure-Python passes via wall-clock `LoopYield` backed by `loop.call_later(0, ...)` rather than `asyncio.sleep(0)` so due timers and IO sessions run between chunks.
5. **Retry vs. Resume, Output-Cap Escalation & Sanitized Errors (`core/runtime/provider_retry.py`):**
   - Retry transient failures (429, 5xx/529, connection, stall) in place only before any assistant text reaches the client (discarding held text and closing opened thinking blocks). Once client-visible text exists, preserve it and resume on the next inner turn under a request-wide resume budget.
   - Escalate thinking-only output cutoffs by doubling `max_tokens` up to 3x (bounded by model limit and remaining context), continue cut-off text answers separately, allow one compact-and-retry per send on size rejection, and emit fixed client `Error` sentences with status/`request_id` instead of raw provider exception bodies.
6. **Three-Detector Doom Loop, Read Dedupe & Shared Wake Budget (`core/runtime/doom_loop.py`):**
   - Combine three re-arming detectors ignoring `doom_loop_exempt` polling tools: (a) consecutive identical tool name+args regardless of outcome, (b) same-tool failure streak on canonicalized file path / single-file patch, and (c) repeating period 2..3 call cycles.
   - Treat `read_file` dedupe ledger entries as unverified hints confirmed against live thread history before emitting a stub (only above minimum length, re-expanding on subsequent reads or after trimming). Bound consecutive non-human harness wakes across both background subagents and commands with one shared `WakeBudget` reset on human input.
7. **Hooks, Coding Verification Gate, Evidence Guard & Todo Store (`core/hooks/`, `core/coding/`, `todo_list/store.py`):**
   - Enforce four `HookManager` invariants: bounded execution (read-side awaited under `timeout_s`; write-side fire-and-forget at `timeout_s=0` tracked for `drain_settlement`), silent error/timeout isolation (WARNING log only), contextvar re-entrancy blocking, and a no-op manager for subagents.
   - Keep turn-end verification policy inside `VerificationGate` using the generic `hold_assistant_text` / `PRE_FINAL_ANSWER` seam (refusing unverified answers at most once per user message; subagents ungated; requiring whole-argv matches, foreground `ok: true`, and rejecting exit-masking operators `||`, `;`, pipes, `&`, and command substitutions; gating on open todos only when the turn edited files or touched todos). Run post-edit diagnostics strictly fail-open (suppressing duplicate `ruff` syntax errors already reported by `python-ast`) and inject git status into volatile `## Runtime notes` with a 1s timeout.
   - Scan `Evidence:` citations in both assistant text and `write_file`/`replace_in_file` payloads via `evidence_guard.py`, treating `read_file`, `glob` (for binary assets), and self-writes as confirmation, allowing monorepo prefix tolerance only when the citation is strictly longer than the confirmed path, and injecting one-shot corrections in the send-time tail on `BEFORE_PROVIDER_REQUEST`.
   - Keep in-memory `TodoListStore` authoritative (YAML-only switches) with off-loop `asyncio.to_thread` debug `todos.json` mirroring (surfacing failures in `mirror_error` without failing mutations), a monotonic `next_n` high-water mark so IDs are never reused, single-`in_progress` hydration normalization, and `(thread_id, store.instance_id)` reminder keying so chat and voice sharing a thread ID stay independent.

## Alternatives considered

- **Appending volatile state and hook notices directly to the system message:** Rejected because every per-turn change invalidated Anthropic and Bedrock prompt caches across the entire conversation.
- **Per-chunk `Message` rows for tool batches:** Rejected because Gemini strictly requires all `functionResponse` blocks for a model turn to appear in the single following `user` message.
- **Retrying failed streams after deltas reached the client:** Rejected because replaying duplicates partial text already rendered in UIs.
- **Embedding verification-gate policy directly in `turn_loop.py`:** Rejected to keep the core loop policy-free and testable via the generic `PRE_FINAL_ANSWER` hook seam.

## Consequences

### Positive

- Stable system prefixes preserve prompt caching across tool loops, git status updates, and hook interventions.
- Provider wire contracts hold across parallel tool execution, aborts, retries, and UI-block persistence.
- Runaway tool loops, fabricated citations, and exit-masked verification commands are caught deterministically.

### Negative

- Send-time tail folding and held-text buffering add state-machine complexity that requires dedicated unit and T2 regression coverage.
- Several internal helpers rely on lazy imports to break cycles (`turn_loop`/`error_text`, `history_compaction`/`background_summary`).

### Follow-up

- Track `ctx.tools` in-place mutation, `MAX_TURNS_ERROR` string matching, lazy import cleanup, and `RequestHistory` voice-write probing under **Core Runtime, Context & Verifier** in [comment-excuses.md](../../comment-excuses.md).

## Validation

- Run `uv run --no-sync pytest tests/unit/core/runtime tests/unit/core/context tests/unit/core/coding tests/unit/core/hooks tests/unit/core/messages tests/unit/todo_list -q`.
- Run `uv run --no-sync pytest regression/t2/loop -q`.

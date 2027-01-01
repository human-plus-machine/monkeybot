# 0004: Raw-Row History Compaction, Speculative Summarization, Branch Trees, Attachments, and Secret Egress Scanning

- **Status:** Accepted
- **Date:** 2026-12-31
- **Owners:** Monkeybot Core Runtime, Context & Security
- **Related docs:** [features.md](../../features.md), [spill-dynamic-design.md](../../spill-dynamic-design.md), [harness-improvement-findings.md](../../harness-improvement-findings.md)
- **Supersedes:** None

## Context

Long-running sessions accumulate large tool outputs, media attachments, compaction summaries, and edit/regenerate/fork branches while potentially touching sensitive credentials or canaries. Five correctness and security forces drive this design:

- **Lossy views vs. raw rows:** Passing a `transform_context` view into `history.reset` permanently destroys verifier verdicts, attachment descriptors, thinking traces, and `row_id`s, and persists synthetic in-memory tool repairs.
- **Compaction latency and token drift:** Synchronous inline summarization stalls the pressured turn; calling `count_input_tokens` on every inner turn adds network latency; providers disagree on whether `prompt_tokens` includes cached tokens; naive head-only trimming drops test summaries and exit codes.
- **Branch integrity across compaction:** Users can edit, regenerate, rewind, truncate, or fork conversations while parent and child branches compact independently; positional indices break as soon as either side compacts.
- **Media payload bloat:** Storing raw base64 images/PDFs in tool results forces every subsequent load, token count, and compaction pass to pay for bytes already on disk, while aggressive ingress redaction of readable JSON fields destroys diffs and browser trees that soft spill can preserve.
- **In-process secret and canary egress:** An agent that captures a credential or canary via `browser_login` or environment inspection can exfiltrate it directly to LLM providers, durable transcripts, or outbound tools (shell, file writes, web, browser) completely inside Monkeybot's process, where browser-bridge scrubs cannot see it. At the same time, manually pasted user passwords must not trip the scanner, and Monkeybot itself must never hold raw secret material in memory.

## Decision

1. **Raw-Row History Compaction (`core/runtime/history_compaction.py`):**
   - Always load and compact raw stored rows directly—never a `transform_context` view. Keep `HISTORY_LOAD_MAX` strictly as an emergency bug guard while normal compaction remains token-ratio driven.
   - Size only provider-visible blocks at untruncated length (with fixed `IMAGE_TOKEN_ESTIMATE` for images/image refs and recorded `base64_chars` for file refs).
   - Splice pinned verifier verdicts and attachment descriptors back in original relative order; pull straddling tool requests into the kept tail (ignoring synthetic in-memory repairs); fold oversized middles across chunked summarization calls with up to 3x halving on provider size rejection.
   - Attach the harness-recorded workspace facts trailer at apply time (replacing any echoed prior trailer), clear `read_ledger` directly so hookless subagents forget stale reads, and assign the summary `row_id` before archiving `reset`.
2. **Speculative Non-Writing Background Summarization (`core/runtime/background_summary.py`):**
   - Schedule at most one in-flight background summary per thread at moderate context pressure (70%+) using a smaller tail budget so rows appended while streaming still fit at apply time.
   - Stream summary text only—never write history from the background job. Gate apply on model, window, covered prefix, non-shrinking length (invalidating on rewind/truncate), and tail-growth ceiling. Keep the job registered until immediately before history write so turn cancellation does not discard a running summary, and decouple waiter cancellation from job cancellation.
3. **Provider-Anchored Prompt Ledger & 70/30 Tool Trimming (`core/runtime/prompt_ledger.py`):**
   - Anchor local size estimates to verified provider prompt counts, re-counting on first call, history/tool-list change, large char delta, or whenever the widened uncertainty band (with ~40-token tokenizer slack) straddles a pressure threshold. Normalize total prompt tokens across Gemini (inclusive of cached) versus Anthropic/Bedrock/OpenAI (uncached + `cache_read` + `cache_creation`).
   - Preserve 70% head + 30% tail when trimming tool outputs and keep soft-spilled inventory pointers intact.
4. **Linear-Thread Branch Tree by Stable `row_id` (`core/runtime/history_rewrite.py`):**
   - Store each branch as its own linear history thread copying `Message.row_id` so divergence points remain addressable even after either side compacts independently.
   - Reject cuts that split a straddling tool request/response pair (ignoring pre-existing unpaired calls), empty branches, or in-place truncates that drop the newest compaction summary or strand another branch's navigator (computing navigator points on the full thread before tail slicing).
   - Copy attachments before creating a forked session (which may start inside a summarized prefix), delete branch threads before branch metadata rows so failed deletes remain retryable, and propagate branch-store failures on next-turn resolution so turns never silently fall back to writing the root thread.
5. **Deferred `AttachmentRef` Persistence & Selective Ingress Redaction (`core/attachments/refs.py`, `core/context/tool_result_ingress.py`):**
   - Replace tool-result `Image`/`File` blocks with `AttachmentRef` before persisting history; keep HTML as `File` (not inline `Text`) for UI preview rendering; resolve and memoize bounded provider previews per request with encoding outside the cache lock; give PDF precedence over image when freezing mixed results; treat frozen `Text` descriptors as the durable source of truth for `SessionAttachmentCatalog`; copy attachment metadata verbatim (including `created_at_ms`) on session fork so copies inherit the original TTL.
   - At tool-result ingress, field-redact only denylisted blob keys whose payloads look like binary/base64 or compact non-whitespace runs, skipping ingress JSON field redaction for workspace tools so readable diffs/logs/browser trees reach soft spill and window-derived shaping; leave the newest `protect_recent` rows verbatim during pressure shaping; keep live MCP tool-name registrations intact during config-reload cache invalidation.
6. **Dual-Layer Outbound Secret & Canary Egress Scanning (`core/context/secret_egress.py`, `core/tools/core_tool_executor.py`):**
   - **Provider & transcript egress:** Scan only **new** assistant `Text`/`Thinking`/`ToolRequest` blocks and `ToolResponse`-nested `Text` blocks (never user-authored `Text`) against Spaces' loopback `/json/scan` bridge, duplicating the bridge-file contract so `core` stays independent of `browser-mcp`, bypassing `HTTP_PROXY` via `ProxyHandler({})`, and running synchronous `urllib` off-loop in a worker thread. Run before both provider send and transcript write using a dedicated delta counter independent of `transcript_writer`.
   - Bound clean-text caching by TTL and guard dead bridges with a per-endpoint circuit breaker; fail closed (withhold without caching clean) on oversized encoded JSON bodies, HTTP 413, or scanner exceptions. Redact every scannable block in a flagged message, keep `ToolRequest` `id`/`name` intact for provider pairing, and convert flagged `Thinking` to `RedactedThinking` for Anthropic signature compatibility. Terminate the turn on hit only when `MONKEYBOT_RUN_KIND=routine` (not `MONKEYBOT_RUN_ID`); interactive chats surface a notice and continue redacted.
   - **Pre-dispatch tool-argument egress:** Scan serialized tool arguments off-loop via `SecretScanner` before dispatching shell, file-write, web, and browser tools, maintaining a small exemption denylist of provably non-exfiltrating/sealed `browser_*` tools rather than a leaky-tool allowlist that bit-rots as new browser tools are added.

## Alternatives considered

- **Compacting from `transform_context` output:** Rejected because it permanently erased verifier verdicts, attachment descriptors, and `row_id`s.
- **Letting the background summary job commit directly to history:** Rejected because concurrent turns, steers, or rewinds would race with background writes.
- **Holding raw secrets/canaries in Monkeybot memory for local regex scanning:** Rejected to keep the hot credential set confined to the Electron main process behind `/json/scan`.
- **Allowlisting leaky `browser_*` tools for pre-dispatch scanning:** Rejected because every newly added browser tool would default to unscanned.

## Consequences

### Positive

- Pressured turns apply precomputed summaries with near-zero latency while preserving metadata, tool-pair integrity, and verified workspace facts.
- Branches and forks survive independent compaction and failed deletes without orphaned threads or extended attachment TTLs.
- Secrets and canaries are blocked before reaching LLM APIs, disk transcripts, or outbound tools without breaking provider wire schemas or tripping on user-pasted text.

### Negative

- Duplicate bridge-file discovery logic exists between `core/context/secret_egress.py` and `browser_mcp/in_app_cdp.py` to avoid a core dependency on `browser-mcp`.
- `background_summary.apply_ready` currently relies on snapshotted object identity for head matching until migrated to `row_id`.

### Follow-up

- Track `apply_ready` `row_id` matching, `truncate_branch` duplicate-`row_id` guard, and `history_compaction`/`background_summary` shared leaf extraction under **Core Runtime, Context & Verifier** in [comment-excuses.md](../../comment-excuses.md).

## Validation

- Run `uv run --no-sync pytest tests/unit/core/runtime/test_history_compaction.py tests/unit/core/runtime/test_background_summary.py tests/unit/core/runtime/test_history_rewrite.py tests/unit/core/context/test_secret_egress.py tests/unit/core/attachments -q`.
- Run `uv run --no-sync pytest regression/t2/loop -q`.

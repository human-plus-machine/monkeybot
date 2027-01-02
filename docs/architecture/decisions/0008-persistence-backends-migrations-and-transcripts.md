# 0008: Multi-Backend Persistence (SQLite, Postgres, Firestore), Multi-Tenant Scoping, Worker CAS, and Replay-Grade Transcripts

- **Status:** Accepted
- **Date:** 2026-12-31
- **Owners:** Monkeybot Persistence, Observability & Serverless
- **Related docs:** [agent-scope-namespacing.md](../../migrations/agent-scope-namespacing.md), [deploy-pattern-b-serverless.md](../../deploy-pattern-b-serverless.md), [deploy-pattern-c-agent-platform.md](../../deploy-pattern-c-agent-platform.md), [cloud-deployment-design.md](../../cloud-deployment-design.md), [observability-runbook.md](../../observability-runbook.md)
- **Supersedes:** None

## Context

Monkeybot persists conversation history, branch metadata, compaction archives, usage metrics, scheduled loops/goals, subagent runs, memory outboxes, and debugging/observability logs across three backends (`sqlite://`, `postgresql://`/`postgres://`, `firestore://`) and four deployment patterns (single-node desktop/CLI, multi-replica container, FaaS serverless, and cloud agent platforms). Production and migration constraints include:

- **Optional driver isolation & multi-tenant sharing:** Core installs must never import `asyncpg` or `google-cloud-firestore` eagerly, and multiple agent gateways sharing one Postgres/Firestore database (or an explicit shared SQLite path) must never leak threads across agents via `list_threads`/`load`.
- **Backend-specific platform limits:** Python `sqlite3`'s implicit transactions conflict with explicit `BEGIN IMMEDIATE`; `PRAGMA journal_mode=WAL` ignores `busy_timeout`; SQLite caps bound parameters (999 on older builds) and cannot `ALTER PRIMARY KEY`. Concurrent Postgres startups race on schema migrations. Firestore lacks partial unique indexes, server-side `NOT STARTS WITH` filters, and unbounded single transactions (500-op batch cap), and orders rows by `created_at` alone.
- **Compaction, branch & wire fidelity:** Rewriting history during compaction or branching must preserve timestamps, provenance, dropped rows, and stable fork anchors across backends; chat-history UIs need full SSE-equivalent trace reconstruction without inline base64 or hidden reserved session IDs.
- **Concurrent worker polling, serverless freezes & observability:** Multiple scheduler/subagent workers can race on stale-lease reclaim; FaaS containers freeze immediately after a turn returns; OpenTelemetry tool spans (~6 MiB each across mirrored keys) overflow OTLP's 64 MiB limit under the SDK's default batch size of 512, and running loopback `SecretScanner` calls inside a SQLite write lock stalls concurrent span writers.

## Decision

1. **Protocol-Only Backend Factory & Ownership-Gated `agent_scope` (`core/persistence/backends.py`, `core/bootstrap.py`):**
   - Keep `backends.py` protocol-only and import SQLite, Postgres, and Firestore implementations lazily inside `create_storage_backend()` (accepting both `postgres://` and `postgresql://`).
   - Namespace conversation history and branches by `agent_scope` (defaulting to `MONKEYBOT_AGENT_ID` in serverless Pattern B/C). Auto-claim legacy unscoped rows (`agent_scope=""`) **only** for SQLite files residing under `agent_root` (`db_owned_by_agent_root`), running idempotently on every `open()` rather than gating on whether the current process added the column; warn operators for manual backfill on Postgres, Firestore, and external SQLite paths.
   - In serverless Pattern B/C (`run_pattern_bc_turn` / `HarnessDeps.close()`), drain the durable SQLite memory outbox before FaaS container freeze and default `hook_manager=None` (keeping MemPalace wake-up active while avoiding detached fire-and-forget tasks unless positive timeouts are configured).
2. **Canonical Message Storage, Stable `row_id` & Archiving (`core/persistence/history.py`, `core/persistence/row_meta.py`):**
   - Persist durable conversation facts as `Message` rows with typed `ContentBlock` JSON (not `AgentEvent` rows). During atomic rewrites, pass `strict=True` so a `message_id` uniqueness collision rolls back the transaction instead of silently dropping a row. Yield cooperatively via `LoopYield` during row JSON decoding across all three backends.
   - Assign every row a stable `row_id` (deriving `legacy:<storage_key>` for pre-column rows and persisting it on rewrite). Match compaction survivors by count per `row_id` in load order; carry `created_at`, `turn_id`, and `message_id` through `reset()` for survivors on the same thread while never copying `message_id` onto another thread; compute monotonic rewritten `created_at` timestamps with `step=0` for SQL (tie-broken by PK) and `step=1` for Firestore. Store branch prefixes under `branch:{session_id}:{branch_id}` preserving `row_id`.
3. **Backend-Specific Durability & Concurrency Controls (`sqlite.py`, `postgres.py`, `firestore.py`, `tests/contracts/test_migrations_replay.py`):**
   - **SQLite:** Open connections with `isolation_level=None` (autocommit) so manual `BEGIN IMMEDIATE` blocks never nest; retry `PRAGMA journal_mode=WAL` with bounded backoff (accepting `memory` mode on `:memory:`); chunk `IN`-clauses (`_DELETE_CHUNK=500`, `_ARCHIVE_CHUNK=200`, `_IN_CHUNK=500`); rebuild legacy `session_branches` under `BEGIN IMMEDIATE` with re-check (dropping positional non-`row_id` links); tolerate concurrent duplicate-column `ALTER TABLE` races; use `GLOB` instead of case-folding `LIKE` for exact-case hidden-thread exclusion; sweep orphaned `session_turn_locks` at startup. Pin legacy replay fixtures (T1-STORE-20..25) to their originating git schema commits (`pre_row_id`: `b4378f48`, `pre_agent_scope`: `16a9f637`, `pre_usage_cache_cols`: `3d1e4f48`, `pre_branch_pk`: `164b76cd`).
   - **Postgres:** Use `ALTER TABLE ... ADD COLUMN IF NOT EXISTS` for incremental migrations and guard legacy `session_branches` reshaping with `pg_advisory_xact_lock` plus an inside-transaction re-check.
   - **Firestore:** Key thread summary docs by `sha256(agent_scope + "\0" + thread_id)` and archive copies by `sha256("archive\0" + source_id)` for idempotent retries; use a fixed `memory_outbox` subcollection ID so shipped indexes apply to every prefix; enforce strictly increasing `_next_created_at` timestamps; skip summary docs for hidden threads and paginate client-side in `list_threads()` past legacy hidden summaries so `limit(1)` (`--continue`) never returns empty; for rewrites exceeding `_FIRESTORE_BATCH_LIMIT`, commit archive -> live sets/updates -> deletes so crashes prefer extra rows over lost survivors; delete legacy raw-ID summary docs only with `last_update_time` preconditions; query archives with equality filters only to minimize composite indexes.
4. **Worker Lease CAS, Goal vs. Loop Semantics & Usage Buckets (`scheduled_loops.py`, `usage_buckets.py`):**
   - Gate subagent and loop completion/failure/defer updates on `(worker_id + running/tick_in_flight)` CAS (transactional in Firestore) so stale-release + reclaim races never overwrite another worker's claim. Share `SubagentEnvelope` and `GOAL_CONTINUATION_PREFIX` across producers and runners. Differentiate goals (retry transient errors, pause on budget exhaustion, re-tick immediately on wake-during-tick) from loops (stop on `max_ticks`/`max_runtime`). In Firestore, enforce single-open-goal-per-session via a per-session lock doc in a transaction and skip malformed loop docs rather than stalling polls.
   - Cap `bucket=hour` usage queries at a 7-day lookback (`HOUR_BUCKET_MAX_LOOKBACK_MS`, max 168 buckets/model) and pin identical sortable UTC bucket formats across `utc_bucket_key`, `sqlite_bucket_sql`, and `postgres_bucket_sql`.
5. **Chat-History Wire Serialization & Replay-Grade NDJSON Transcripts (`thread_summary.py`, `transcript.py`):**
   - Reject client-supplied session IDs colliding with reserved prefixes (`subagent:`, `branch:`, `swarm:`) at creation time. Scope frozen-image stub recovery strictly to `_IMAGE_CAPABLE_TOOLS` (`load_file`) using durable paths only (never inline base64); elevate `task` linkage fields (`run_id`, `child_thread_id`, `subagent_type`) before truncating wire results; gate edit/restore/regenerate/rewind anchors on preserving the newest compaction summary.
   - Gate append-only NDJSON harness transcripts on YAML-only `runtime.transcript_enabled` (self-describing `_STUB_FORMAT` in `SessionManifest`), stubbing repeated tool schemas, tool results, message bodies (>=200 chars), and injected text by `seq` pointer and lifting send-time `context_tail` before hashing. Collapse drifting system prompts via non-chaining headerless unified diffs (re-anchoring above 50% ratio, splitting strictly on `"\n"` and slicing `hunks[2:]` so body lines starting with `--`/`++` survive). Flag empty non-tool assistant replies as `assistant_text_empty` and attach child transcripts under `subagents/` into parent digests and struggle scores.
6. **Opt-In OTel Batch Sizing & Off-Lock Dual-Layer Trace Redaction (`observability/sqlite_exporter.py`):**
   - Keep OTel tracing opt-in (`MONKEYBOT_OTEL_ENABLED`); cap export batch size at 8 for both OTLP and SQLite (<64 MiB OTLP cap); allow 1 MiB once-per-span I/O vs 8 KiB prompt / 4 KiB generic SQLite clips; exempt `gen_ai.*` from key denylist for local SQLite UI inspection while running deduplicated value-level `SecretScanner` **before** taking SQLite's write lock on `BatchSpanProcessor`'s background thread; drop redundant `langfuse.*` mirrors in SQLite; initialize trace aggregate rows at zero before applying deltas to prevent concurrent first-insert `IntegrityError`s.

## Alternatives considered

- **Storing `AgentEvent` streams as primary conversation history:** Rejected because streaming deltas bloat storage and complicate provider replay compared to canonical `Message`/`ContentBlock` rows.
- **Auto-claiming unscoped legacy rows on shared Postgres/Firestore DBs:** Rejected because the first upgraded gateway would steal threads belonging to other agents sharing the same database.
- **Chained incremental diffs for transcript system prompts:** Rejected because reconstructing turn N would require replaying N-1 diffs and any intermediate corruption would invalidate the tail.
- **Running `SecretScanner` inside SQLite's `BEGIN IMMEDIATE` write lock:** Rejected because loopback HTTP scans stall all concurrent exporter writers.

## Consequences

### Positive

- Identical durability, compaction-archive, branching, worker-CAS, and usage-bucket semantics hold across SQLite, Postgres, and Firestore without eager optional-driver imports.
- Replay-grade transcripts stay compact and byte-accurate; OTel traces never drop batches on OTLP limits or leak embedded secrets.

### Negative

- Firestore requires composite indexes for compound `agent_scope` + timestamp queries and currently falls back to collection scans for unscoped usage and legacy `kind`-less loop queries.
- `SqliteSpanExporter` and `sqlite.py` both maintain explicit WAL-retry loops and `isolation_level=None` manual `BEGIN IMMEDIATE` blocks.

### Follow-up

- Track Firestore usage rollups, `kind='loop'` backfill, `db.py` shim removal, `FrozenAttachmentMetadata` blocks, and `ToolCallResult` top-level `child_thread_id` fields under **Persistence, Config, MCP & Memory** in [comment-excuses.md](../../comment-excuses.md).

## Validation

- Run `uv run --no-sync pytest tests/unit/core/persistence tests/unit/observability tests/contracts/test_migrations_replay.py -q`.
- Run `uv run --no-sync pytest regression/t2/storage -q`.

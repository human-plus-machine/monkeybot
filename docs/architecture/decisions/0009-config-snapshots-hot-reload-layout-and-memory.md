# 0009: Immutable RuntimeConfig Snapshots, Agent-Root Layout Anchoring, and MemPalace Memory Durability

- **Status:** Accepted
- **Date:** 2026-12-31
- **Owners:** Monkeybot Core Config, Layout & Memory
- **Related docs:** [config.md](../../config.md), [agent-layout.md](../../agent-layout.md), [skills.md](../../skills.md), [features.md](../../features.md)
- **Supersedes:** None

## Context

Monkeybot loads agent configuration from `monkeybot_config/monkeybot.yaml` (with optional `includes`), process environment overlays, and content-addressed files (`AGENT.md`, skills, allowlists), while managing local MemPalace vector stores and SQLite memory outboxes. Historically, direct `os.environ` reads, cwd-relative paths, and concurrent startup migrations caused recurring issues:

- **Mid-turn config drift & env hijacking:** Reading `os.environ` directly across turns allowed post-bootstrap mutations or stale shell variables (`MODEL_PROVIDER`, `MONKEYBOT_MEMORY_HOOK_ENABLED`) to silently override an agent's model or safety switches, and partial reloads poisoned config digests.
- **Process-cwd coupling & unsafe write defaults:** CLI wrappers, desktop launchers, and service managers start processes from arbitrary working directories. Auto-deriving a writable `artifacts_path` from a custom `workspace_root` would silently grant write access outside both the project and agent root.
- **Memory durability, embedder hangs & startup races:** Memory capture must never fail a user turn; local embedders can hang indefinitely on shutdown; legacy `embeddinggemma-300m` palaces (actually backed by MiniLM vectors) break on MemPalace 3.11 if identity is rewritten before config YAML; migrating `data/memory -> memory` across every agent under `~/.monkeybot/agents/` on every boot races between desktop, CLI, and gateway processes.

## Decision

1. **YAML-Only Keys, Process-Env Precedence & `ENV_SPEC` Reload Tiers (`core/config/runtime_env.py`, `core/config/realtime_config.py`, `tests/unit/core/config/test_env_map_grep_gates.py`):**
   - Existing process env (plus `WORKSPACE_ROOT` / `GOOGLE_CLOUD_PROJECT`) wins for `ENV_MAP` keys, while `YAML_ONLY_ENV_KEYS` (`model.*`) and YAML-only switches (`memory.enabled`, `tools.denied_patterns`, `scheduler.enabled`, `computer.enabled`, Ollama `keep_alive`/`num_ctx`, `paths.auto_schema`, `vertex_google_search`) are never overlaid from or written back to `os.environ`. Leftover `MODEL_PROVIDER` with no YAML `model.provider` raises `ConfigError`; retired YAML keys remain accepted with a one-time warning.
   - Maintain a single `ENV_SPEC` mapping every `ENV_MAP` key 1:1 to `(ConfigTier, dotted RuntimeConfig path)` alongside `CONTENT_DIGEST_TIERS` and synthetic diff keys so every setting has an explicit reload tier. Enforce a CI grep gate restricting direct `os.environ.get`/`os.getenv` lookups of `ENV_MAP` keys strictly to `snapshot.py` and `layout.py`.
   - Keep `realtime.model` (`RealtimeModelConfig`) as an independent override defaulting to `model` so live-only models (e.g. `gemini-3.1-flash-live-preview`) never break turn-based auxiliary providers (curator, memory organizer).
2. **Immutable Versioned `RuntimeConfig` & Two-Phase Reload (`core/config/snapshot.py`, `core/config/settings.py`, `core/config/validation.py`):**
   - Store an immutable, versioned `RuntimeConfig` in `ConfigStore`. Once a snapshot is loaded, `env_value` never falls through to `os.environ`. Reloads run two-phase `prepare_reload() -> apply -> commit()` (minting revisions under the store lock); layout path overlays update `env_values` and the folded digest without mutating `_source_digest` and still flag restart-tier edits hidden by overlays; admin env patches snapshot pins and `os.environ` independently for rollback.
   - Hash skills directories by metadata (`relpath + mtime + size`) with a file-count cap rather than reading file bytes.
   - Apply asymmetric fail-closed vs. fallback parsing: safety controls (`wsp:`, `modes:`, `commands:`) and duplicate subagent personas raise `ConfigError` (preserving the last known-good snapshot on reload), while non-safety malformed sections (`subagents` shape, `goals:`, `coding:`, `verifier:`) log errors and fall back to defaults.
   - Share `*_config_from_section` parsers between direct YAML reads and snapshot builds; return pre-parsed sections when a pinned `RuntimeConfig` is passed; pass `""` for unset `reasoning_effort` so providers do not fall back to stale process env; share `_DEFAULT_MODEL_NAME` with `effective_verifier_model` without constructing a `Provider`; keep `verifier.judge` non-blocking (`tail_grace_s=0.0`, separate `queue_cap` vs `max_in_flight`); block policy-bypassing Python calls in `DEFAULT_WSP_DENY_CALLS`.
   - Validate `memory.backend` strictly against `SUPPORTED_PALACE_BACKENDS` (`"chroma"`) separately from `MEMORY_BACKEND` / storage URIs (`local`/`gcs`/`drive`), validate raw YAML provider aliases against `SUPPORTED_YAML_MODEL_PROVIDERS`, and validate realtime audio formats eagerly even in `turn_based` mode.
3. **Agent-Root Anchoring & Opt-In Artifacts Mount (`core/layout.py`):**
   - Anchor all relative configuration and data paths to the nearest ancestor containing `monkeybot_config/` (`agent_root`), never process cwd. Support absolute `MONKEYBOT_WORKSPACE_ROOT_OVERRIDE` for desktop workspace remapping.
   - Require `ARTIFACTS_PATH` to be opted in explicitly (never derived relative to `workspace_root`), and anchor cross-agent command/folder grants at `MONKEYBOT_APP_HOME` when desktop-managed versus per-agent `monkeybot_config/` for headless/CLI processes.
4. **History-Canonical Memory Durability, Lock-Free Palace Reads & Safe Migrations (`core/memory/`):**
   - Resolve memory enablement strictly from YAML (`memory.enabled -> memory_hook.enabled -> true`), ignoring `MONKEYBOT_MEMORY_HOOK_ENABLED`, and treat it as a feature switch (not a filesystem sandbox; OS jail hiding handles sandboxing).
   - Treat conversation history as canonical: key combined history + memory outbox writes by `message_id` for idempotency, log outbox enqueue failures without failing the user turn, and gate `release_processing()` on `(status="processing", lease_owner)` so a winning commit cannot be reverted.
   - Enforce bounded timeouts in `MemoryWriter.drain()` and `stop()`: on timeout, abandon the hung in-flight embedder, return claimed rows to `pending` via lease-checked release, and let shutdown complete.
   - Read `.palace_id` lock-free (taking `palace_volume_lock` only on creation) so subsystem construction never stalls behind embedding writes; execute L2 recall metadata-first sorted by recency before loading the newest N documents (deduped against wake-up); share saved wing drawers across project threads by default unless `MONKEYBOT_MEMORY_SHARE_THREADS` is off; centralize object-store URI detection in `uri.py`.
   - Rewrite legacy `embeddinggemma-300m`/`embeddinggemma_300m` to `minilm` while preserving real custom models (`PRESERVE_EMBEDDING_MODELS`), always writing config YAML **before** updating palace identity under a non-blocking `flock`. Scope `data/memory -> memory` layout migration to the starting agent by default (`MONKEYBOT_MIGRATE_ALL_AGENTS=1` to migrate all), re-checking state under lock and preferring legacy notes over empty scaffold `INDEX.md`.

## Alternatives considered

- **Reading `os.environ` directly in runtime subsystems:** Rejected because hot reloads, multi-turn pinning, and YAML-only safety switches cannot be guaranteed against ambient env mutations.
- **Failing user turns when memory outbox enqueue fails:** Rejected because conversation durability outranks asynchronous memory indexing.
- **Rewriting palace identity before config YAML during embedding migration:** Rejected because crashing between the two writes trips MemPalace's embedder-mismatch check.

## Consequences

### Positive

- In-flight turns stay pinned to a single config revision; safety-section typos fail closed; CI enforces no new raw `os.environ` leaks.
- Agent layout resolution is independent of process cwd, and artifacts never silently open an unrequested write mount.
- Memory indexing failures or hung embedders cannot fail turns or block gateway shutdown.

### Negative

- Circular imports between `config.snapshot`, `config.settings`, `core.layout`, `core.memory`, and `core.persistence.sqlite` currently require lazy in-function imports.
- Abandoning a hung embedder in `MemoryWriter` intentionally leaves its dedicated executor thread running until process exit.

### Follow-up

- Track `ConfigStore` leaf extraction, surfacing `_parse_verifier` fallbacks in `ConfigDiff`, switching `migrate_layout.py` from mtime lockfiles to `flock`, and isolating local embedders in a killable subprocess under **Persistence, Config, MCP & Memory** in [comment-excuses.md](../../comment-excuses.md).

## Validation

- Run `uv run --no-sync pytest tests/unit/core/config tests/unit/core/memory tests/unit/core/test_layout.py -q`.
- Verify `tests/unit/core/config/test_env_map_grep_gates.py` passes cleanly.

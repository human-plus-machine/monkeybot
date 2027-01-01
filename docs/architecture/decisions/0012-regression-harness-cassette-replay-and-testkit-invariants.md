# 0012: Regression Harness Tiers (T1-T5), Cassette Replay Staleness, Statistical Gating, and Test Isolation Contracts

- **Status:** Accepted
- **Date:** 2026-12-31
- **Owners:** Monkeybot Quality, Testing & Regression Harness
- **Related docs:** [testing.md](../../testing.md), [live-evals.md](../../live-evals.md), [harness-improvement-findings.md](../../harness-improvement-findings.md)
- **Supersedes:** None

## Context

Monkeybot validates correctness across five tiers—T1 unit/contract tests, T2 scripted loop/gateway/realtime scenarios, T3 offline trajectory & wire cassette replays, T4 live evaluation suites, and T5 multi-trial statistical release gates—plus subproject suites under `cli/` and `integrations/browser-mcp/`. Scaling this harness without flakes, secret leaks, or silent false passes requires strict architectural invariants:

- **Pytest plugin & env leakage:** `tests/conftest.py` does not load during regression-only runs; subpackages share the repository root without installing OpenTelemetry; `deepeval` auto-loads `<cwd>/.env` on import; duplicate `addoption` calls crash pytest; `monkeypatch.delenv` skips undo registration for initially unset keys; pre-commit/direnv export `GIT_DIR` overriding `git -C`; and `httpx.ASGITransport` buffers responses until `more_body=False`, hanging forever on infinite `GET /events` streams.
- **Hostile fixtures & offline replay fidelity:** Oversized files, NUL-byte binaries, 301-entry directories, and escaping symlinks should not be committed to git, while committed attachment sidecars expire against wall-clock TTL unless refreshed. Offline T3 replays must execute real tools/gateways with sockets blocked while catching breaking tool schema drift without failing on harmless prompt edits or committing secrets inside cassettes.
- **Live eval noise & statistical rigor:** Single-trial live LLM evals are noisy, cross-model baseline comparisons are invalid, and committing full transcripts bloats git and risks leaking text.
- **Mock fidelity & OS-level test isolation:** Plain string-capturing `asyncpg` mocks missed live SQL placeholder arity bugs; `Path.expanduser()` ignores patched `Path.home()` unless `$HOME` is also set; `pytest`'s `tmp_path` sits inside the always-allowed OS temp dir; and `TerminalExecutor` argv pre-flight masks OS jail enforcement unless deliberately widened in jail-isolation tests.

## Decision

1. **Root & Regression Pytest Plugin Architecture (`conftest.py`, `regression/conftest.py`, `regression/plugin.py`):**
   - Register OpenTelemetry pytest plugins conditionally in root `conftest.py` only when `opentelemetry.sdk` is importable, and unconditionally set `DEEPEVAL_DISABLE_DOTENV=1` at import time so developer `.env` keys cannot leak.
   - Register all regression CLI options exclusively in `regression/plugin.py` (`-p regression.plugin`). Keep T4, T5, and `live`-marked tests deselected unless `--live` is passed, collecting T4 YAML files side-effect-free (reading only `case` and `tags`, deferring schema load, preflight, and gateway boot until execution) and grouping live items by gateway spec from YAML alone.
2. **Session-Generated Hostile Fixtures & Mode-Gated Schema (`regression/fixtures/build.py`, `regression/schema/assertions.py`):**
   - Keep text fixtures committed under `regression/fixtures/` and generate oversized (>512 KiB), crowded (301 entries), NUL-binary, and escaping-symlink overlays once per session via `regression.fixtures.build`. Ignore `workspaces/` during pytest collection, copy workspaces with `symlinks=True`, and refresh seeded attachment `created_at_ms` clocks after copy (skipping symlinked sidecars).
   - Centralize validation, assertions, steps, and global invariants in `regression/schema/`: reject mode-incompatible assertion keys, require `EVAL_VERIFIER_MODE` at load time whenever `verifier_on`/`verifier_off` blocks appear, evaluate tool error forgiveness by `canonical_target`, enforce global invariants automatically with mandatory non-blank `invariants_skip` reasons, and partition step actions strictly by driver (failing closed on unsupported actions).
3. **In-Process Streaming SSE Reader & Loop-Driver Bundle Plugins (`testkit/sse.py`, `regression/schema/sse_norm.py`, `regression/drivers/bundles/__init__.py`):**
   - Drive infinite `GET /events` streams via `testkit.sse.StreamingAsgiResponse` (running the ASGI app concurrently with incremental frame parsing and task cancellation on close) rather than `httpx.ASGITransport`, and normalize golden SSE streams via `normalize_sse` (dropping heartbeat pings, fixing volatile IDs/timestamps, zeroing temp-root token estimates).
   - Discover loop-driver setup slices via ordered `Bundle` plugins under `regression/drivers/bundles/` isolating all per-run state on `RunCtx`. Push scenario env only after `build_runtime_config` captures pins; fold expanded `{workspace}`/`{repo_root}` tokens into `RuntimeConfig` snapshots and workspace `MCP_CONFIG` copies so subagent children resolve real paths; apply policy inspectors in gateway order; slice multi-message runs per message for `TurnComplete` checks; force jail unavailability in `test_jail` so fail-open behavior is always verified without host skips.
4. **T3 Offline Cassette Replay, Two-Tier Staleness & Secret Scrubbing (`regression/drivers/replay.py`, `testkit/backends.py`):**
   - Replay T3a/T3b cassettes offline with network sockets blocked and strict turn exhaustion (`ScriptedProviderExhaustedError`). Enforce two-tier staleness: missing tools or removed argument keys fail replay (`CassetteStaleError`), whereas `tool_schema_digest` or stable `prompt_digest` (hashed up to `"### Runtime paths"`) drift emits `CassetteDigestWarning` only. Verify T3b wire cassette SDK versions against installed packages / `uv.lock`; scrub both individual chunks and joined payloads (longest-first with `_MIN_SECRET_LEN=8` / `_MIN_PROJECT_LEN=4` guards) to catch cross-chunk secret splits; refuse `--update-golden` when `CI` is set.
   - Keep `testkit` failure ledger and scrubber stdlib-only for cross-subproject imports; isolate `open_gateway` on a temp root and temp SQLite DB unless `db_from_config` is requested; require explicit `db_url` for SQLite contract backends so scopes can share a file; distinguish `{"_never": True}` from `{"_timeout": True}` in `PresetPendingBus`.
5. **T4 Managed Gateway Pooling & T4/T5 Statistical Release Gates (`regression/t4/gateway.py`, `regression/t4/paired.py`):**
   - Pool live gateways by `GatewaySpec` (one process/port/SQLite DB per unique config) using a merged YAML (avoiding `includes:` which override the including file) and `--project` + `REGRESSION_AGENT_ROOT` isolation. Run preflight once before the first scenario to verify credentials (`env > repo-root .env`) and one cheap stream probe, recording `run_error` ledger entries without masking root failures.
   - Decouple `--fail-on-regression` from `--require-baseline`; distinguish intentional judge skips (`metrics: []` or disabled provider) from judge flakes; apply provider-specific cache-read-share denominators (Gemini prompt total includes cached tokens).
   - Persist gitignored full T4 runs with turn logs while committing aggregate-only baselines with `schema_version`. Evaluate paired changes via 95% cluster-bootstrap CIs with two-tier guards (`strict` point warning vs `evidence` CI-bound hard failure, failing closed on empty matches). Key T5 baselines strictly by `<suite>[@<config>]__<provider>__<model>.json` (writable only via `--update-baseline`), score reliability by `pass^N` (default 5 trials) and capability by Wilson 95% intervals (`z=1.96`, default 8 trials), exiting 2 on missing baselines.
6. **Unit-Test Isolation & Fidelity Contracts (`tests/unit/core/`):**
   - Explicitly snapshot and restore all `runtime_env._ENV_MAP` keys when testing direct `os.environ` writers; strip ambient `GIT_*` vars via `git_workspace_env()` in git-spawning tests; block stalling mock HTTP servers on client EOF (`reader.read(1)`) instead of fixed sleeps; validate `$N` SQL placeholder arity inside `_FakeAsyncpgConn`; simulate missing optional dependencies deterministically via `sys.modules[mod] = None`.
   - Keep `tool_scope=ALL_TOOLS` permissive for synthetic test contexts with partial `ctx.tools`; probe live Linux user+mount namespace support before running Linux bootstrap tests; redirect `tempfile.gettempdir` when testing cwd denial under `tmp_path`; patch both `Path.home` and `$HOME` when mocking home directories; and deliberately widen `allowed_path_prefixes` in OS jail tests so argv pre-flight admits the secret path and the OS jail itself is proven to block it.

## Alternatives considered

- **Checking hostile binary/oversized/symlink fixtures directly into git:** Rejected due to repository bloat, cross-OS symlink issues, and wall-clock attachment TTL expiry.
- **Using `httpx.ASGITransport` for SSE gateway scenarios:** Rejected because it buffers the response body indefinitely on infinite event streams.
- **Failing T3 replay on any prompt digest change:** Rejected because harmless prompt prose refinements would break every recorded cassette; splitting missing-tool/arg errors from digest warnings keeps T3 both strict on contracts and maintainable.
- **Single-trial pass/fail gating for live T5 releases:** Rejected because LLM sampling variance produces unacceptable false-positive noise without `pass^N` / Wilson / cluster-bootstrap bounds.

## Consequences

### Positive

- T1–T3 run completely offline, fast, and deterministically across developer laptops, pre-commit hooks, and CI runners.
- T4/T5 live suites minimize gateway churn, separate real regressions from sampling noise, and prevent cross-model baseline contamination or secret leakage.
- High-fidelity test doubles (`_FakeAsyncpgConn`, `StreamingAsgiResponse`, widened-preflight jail tests) catch real production bugs offline.

### Negative

- The regression driver currently carries several coupling workarounds (`_HeldCancel`, `_JudgeScriptProvider`, `_SUMMARY_MARK`, unmerged D7 testkit doubles, `aiosqlite` GC teardown) tracked for cleanup.
- T4 multi-session memory scenarios still rely on a fixed `session_pause_sec` sleep pending an explicit memory-drain quiescence hook.

### Follow-up

- Track all regression driver, testkit, and unit-test synchronization/cleanup items under **Testkit, Unit Tests & Regression** in [comment-excuses.md](../../comment-excuses.md).

## Validation

- Run `uv run --no-sync python -m regression.t3.tools.check_staleness`.
- Run `uv run --no-sync pytest tests regression -m "t1 or t2 or t3" -q -n auto`.

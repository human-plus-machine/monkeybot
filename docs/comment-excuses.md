# Comment Excuses Ledger

This ledger tracks workarounds, hacks, fragile ordering dependencies, compatibility shims, and missing abstractions that previously lived as explanatory code comments or non-runtime docstrings. Per [AGENTS.md](../AGENTS.md), explanatory code comments are disallowed; durable architectural rationale lives in [Architecture Decision Records](./architecture/decisions/index.md), while temporary workarounds and tech-debt excuses are logged here as an actionable checklist so no engineering context is lost.

## Sweep Summary

Totals across all 9 Phase 2 sweep partitions (`2026-12-31`):

| Partition | Files Cleaned | `#` Comments | Non-Runtime Docstrings | Total Categorized | Tautology (T) | Stale (S) | Excuse (E) | Decision Record (D) | Lines Shed |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `mb-providers-gw` | 52 | 371 | 488 | 859 | 387 | 9 | 42 | 421 | 2,128 |
| `mb-core-runtime` | 51 | 374 | 531 | 905 | 379 | 19 | 33 | 474 | 2,313 |
| `mb-core-tools` | 36 | 524 | 441 | 965 | 412 | 4 | 83 | 466 | 2,461 |
| `mb-core-data` | 50 | 218 | 654 | 872 | 539 | 5 | 46 | 282 | 2,167 |
| `mb-core-misc` | 106 | 198 | 468 | 666 | 397 | 7 | 43 | 219 | 1,951 |
| `mb-cli-browser` | 130 | 265 | 548 | 813 | 640 | 9 | 64 | 100 | 1,749 |
| `mb-regression` | 140 | 194 | 594 | 788 | 579 | 15 | 63 | 131 | 1,828 |
| `mb-tests-core` | 169 | 599 | 615 | 1,214 | 1,166 | 11 | 11 | 26 | 2,020 |
| `mb-tests-other` | 119 | 180 | 316 | 496 | 454 | 3 | 7 | 32 | 926 |
| **Total** | **853** | **2,923** | **4,655** | **7,578** | **4,953** | **82** | **392** | **2,151** | **17,543** |

The **392** categorized Excuse occurrences (reported as 170 distinct entries across the 9 sweep reports) are consolidated and deduplicated below into **168** actionable checklist items grouped by subsystem.

## How to Maintain This Ledger

1. Place new entries under the subsystem owning the file.
2. Identify the exact repo-relative file path and symbol name.
3. Summarize the workaround or constraint that required an excuse.
4. State a concrete proposed fix that eliminates the workaround.
5. Check off and remove entries once the underlying workaround is fixed in code.

---

## Excuses Checklist (Actionable Workarounds to Fix)

> [!IMPORTANT]
> **Excuses start here.** Everything below this line is a workaround, hack, or missing abstraction that previously relied on a code comment or docstring as an escape hatch. Each item is an actionable tech-debt task to revisit and fix.

### Providers & Gateway

- [ ] `src/monkeybot/providers/gemini_live.py` (`_build_live_config`): Duplicates `response_modalities=["AUDIO"]` in both top-level `LiveConnectConfig` and nested `generation_config`, plus forces `speech_config`, to stop Gemini Live preview models from dropping to text-only after `send_tool_response`. **Proposed fix:** Remove the redundant `generation_config` duplication once `google-genai` and Gemini Live GA models honor top-level `response_modalities` across tool turns.
- [ ] `src/monkeybot/gateway/sse/session_bus.py` (`SessionRegistry` / `RealtimeSessionManager`): SSE `SessionRegistry`, follow-up/steer queues (`_drain_follow_up`), and `RealtimeSessionManager` are process-local in-memory state, requiring sticky routing across multi-replica deployments. **Proposed fix:** Introduce a distributed pub/sub and admission-queue backend (e.g. Redis) behind the registry/bus interfaces if multi-replica non-sticky routing is required.

### Core Runtime, Context & Verifier

- [ ] `src/monkeybot/core/verifier/tracker.py` (`ProgressTracker._observe_provider`): `budget_burn` and `no_progress` fire falsely on healthy long tool loops, so both signals are logged only (`mailbox=False`) and withheld from the verifier mailbox pending precision calibration. **Proposed fix:** Calibrate `no_progress` and `budget_burn` against long-horizon tool-loop benchmarks (or gate on stalled/repeated outputs) and either wire them into mailbox emission or remove the uncalibrated logging.
- [ ] `src/monkeybot/core/verifier/ledger.py` (`_REWRITE_DRAIN_S`): History rewrites hold the session turn lock and wait only `2.0s` for queued goal-ledger classifications; any classification still running after the timeout is silently omitted from branch/truncate carry-over. **Proposed fix:** Persist pending classification work keyed by `row_id` or cancel and deterministically replay in-flight classifications onto the rewritten thread instead of dropping them on timeout.
- [ ] `src/monkeybot/core/context/__init__.py` (`LoopsToolRegistry`): Progressive scheduled-loop advertisement state is stored process-locally in memory, requiring single-replica or sticky-routing deployments to keep `enable_loops` / `disable_loops` consistent. **Proposed fix:** Persist per-session progressive tool advertisement flags in shared session storage so multi-replica gateways stay consistent without sticky routing.

### Core Tools & Computer Safety

- [ ] `src/monkeybot/computer/safety.py` (`<module>`): Restricts allowed roots strictly to `Path.home()` and blocks `/Volumes` because the denylist matches path prefixes rather than device/inode identity (macOS mounts the boot volume under `/Volumes/<name>`). **Proposed fix:** Replace prefix-only denylist checks with device+inode identity verification before ever adding external volume support.
- [ ] `src/monkeybot/core/tools/change_recorder.py` (`ChangeStore._restore`): Fails closed with a conflict error when encountering legacy change logs created before workspace-scoping that still hold absolute out-of-workspace paths. **Proposed fix:** Add a one-time migration or pruning pass on `ChangeStore` load to strip/archive pre-fix out-of-workspace entries.
- [ ] `src/monkeybot/core/tools/fs_isolation.py` (`<module>`, `_LINUX_JAIL_BOOTSTRAP`): Linux mount-namespace jail bootstrap is unverified on a real Linux host and relies on fail-closed exit-126 error checks instead of live integration coverage. **Proposed fix:** Add a Linux CI job exercising `_LINUX_JAIL_BOOTSTRAP` against a real kernel with unprivileged user namespaces.
- [ ] `src/monkeybot/core/tools/fs_isolation.py` (`_seatbelt_jail_profile`): Hardcodes empirically discovered macOS Seatbelt IOKit/IPC exceptions for Headless Chromium/Chrome 145 WebGL, PyInstaller onefile bootloaders (`yt-dlp`), and `numpy`/`joblib` semaphores. **Proposed fix:** Factor runtime Seatbelt capability profiles cleanly and cover each exception with targeted macOS smoke tests.
- [ ] `src/monkeybot/core/tools/sandbox_executor.py` (`<module>`): Works around OpenSandbox `execd` background-launch `Execution.complete` firing with unset `exit_code`, unverified live `execd` v1.0.22 endpoints, and unknown server-side `max_sandbox_timeout_seconds` renew caps. **Proposed fix:** Run CI integration tests against a pinned `opensandbox-execd` container and query server timeout/capability metadata if exposed by the SDK.
- [ ] `src/monkeybot/core/tools/workspace_service.py` (`WorkspaceFileService._format_read_slice`): Hard-slices single lines exceeding `max_chars` with a truncation marker because line-based offset paging cannot access the remainder of a long line. **Proposed fix:** Support optional character/column offset slicing on `read_file` if reading minified or single-line files in full is required.

### Persistence, Config, MCP & Memory

- [ ] `src/monkeybot/core/config/settings.py` (`SubagentSettings.timeout_sec`): Sets a coarse `3600s` default subagent timeout ceiling rather than per-persona or per-task-class timeout budgets. **Proposed fix:** Allow per-persona timeout overrides in `SubagentConfig` and add idle/heartbeat timeout detection for wedged children.
- [ ] `src/monkeybot/core/mcp/mcp_client.py` (`_mcp_runtime_teardown_noise` / `_mcp_disconnect_teardown_noise`): Matches `RuntimeError` message substrings (`'cancel scope'`, `'different task'`) and `GeneratorExit` inside `BaseExceptionGroup` to suppress MCP SDK / AnyIO teardown exceptions. **Proposed fix:** Upgrade to an MCP SDK / AnyIO release with clean cross-task teardown or isolate each transport teardown cleanly so string-matched error suppression can be removed.
- [ ] `src/monkeybot/core/mcp/mcp_client.py` (`MCPClient._release_held_session`): Calls `current.uncancel()` in a loop to temporarily clear cancellation state while awaiting the session owner task, then re-cancels. **Proposed fix:** Use `asyncio.shield` or structured teardown supervision so cancellation propagation does not require manual `uncancel()` / `cancel()` juggling.
- [ ] `src/monkeybot/core/memory/writer.py` (`_UPSERT_EXECUTOR` / `MemoryWriter._upsert_async`): Uses a dedicated module-level `ThreadPoolExecutor` that is never shut down, intentionally leaking worker threads if an embedder call hangs so gateway shutdown / interpreter exit does not block forever. **Proposed fix:** Move local embedding inference into an isolated killable subprocess (or cancelable HTTP client) so hung embeds can be terminated cleanly without leaking threads.
- [ ] `src/monkeybot/core/persistence/firestore.py` (`FirestoreHistoryStore._transaction_snapshots`): Bypasses buggy `AsyncTransaction.get_all` in `google-cloud-firestore` 2.27 by calling `self._client.get_all(refs, transaction=txn)` directly. **Proposed fix:** Verify whether newer `google-cloud-firestore` releases fix `AsyncTransaction.get_all` and keep a regression test pinning the behavior.
- [ ] `src/monkeybot/core/persistence/firestore.py` (`FirestoreUsageStore.summary` / `breakdown`): Unbounded full-collection scan and in-process aggregation for unscoped Firestore usage queries (`thread_id` / `since_ms` omitted). **Proposed fix:** Maintain pre-aggregated daily/model rollup documents or require bounded time ranges with Firestore aggregation queries.
- [ ] `src/monkeybot/core/persistence/firestore_scheduled_loops.py` (`FirestoreScheduledLoopStore.list_kind`): Falls back to scanning the entire `scheduled_loops` collection for `KIND_LOOP` queries because legacy documents lack the `kind` field. **Proposed fix:** Backfill `kind='loop'` on legacy Firestore `scheduled_loops` documents and switch `list_kind(KIND_LOOP)` to an indexed equality query.

### Core Subsystems, Scripts & Examples

- [ ] `src/monkeybot/core/layout.py` (`resolve_memory_storage_uri`): Silently downgrades `gcs://` and `s3://` memory storage URIs to `local://` under the agent root to preserve startup compatibility for older configs. **Proposed fix:** Fail fast on unsupported remote memory URI schemes in the next major release after migration notices expire.
- [ ] `src/monkeybot/core/layout.py` (`bootstrap_agent_layout`): Runs two inline filesystem/config migrations (`data/memory -> memory` layout move and `embeddinggemma-300m -> minilm` rename) on every startup layout bootstrap. **Proposed fix:** Move one-shot on-disk migrations into an explicit versioned migration step or CLI upgrade command and retire legacy shims after rollout.
- [ ] `src/monkeybot/core/path_safety.py` (`is_legacy_path_component_safe` / `resolve_legacy_or_sanitized_dir`): Probes for pre-sanitization directories containing glob metacharacters before falling back to sanitized directory names. **Proposed fix:** Migrate remaining legacy session directories to sanitized names on disk and remove the dual-lookup path.
- [ ] `src/monkeybot/core/testing/mocks_provider.py` (`scripted_provider_from_env`): Performs manual two-tier lookup across `current_env_or_none` and `os.environ` because `MONKEYBOT_FAKE_PROVIDER_SCRIPT` is excluded from `ENV_MAP`. **Proposed fix:** Support explicit test-only provider injection via `HarnessDeps` / gateway builder rather than ambient env-var fallback.
- [ ] `src/monkeybot/observability/__init__.py` (`_otlp_export_batch_size`): Re-parses `OTEL_BSP_MAX_EXPORT_BATCH_SIZE` manually before passing an integer to `BatchSpanProcessor` to prevent OTel SDK's silent fallback to `512` (which overflows OTLP's 64 MiB request limit). **Proposed fix:** Keep explicit validated batch sizing at startup and surface invalid env values via config validation.

### CLI & Browser MCP

- [ ] `cli/src/monkeybot_cli/chat_tui_widgets.py` (`install_terminal_newline_keys`): Monkey-patches Textual's private `XTermParser._sequence_to_key_events` because Textual drops Alt on `ESC CR` and mislabels `modifyOtherKeys` Shift+Enter as `shift+\r` or `shift+\n`. **Proposed fix:** Upgrade Textual once native `modifyOtherKeys` Shift+Enter and Alt+Enter decoding lands upstream, then remove the private `_xterm_parser` patch.
- [ ] `cli/src/monkeybot_cli/chat_tui.py` (`ChatApp._scroll_to_latest`) & `cli/src/monkeybot_cli/chat_tui_widgets.py` (`TranscriptPane.watch_scroll_y`): Inspects Textual's private `transcript._anchor_released`, defers scroll via `call_after_refresh`, maintains a shadow `_turn_count` because Textual `remove()` is deferred, and duplicates `Widget.watch_scroll_y` internals. **Proposed fix:** Use Textual's public scroll/anchor hooks once available (or delegate to `super().watch_scroll_y`) and track mounted turns via an explicit widget list rather than a shadow counter.
- [ ] `cli/src/monkeybot_cli/process_tree.py` (`popen_kwargs_for_platform`): Uses `getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)` for POSIX import compatibility and relies on `taskkill /F /T` on Windows where `send_signal(SIGTERM)` only reaches the immediate child. **Proposed fix:** Use a Win32 Job Object (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`) on Windows so gateway and shell process trees terminate reliably without `taskkill` fallbacks.
- [ ] `integrations/browser-mcp/src/browser_mcp/login.py` (`_sealed_passkey`): Phase 4.4 `/json/passkey` plumbing and unit tests (`integrations/browser-mcp/tests/test_in_app_cdp.py`) have not been exercised end-to-end against a live Electron instance's WebAuthn CDP calls. **Proposed fix:** Add a live Electron integration test verifying WebAuthn CDP passkey sign-in in Spaces, or gate `browser_passkey` behind a feature flag until verified.
- [ ] `integrations/browser-mcp/src/browser_mcp/chat_context.py` (`install_send_router`): Captures private `browser_harness._ipc` at import time and monkey-patches private `browser_harness.helpers._send` because `helpers._send` hardcodes `helpers.NAME`. **Proposed fix:** Add a public per-call or context-scoped daemon routing API in `browser-harness` and remove the private `_ipc` / `_send` monkey-patch.
- [ ] `integrations/browser-mcp/src/browser_mcp/playwright_helpers.py` (`_connect_impl` / `wait_for_network_idle`): Passes `headers or None` because Playwright's driver rejects an empty headers dict, and `wait_for_network_idle` accepts but ignores `idle_ms` because Playwright's `networkidle` state hardcodes ~500ms internally. **Proposed fix:** Implement a Playwright request-counter wait if configurable `idle_ms` is needed, and remove the empty-headers coercion once Playwright accepts empty header maps.
- [ ] `integrations/browser-mcp/src/browser_mcp/chat_scope.py` (`announce`), `backend.py`, & `tab_ops.py`: Retains `Monkeybot.setChatScope` CDP announcements and legacy regex `'Tab limit reached (N)'` matching for older Spaces desktop builds that predate `chat=` WS query routing and JSON-RPC error code `-32010`. **Proposed fix:** Remove `setChatScope` announcement and legacy tab-limit regex fallback once older Spaces desktop builds are retired.

### Testkit, Unit Tests & Regression

- [ ] `regression/drivers/bundles/memory.py` (`MemoryBundle`): Awaits memory outbox drain during settlement because the turn loop wakes the writer on `POST_TURN` and never fires `SESSION_END`; also intercepts `run_command` `'mempalace search'` because `InMemoryPalace` cannot be queried via the `mempalace` CLI. **Proposed fix:** Expose an explicit flush hook or session-end lifecycle signal in the loop driver and route palace search through an injectable search port instead of CLI interception.
- [ ] `regression/t4/models.py` (`Scenario.session_pause_sec`): Sleeps a fixed `5.0` seconds between live multi-session turns hoping the debounced background `POST_TURN` memory organizer finishes promoting writes before the next session probes. **Proposed fix:** Expose a gateway/admin memory-drain or quiescence endpoint that live multi-session scenarios can await instead of sleeping.
- [ ] `regression/t4/runner.py` (`NO_HUMAN_ANSWER` / `DUPLICATE_TURN_COMPLETE_GRACE_SEC`): Auto-answers `ask_user` prompts and auto-denies unclaimed tool confirmations because SSE keepalive pings prevent HTTP read timeouts from firing; polls for `0.3s` after `TurnComplete` to catch duplicate terminal events. **Proposed fix:** Enforce an overall turn wall-clock deadline independent of SSE keepalive pings and add server-side single-`TurnComplete` enforcement so clients do not need a fixed grace sleep.
- [ ] `regression/t4/score.py` (`_build_judge_model`): Checks a hardcoded tuple of Gemini model names and forces fallback to `gemini-2.5-flash` because `deepeval.models.GeminiModel` only recognizes a fixed set of model names. **Proposed fix:** Upgrade `deepeval` or configure the judge via a provider-agnostic adapter that does not reject preview/custom Gemini model IDs.

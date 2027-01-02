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

### Persistence, Config, MCP & Memory

- [ ] `src/monkeybot/core/mcp/mcp_client.py` (`_mcp_runtime_teardown_noise` / `_mcp_disconnect_teardown_noise`): Matches `RuntimeError` message substrings (`'cancel scope'`, `'different task'`) and `GeneratorExit` inside `BaseExceptionGroup` to suppress MCP SDK / AnyIO teardown exceptions. **Proposed fix:** Upgrade to an MCP SDK / AnyIO release with clean cross-task teardown or isolate each transport teardown cleanly so string-matched error suppression can be removed.
- [ ] `src/monkeybot/core/persistence/firestore.py` (`FirestoreHistoryStore._transaction_snapshots`): Bypasses buggy `AsyncTransaction.get_all` (verified still broken through `google-cloud-firestore` 2.34.3: `async def get_all` returns `await self._client.get_all(...)` on an async generator, raising `TypeError`) by calling `self._client.get_all(refs, transaction=txn)` directly. **Proposed fix:** Verify whether newer `google-cloud-firestore` releases fix `AsyncTransaction.get_all` and update the pinning test in `tests/unit/core/persistence/test_firestore_history.py`.

### CLI & Browser MCP

- [ ] `cli/src/monkeybot_cli/chat_tui_widgets.py` (`install_terminal_newline_keys`): Monkey-patches Textual's private `XTermParser._sequence_to_key_events` because Textual drops Alt on `ESC CR` and mislabels `modifyOtherKeys` Shift+Enter as `shift+\r` or `shift+\n`. **Proposed fix:** Upgrade Textual once native `modifyOtherKeys` Shift+Enter and Alt+Enter decoding lands upstream, then remove the private `_xterm_parser` patch.
- [ ] `cli/src/monkeybot_cli/chat_tui.py` (`ChatApp._scroll_to_latest`) & `cli/src/monkeybot_cli/chat_tui_widgets.py` (`TranscriptPane.watch_scroll_y`): Inspects Textual's private `transcript._anchor_released`, defers scroll via `call_after_refresh`, maintains a shadow `_turn_count` because Textual `remove()` is deferred, and duplicates `Widget.watch_scroll_y` internals. **Proposed fix:** Use Textual's public scroll/anchor hooks once available (or delegate to `super().watch_scroll_y`) and track mounted turns via an explicit widget list rather than a shadow counter.
- [ ] `integrations/browser-mcp/src/browser_mcp/chat_context.py` (`install_send_router`): Captures private `browser_harness._ipc` at import time and monkey-patches private `browser_harness.helpers._send` because `helpers._send` hardcodes `helpers.NAME`. **Proposed fix:** Add a public per-call or context-scoped daemon routing API in `browser-harness` and remove the private `_ipc` / `_send` monkey-patch.
- [ ] `integrations/browser-mcp/src/browser_mcp/playwright_helpers.py` (`_connect_impl` / `wait_for_network_idle`): Passes `headers or None` because Playwright's driver rejects an empty headers dict, and `wait_for_network_idle` accepts but ignores `idle_ms` because Playwright's `networkidle` state hardcodes ~500ms internally. **Proposed fix:** Implement a Playwright request-counter wait if configurable `idle_ms` is needed, and remove the empty-headers coercion once Playwright accepts empty header maps.

# 0005: Verifier Agent Trusted Actuation, Off-Loop Judging, Goal Ledger Semantics, and Durable Goals

- **Status:** Accepted
- **Date:** 2026-12-31
- **Owners:** Monkeybot Core Runtime & Verifier
- **Related docs:** [verifier-agent-design.md](../../verifier-agent-design.md), [features.md](../../features.md), [progressive-loop-tools.md](../../progressive-loop-tools.md)
- **Supersedes:** None

## Context

Monkeybot includes a Verifier Agent that monitors tool loops for drift, stalls, and constraint violations, alongside durable `/goal` workflows that persist across scheduled ticks. Integrating an asynchronous judge and durable goal ledger with the live turn loop raises several trust and concurrency hazards:

- **Untrusted judge free-form output:** An LLM judge can hallucinate, over-escalate severities on an `on_track` verdict, or echo prompt-injected instructions inside its free-form `correction` field. Injecting judge-authored prose directly into the agent's system prompt opens a prompt-injection escalation channel.
- **Unbounded judge latency & rate-limit bypasses:** Calling a judge provider synchronously on the turn path stalls user turns; charging rate limits only when calls return allows slow ports to overrun budgets; stale checkpoints can return after a newer turn or after a request ends.
- **History rewrites & ledger consistency:** Branching or truncating a conversation drops rows whose asynchronous classifications may already have superseded or deferred earlier goals, or whose classifications are still in flight. Model-inferred entries must never silently erase human-stated scope or safety constraints.
- **Durable `/goal` races and false completions:** Concurrent `/goal` creation requests across SQL and Firestore backends could create multiple open goals for one session, and LLM completion judges could rubber-stamp incomplete work or fail open on timeout/malformed JSON.

## Decision

1. **Deterministic Trusted Verifier Actuation Boundary (`core/verifier/intervention.py`):**
   - Treat model-authored judge `correction` text strictly as telemetry—never inject it into the agent prompt.
   - Normalize `on_track` verdicts to `severity="none"` regardless of model-emitted severity, and normalize missing/invalid severities on `drifting`/`stuck` verdicts to `"nudge"`.
   - Generate all prompt-injected `[Verifier]` intervention text deterministically from trusted tracker signal names.
2. **Off-Loop Judge Concurrency, Eager Rate Limiting & Superseding (`core/verifier/judge.py`):**
   - Verifier hooks only enqueue jobs off-loop; `take_ready` on the mailbox never waits on the judge.
   - Charge attempts against rate limits at enqueue time (refunding if skipped) so slow ports cannot exceed concurrency or rate caps.
   - Cancel older in-flight checkpoints when a newer checkpoint arrives, serialized behind a refcounted per-scope lock so late cancelled results become harmless stale drops. Cap reload drain wait time by concurrent waves so a wedged judge port cannot hold the gateway reload lock indefinitely.
3. **Request-Scoped Mailbox Fencing & Escalation (`core/verifier/mailbox.py`):**
   - Accept mailbox deposits only for an explicitly opened `(thread_id, request_id)` with no implicit auto-open.
   - Let later same-turn arrivals win so `on_track` clears a pending nudge; fence sticky nudges by signal episode counter and arm immediately at deposit without letting a later `none` swallow an earlier `replan` or `block`.
   - Escalate repeated distinct `research_spin` `verdict_id`s to a one-turn tool-free replan, and expire inspector `block` verdicts whenever `request_id` changes (treating missing `request_id` as expired).
4. **Human-Only Goal Provenance, Sticky Constraints & Rewrite Undo (`core/persistence/goal_ledger.py`, `core/verifier/ledger.py`):**
   - Include only `Provenance.HUMAN` entries when deriving `ResolvedIntent`. Accumulate `standing_constraints` across every human entry regardless of status (keeping constraints sticky across later scope refinements until a correction replaces the same `(kind, pattern)` key), and remap internal `entry_id`, `relates_to`, and constraint-source links when copying ledger entries onto a branch.
   - On branch/truncate rewrites, recompute kept-row statuses to undo `_RELATED_STATUS` mutations caused by dropped rows while preserving compacted rows whose IDs appear in neither set; skip queued classifications for dropped rows or older clear generations; drop mid-flight writes for removed rows.
   - Carry workspace file read/write knowledge across branches in `ProgressTracker` (since the workspace filesystem was not reverted) while resetting turn-scoped suspicion; count touching a path named in a correction entry as an immediate repeat.
   - Fall back to persisting verbatim text without inventing constraints when classification fails (marking as `answer` if any open human entry exists), and resolve verifier model precedence as YAML override -> `session_model` snapshot (`""` pins the job snapshot) -> pinned agent model.
5. **Fail-Closed Durable Goal Completion & Single-Open-Goal Invariant (`core/goals/completion.py`):**
   - Require every deterministic audit requirement to reach `proved` before invoking `ProviderCompletionJudge`, which fails closed on timeout, unusable/malformed JSON output, or a missing provider.
   - Enforce at most one open goal per origin session via a SQL partial unique index (SQLite/Postgres) and a per-session transactional lock document (Firestore), re-reading on `OpenGoalExistsError` for idempotent creation semantics.

## Alternatives considered

- **Injecting judge-authored `correction` prose directly into the agent prompt:** Rejected because it turns compromised tool output seen by the judge into a trusted system-level instruction channel.
- **Synchronous turn-loop judging:** Rejected because judge provider latency and outages would stall every user turn.
- **Dropping standing constraints when a goal is superseded:** Rejected because path/safety constraints stated on an initial prompt must persist when the user refines scope.

## Consequences

### Positive

- Verifier actuation vocabulary is strictly bounded and immune to prompt injection through the judge.
- Judge latency, cancellations, and history branches cannot stall turns, leak stale blocks across requests, or corrupt goal ledger statuses.
- Durable `/goal` workflows cannot falsely mark incomplete work done or spawn duplicate open goals per session.

### Negative

- Two tracker signals (`budget_burn` and `no_progress`) remain telemetry-only pending calibration against long-horizon tool loops.
- History rewrites bound classification drain wait to `_REWRITE_DRAIN_S` (2.0s), omitting classifications still running past that window.

### Follow-up

- Track `budget_burn`/`no_progress` calibration and `_REWRITE_DRAIN_S` carry-over improvements under **Core Runtime, Context & Verifier** in [comment-excuses.md](../../comment-excuses.md).

## Validation

- Run `uv run --no-sync pytest tests/unit/core/verifier tests/unit/core/goals tests/unit/core/persistence/test_goal_ledger.py -q`.
- Run `uv run --no-sync pytest regression/t2/loop -k verifier -q`.

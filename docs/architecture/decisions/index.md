# Architecture decision records

Architecture decision records (ADRs) capture decisions that materially change Monkeybot's system boundaries, runtime invariants, persistence schemas, provider adapters, security controls, or cross-repository contracts. Design and reference docs under `docs/` describe how Monkeybot works today; ADRs explain why a consequential choice was made.

## When to add an ADR

Add one before implementing a decision that:

- changes a process, trust, sandbox, network, or persistence boundary;
- introduces or replaces a major runtime loop, gateway protocol, MCP transport, or storage backend;
- changes an SSE/WebSocket wire schema, tool-execution invariant, or provider conformance contract;
- establishes a compatibility contract with Spaces (`monkeyapp`), `monkeybot-cli`, or `browser-mcp`;
- has credible alternatives whose tradeoffs future maintainers will need.

Routine implementation choices and temporary rollout steps do not need ADRs.

## Naming and lifecycle

Name records `NNNN-short-title.md`, starting with `0001`. Copy [the template](./template.md), assign one status, and link affected documents.

Statuses:

- **Proposed** — under review; not yet authoritative.
- **Accepted** — approved and reflected in implementation.
- **Superseded** — replaced by a later ADR; link both records.
- **Rejected** — considered but not selected.

Do not rewrite the decision after it is accepted. Add a new ADR when the architecture changes.

## Decision index

| ADR | Title | Status | Date |
| --- | ----- | ------ | ---- |
| [0001](./0001-provider-wire-translation-caching-and-token-estimation.md) | Provider Wire Translation, SDK Client Caching, Prompt Caching, and Token Estimation | Accepted | 2026-12-31 |
| [0002](./0002-sse-and-realtime-gateway-contracts.md) | Combined SSE and Realtime Gateway, Session Bus, Turn Admission, and Hot-Reload Boundaries | Accepted | 2026-12-31 |
| [0003](./0003-turn-loop-invariants-and-prompt-cache-context-epochs.md) | Turn-Loop Wire Invariants, Context Epochs, Prompt-Cache Tail Boundaries, and Retry/Recovery Semantics | Accepted | 2026-12-31 |
| [0004](./0004-history-compaction-branch-rewrites-and-egress-security.md) | Raw-Row History Compaction, Speculative Summarization, Branch Trees, Attachments, and Secret Egress Scanning | Accepted | 2026-12-31 |
| [0005](./0005-verifier-agent-goal-ledger-and-durable-goals.md) | Verifier Agent Trusted Actuation, Off-Loop Judging, Goal Ledger Semantics, and Durable Goals | Accepted | 2026-12-31 |
| [0006](./0006-tool-execution-filesystem-isolation-and-sandboxing.md) | Tool Execution, Command Screening, OS Filesystem Jail, Sandbox/Background Jobs, and Subagent Process Isolation | Accepted | 2026-12-31 |
| [0007](./0007-local-computer-tools-safety-and-cross-process-grants.md) | Local Computer Tools Hard Safety Boundary, Layered Permissions, and Cross-Process Grant Locks | Accepted | 2026-12-31 |
| [0008](./0008-persistence-backends-migrations-and-transcripts.md) | Multi-Backend Persistence (SQLite, Postgres, Firestore), Multi-Tenant Scoping, Worker CAS, and Replay-Grade Transcripts | Accepted | 2026-12-31 |
| [0009](./0009-config-snapshots-hot-reload-layout-and-memory.md) | Immutable RuntimeConfig Snapshots, Agent-Root Layout Anchoring, and MemPalace Memory Durability | Accepted | 2026-12-31 |
| [0010](./0010-mcp-client-lifecycle-oauth-and-progressive-tools.md) | MCP Client Session Ownership, OAuth PKCE Flows, Progressive Catalog, and Compaction-Aligned Tool Hiding | Accepted | 2026-12-31 |
| [0011](./0011-cli-runtime-resolution-and-browser-mcp-architecture.md) | Thin CLI Runtime Resolution, Process-Group Lifecycle, and Browser MCP Multi-Chat & Sealed-Login Architecture | Accepted | 2026-12-31 |
| [0012](./0012-regression-harness-cassette-replay-and-testkit-invariants.md) | Regression Harness Tiers (T1-T5), Cassette Replay Staleness, Statistical Gating, and Test Isolation Contracts | Accepted | 2026-12-31 |

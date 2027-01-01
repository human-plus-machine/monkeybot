# 0007: Local Computer Tools Hard Safety Boundary, Layered Permissions, and Cross-Process Grant Locks

- **Status:** Accepted
- **Date:** 2026-12-31
- **Owners:** Monkeybot Computer Safety & Desktop Integration
- **Related docs:** [config.md](../../config.md), [features.md](../../features.md), [agent-layout.md](../../agent-layout.md)
- **Supersedes:** None

## Context

Local macOS `computer_*` tools let desktop agents open files/folders/apps/URLs, read/write the clipboard, and browse/move/trash files under the user's home directory. Unlike workspace tools, `computer_*` tools operate outside the agent workspace and bypass `run_command` binary allowlists. Five distinct security and cross-repository constraints govern their design:

- **Fail-open user config vs. hard limits:** `permissions.yaml` is user-editable and intentionally fail-open (a missing or malformed file returns no inspector). Placing the ask-by-default baseline or credential/exec-surface denials in `permissions.yaml` would allow deleting or breaking one YAML file to silently auto-allow destructive host actions.
- **No permanent deletion & no standing approvals for mutating tools:** `computer_move` and `computer_trash` derive their permission resource key solely from the source path; a standing "Always allow" rule would allow future calls to move that source to arbitrary destinations without re-prompting.
- **Uniform home/tilde resolution:** `Path.expanduser()` consults `$HOME` / `pwd` differently from `Path.home()`, and unknown `~otheruser` paths either raise `RuntimeError` or stay relative and resolve against the gateway cwd, creating path-policy discrepancies across modules.
- **Cross-repository Python + Electron concurrency:** Both Python Monkeybot (`computer/approvals.py`, `core/tools/grant_store.py`) and Electron Spaces (`monkeyapp`'s `electron/main/agent-approvals.ts::withApprovalsLock`) concurrently read and mutate durable approval/grant JSON files, while Node.js lacks an `fcntl.flock` binding and users hand-edit comments inside `permissions.yaml`.
- **Autonomous subagent isolation:** Subagents execute without an interactive human user and convert `ask` into `deny`, so they must never even receive or advertise host `computer_*` tools.

## Decision

1. **Hard Security Boundary & Trash-Only Invariant Inside Tool Bodies (`computer/__init__.py`, `computer/safety.py`):**
   - Keep `computer_*` tools opt-in strictly via `computer.enabled` in `monkeybot.yaml` (ignoring `MONKEYBOT_COMPUTER_TOOLS`) gated on `darwin`, so server/cloud deployments never advertise them.
   - Enforce all non-negotiable security checks directly in `computer/safety.py` and unconditionally inside every tool execution body: confine operations to `Path.home()` (blocking `/Volumes` until device+inode checks exist), deny credentials, keychains, browser profiles, agent config, and workspace writes (allowing only a read/export carve-out for generated workspace documents), block exec-surface file suffixes and code-executing apps, enforce "trash, never delete" (including overwritten move destinations), and filter denied entries before/during listing and `rg` searches so neither filenames nor macOS TCC prompts leak.
   - Exclude `computer_move`, `computer_trash`, and `computer_open_app` from `ALWAYS_SCOPE` so neither the UI nor raw API callers can create standing approvals for mutating or broad app-launch tools.
2. **Three-Layer Permission Precedence, Precheck-Before-Prompt & Vetoable Persist Hook (`computer/permissions.py`, `tests/unit/computer/test_permissions.py`):**
   - Run `safety.precheck_policy()` unconditionally before session caches or rules so hard-policy denials refuse immediately without displaying an approval card (defense-in-depth alongside each tool's own execution check).
   - Assemble the effective ruleset in fixed last-match-wins order:
     1. Hard-coded built-in baseline (`tool: "computer_*"`, `pattern: "*"`, `effect: ask`) in code—never in scaffolded `permissions.yaml`.
     2. Machine-owned `monkeybot_config/approvals.json` overlay (reloaded on mtime/size/inode change, clearing only `computer_*` keys from in-memory `SessionApprovals` so Settings revocations take effect immediately without disturbing unrelated tool approvals).
     3. User-edited `permissions.yaml` (highest authority, so explicit user `deny` rules always win).
   - In `remember_always_approval`, treat a persist hook returning `False` or raising as a fail-closed veto of **both** durable storage and in-memory `SessionApprovals`, while returning `True` (no-op) for tools outside `monkeybot.computer` so global "Always allow" continues functioning for non-computer tools.
3. **Separate Machine-Owned JSON Stores & Exclusive-Create Lock Protocol (`computer/approvals.py`, `core/tools/grant_store.py`, `tests/unit/computer/test_approvals.py`):**
   - Never programmatically round-trip `permissions.yaml`; persist durable grants in separate machine-only JSON files (`approvals.json` per agent for `computer_*` and `grants.json` for cross-agent command/folder grants, mode `0600`, atomic `os.replace`). Leave corrupted or unreadable `grants.json` untouched on disk rather than overwriting.
   - Synchronize concurrent Python and Electron access using an identical sibling `.lock` file acquired with `O_CREAT | O_EXCL` and stale-lock reclaim, unlinking the `.lock` file immediately on release so zero stray lock files remain to confuse Node's staleness detection.
   - Escape literal resource strings with `glob.escape` before `fnmatch`, prevent existing write grants from narrowing back to read, and centralize `PATH_GRANT_TOOLS` as the single source of truth.
4. **Uniform Strict Tilde Expansion (`computer/safety.py`):**
   - Standardize leading tilde handling on `computer.safety.expand_user_tilde` across `safety.py`, `PathGrantInspector`, `WorkspaceFileService`, and `TerminalExecutor`: expand only bare `~` and `~/...` against `Path.home()` and raise `ValueError` on `~otheruser/...`.
5. **Subagent Exclusion Boundary (`tests/unit/computer/test_subagent_exclusion.py`):**
   - Prohibit `subagent_worker.py` from importing `monkeybot.computer` or wiring `gateway_runtime.computer_tools` into subagent `extra_tools`, enforced by a permanent AST import guard.

## Alternatives considered

- **Storing the `computer_*` ask baseline in scaffolded `permissions.yaml`:** Rejected because `permissions.yaml` is optional and fail-open; deleting or corrupting it would silently disable prompts.
- **Using `fcntl.flock` for `approvals.json`:** Rejected because Node.js/Electron has no native `flock` binding and persistent unlocked lock files complicate stale-lock detection across runtimes.
- **Allowing `/Volumes` under path-prefix denylists:** Rejected because macOS mounts the boot volume itself under `/Volumes/<name>`, bypassing `$HOME`-anchored denylist paths into `~/Library/Keychains`.
- **Using `Path.expanduser()` for tilde paths:** Rejected because discrepancies between `$HOME`/`pwd` and `Path.home()` create cross-boundary policy bypasses.

## Consequences

### Positive

- Hard host-safety invariants survive deleted/corrupted `permissions.yaml` and broad Always-Allow clicks.
- Python Monkeybot and Electron Spaces safely share `approvals.json` and `grants.json` without corrupting user-commented YAML or leaving ambiguous lock files.
- Subagents are provably isolated from host `computer_*` tools at import time.

### Negative

- `precheck_policy` currently duplicates a subset of per-tool validation logic, and `remove_approval` remains an uncalled reference helper in Python while Electron edits `approvals.json` directly.
- Supporting external disks (`/Volumes`) requires a future device+inode identity design rather than path-prefix checks.

### Follow-up

- Track shared per-tool policy validator extraction, single-writer `approvals.json` API consideration, and device+inode external-volume research under **Core Tools & Computer Safety** in [comment-excuses.md](../../comment-excuses.md).

## Validation

- Run `uv run --no-sync pytest tests/unit/computer tests/unit/core/tools/test_path_grant_inspector.py tests/unit/core/tools/test_home_access_hardening.py -q`.
- Run `uv run --no-sync pytest regression/t2/policy -q`.

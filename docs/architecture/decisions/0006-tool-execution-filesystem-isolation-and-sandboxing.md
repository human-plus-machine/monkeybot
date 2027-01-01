# 0006: Tool Execution, Command Screening, OS Filesystem Jail, Sandbox/Background Jobs, and Subagent Process Isolation

- **Status:** Accepted
- **Date:** 2026-12-31
- **Owners:** Monkeybot Core Tools & Subagents
- **Related docs:** [spill-dynamic-design.md](../../spill-dynamic-design.md), [features.md](../../features.md), [agent-layout.md](../../agent-layout.md), [config.md](../../config.md)
- **Supersedes:** None

## Context

Monkeybot executes local file tools, host shell commands (`run_command`), containerized OpenSandbox jobs, and child subagent processes (`task`). Security, concurrency, and stability constraints span every layer of tool execution:

- **Argv validation is insufficient alone:** Shells and interpreters compute paths dynamically at runtime, and naive whole-command regexes miss commands hidden inside `bash -c`, pipes, heredocs, command substitutions, wrapper binaries (`env`/`timeout`), full paths (`/bin/rm`), or inline `python -c`. Meanwhile, desktop workspaces, bundled Pythons, PATH tools, and model weights frequently sit inside `$HOME`, and granted host folders may contain nested credential directories or case-variant filenames on APFS.
- **Event-loop blocking & container thread explosion:** Running disk scans or `ripgrep` on the single gateway event loop stalls every session; sharing `asyncio.to_thread`'s default executor starves provider streams; Python's CPU count ignores Linux cgroup quotas.
- **Cross-tool lifecycle, undo, and spill safety:** `write_file`/`replace_in_file`/`apply_patch` overwrite files before the UI observes them; linked folders can live on separate filesystems (`EXDEV` on rename); huge tool outputs overflow context or break JSON syntax if sliced by raw prefix; untrusted session IDs must never escape `.monkeybot/spill/`.
- **Host vs. container ownership and subagent boundaries:** Gateway chat sessions keep sandboxes and background jobs alive across turns while voice, serverless, and subagent runs require turn-scoped cleanup. Subagents run over NDJSON pipes with no interactive user to answer HITL `ask` prompts, and parent turn Stop must unblock `await_task` without killing background subagents or risking recycled-PID collateral kills.

## Decision

1. **Single-Source Command Parsing & Defense-in-Depth Python AST Screen (`core/tools/inspector.py`):**
   - Share `parse_run_command` between `CommandTierInspector` and `CoreToolExecutor` so confirmation prompts and allowlist enforcement always agree on the target binary.
   - Run `deny_patterns` over shell-split segments (expanding command substitutions, heredocs, and wrapper prefixes, failing closed via `UnscreenableScript` on unmodeled constructs), then gate unknown binaries with `confirm` before `permissions.yaml`.
   - Layer `PythonScreenInspector` (`wsp.python_screen`) to AST-screen inline, file, and stdin/heredoc Python—retaining all alias bindings across the module and blocking dynamic imports of denied modules—while deferring non-Python unscreenable shell constructs to `CommandTierInspector`.
2. **OS-Level Deny-by-Default Filesystem Jail (`core/tools/core_tool_executor.py`, `core/tools/fs_isolation.py`, `tests/unit/core/tools/test_core_tool_executor.py`):**
   - Wrap host `run_command` children with macOS `sandbox-exec` Seatbelt profiles and single-threaded Linux unprivileged user+mount namespace bootstraps (avoiding multi-threaded `preexec_fn` `unshare` failures).
   - Enforce four precedence tiers in `JailRoots`: `read_write`/`read_only` deliberate roots beat `deny` (`$HOME`); `shared_write` (`/tmp`) keeps `deny` active underneath; `always_deny` (memory-off hide list, emitted last in Seatbelt) overrides everything including workspace `read_write`; `credential_scopes` emits case-insensitive Seatbelt regex denies for APFS.
   - Keep `$HOME` denied by default without carving out credential-adjacent CLI configs such as `~/.config/gh/hosts.yml` (allowing only narrow non-secret git preference dotfiles and same-sandbox signals). Redirect `uv`/Playwright/matplotlib/XDG caches into per-workspace `.monkeybot/tool-cache` (never shared across agents, excluded from host `mempalace`).
   - Fail closed (exit 126 / reject metacharacters) for explicit memory-off hiding; fail open with a once-per-process warning for the default-on workspace jail when host kernel support is absent.
3. **Terminal Capability Isolation, Ripgrep Hardening & macOS RSS Guard (`core/tools/core_tool_executor.py`, `core/tools/memory_guard.py`):**
   - Strip `MEMORY_STORAGE_URI`/`MEMORY_PATH` from generic commands and route authorized `mempalace` searches through a dedicated host `TerminalExecutor` (never mounting the palace into sandbox containers). Always inject `--no-config` for `rg` and reject exec flags (`--pre`).
   - Resolve relative `allowed_path_prefixes` against `workspace_root`, screen bare/relative argv values against credentials in granted folders (exempting `<workspace>/.monkeybot/` while keeping nested `.ssh`/`.aws` denied), prepend gateway venv `bin` to `PATH`, run children in new sessions with bounded concurrent stream pumps, and fail commands whose pipe-holding descendants had to be force-killed.
   - Because macOS does not enforce `RLIMIT_AS`, sample `ps` periodically in `MemoryGuard` across `root_pid`, its process group, and all descendants (skipping zombies/already-signalled PIDs) and send `SIGKILL` to the largest process over limit. Stop the guard immediately after root reap (before pipe drain) and evict vanished PIDs to prevent recycled-PID kills.
4. **Out-of-Workspace Path Grants, Per-Call Snapshots & Cgroup-Aware File-Tool Pool (`core/tools/core_tool_executor.py`, `core/tools/fs_worker.py`):**
   - Allow non-credential home reads without prompting while requiring folder write grants (`path_write`) for external writes and `run_command` paths (skipping prompts when sandbox is active). Give each concurrent file-tool call a shallow `WorkspaceFileService` snapshot via `_CALL_WORKSPACE` `ContextVar` and replace (never merge) roots on sync so revocations take effect immediately without mutating in-flight scans.
   - Enforce credential filtering directly inside `WorkspaceFileService` (protecting pattern-BC harnesses running with `inspectors=[]`) and exclude credential globs before walking/`ripgrep` to prevent TCC prompts and match-count leaks. Preserve final symlinks on `delete_file`, validate `skills/` argv against symlink/`..` escapes, fail closed on invalid write scopes, and return policy errors instructing the model to request access rather than rewrite paths.
   - Execute workspace file tools on a dedicated process-wide thread pool sized as `min(32, effective_cpus + 4)` using CPU affinity capped by cgroup v2/v1 quotas. Attach `rg` subprocesses to cooperative `FsCancel` raising `FsCancelledError` (distinct from `OSError` so cancelled `rg` never triggers an abandoned Python fallback walk); fail closed with `incomplete_scan` on `rg` timeouts; scope `GitignoreRules` strictly to in-tree `.gitignore` files.
5. **Background Command Protocol, Sandbox Lifecycle & Cursor Paging (`core/tools/background_jobs.py`, `tests/unit/core/tools/test_background_jobs.py`):**
   - Standardize foreground/background execution on `BackgroundCommandExecutor` (`execute`, `start_background`, `get_status`, `read_output`, `kill`, `aclose`, `running_jobs`) across `TerminalExecutor`, `SandboxExecutor`, and external adapters.
   - Separate session-owned versus private `SandboxSession` and `SessionJobs`: session-owned containers and jobs survive turn `aclose` (attached clients drop only their own client handle), while private executors destroy both on `aclose`. Guard container creation under a single-flight lock (never caching failed creates), enforce binary/path allowlists before contacting OpenSandbox, reject host paths in compute-only sandboxes, cap background log pages at 16 KiB backing off before split UTF-8 sequences, and interrupt + mark `lost` on unknown remote status.
6. **Workspace-Scoped Undo, Fail-Closed Patch Rollback, Spills & Error Envelopes (`core/tools/change_recorder.py`, `core/tools/core_tool_executor.py`, `tests/contracts/test_tool_error_catalog.py`):**
   - Capture content-addressed pre/post snapshots in `ChangeStore` strictly for workspace paths (excluding granted external folders) and restore via in-place `write_bytes` (preserving inodes/permissions and avoiding `EXDEV`). Plan and validate all `apply_patch` hunks before writing, recording move destinations before deleting sources for reverse-order rollback. Maintain a lock-protected `FileReadLedger` keyed by `(mtime_ns, size)` whose written-path and command histories survive compaction `clear()`.
   - Spill oversized outputs to `.monkeybot/spill/{session_id}/` (and `subagent:{session_id}:*` discovered by prefix) with resolved symlink containment; shape oversized JSON via decreasing array caps rather than raw prefix cuts; let `run_command` self-spill so `exit_code` and tails survive; defer spill cleanup to session teardown.
   - Require built-in tools to emit structured error envelopes with Appendix A `details.code` values (T1-FILE-02), restricting plain error strings strictly to the explicitly tracked legacy exceptions.
7. **Declarative Scoping, Subagent Process Boundary & PGID/Start-Time Identity (`core/tools/core_tool_executor.py`, `core/subagents/subagent_worker.py`, `core/subprocess_groups.py`):**
   - When `ToolScope(mode="read_only")` specifies `writable_paths`, retain `write_file`/`replace_in_file` for `WritablePathsInspector` while excluding `run_command`/`apply_patch`. Set `allow_ask=False` on `PermissionInspector` for subagents so `ask` resolves to `deny` while honoring durable grants. Scope `computer_*` URL/app resource keys strictly to `computer_*` tools and sort JSON keys for fallback resource strings.
   - Run subagents in child processes with parent `StreamReader` limit raised to 16 MiB and shrunk `SystemPromptSnapshot`, ordering `PythonScreenInspector` before approval checks, starting each child with a fresh `FileReadLedger` and no memory ingest hooks (parent owns capture), giving background `SubagentSupervisor` runs independent cancel events (so Stop unblocks `await_task` without killing the child), coalescing nested `AssistantDelta` frames (<=66ms / <=512 chars flushed on `request_id` boundaries), always emitting `SubagentCompleted`, killing inline subagents on task cancellation, and forcing `timeout`/`cancelled` exit reasons ahead of child-crash events.
   - Track and signal spawn-time `pgid` directly once a child leader is reaped, and verify recorded subagent PIDs against OS start-time tokens (`/proc/<pid>/stat` + `boot_id` on Linux, `ps` start time on other Unix) before killing.

## Alternatives considered

- **Relying exclusively on argv regex screening without an OS jail:** Rejected because shells, scripts, and subprocesses can construct paths dynamically outside argv inspection.
- **Sharing `asyncio.to_thread`'s default executor for workspace file tools:** Rejected because slow directory walks or `ripgrep` scans starved concurrent LLM provider streams.
- **Atomic rename restore in `ChangeStore`:** Rejected because cross-device linked folders fail with `EXDEV` and renames break file inodes/permissions.
- **Killing recorded PIDs on restart without start-time identity verification:** Rejected due to OS PID recycling risk.

## Consequences

### Positive

- Multi-layered defense-in-depth (command parsing, Python AST screen, OS filesystem jail, RSS guard, credential filtering) holds even when individual layers are bypassed or disabled.
- Gateway responsiveness and multi-tenant isolation hold under heavy parallel file scans, background jobs, and subagent fan-out.
- Container, background-job, undo, and spill lifecycles are clean and predictable across SSE, voice, serverless, and subagent modes.

### Negative

- Linux credential-name pattern enforcement inside granted folders remains a parity gap compared to macOS Seatbelt regexes (mitigated by argv screening), and `_LINUX_JAIL_BOOTSTRAP` requires live Linux CI coverage.
- Several tool modules carry minor circular-import workarounds or duplicated alias tables logged in the excuses ledger.

### Follow-up

- Track Linux jail CI validation, `path_policy`/`SandboxConfig` leaf extractions, `PathGrantInspector` alias deduplication, `execd` integration tests, and migrating the three remaining T1-FILE-02 plain-error tool exceptions under **Core Tools & Computer Safety** in [comment-excuses.md](../../comment-excuses.md).

## Validation

- Run `uv run --no-sync pytest tests/unit/core/tools tests/unit/core/subagents tests/contracts/test_tool_error_catalog.py -q`.
- Run `uv run --no-sync pytest regression/t2/tools regression/t2/policy -q`.

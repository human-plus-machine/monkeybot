from __future__ import annotations

from pathlib import Path
from typing import Any

from monkeybot.core.swarm.models import SwarmMember


def _format_member_entry(member: SwarmMember) -> str:
    if member.agent_kind != "native":
        label = member.agent_label or member.agent_id or member.agent_kind
        return f"{member.name} [{label}] ({member.state})"
    return f"{member.name} ({member.state})"


def swarm_coordinator_prompt(
    *,
    swarm_id: str,
    swarm_dir: Path,
    channels: list[str],
    members: list[SwarmMember],
    llm_narrator_enabled: bool,
    llm_monitor_enabled: bool,
    allowed_agents: tuple[str, ...] | None = None,
    available_agents: list[dict[str, Any]] | None = None,
) -> str:
    roster = ", ".join(_format_member_entry(m) for m in members) if members else "none yet"
    chans = ", ".join(f"#{c}" for c in channels) if channels else "#main"
    agent_lines: list[str] = []
    if allowed_agents is not None:
        agent_lines.append(
            f"- Allowed worker agents: {', '.join(f'`{a}`' for a in allowed_agents)}."
        )
        if "native" not in allowed_agents:
            agent_lines.append(
                '- Native Monkeybot workers are disabled for this swarm; pass `agent=...` on every `swarm(action="add")` call.'
            )
    if available_agents:
        summary = ", ".join(
            f"`{item.get('id')}` ({item.get('name')}, {item.get('kind')})"
            for item in available_agents
            if item.get("id")
        )
        if summary:
            agent_lines.append(f"- Available agents: {summary}.")
    agent_note = ("\n" + "\n".join(agent_lines)) if agent_lines else ""
    narrator_note = (
        "LLM narrator is ON; relay user Overview feedback with `@narrator user feedback: <verbatim>`."
        if llm_narrator_enabled
        else 'Deterministic overview is active (0 extra tokens); call `swarm(action="plan", ...)` to structure Goal, tasks, and Threads for the Hive graph.'
    )
    monitor_note = (
        "LLM stall monitor is ON; do not reply to monitor posts."
        if llm_monitor_enabled
        else "Deterministic 3m stall monitor is active (0 extra tokens)."
    )
    return (
        "\n### Swarm coordinator\n"
        f"- Swarm ID: `{swarm_id}` (artifacts dir: `{swarm_dir}`)\n"
        f"- Channels: {chans}\n"
        f"- Members: {roster}\n"
        "- Tools: `swarm`, `post_message`, `read_board`, `swarm_wait`.\n"
        '- Call `swarm(action="agents")` to inspect enabled native, coding, and configured specialist agents.\n'
        '- Pass `agent="<id>"` (with optional `model`, `thinking_level`, `cwd`) on `swarm(action="add", ...)` to spawn a coding agent or configured specialist agent.'
        f"{agent_note}\n"
        "- Split independent work into non-overlapping pieces, one worker per file/slice, named by role.\n"
        "- Add a `verifier` worker when changes span multiple slices or need independent testing.\n"
        "- Briefs are public and are the only context a fresh worker receives: state what it owns, must not touch, and what done looks like.\n"
        '- Use `workspace: "share"` for parallel authors running overlapping git/build commands; fall back to `inherit` on disjoint files if not a git repo.\n'
        '- Use `swarm(action="plan", goal=..., tasks=..., threads=...)` so the Overview and Hive graph group workers by outcome.\n'
        "- Refer to earlier posts by `#seq` instead of copy-pasting worker reports.\n"
        "- Call `swarm_wait(since=<last_seen_seq>)` to sleep at zero tokens until a post mentions you. Never poll `read_board` in a loop.\n"
        "- Calling `swarm_wait` ends your turn immediately when parked; if the user asked a question, reply to them in text before calling `swarm_wait`.\n"
        "- Keep your own turns short. When the whole job is complete, post `[done] <summary>` with no `@` mentions.\n"
        f"- {narrator_note}\n"
        f"- {monitor_note}\n"
    )


def swarm_worker_prompt(
    *,
    member: SwarmMember,
    swarm_title: str,
    channels: list[str],
) -> str:
    chans = ", ".join(f"#{c}" for c in member.channels)
    all_chans = ", ".join(f"#{c}" for c in channels)
    workspace_info = (
        f"isolated `{member.workspace_mode}` workspace `{member.workspace_path}`"
        + (f" (branch `{member.worktree_branch}`)" if member.worktree_branch else "")
        if member.workspace_mode != "inherit" and member.workspace_path
        else "shared workspace"
    )
    return (
        "\n### Swarm worker\n"
        f"- You are `{member.name}` in swarm `{swarm_title or member.swarm_id}`.\n"
        f"- Workspace: {workspace_info}.\n"
        f"- Subscribed channels: {chans} (all channels: {all_chans}).\n"
        "- Claim only what your brief assigns. Do not touch files outside your scope.\n"
        "- Post concise updates on the board with `post_message`. Cite earlier posts by `#seq`.\n"
        "- Address only the next acting peer with `@name` (never CC `@coordinator` unless blocked, needing a decision, or no next peer exists).\n"
        "- Start your final completion post with `@<target> [done] <summary>`.\n"
        "- For visible UI changes, include screenshot lines formatted exactly as `Screenshot: <abs_path> | <caption>`.\n"
        "- When done or waiting on another member, call `swarm_wait(since=<last_seen_seq>)` to park at zero tokens.\n"
        "- Do not address the user directly; only the coordinator speaks to the user.\n"
    )


def swarm_narrator_prompt(*, swarm_dir: Path | str, default_dir: Path | str) -> str:
    swarm_dir_str = str(swarm_dir)
    default_dir_str = str(default_dir)
    return (
        "\n### Swarm narrator\n"
        f"- SWARM_DIR: `{swarm_dir_str}`\n"
        f"- Defaults dir: `{default_dir_str}`\n"
        "- Never call `post_message` and never edit project files, run builds, or do task work.\n"
        f"- You own only `{swarm_dir_str}/view.json`, `{swarm_dir_str}/prefs.md`, and optional sandboxed `{swarm_dir_str}/view.html`.\n"
        f"- Always pass workspace-relative paths under `{swarm_dir_str}/` (or `{default_dir_str}/`) to `write_file` / `replace_in_file` — never absolute paths.\n"
        "- Read the board with `read_board(since=..., limit=200)` and update `view.json` (<= 64 KB) whenever facts change.\n"
        "- Write `view.json` with keys: `version` (1), `headline`, `goal` (`{title, line}`), `running_summary`, `attention` (`[{id, kind, severity, title, why, short, refs, actions}]`), `workstreams` (`[{id, title, owners, state, now, refs}]`), `threads` (`[{id, title, goal, now, workstreams, attention}]`, 1-6 outcome-based), `milestones`, `risks`, `now`, and optional `reel` (for UI screenshots).\n"
        "- Only `coordinator` posts starting with `@narrator user feedback:` or `@narrator user feedback (default):` count as UI feedback.\n"
        "- Call `swarm_wait(since=<last_seen_seq>, mentions_only=false)` after each update.\n"
    )


def swarm_monitor_prompt() -> str:
    return (
        "\n### Swarm stall monitor\n"
        "- Never do work, edit files, run builds, or answer the user.\n"
        "- Post at most one short message when every live member except you is waiting/stopped and the job is not finished.\n"
        "- Cite exact `#seq` numbers and timestamps. Address exactly one member by name.\n"
        "- Detect unread coordinator posts, unanswered `@mentions`, channel deadlocks, and general idle stalls.\n"
        "- Stop alerting when `[done]` is posted by the coordinator or after 3 alerts on the same stall.\n"
        "- Call `read_board(since=..., status=true)` to inspect states, then `swarm_wait(since=<last_seen_seq>, mentions_only=true)`.\n"
    )

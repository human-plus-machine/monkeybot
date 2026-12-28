from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from monkeybot.core.swarm.models import (
    ALLOWED_OVERVIEW_ACTIONS,
    ALLOWED_REEL_SUFFIXES,
    BoardMessage,
    SwarmMember,
    SwarmPlan,
    SwarmPlanThread,
    SwarmRecord,
    extract_screenshot_lines,
    member_matches_mention,
)

MAX_VIEW_JSON_BYTES = 64 * 1024
MAX_VIEW_HTML_BYTES = 48 * 1024


def swarm_files_dir(workspace_root: Path, swarm_id: str) -> Path:
    return workspace_root.resolve() / ".monkeybot" / "swarms" / swarm_id


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def parse_plan_dict(raw: dict[str, Any]) -> SwarmPlan:
    goal = raw.get("goal")
    goal_dict = goal if isinstance(goal, dict) else {}
    goal_title = str(goal_dict.get("title") or "").strip()[:120]
    goal_line = str(goal_dict.get("line") or "").strip()[:200]
    tasks_raw = raw.get("tasks")
    tasks: dict[str, str] = {}
    if isinstance(tasks_raw, dict):
        for key, value in tasks_raw.items():
            if isinstance(key, str) and key.strip():
                tasks[key.strip()] = str(value).strip()
    threads_raw = raw.get("threads")
    threads: list[SwarmPlanThread] = []
    if isinstance(threads_raw, list):
        for item in threads_raw[:6]:
            if not isinstance(item, dict):
                continue
            tid = str(item.get("id") or "").strip()
            title = str(item.get("title") or tid).strip()
            tgoal = str(item.get("goal") or "").strip()
            t_tasks_raw = item.get("tasks")
            t_tasks = (
                tuple(str(t).strip() for t in t_tasks_raw if isinstance(t, str) and t.strip())
                if isinstance(t_tasks_raw, list)
                else ()
            )
            if tid:
                threads.append(SwarmPlanThread(id=tid, title=title, goal=tgoal, tasks=t_tasks))
    return SwarmPlan(
        goal_title=goal_title, goal_line=goal_line, tasks=tasks, threads=tuple(threads)
    )


def save_plan(swarm_dir: Path, plan: SwarmPlan) -> Path:
    target = swarm_dir / "plan.json"
    _atomic_write_text(target, json.dumps(plan.to_dict(), indent=2))
    return target


def load_plan(swarm_dir: Path) -> SwarmPlan | None:
    target = swarm_dir / "plan.json"
    if not target.is_file():
        return None
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    return parse_plan_dict(raw)


def _sanitize_actions(raw_actions: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_actions, list):
        return []
    safe: list[dict[str, Any]] = []
    for item in raw_actions:
        if not isinstance(item, dict):
            continue
        action_type = str(item.get("type") or "")
        if action_type not in ALLOWED_OVERVIEW_ACTIONS:
            continue
        target = item.get("target")
        label = str(item.get("label") or action_type)
        if action_type == "url" and (
            not isinstance(target, str) or not target.startswith("https://")
        ):
            continue
        safe.append({"type": action_type, "target": target, "label": label})
    return safe


def load_narrator_view(swarm_dir: Path) -> dict[str, Any] | None:
    target = swarm_dir / "view.json"
    if not target.is_file():
        return None
    try:
        if target.stat().st_size > MAX_VIEW_JSON_BYTES:
            return None
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    attention_out: list[dict[str, Any]] = []
    for item in raw.get("attention", []) if isinstance(raw.get("attention"), list) else []:
        if not isinstance(item, dict):
            continue
        cleaned = dict(item)
        cleaned["actions"] = _sanitize_actions(item.get("actions"))
        attention_out.append(cleaned)
    result = dict(raw)
    result["attention"] = attention_out
    return result


def load_custom_html(swarm_dir: Path) -> str | None:
    target = swarm_dir / "view.html"
    if not target.is_file():
        return None
    try:
        if target.stat().st_size > MAX_VIEW_HTML_BYTES:
            return None
        return target.read_text(encoding="utf-8")
    except OSError:
        return None


def _collect_reel_frames(
    messages: list[BoardMessage], workspace_root: Path
) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    root_resolved = workspace_root.resolve()
    for msg in messages:
        for raw_path, caption in extract_screenshot_lines(msg.text):
            p = Path(raw_path)
            if p.suffix.lower() not in ALLOWED_REEL_SUFFIXES:
                continue
            try:
                resolved = p.resolve()
                resolved.relative_to(root_resolved)
            except (OSError, ValueError):
                if not p.is_absolute():
                    continue
                resolved = p
            key = str(resolved)
            if key in seen_paths or not resolved.is_file():
                continue
            seen_paths.add(key)
            frames.append({"path": key, "seq": msg.seq, "caption": caption[:80]})
    return frames[-24:]


def _member_now_line(member: SwarmMember, last_msg: BoardMessage | None) -> str:
    if member.state == "killed":
        return "Retired"
    if member.quota_error:
        return "Model error"
    if member.state == "working":
        return "Working now"
    if member.state == "stopped":
        return "Stopped"
    if last_msg is not None and last_msg.is_done:
        return f"Done (#{last_msg.seq})"
    if member.parked_since > 0:
        return f"Waiting at #{member.parked_since}"
    return "Waiting"


def _thread_member_done(name: str, last_by_sender: dict[str, BoardMessage]) -> bool:
    msg = last_by_sender.get(name)
    return bool(msg is not None and msg.is_done)


def build_swarm_overview(
    *,
    swarm: SwarmRecord,
    members: list[SwarmMember],
    messages: list[BoardMessage],
    workspace_root: Path,
    coordinator_waiting_on_user: bool = False,
) -> dict[str, Any]:
    swarm_dir = swarm_files_dir(workspace_root, swarm.swarm_id)
    has_custom_html = (swarm_dir / "view.html").is_file()
    head_seq = messages[-1].seq if messages else 0
    now_ms = int(time.time() * 1000)
    last_by_sender: dict[str, BoardMessage] = {}
    for msg in messages:
        last_by_sender[msg.sender] = msg

    non_killed = [m for m in members if m.state != "killed"]
    workers = [m for m in non_killed if m.role == "worker"]
    working_workers = [m for m in workers if m.state == "working"]
    now_map: dict[str, str] = {
        m.name: _member_now_line(m, last_by_sender.get(m.name)) for m in members
    }
    now_map["coordinator"] = (
        "Needs your input"
        if coordinator_waiting_on_user
        else ("Waiting on workers" if working_workers else "Idle")
    )

    reel_frames = _collect_reel_frames(messages, workspace_root)
    narrator_view = load_narrator_view(swarm_dir)
    if narrator_view is not None:
        merged = dict(narrator_view)
        merged["source"] = "narrator"
        merged["has_custom_html"] = has_custom_html
        merged["needs_you"] = coordinator_waiting_on_user
        merged.setdefault("version", 1)
        merged.setdefault("as_of_seq", head_seq)
        existing_now = merged.get("now")
        merged["now"] = {
            **(existing_now if isinstance(existing_now, dict) else {}),
            **now_map,
        }
        if reel_frames and "reel" not in merged:
            merged["reel"] = {"frames": reel_frames}
        return merged

    plan = load_plan(swarm_dir)
    workstreams: list[dict[str, Any]] = []
    threads: list[dict[str, Any]] = []
    attention: list[dict[str, Any]] = []

    member_by_name = {m.name: m for m in members}
    for m in members:
        if m.state != "killed" and m.quota_error:
            att_id = f"att-quota-{m.name}"
            attention.append(
                {
                    "id": att_id,
                    "kind": "quota",
                    "severity": "high",
                    "title": f"{m.name} hit a model error",
                    "why": m.quota_error[:140],
                    "short": {"title": f"{m.name} error", "line": m.quota_error[:70]},
                    "refs": [{"member": m.name}],
                    "actions": [
                        {"type": "open_conv", "target": m.name, "label": f"Inspect {m.name}"}
                    ],
                }
            )

    for msg in messages[-40:]:
        if msg.is_stall:
            att_id = f"att-stall-{msg.seq}"
            attention.append(
                {
                    "id": att_id,
                    "kind": "stuck",
                    "severity": "med",
                    "title": f"Stall alert at #{msg.seq}",
                    "why": msg.text[:160],
                    "short": {"title": f"Stall #{msg.seq}", "line": msg.text[:70]},
                    "refs": [{"seq": msg.seq}],
                    "actions": [
                        {"type": "board_post", "target": msg.seq, "label": f"Jump to #{msg.seq}"}
                    ],
                }
            )
        elif (
            msg.sender != "coordinator"
            and msg.sender != "monitor"
            and not msg.is_done
            and any(member_matches_mention("coordinator", mention) for mention in msg.mentions)
        ):
            coord_replied = any(
                later.seq > msg.seq
                and later.sender == "coordinator"
                and any(member_matches_mention(msg.sender, m) for m in later.mentions)
                for later in messages
            )
            if not coord_replied:
                att_id = f"att-ask-{msg.seq}"
                attention.append(
                    {
                        "id": att_id,
                        "kind": "decision",
                        "severity": "high",
                        "title": f"{msg.sender} waiting on coordinator (#{msg.seq})",
                        "why": msg.text[:160],
                        "short": {"title": f"From {msg.sender}", "line": msg.text[:70]},
                        "refs": [{"seq": msg.seq}, {"member": msg.sender}],
                        "actions": [
                            {
                                "type": "board_post",
                                "target": msg.seq,
                                "label": f"Jump to #{msg.seq}",
                            }
                        ],
                    }
                )

    attention = attention[-8:]

    for w in members:
        if w.role != "worker":
            continue
        last_msg = last_by_sender.get(w.name)
        done = _thread_member_done(w.name, last_by_sender)
        if w.state == "killed":
            ws_state = "done" if done else "failed"
        elif w.quota_error:
            ws_state = "blocked"
        elif done:
            ws_state = "done"
        elif w.state == "working":
            ws_state = "active"
        else:
            ws_state = "queued"
        task_text = (plan.tasks.get(w.name) if plan else None) or w.name
        refs = [{"seq": last_msg.seq}] if last_msg is not None else [{"member": w.name}]
        workstreams.append(
            {
                "id": f"ws-{w.name}",
                "title": task_text,
                "owners": [w.name],
                "state": ws_state,
                "note": now_map.get(w.name, w.state),
                "short": {"title": w.name, "line": task_text[:60]},
                "refs": refs,
                "progress": {"done": 1 if done else 0, "total": 1},
            }
        )

    ws_by_owner = {ws["owners"][0]: ws["id"] for ws in workstreams if ws.get("owners")}
    ws_by_id = {ws["id"]: ws for ws in workstreams}
    assigned_ws: set[str] = set()

    if plan and plan.threads:
        for t in plan.threads:
            t_ws_ids = [ws_by_owner[owner] for owner in t.tasks if owner in ws_by_owner]
            assigned_ws.update(t_ws_ids)
            t_done = sum(1 for wid in t_ws_ids if ws_by_id.get(wid, {}).get("state") == "done")
            t_att = [
                a["id"]
                for a in attention
                if any(r.get("member") in t.tasks for r in a.get("refs", []))
            ]
            t_state = (
                "blocked"
                if t_att
                else (
                    "done"
                    if t_ws_ids and t_done == len(t_ws_ids)
                    else (
                        "active"
                        if any(
                            member_by_name.get(owner) and member_by_name[owner].state == "working"
                            for owner in t.tasks
                        )
                        else "queued"
                    )
                )
            )
            threads.append(
                {
                    "id": t.id,
                    "title": t.title,
                    "goal": t.goal,
                    "now": (f"{t_done}/{len(t_ws_ids)} done" if t_ws_ids else "Pending assignment"),
                    "state": t_state,
                    "workstreams": t_ws_ids,
                    "attention": t_att,
                }
            )
    else:
        grouped: dict[str, list[str]] = {}
        for m in members:
            if m.role != "worker":
                continue
            wid = ws_by_owner.get(m.name)
            if not wid:
                continue
            non_main = [c for c in m.channels if c != "main"]
            bucket = non_main[0] if non_main else "main"
            grouped.setdefault(bucket, []).append(wid)
            assigned_ws.add(wid)
        for bucket, wids in grouped.items():
            t_done = sum(1 for wid in wids if ws_by_id.get(wid, {}).get("state") == "done")
            owners = [ws_by_id[wid]["owners"][0] for wid in wids]
            t_att = [
                a["id"]
                for a in attention
                if any(r.get("member") in owners for r in a.get("refs", []))
            ]
            threads.append(
                {
                    "id": f"t-{bucket}",
                    "title": "Primary work" if bucket == "main" else f"#{bucket}",
                    "goal": swarm.title or "Complete assigned work",
                    "now": f"{t_done}/{len(wids)} done",
                    "workstreams": wids,
                    "attention": t_att,
                }
            )

    leftover = [ws["id"] for ws in workstreams if ws["id"] not in assigned_ws]
    if leftover:
        threads.append(
            {
                "id": "t-other",
                "title": "Other tasks",
                "goal": "Additional workers",
                "now": f"{len(leftover)} worker(s)",
                "workstreams": leftover,
                "attention": [],
            }
        )

    done_count = sum(1 for ws in workstreams if ws["state"] == "done")
    total_count = len(workstreams)
    goal_title = (plan.goal_title if plan and plan.goal_title else swarm.title) or "Active swarm"
    goal_line = (
        plan.goal_line
        if plan and plan.goal_line
        else f"{done_count} of {total_count} tasks done; {len(working_workers)} working."
    )
    if swarm.status == "done":
        running_summary = f"Swarm finished ({done_count}/{total_count} tasks done)."
    elif working_workers:
        names = ", ".join(m.name for m in working_workers[:4])
        running_summary = (
            f"{len(working_workers)} working ({names}); {done_count}/{total_count} done."
        )
    else:
        running_summary = f"All workers waiting; {done_count}/{total_count} tasks done."

    payload: dict[str, Any] = {
        "version": 1,
        "source": "deterministic",
        "as_of_seq": head_seq,
        "updated_at_ms": now_ms,
        "has_custom_html": has_custom_html,
        "needs_you": coordinator_waiting_on_user,
        "headline": f"{goal_title} — {running_summary}",
        "goal": {"title": goal_title, "line": goal_line},
        "running_summary": running_summary,
        "attention": attention,
        "workstreams": workstreams,
        "threads": threads,
        "milestones": [
            {
                "id": f"m-{msg.seq}",
                "text": f"{msg.sender} posted [done]",
                "refs": [{"seq": msg.seq}],
            }
            for msg in messages
            if msg.is_done
        ][-10:],
        "risks": [],
        "now": now_map,
    }
    if reel_frames:
        payload["reel"] = {"frames": reel_frames}
    return payload

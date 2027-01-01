from __future__ import annotations

_TOOL_KIND: dict[str, str] = {
    "run_command": "Shell",
    "await_command": "Shell",
    "kill_command": "Shell",
    "await_task": "Subagent",
    "kill_task": "Subagent",
    "execute": "Shell",
    "shell": "Shell",
    "bash": "Shell",
    "read_file": "Read",
    "read": "Read",
    "write_file": "Write",
    "write": "Write",
    "edit_file": "Edit",
    "apply_patch": "Edit",
    "str_replace": "Edit",
    "grep": "Search",
    "web_search": "Search",
    "glob": "Glob",
    "list_dir": "List",
    "list_directory": "List",
    "task": "Task",
}


def tool_kind_label(tool: str) -> str:
    key = tool.strip().lower().replace("-", "_")
    kind = _TOOL_KIND.get(key)
    if kind is not None:
        return kind
    cleaned = tool.strip().replace("_", " ").replace("-", " ")
    return cleaned.title() if cleaned else "Tool"

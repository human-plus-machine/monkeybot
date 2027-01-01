from __future__ import annotations

SUBAGENT_THREAD_ID_PREFIX = "subagent:"

BRANCH_THREAD_ID_PREFIX = "branch:"

SWARM_WORKER_THREAD_ID_PREFIX = "swarm:"

_RESERVED_THREAD_PREFIXES: tuple[tuple[str, str], ...] = (
    (SUBAGENT_THREAD_ID_PREFIX, "subagent transcripts"),
    (BRANCH_THREAD_ID_PREFIX, "conversation branches"),
    (SWARM_WORKER_THREAD_ID_PREFIX, "swarm worker sessions"),
)


def is_hidden_thread_id(thread_id: str) -> bool:
    return any(thread_id.startswith(prefix) for prefix, _ in _RESERVED_THREAD_PREFIXES)


def reserved_thread_id_error(thread_id: str) -> str | None:
    for prefix, used_for in _RESERVED_THREAD_PREFIXES:
        if thread_id.startswith(prefix):
            return (
                f"session_id may not start with the reserved prefix "
                f"{prefix!r} (used internally for {used_for}) — a session with "
                "this id would be silently excluded from list_threads/--continue."
            )
    return None

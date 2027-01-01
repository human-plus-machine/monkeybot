from __future__ import annotations

CURRENT_DATE_HEADING = "\n\n## Current date\n"
MEMORY_INDEX_HEADING = (
    "\n\n## Memory wake-up\n"
    "Past sessions live in the palace; prefer `memory_search` to recall "
    "(`mempalace search` via `run_command` is the same search). "
    "Do not read_file palace paths.\n"
)
MEMORY_NUDGE_HEADING = "\n\n## Memory\n"
SKILLS_HEADING = "\n\n## Skills\n"
TODO_LIST_HEADING = "\n\n## Todo list\n"
BACKGROUND_TASKS_HEADING = "\n\n## Background subagents\n"
BACKGROUND_COMMANDS_HEADING = "\n\n## Background commands\n"
INVOKED_SKILL_HEADING = "\n\n## Invoked skill\n"
CURRENT_REQUEST_HEADING = "\n\n## Current request\n"
RUNTIME_NOTES_HEADING = "\n\n## Runtime notes\n"
VERIFIER_HEADING = "\n\n## Verifier\n"
SYSTEM_CONTEXT_UPDATE_HEADING = "\n\n## System context update\n"

PROJECT_INSTRUCTIONS_HEADING = "\n\n## Project instructions\n"
REPO_OVERVIEW_HEADING = "\n\n## Repo overview\n"

VOLATILE_SECTION_HEADINGS = (
    CURRENT_DATE_HEADING,
    MEMORY_INDEX_HEADING,
    MEMORY_NUDGE_HEADING,
    SKILLS_HEADING,
    TODO_LIST_HEADING,
    BACKGROUND_TASKS_HEADING,
    BACKGROUND_COMMANDS_HEADING,
    INVOKED_SKILL_HEADING,
    CURRENT_REQUEST_HEADING,
    RUNTIME_NOTES_HEADING,
    VERIFIER_HEADING,
    SYSTEM_CONTEXT_UPDATE_HEADING,
)


def heading_marker(heading: str) -> str:
    return heading[: heading.index("\n", 2) + 1]


def is_system_context_update(text: str) -> bool:
    title = heading_marker(SYSTEM_CONTEXT_UPDATE_HEADING).strip()
    return text.lstrip("\n").startswith(title)


VOLATILE_SECTION_MARKERS = tuple(heading_marker(h) for h in VOLATILE_SECTION_HEADINGS)

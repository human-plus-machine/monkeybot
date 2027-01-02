from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import replace

from monkeybot.core.context import (
    GOAL_TOOL_DEFS,
    GOAL_TOOL_NAMES,
    ActiveToolSet,
    SkillRef,
    TurnContext,
)
from monkeybot.core.persistence.scheduled_loops import GOAL_CONTINUATION_PREFIX

SWARM_WAKE_PREFIX = "⟦swarm-wake⟧"
_SLASH_TOKEN = re.compile(r"(?:^|\s)/([^\s]+)")


def is_swarm_invoked(user_text: str) -> bool:
    if user_text.startswith(SWARM_WAKE_PREFIX):
        return True
    return any(match.group(1).lower() == "swarm" for match in _SLASH_TOKEN.finditer(user_text))


def resolve_invoked_skill(text: str, skills: Sequence[SkillRef]) -> SkillRef | None:
    by_name = {skill.name.lower(): skill for skill in skills}
    for match in _SLASH_TOKEN.finditer(text):
        skill = by_name.get(match.group(1).lower())
        if skill is not None:
            return skill
    return None


def apply_invoked_skill(ctx: TurnContext, user_text: str) -> TurnContext:
    skill = resolve_invoked_skill(user_text, ctx.skills)
    tools = _with_goal_tools(ctx, skill=skill, user_text=user_text)
    if skill is None and tools is ctx.tools:
        return ctx
    return replace(ctx, invoked_skill=skill, tools=tools)


def _with_goal_tools(
    ctx: TurnContext,
    *,
    skill: SkillRef | None,
    user_text: str,
) -> ActiveToolSet:
    if not ctx.scheduled_loops_available:
        return ctx.tools
    if skill is not None and skill.name.lower() == "goal":
        wanted = GOAL_TOOL_NAMES
    elif user_text.startswith(GOAL_CONTINUATION_PREFIX):
        wanted = frozenset({"update_goal"})
    else:
        return ctx.tools
    missing = wanted - {tool.name for tool in ctx.tools}
    if not missing:
        return ctx.tools
    return ActiveToolSet([*ctx.tools, *(tool for tool in GOAL_TOOL_DEFS if tool.name in missing)])

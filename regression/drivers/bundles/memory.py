from __future__ import annotations

import json
import os
from typing import Any

from monkeybot.core.context import TurnContext
from monkeybot.core.hooks import HookManager
from monkeybot.core.memory.ids import conversation_wing
from monkeybot.core.memory.ingest import workspace_id_from_env
from monkeybot.core.memory.palace import CONVERSATION_ROOM
from monkeybot.core.memory.subsystem import MemoryConfigurationError, MemorySubsystem
from regression.drivers.bundles.protocol import Bundle, RunCtx
from regression.drivers.support.executor import _ObservedExecutor
from testkit.palace import InMemoryPalace

_SHARED_SCHEMES = ("postgresql://", "postgres://", "firestore://")


class _SharedOutbox:
    shares_outbox = True

    def outbox(self) -> Any:
        raise RuntimeError("shared outbox stub is not a live database")


def _shared_db_url(ctx: RunCtx) -> str | None:
    raw = ctx.env.get("DB_URL", "").strip()
    if not raw:
        paths = ctx.merged.get("paths")
        if isinstance(paths, dict) and isinstance(paths.get("db_url"), str):
            raw = paths["db_url"].strip()
    lowered = raw.lower()
    if any(lowered.startswith(scheme) for scheme in _SHARED_SCHEMES):
        return raw
    return None


def _make_palace_search(memory: Any) -> Any:
    async def _search(argv: list[str], ctx: TurnContext) -> tuple[str | None, str | None] | None:
        query = " ".join(str(part) for part in argv[2:]).strip().lower()
        wing = conversation_wing(workspace_id_from_env())
        drawers = await memory.recall(
            wing=wing,
            room=CONVERSATION_ROOM,
            thread_id=ctx.thread_id,
        )
        if query:
            drawers = [drawer for drawer in drawers if query in drawer.content.lower()]
        stdout = "\n".join(drawer.content for drawer in drawers)
        payload = json.dumps(
            {"ok": True, "stdout": stdout, "stderr": "", "exit_code": 0},
            separators=(",", ":"),
        )
        return (payload, None)

    return _search


class _MemoryBundle(Bundle):
    order = 41
    hooks = ()

    async def prepare(self, ctx: RunCtx) -> None:
        await _reject_shared_ephemeral(ctx)
        if ctx.boot_error is not None:
            return
        memory = ctx.hook_memory
        executor = ctx.executor
        palace = getattr(memory, "_palace", None)
        if memory is None or not isinstance(palace, InMemoryPalace):
            return
        search_fn = _make_palace_search(memory)
        ctx.palace_search = search_fn
        inner = executor._inner if isinstance(executor, _ObservedExecutor) else executor
        setter = getattr(inner, "set_palace_search", None)
        if callable(setter):
            setter(search_fn)

    def register(self, manager: HookManager, ctx: RunCtx) -> None:
        del manager, ctx
        return None

    async def after_turn(self, ctx: RunCtx) -> None:
        memory = ctx.hook_memory
        if memory is None or ctx.boot_error is not None:
            return
        try:
            await memory.drain_writer(timeout_s=5.0)
        except Exception:
            ctx.outbox_count = 0
            return
        ctx.outbox_count = await memory.total_outbox_count()

    async def close(self, ctx: RunCtx) -> None:
        del ctx


async def _reject_shared_ephemeral(ctx: RunCtx) -> None:
    url = _shared_db_url(ctx)
    if url is None or ctx.hook_memory is None:
        return
    await ctx.hook_memory.close()
    palace = InMemoryPalace(ctx.workdir / "shared-palace", agent_name="loop-scenario")
    memory = MemorySubsystem(
        memory_uri=f"local://{palace.palace_path}",
        db_url=url,
        agent_id="loop-scenario",
        agent_name="loop-scenario",
        palace=palace,
        storage=_SharedOutbox(),
        writer_enabled=True,
    )
    ctx.hook_memory = memory
    held = os.environ.pop("MONKEYBOT_MEMORY_ALLOW_EPHEMERAL", None)
    try:
        await memory.ensure_ready()
    except MemoryConfigurationError as exc:
        ctx.boot_error = f"MemoryConfigurationError: {exc}"
    finally:
        if held is not None:
            os.environ["MONKEYBOT_MEMORY_ALLOW_EPHEMERAL"] = held


BUNDLE = _MemoryBundle()

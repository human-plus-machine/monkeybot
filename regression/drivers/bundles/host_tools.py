from __future__ import annotations

import os
from pathlib import Path

from monkeybot.computer import (
    build_computer_tools,
    should_enable_computer_tools,
)
from monkeybot.computer.permissions import (
    build_computer_permission_inspector,
    build_persist_hook,
)
from monkeybot.core.attachments.store import FilesystemAttachmentStore
from monkeybot.core.attachments.tools import load_file_tool_def
from monkeybot.core.config.snapshot import env_value
from monkeybot.web_search import WebSearchTool, build_backend
from regression.drivers.bundles.protocol import Bundle, RunCtx
from testkit.web_search import FakeWebSearchBackend

_HUGE_TRASH_ITEMS = 10_001


def _web_search_tool(ctx: RunCtx) -> WebSearchTool | None:
    name = ctx.env.get("WEB_SEARCH_BACKEND", "").strip().lower()
    if not name or name == "none":
        return None
    if name == "fake":
        return WebSearchTool(FakeWebSearchBackend(), cfg=ctx.cfg)
    backend = build_backend(ctx.cfg)
    if backend is None:
        return None
    return WebSearchTool(backend, cfg=ctx.cfg)


def _plant_huge_trash_tree(workdir: Path, workspace: Path) -> Path:
    home_root = workdir / "computer-home"
    tree = home_root / "Downloads" / "huge"
    tree.mkdir(parents=True, exist_ok=True)
    for index in range(_HUGE_TRASH_ITEMS):
        fd = os.open(tree / f"{index}.txt", os.O_CREAT | os.O_WRONLY, 0o644)
        os.close(fd)
    link = workspace / "huge"
    if link.is_symlink() or link.exists():
        link.unlink()
    link.symlink_to(tree, target_is_directory=True)
    return home_root


class _HostToolsBundle(Bundle):
    order = 35

    async def prepare(self, ctx: RunCtx) -> None:
        if ctx.scenario.executor != "real" or ctx.workspace is None:
            return
        if env_value(ctx.cfg, "ATTACHMENTS_ENABLED", "true").strip().lower() not in {
            "0",
            "false",
            "no",
            "off",
            "",
        }:
            ctx.attachment_store = FilesystemAttachmentStore(ctx.workspace)
            ctx.extra_tool_defs.append(load_file_tool_def())
        search = _web_search_tool(ctx)
        if search is not None:
            ctx.host_tools.append(search)
            ctx.extra_tool_defs.append(search.tool_def)
        home_root: Path | None = None
        if ctx.scenario.case == "T2-COMP-06":
            home_root = _plant_huge_trash_tree(ctx.workdir, ctx.workspace)
        if should_enable_computer_tools(ctx.cfg):
            tools = build_computer_tools(home_root=home_root)
            ctx.host_tools.extend(tools)
            ctx.extra_tool_defs.extend(tool.tool_def for tool in tools)
            approvals = ctx.workdir / "computer-approvals.json"
            permissions = ctx.workdir / "computer-permissions.yaml"
            ctx.computer_inspector = build_computer_permission_inspector(
                permissions, approvals, home_root=home_root
            )
            ctx.approvals_persist = build_persist_hook(approvals)


BUNDLE = _HostToolsBundle()

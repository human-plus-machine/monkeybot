"""Inspector enforcing ``writable_paths`` globs when a scoped mode permits narrow file writes."""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath

from monkeybot.core.context import TurnContext
from monkeybot.core.path_safety import path_contained_under
from monkeybot.core.tools.inspector import Decision, InspectorToolCall
from monkeybot.core.tools.scope import matches_writable_path

_WRITABLE_PATH_TOOLS = frozenset({"write_file", "replace_in_file", "apply_patch"})
_FILE_PATH_ARGS = ("path", "file_path", "file")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def _extract_write_targets(call: InspectorToolCall) -> list[str]:
    if call.name in {"write_file", "replace_in_file"}:
        for key in _FILE_PATH_ARGS:
            raw = call.args.get(key)
            if isinstance(raw, str) and raw.strip():
                return [raw.strip()]
        return []
    if call.name == "apply_patch":
        text = call.args.get("patch_text")
        if text is None:
            text = call.args.get("patch") or call.args.get("text") or ""
        if not isinstance(text, str) or not text.strip():
            return []
        from monkeybot.core.tools.patch import PatchError, parse_patch

        try:
            hunks = parse_patch(text)
        except PatchError:
            return []
        targets: list[str] = []
        for hunk in hunks:
            targets.append(hunk.path)
            move = getattr(hunk, "move_path", None)
            if isinstance(move, str) and move.strip():
                targets.append(move.strip())
        return targets
    return []


class WritablePathsInspector:
    """Restricts write targets to ``ctx.tool_scope.writable_paths`` when non-empty."""

    async def check(self, call: InspectorToolCall, ctx: TurnContext) -> Decision:
        patterns = ctx.tool_scope.writable_paths
        if not patterns:
            return Decision(kind="allow")
        if call.name not in _WRITABLE_PATH_TOOLS:
            return Decision(kind="allow")

        deny_prefix = f"Write denied in this mode; allowed writable_paths: {', '.join(patterns)}."
        if ctx.workspace_root is None:
            return Decision(
                kind="deny",
                message=f"{deny_prefix} Workspace root is not configured.",
                error_code="writable_path_denied",
            )

        targets = _extract_write_targets(call)
        if not targets:
            return Decision(
                kind="deny",
                message=f"{deny_prefix} Target path is missing or unparseable.",
                error_code="writable_path_denied",
            )

        ws_root = ctx.workspace_root.resolve()
        for raw in targets:
            norm = raw.replace("\\", "/")
            while norm.startswith("./"):
                norm = norm[2:]
            if (
                not norm
                or norm.startswith("/")
                or norm.startswith("~")
                or _WINDOWS_DRIVE_RE.match(norm)
                or Path(raw).is_absolute()
                or ".." in PurePosixPath(norm).parts
            ):
                return Decision(
                    kind="deny",
                    message=f"Path {raw!r} is outside allowed writable_paths. {deny_prefix}",
                    error_code="writable_path_denied",
                )

            candidate = ws_root / norm
            if path_contained_under(ws_root, candidate) is None:
                return Decision(
                    kind="deny",
                    message=f"Path {raw!r} escapes workspace_root. {deny_prefix}",
                    error_code="writable_path_denied",
                )

            resolved_rel = candidate.resolve().relative_to(ws_root).as_posix()
            if not (
                matches_writable_path(norm, patterns)
                and matches_writable_path(resolved_rel, patterns)
            ):
                return Decision(
                    kind="deny",
                    message=f"Path {raw!r} is outside allowed writable_paths. {deny_prefix}",
                    error_code="writable_path_denied",
                )

        return Decision(kind="allow")

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
from pathlib import Path

from monkeybot.core.swarm.models import WorkspaceMode, WorktreeUnsupportedError


def _is_inside(root: Path, candidate: Path) -> bool:
    try:
        candidate.resolve().relative_to(root.resolve())
        return candidate.resolve() != root.resolve()
    except ValueError:
        return False


_GIT_ENV_STRIP_KEYS = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    }
)


async def _run_git(cwd: Path, *args: str) -> tuple[int, str, str]:
    clean_env = {k: v for k, v in os.environ.items() if k not in _GIT_ENV_STRIP_KEYS}
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=str(cwd),
        env=clean_env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
    return (
        int(proc.returncode or 0),
        out.decode("utf-8", errors="replace").strip(),
        err.decode("utf-8", errors="replace").strip(),
    )


async def detect_repo_root(path: Path) -> Path | None:
    if not path.exists():
        return None
    code, stdout, _ = await _run_git(path, "rev-parse", "--show-toplevel")
    if code != 0 or not stdout:
        return None
    return Path(stdout).resolve()


class SwarmWorktreeManager:
    async def prepare_workspace(
        self,
        *,
        base_root: Path,
        swarm_id: str,
        member_name: str,
        mode: WorkspaceMode,
    ) -> tuple[Path, str | None]:
        resolved_base = base_root.resolve()
        if mode == "inherit":
            return resolved_base, None

        repo_root = await detect_repo_root(resolved_base)
        if repo_root is None:
            raise WorktreeUnsupportedError(
                f"Workspace mode {mode!r} requires a git repository; {resolved_base} is not one."
            )

        branch_name = f"swarm/{swarm_id[:8]}/{member_name}"
        if mode == "share":
            target = repo_root / ".monkeybot" / "swarm-worktrees" / swarm_id / member_name
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                await _run_git(repo_root, "worktree", "remove", "--force", str(target))
                if target.exists():
                    shutil.rmtree(target, ignore_errors=True)
            code, _, stderr = await _run_git(
                repo_root, "worktree", "add", "-B", branch_name, str(target), "HEAD"
            )
            if code != 0:
                raise WorktreeUnsupportedError(
                    f"Could not create git worktree for {member_name}: {stderr or 'git error'}"
                )
            return target.resolve(), branch_name

        if mode == "branch":
            target = repo_root / ".monkeybot" / "swarm-clones" / swarm_id / member_name
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                shutil.rmtree(target, ignore_errors=True)
            code, _, stderr = await _run_git(
                repo_root, "clone", "--local", str(repo_root), str(target)
            )
            if code != 0:
                raise WorktreeUnsupportedError(
                    f"Could not create local git clone for {member_name}: {stderr or 'git error'}"
                )
            code, _, stderr = await _run_git(target, "checkout", "-B", branch_name)
            if code != 0:
                shutil.rmtree(target, ignore_errors=True)
                raise WorktreeUnsupportedError(
                    f"Could not create branch {branch_name} in clone: {stderr or 'git error'}"
                )
            return target.resolve(), branch_name

        raise WorktreeUnsupportedError(f"Unsupported workspace mode: {mode!r}")

    async def _resolve_cleanup_repo_root(
        self,
        *,
        base_root: Path,
        mode: WorkspaceMode,
        target: Path,
    ) -> Path | None:
        folder = "swarm-worktrees" if mode == "share" else "swarm-clones"
        for parent in target.parents:
            if parent.name == folder and parent.parent.name == ".monkeybot":
                candidate = parent.parent.parent
                detected = await detect_repo_root(candidate)
                if detected is not None:
                    return detected
                break
        return await detect_repo_root(base_root.resolve())

    async def cleanup_workspace(
        self,
        *,
        base_root: Path,
        mode: WorkspaceMode,
        workspace_path: str | None,
        branch: str | None = None,
    ) -> bool:
        del branch
        if mode == "inherit" or not workspace_path:
            return False
        target = Path(workspace_path).resolve()
        repo_root = await self._resolve_cleanup_repo_root(
            base_root=base_root,
            mode=mode,
            target=target,
        )
        if repo_root is None:
            return False
        if mode == "share":
            container = repo_root / ".monkeybot" / "swarm-worktrees"
            if not _is_inside(container, target):
                return False
            await _run_git(repo_root, "worktree", "remove", "--force", str(target))
            if target.exists():
                shutil.rmtree(target, ignore_errors=True)
            await _run_git(repo_root, "worktree", "prune")
            self._prune_empty_parent(container, target)
            return True
        if mode == "branch":
            container = repo_root / ".monkeybot" / "swarm-clones"
            if not _is_inside(container, target):
                return False
            if target.exists():
                shutil.rmtree(target, ignore_errors=True)
            self._prune_empty_parent(container, target)
            return True
        return False

    @staticmethod
    def _prune_empty_parent(container: Path, target: Path) -> None:
        parent = target.parent
        if _is_inside(container, parent):
            with contextlib.suppress(OSError):
                parent.rmdir()

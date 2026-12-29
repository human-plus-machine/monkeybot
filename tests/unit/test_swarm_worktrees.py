from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from monkeybot.core.swarm.models import WorktreeUnsupportedError
from monkeybot.core.swarm.worktrees import SwarmWorktreeManager


async def _git(cwd: Path, *args: str) -> None:
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=str(cwd),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, err = await proc.communicate()
    assert proc.returncode == 0, err.decode("utf-8", errors="replace")


@pytest.mark.asyncio
async def test_worktrees_non_git_error_and_share_branch_roundtrip(tmp_path: Path) -> None:
    mgr = SwarmWorktreeManager()
    plain_dir = tmp_path / "plain"
    plain_dir.mkdir()

    inherited, branch = await mgr.prepare_workspace(
        base_root=plain_dir, swarm_id="sw_1", member_name="dev", mode="inherit"
    )
    assert inherited == plain_dir.resolve()
    assert branch is None

    with pytest.raises(WorktreeUnsupportedError):
        await mgr.prepare_workspace(
            base_root=plain_dir, swarm_id="sw_1", member_name="dev", mode="share"
        )

    repo = tmp_path / "repo"
    repo.mkdir()
    await _git(repo, "init")
    await _git(repo, "config", "user.email", "test@example.com")
    await _git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    await _git(repo, "add", "README.md")
    await _git(repo, "commit", "-m", "init")

    wt_path, wt_branch = await mgr.prepare_workspace(
        base_root=repo, swarm_id="sw_12345678", member_name="auth", mode="share"
    )
    assert wt_path.exists()
    assert wt_branch == "swarm/sw_12345/auth"
    assert (wt_path / "README.md").is_file()
    cleaned_wt = await mgr.cleanup_workspace(
        base_root=repo, mode="share", workspace_path=str(wt_path), branch=wt_branch
    )
    assert cleaned_wt is True
    assert not wt_path.exists()

    clone_path, clone_branch = await mgr.prepare_workspace(
        base_root=repo, swarm_id="sw_12345678", member_name="billing", mode="branch"
    )
    assert clone_path.exists()
    assert clone_branch == "swarm/sw_12345/billing"
    cleaned_clone = await mgr.cleanup_workspace(
        base_root=repo, mode="branch", workspace_path=str(clone_path), branch=clone_branch
    )
    assert cleaned_clone is True
    assert not clone_path.exists()

    outside = tmp_path / "outside"
    outside.mkdir()
    assert (
        await mgr.cleanup_workspace(base_root=repo, mode="branch", workspace_path=str(outside))
        is False
    )
    assert outside.exists()


@pytest.mark.asyncio
async def test_worktree_cleanup_across_different_repos(tmp_path: Path) -> None:
    mgr = SwarmWorktreeManager()
    base_repo = tmp_path / "base-repo"
    other_repo = tmp_path / "other-repo"
    for repo in (base_repo, other_repo):
        repo.mkdir()
        await _git(repo, "init")
        await _git(repo, "config", "user.email", "test@example.com")
        await _git(repo, "config", "user.name", "Test")
        (repo / "README.md").write_text("ok\n", encoding="utf-8")
        await _git(repo, "add", "README.md")
        await _git(repo, "commit", "-m", "init")

    wt_path, wt_branch = await mgr.prepare_workspace(
        base_root=other_repo, swarm_id="sw_cross123", member_name="coder", mode="share"
    )
    assert wt_path.exists()
    cleaned = await mgr.cleanup_workspace(
        base_root=base_repo,
        mode="share",
        workspace_path=str(wt_path),
        branch=wt_branch,
    )
    assert cleaned is True
    assert not wt_path.exists()

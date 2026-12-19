"""Tests for the ``computer_*`` CustomTool bodies.

``safety.run_argv`` is monkeypatched everywhere so no test ever invokes the
real ``open``/``pbcopy``/``pbpaste`` binaries (which would open real Finder
windows / touch the real clipboard). Filesystem tools (list/find/move/trash)
run against a real temp "home" directory instead — no OS-level side effects.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

import pytest

from monkeybot.computer import safety
from monkeybot.computer.tools import (
    ComputerClipboardReadTool,
    ComputerClipboardWriteTool,
    ComputerFindTool,
    ComputerListDirTool,
    ComputerMoveTool,
    ComputerOpenAppTool,
    ComputerOpenTool,
    ComputerOpenURLTool,
    ComputerTrashTool,
)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.delenv("MONKEYBOT_APP_HOME", raising=False)
    monkeypatch.delenv("MONKEYBOT_CONFIG", raising=False)
    monkeypatch.delenv("MONKEYBOT_WORKSPACE_ROOT", raising=False)
    return fake_home


@pytest.fixture(autouse=True)
def pretend_macos(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tool bodies hard-refuse on non-darwin; CI runs on Linux."""
    monkeypatch.setattr(sys, "platform", "darwin")


@pytest.fixture(autouse=True)
def no_real_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail loudly if a test forgets to stub ``run_argv`` and would hit real OS state."""

    def _boom(argv, **kwargs):
        raise AssertionError(f"real subprocess invoked in test: {argv!r}")

    monkeypatch.setattr(safety, "run_argv", _boom)


def _stub_run_argv(monkeypatch: pytest.MonkeyPatch, *, stdout: str = "", returncode: int = 0):
    calls: list[list[str]] = []

    def fake(argv, *, input_text=None, timeout=safety.DEFAULT_TIMEOUT_SEC):
        calls.append(argv)
        return safety.RunResult(stdout=stdout, stderr="", returncode=returncode)

    monkeypatch.setattr(safety, "run_argv", fake)
    return calls


class TestRequireMacos:
    @pytest.mark.asyncio
    async def test_refuses_on_non_macos(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(sys, "platform", "linux")
        result = json.loads(await ComputerClipboardReadTool().execute({}))
        assert result["ok"] is False
        assert result["error_kind"] == "policy"
        assert "macOS" in result["message"]


class TestComputerOpen:
    @pytest.mark.asyncio
    async def test_opens_existing_folder(self, home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        target = home / "Downloads"
        target.mkdir()
        calls = _stub_run_argv(monkeypatch)
        result = json.loads(await ComputerOpenTool().execute({"path": str(target)}))
        assert result["ok"] is True
        assert calls == [["/usr/bin/open", str(target.resolve())]]

    @pytest.mark.asyncio
    async def test_missing_path_is_validation_error(self, home: Path) -> None:
        result = json.loads(await ComputerOpenTool().execute({"path": str(home / "nope")}))
        assert result["ok"] is False
        assert result["error_kind"] == "validation"

    @pytest.mark.asyncio
    async def test_denied_path_is_policy_error_no_subprocess(self, home: Path) -> None:
        target = home / ".ssh"
        target.mkdir()
        result = json.loads(await ComputerOpenTool().execute({"path": str(target)}))
        assert result["ok"] is False
        assert result["error_kind"] == "policy"

    @pytest.mark.asyncio
    async def test_exec_suffix_is_policy_error_no_subprocess(self, home: Path) -> None:
        target = home / "installer.command"
        target.write_text("x")
        result = json.loads(await ComputerOpenTool().execute({"path": str(target)}))
        assert result["ok"] is False
        assert result["error_kind"] == "policy"


class TestComputerOpenURL:
    @pytest.mark.asyncio
    async def test_opens_https(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls = _stub_run_argv(monkeypatch)
        result = json.loads(await ComputerOpenURLTool().execute({"url": "https://example.com"}))
        assert result["ok"] is True
        assert calls == [["/usr/bin/open", "https://example.com"]]

    @pytest.mark.asyncio
    async def test_rejects_file_scheme(self) -> None:
        result = json.loads(await ComputerOpenURLTool().execute({"url": "file:///etc/passwd"}))
        assert result["ok"] is False
        assert result["error_kind"] == "policy"


class TestComputerOpenApp:
    @pytest.mark.asyncio
    async def test_launches_installed_app(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        apps = home / "Applications"
        apps.mkdir()
        (apps / "Notes.app").mkdir()
        calls = _stub_run_argv(monkeypatch)
        result = json.loads(await ComputerOpenAppTool().execute({"app": "Notes"}))
        assert result["ok"] is True
        assert calls == [["/usr/bin/open", "-a", str((apps / "Notes.app").resolve())]]

    @pytest.mark.asyncio
    async def test_refuses_terminal(self, home: Path) -> None:
        apps = home / "Applications"
        apps.mkdir()
        (apps / "Terminal.app").mkdir()
        result = json.loads(await ComputerOpenAppTool().execute({"app": "Terminal"}))
        assert result["ok"] is False
        assert result["error_kind"] == "policy"


class TestClipboard:
    @pytest.mark.asyncio
    async def test_read(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _stub_run_argv(monkeypatch, stdout="hello")
        result = json.loads(await ComputerClipboardReadTool().execute({}))
        assert result == {"ok": True, "text": "hello", "truncated": False}

    @pytest.mark.asyncio
    async def test_write(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[tuple[list[str], str | None]] = []

        def fake(argv, *, input_text=None, timeout=safety.DEFAULT_TIMEOUT_SEC):
            calls.append((argv, input_text))
            return safety.RunResult("", "", 0)

        monkeypatch.setattr(safety, "run_argv", fake)
        result = json.loads(await ComputerClipboardWriteTool().execute({"text": "abc"}))
        assert result["ok"] is True
        assert calls == [(["/usr/bin/pbcopy"], "abc")]

    @pytest.mark.asyncio
    async def test_write_requires_text(self) -> None:
        result = json.loads(await ComputerClipboardWriteTool().execute({}))
        assert result["ok"] is False
        assert result["error_kind"] == "validation"


class TestListDir:
    @pytest.mark.asyncio
    async def test_lists_entries_sorted_dirs_first(self, home: Path) -> None:
        target = home / "Downloads"
        target.mkdir()
        (target / "b.txt").write_text("x")
        (target / "a.txt").write_text("x")
        (target / "subdir").mkdir()
        result = json.loads(await ComputerListDirTool().execute({"path": str(target)}))
        assert result["ok"] is True
        names = [e["name"] for e in result["entries"]]
        assert names == ["subdir", "a.txt", "b.txt"]

    @pytest.mark.asyncio
    async def test_hides_dotfiles_by_default(self, home: Path) -> None:
        target = home / "Downloads"
        target.mkdir()
        (target / ".hidden").write_text("x")
        (target / "visible.txt").write_text("x")
        result = json.loads(await ComputerListDirTool().execute({"path": str(target)}))
        names = [e["name"] for e in result["entries"]]
        assert names == ["visible.txt"]

    @pytest.mark.asyncio
    async def test_filters_denied_entries(self, home: Path) -> None:
        target = home / "Downloads"
        target.mkdir()
        (target / "id_rsa").write_text("x")
        (target / "notes.txt").write_text("x")
        result = json.loads(await ComputerListDirTool().execute({"path": str(target)}))
        names = [e["name"] for e in result["entries"]]
        assert names == ["notes.txt"]

    @pytest.mark.asyncio
    async def test_rejects_denied_root_before_listing(self, home: Path) -> None:
        target = home / ".ssh"
        target.mkdir()
        (target / "id_rsa").write_text("x")
        result = json.loads(await ComputerListDirTool().execute({"path": str(target)}))
        assert result["ok"] is False
        assert result["error_kind"] == "policy"


class TestFind:
    @pytest.mark.asyncio
    async def test_finds_by_substring(self, home: Path) -> None:
        root = home / "Downloads"
        (root / "sub").mkdir(parents=True)
        (root / "report-final.pdf").write_text("x")
        (root / "sub" / "report-draft.pdf").write_text("x")
        (root / "other.txt").write_text("x")
        result = json.loads(
            await ComputerFindTool().execute({"path": str(root), "query": "report"})
        )
        assert result["ok"] is True
        assert result["truncated"] is False
        assert "incomplete" not in result
        found_names = {Path(r["path"]).name for r in result["results"]}
        assert found_names == {"report-final.pdf", "report-draft.pdf"}

    @pytest.mark.asyncio
    async def test_prunes_denied_subdirs(self, home: Path) -> None:
        root = home / "Downloads"
        root.mkdir()
        (root / ".ssh").mkdir()
        (root / ".ssh" / "report.txt").write_text("x")
        result = json.loads(
            await ComputerFindTool().execute({"path": str(root), "query": "report"})
        )
        assert result["results"] == []
        # Denied credential directories must not even be leaked in skipped_dirs.
        assert ".ssh" not in result.get("skipped_dirs", [])

    @pytest.mark.asyncio
    async def test_bfs_finds_shallow_matches_under_tight_dir_budget(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regression: searching ~ finds shallow Desktop PDF / code repo via BFS
        before a deep subtree exhausts the scan budget."""
        # Build a deep lexicographically-earlier directory ("aaa/...") that would
        # starve depth-first os.walk before reaching Desktop or code.
        deep = home / "aaa"
        for i in range(15):
            deep = deep / f"level_{i}"
        deep.mkdir(parents=True)
        (deep / "aurigaos_deep.txt").write_text("x")

        (home / "Desktop").mkdir()
        pdf = home / "Desktop" / "College Readiness Pilot.pdf"
        pdf.write_text("pdf")
        repo = home / "code" / "aurigaos"
        repo.mkdir(parents=True)

        # Budget covers root + top-level dirs (aaa, code, Desktop) + 1 level, not all 15 deep levels.
        monkeypatch.setattr(safety, "FIND_MAX_DIRS", 6)

        pdf_res = json.loads(
            await ComputerFindTool().execute(
                {"path": "~", "query": "College Readiness Pilot", "kind": "file"}
            )
        )
        assert pdf_res["ok"] is True
        assert [r["path"] for r in pdf_res["results"]] == [str(pdf.resolve())]
        assert pdf_res["truncated"] is True
        assert pdf_res["incomplete"] is True
        assert pdf_res["stop_reason"] == "max_dirs"
        assert "hint" in pdf_res

        repo_res = json.loads(
            await ComputerFindTool().execute({"path": "~", "query": "aurigaos", "kind": "dir"})
        )
        assert repo_res["ok"] is True
        assert [r["path"] for r in repo_res["results"]] == [str(repo.resolve())]
        assert repo_res["stop_reason"] == "max_dirs"

    @pytest.mark.asyncio
    async def test_timeout_stops_walk_and_returns_partial_results(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (home / "Desktop").mkdir()
        (home / "Desktop" / "target.pdf").write_text("x")
        for i in range(10):
            d = home / "zzz" / f"dir_{i}"
            d.mkdir(parents=True)
            (d / "other.txt").write_text("x")

        # Advance fake monotonic clock past the timeout after scanning the first few dirs.
        calls = 0

        def fake_monotonic() -> float:
            nonlocal calls
            calls += 1
            return 0.0 if calls <= 4 else 100.0

        monkeypatch.setattr(safety, "FIND_TIMEOUT_SEC", 1.0)
        monkeypatch.setattr(time, "monotonic", fake_monotonic)

        result = json.loads(await ComputerFindTool().execute({"path": "~", "query": "target"}))
        assert result["ok"] is True
        assert result["truncated"] is True
        assert result["incomplete"] is True
        assert result["stop_reason"] == "timeout"
        assert "hint" in result
        assert any(Path(r["path"]).name == "target.pdf" for r in result["results"])

    @pytest.mark.asyncio
    async def test_max_entries_stops_walk_cleanly(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = home / "Downloads"
        root.mkdir()
        for i in range(20):
            (root / f"file_{i:02d}.txt").write_text("x")
        monkeypatch.setattr(safety, "FIND_MAX_ENTRIES", 5)

        result = json.loads(await ComputerFindTool().execute({"path": str(root), "query": "file_"}))
        assert result["ok"] is True
        assert result["truncated"] is True
        assert result["incomplete"] is True
        assert result["stop_reason"] == "max_entries"
        assert len(result["results"]) == 5

    @pytest.mark.asyncio
    async def test_prunes_noise_dirs_bundles_hidden_dirs_and_home_library(self, home: Path) -> None:
        (home / "Desktop").mkdir()
        (home / "Desktop" / "report.pdf").write_text("x")
        (home / "Desktop" / "node_modules" / "pkg").mkdir(parents=True)
        (home / "Desktop" / "node_modules" / "pkg" / "report.pdf").write_text("x")
        (home / "Desktop" / ".git").mkdir()
        (home / "Desktop" / ".git" / "report.pdf").write_text("x")
        (home / "Desktop" / ".hidden_cache").mkdir()
        (home / "Desktop" / ".hidden_cache" / "report.pdf").write_text("x")
        (home / "Applications" / "Notes.app" / "Contents").mkdir(parents=True)
        (home / "Applications" / "Notes.app" / "Contents" / "report.pdf").write_text("x")
        (home / "Library" / "Mobile Documents").mkdir(parents=True)
        (home / "Library" / "Mobile Documents" / "report.pdf").write_text("x")

        # Home-root scan skips ~/Library, noise dirs, opaque bundles, and hidden dirs.
        home_res = json.loads(await ComputerFindTool().execute({"path": "~", "query": "report"}))
        assert home_res["ok"] is True
        assert [r["path"] for r in home_res["results"]] == [
            str((home / "Desktop" / "report.pdf").resolve())
        ]
        skipped = set(home_res.get("skipped_dirs", []))
        assert {"Library", "node_modules", ".git", ".hidden_cache"} <= skipped

        # Bundles remain matchable by their own name without descending into Contents/.
        app_res = json.loads(await ComputerFindTool().execute({"path": "~", "query": "Notes.app"}))
        assert [r["path"] for r in app_res["results"]] == [
            str((home / "Applications" / "Notes.app").resolve())
        ]

        # Explicit ~/Library/... search works (still skipping denied subdirs inside Library).
        lib_res = json.loads(
            await ComputerFindTool().execute(
                {"path": "~/Library/Mobile Documents", "query": "report"}
            )
        )
        assert [r["path"] for r in lib_res["results"]] == [
            str((home / "Library" / "Mobile Documents" / "report.pdf").resolve())
        ]

        # include_hidden=True descends into non-denied, non-noise dotdirs.
        hidden_res = json.loads(
            await ComputerFindTool().execute(
                {"path": "~/Desktop", "query": "report", "include_hidden": True}
            )
        )
        found = {
            Path(r["path"]).relative_to(home.resolve()).as_posix() for r in hidden_res["results"]
        }
        assert found == {"Desktop/report.pdf", "Desktop/.hidden_cache/report.pdf"}

    @pytest.mark.asyncio
    async def test_max_depth_and_kind_validation(self, home: Path) -> None:
        root = home / "Projects"
        (root / "level1" / "level2").mkdir(parents=True)
        (root / "target_root.txt").write_text("x")
        (root / "level1" / "target_l1.txt").write_text("x")
        (root / "level1" / "level2" / "target_l2.txt").write_text("x")

        d1 = json.loads(
            await ComputerFindTool().execute({"path": str(root), "query": "target", "max_depth": 1})
        )
        assert {Path(r["path"]).name for r in d1["results"]} == {"target_root.txt"}

        d2 = json.loads(
            await ComputerFindTool().execute({"path": str(root), "query": "target", "max_depth": 2})
        )
        assert {Path(r["path"]).name for r in d2["results"]} == {
            "target_root.txt",
            "target_l1.txt",
        }

        for bad_depth in (0, -1, True, "2"):
            bad = json.loads(
                await ComputerFindTool().execute(
                    {"path": str(root), "query": "target", "max_depth": bad_depth}
                )
            )
            assert bad["ok"] is False
            assert bad["error_kind"] == "validation"

        bad_kind = json.loads(
            await ComputerFindTool().execute({"path": str(root), "query": "target", "kind": "link"})
        )
        assert bad_kind["ok"] is False
        assert bad_kind["error_kind"] == "validation"

    @pytest.mark.asyncio
    async def test_symlinks_do_not_loop_or_expose_denied_targets(
        self, home: Path, tmp_path: Path
    ) -> None:
        root = home / "Downloads"
        root.mkdir()
        (home / ".ssh").mkdir()
        ssh_key = home / ".ssh" / "id_rsa"
        ssh_key.write_text("secret")
        outside = tmp_path / "outside_secret.txt"
        outside.write_text("outside")
        safe_file = home / "Desktop" / "safe_notes.txt"
        safe_file.parent.mkdir()
        safe_file.write_text("safe")

        (root / "loop").symlink_to(root)
        (root / "report_ssh_link.txt").symlink_to(ssh_key)
        (root / "report_outside_link.txt").symlink_to(outside)
        (root / "report_safe_link.txt").symlink_to(safe_file)

        result = json.loads(
            await ComputerFindTool().execute({"path": str(root), "query": "report"})
        )
        assert result["ok"] is True
        assert [Path(r["path"]).name for r in result["results"]] == ["report_safe_link.txt"]

    @pytest.mark.asyncio
    async def test_runs_off_event_loop_and_stops_on_cancellation(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = home / "Downloads"
        for i in range(12):
            d = root / f"dir_{i:02d}"
            d.mkdir(parents=True)
            (d / "match.txt").write_text("x")

        real_scandir = os.scandir
        scanned = 0

        def slow_scandir(path: os.PathLike[str] | str):
            nonlocal scanned
            scanned += 1
            time.sleep(0.015)
            return real_scandir(path)

        monkeypatch.setattr(os, "scandir", slow_scandir)

        # Event loop stays responsive while computer_find walks off-loop.
        ticks = 0

        async def heartbeat() -> None:
            nonlocal ticks
            for _ in range(5):
                await asyncio.sleep(0.01)
                ticks += 1

        hb_task = asyncio.create_task(heartbeat())
        res_raw = await ComputerFindTool().execute({"path": str(root), "query": "match"})
        await hb_task
        assert ticks == 5
        assert len(json.loads(res_raw)["results"]) == 12

        # Cancelling the awaiting task cancels the worker via FsCancel promptly.
        scanned = 0
        find_task = asyncio.create_task(
            ComputerFindTool().execute({"path": str(root), "query": "match"})
        )
        await asyncio.sleep(0.03)
        find_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await find_task
        await asyncio.sleep(0.05)
        assert scanned < 12


class TestMove:
    @pytest.mark.asyncio
    async def test_renames_within_same_dir(self, home: Path) -> None:
        target = home / "Downloads" / "old.txt"
        target.parent.mkdir()
        target.write_text("hi")
        result = json.loads(
            await ComputerMoveTool().execute(
                {"path": str(target), "destination": str(home / "Downloads" / "new.txt")}
            )
        )
        assert result["ok"] is True
        assert not target.exists()
        assert (home / "Downloads" / "new.txt").read_text() == "hi"

    @pytest.mark.asyncio
    async def test_moves_into_directory(self, home: Path) -> None:
        src = home / "Downloads" / "file.txt"
        src.parent.mkdir()
        src.write_text("hi")
        dest_dir = home / "Desktop"
        dest_dir.mkdir()
        result = json.loads(
            await ComputerMoveTool().execute({"path": str(src), "destination": str(dest_dir)})
        )
        assert result["ok"] is True
        assert (dest_dir / "file.txt").read_text() == "hi"

    @pytest.mark.asyncio
    async def test_refuses_overwrite_without_flag(self, home: Path) -> None:
        src = home / "Downloads" / "file.txt"
        src.parent.mkdir()
        src.write_text("new")
        dest = home / "Desktop" / "file.txt"
        dest.parent.mkdir()
        dest.write_text("existing")
        result = json.loads(
            await ComputerMoveTool().execute({"path": str(src), "destination": str(dest)})
        )
        assert result["ok"] is False
        assert result["error_kind"] == "validation"
        assert dest.read_text() == "existing"

    @pytest.mark.asyncio
    async def test_workspace_source_is_copied_not_moved(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        workspace = home / "my-agent" / "workspace"
        workspace.mkdir(parents=True)
        monkeypatch.setenv("MONKEYBOT_WORKSPACE_ROOT", str(workspace))
        src = workspace / "Aadhaar_on_white.pdf"
        src.write_text("pdf")
        dest = home / "Desktop" / "Aadhaar_on_white.pdf"
        dest.parent.mkdir()
        result = json.loads(
            await ComputerMoveTool().execute({"path": str(src), "destination": str(dest)})
        )
        assert result["ok"] is True
        assert result["copied"] is True
        assert src.read_text() == "pdf"
        assert dest.read_text() == "pdf"

    @pytest.mark.asyncio
    async def test_workspace_exec_surface_cannot_be_exported(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        workspace = home / "my-agent" / "workspace"
        workspace.mkdir(parents=True)
        monkeypatch.setenv("MONKEYBOT_WORKSPACE_ROOT", str(workspace))
        src = workspace / "x.terminal"
        src.write_text("x")
        dest = home / "Desktop" / "x.terminal"
        dest.parent.mkdir()
        result = json.loads(
            await ComputerMoveTool().execute({"path": str(src), "destination": str(dest)})
        )
        assert result["ok"] is False
        assert result["error_kind"] == "policy"
        assert src.exists()
        assert not dest.exists()

    @pytest.mark.asyncio
    async def test_refuses_moving_dir_into_itself(self, home: Path) -> None:
        src = home / "Downloads"
        src.mkdir()
        result = json.loads(
            await ComputerMoveTool().execute({"path": str(src), "destination": str(src / "sub")})
        )
        assert result["ok"] is False
        assert result["error_kind"] == "validation"


class TestTrash:
    @pytest.mark.asyncio
    async def test_moves_to_trash(self, home: Path) -> None:
        target = home / "Downloads" / "file.txt"
        target.parent.mkdir()
        target.write_text("hi")
        result = json.loads(await ComputerTrashTool().execute({"path": str(target)}))
        assert result["ok"] is True
        assert not target.exists()
        assert Path(result["trashed_to"]).read_text() == "hi"

    @pytest.mark.asyncio
    async def test_refuses_top_level_folder(self, home: Path) -> None:
        target = home / "Documents"
        target.mkdir()
        result = json.loads(await ComputerTrashTool().execute({"path": str(target)}))
        assert result["ok"] is False
        assert result["error_kind"] == "policy"

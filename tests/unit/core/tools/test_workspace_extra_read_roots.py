"""Tests for WorkspaceFileService's extra_read_roots — the read-only grant
mechanism behind PathGrantInspector (see path_grant_inspector.py)."""

from __future__ import annotations

from pathlib import Path

import pytest

from monkeybot.core.tools.workspace_service import WorkspaceError, WorkspaceFileService


def _svc(workspace: Path, *, extra_read_roots: list[Path] | None = None) -> WorkspaceFileService:
    return WorkspaceFileService(workspace, extra_read_roots=extra_read_roots)


class TestReadFileWithGrant:
    def test_absolute_path_rejected_without_a_grant(self, tmp_path: Path) -> None:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        outside = tmp_path / "Desktop"
        outside.mkdir()
        (outside / "x.pdf").write_text("PDF-BYTES", encoding="utf-8")
        svc = _svc(workspace)

        with pytest.raises(WorkspaceError) as exc:
            svc.read_file(str(outside / "x.pdf"))
        assert exc.value.code == "path_needs_grant"

    def test_granted_folder_is_readable_in_place(self, tmp_path: Path) -> None:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        desktop = tmp_path / "Desktop"
        desktop.mkdir()
        target = desktop / "x.pdf"
        target.write_text("PDF-BYTES", encoding="utf-8")
        svc = _svc(workspace, extra_read_roots=[desktop])

        result = svc.read_file(str(target))

        assert "PDF-BYTES" in result["content"]
        # Nothing moved: the file is exactly where it was, and the workspace
        # gained nothing.
        assert target.exists()
        assert list(workspace.iterdir()) == []
        # No repo-relative form exists for an external file — report the
        # real absolute path instead of raising.
        assert result["path"] == str(target.resolve())

    def test_read_file_denies_a_credential_file_in_a_granted_folder(self, tmp_path: Path) -> None:
        """Regression test: `PathGrantInspector` denies asking for a
        credential path at grant *time*, but it isn't the only way to reach
        an already-durable grant — `core/bootstrap.py`'s pattern-BC harness
        runs with `inspectors=[]` while still wiring a `grants_path` into
        this executor. `read_file`/`load_file` must apply the same
        credential filter `glob`/`grep` apply to their results, not rely
        entirely on the inspector having run."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        desktop = tmp_path / "Desktop"
        desktop.mkdir()
        (desktop / ".env").write_text("AWS_SECRET_ACCESS_KEY=leaked", encoding="utf-8")
        svc = _svc(workspace, extra_read_roots=[desktop])

        with pytest.raises(WorkspaceError) as exc:
            svc.read_file(str(desktop / ".env"))
        assert exc.value.code == "credential_denied"

    def test_grant_covers_a_second_file_in_the_same_folder(self, tmp_path: Path) -> None:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        desktop = tmp_path / "Desktop"
        desktop.mkdir()
        (desktop / "a.txt").write_text("A", encoding="utf-8")
        (desktop / "b.txt").write_text("B", encoding="utf-8")
        svc = _svc(workspace, extra_read_roots=[desktop])

        assert "A" in svc.read_file(str(desktop / "a.txt"))["content"]
        assert "B" in svc.read_file(str(desktop / "b.txt"))["content"]

    def test_grant_does_not_cover_a_sibling_folder(self, tmp_path: Path) -> None:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        desktop = tmp_path / "Desktop"
        documents = tmp_path / "Documents"
        desktop.mkdir()
        documents.mkdir()
        (documents / "x.txt").write_text("x", encoding="utf-8")
        svc = _svc(workspace, extra_read_roots=[desktop])

        with pytest.raises(WorkspaceError) as exc:
            svc.read_file(str(documents / "x.txt"))
        assert exc.value.code == "path_needs_grant"

    def test_symlink_inside_granted_folder_cannot_escape_it(self, tmp_path: Path) -> None:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        desktop = tmp_path / "Desktop"
        desktop.mkdir()
        secret = tmp_path / "secret.txt"
        secret.write_text("SECRET", encoding="utf-8")
        (desktop / "link.txt").symlink_to(secret)
        svc = _svc(workspace, extra_read_roots=[desktop])

        with pytest.raises(WorkspaceError) as exc:
            svc.read_file(str(desktop / "link.txt"))
        assert exc.value.code == "path_needs_grant"

    def test_write_file_ignores_extra_read_roots(self, tmp_path: Path) -> None:
        """A read grant must never widen what write_file can touch."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        desktop = tmp_path / "Desktop"
        desktop.mkdir()
        svc = _svc(workspace, extra_read_roots=[desktop])

        with pytest.raises(WorkspaceError) as exc:
            svc.write_file(str(desktop / "new.txt"), "hi")
        assert exc.value.code == "path_needs_grant"
        assert not (desktop / "new.txt").exists()

    def test_sync_extra_read_roots_replaces_the_granted_set(self, tmp_path: Path) -> None:
        """The caller (``CoreToolExecutor.execute``) always passes the full
        current set — this turn's grants plus the durable store's contents —
        so ``sync`` assigns rather than merges: a grant revoked in Settings
        must stop being readable on the very next call, not persist for the
        life of the service (see ``sync_extra_read_roots`` docstring)."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        desktop = tmp_path / "Desktop"
        documents = tmp_path / "Documents"
        desktop.mkdir()
        documents.mkdir()
        (desktop / "a.txt").write_text("A", encoding="utf-8")
        (documents / "b.txt").write_text("B", encoding="utf-8")
        svc = _svc(workspace, extra_read_roots=[desktop])

        svc.sync_extra_read_roots([documents])

        assert "B" in svc.read_file(str(documents / "b.txt"))["content"]
        with pytest.raises(WorkspaceError) as exc:
            svc.read_file(str(desktop / "a.txt"))
        assert exc.value.code == "path_needs_grant"

    def test_sync_extra_read_roots_can_clear_all_grants(self, tmp_path: Path) -> None:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        desktop = tmp_path / "Desktop"
        desktop.mkdir()
        (desktop / "a.txt").write_text("A", encoding="utf-8")
        svc = _svc(workspace, extra_read_roots=[desktop])

        svc.sync_extra_read_roots([])

        with pytest.raises(WorkspaceError) as exc:
            svc.read_file(str(desktop / "a.txt"))
        assert exc.value.code == "path_needs_grant"


class TestGlobAndGrepWithGrant:
    def test_glob_root_can_be_a_granted_folder(self, tmp_path: Path) -> None:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        desktop = tmp_path / "Desktop"
        desktop.mkdir()
        (desktop / "a.pdf").write_text("x", encoding="utf-8")
        (desktop / "b.txt").write_text("x", encoding="utf-8")
        svc = _svc(workspace, extra_read_roots=[desktop])

        result = svc.glob_paths("*.pdf", root=str(desktop))

        assert result["paths"] == [str((desktop / "a.pdf").resolve())]

    def test_glob_root_outside_grant_is_rejected(self, tmp_path: Path) -> None:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        desktop = tmp_path / "Desktop"
        documents = tmp_path / "Documents"
        desktop.mkdir()
        documents.mkdir()
        svc = _svc(workspace, extra_read_roots=[desktop])

        with pytest.raises(WorkspaceError) as exc:
            svc.glob_paths("*", root=str(documents))
        assert exc.value.code == "path_needs_grant"

    def test_grep_root_can_be_a_granted_folder(self, tmp_path: Path) -> None:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        desktop = tmp_path / "Desktop"
        desktop.mkdir()
        (desktop / "notes.txt").write_text("TODO: ship it", encoding="utf-8")
        svc = _svc(workspace, extra_read_roots=[desktop])

        result = svc.grep("TODO", root=str(desktop))

        assert result["match_count"] == 1

    def test_glob_excludes_denied_files_in_a_granted_folder(self, tmp_path: Path) -> None:
        """A folder grant is a directory grant by construction: granting
        Desktop must not also expose Desktop/.env — glob must filter denied
        entries out of its results, not just gate the granted root."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        desktop = tmp_path / "Desktop"
        desktop.mkdir()
        (desktop / ".env").write_text("AWS_SECRET_ACCESS_KEY=leaked", encoding="utf-8")
        (desktop / "notes.txt").write_text("hello", encoding="utf-8")
        svc = _svc(workspace, extra_read_roots=[desktop])

        result = svc.glob_paths("*", root=str(desktop))

        assert result["paths"] == [str((desktop / "notes.txt").resolve())]

    def test_grep_excludes_denied_files_in_a_granted_folder(self, tmp_path: Path) -> None:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        desktop = tmp_path / "Desktop"
        desktop.mkdir()
        (desktop / ".env").write_text("AWS_SECRET_ACCESS_KEY=leaked", encoding="utf-8")
        (desktop / "notes.txt").write_text("AWS_SECRET_ACCESS_KEY mentioned here too")
        svc = _svc(workspace, extra_read_roots=[desktop])

        result = svc.grep("AWS_SECRET_ACCESS_KEY", root=str(desktop))

        assert result["match_count"] == 1
        assert result["matches"][0]["path"] == str((desktop / "notes.txt").resolve())

    def test_grep_excludes_denied_subdir_in_a_granted_folder(self, tmp_path: Path) -> None:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        desktop = tmp_path / "Desktop"
        ssh_dir = desktop / ".ssh"
        ssh_dir.mkdir(parents=True)
        (ssh_dir / "id_rsa").write_text("SECRETKEY", encoding="utf-8")
        svc = _svc(workspace, extra_read_roots=[desktop])

        result = svc.grep("SECRETKEY", root=str(desktop))

        assert result["match_count"] == 0

    def test_run_command_cwd_resolution_ignores_extra_read_roots(self, tmp_path: Path) -> None:
        """_resolve_root_dir (cwd for run_command) must stay workspace-only —
        only _resolve_read_root_dir (glob/grep) is grant-aware."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        desktop = tmp_path / "Desktop"
        desktop.mkdir()
        svc = _svc(workspace, extra_read_roots=[desktop])

        with pytest.raises(WorkspaceError) as exc:
            svc._resolve_root_dir(str(desktop))
        assert exc.value.code == "invalid_path"


def test_allow_home_reads_opens_non_credential_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    desktop = home / "Desktop"
    desktop.mkdir(parents=True)
    (desktop / "notes.txt").write_text("HOME-NOTES", encoding="utf-8")
    (desktop / ".env").write_text("SECRET=1", encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "inside.txt").write_text("INSIDE", encoding="utf-8")
    svc = WorkspaceFileService(workspace, allow_home_reads=True)

    assert "HOME-NOTES" in svc.read_file(str(desktop / "notes.txt"))["content"]
    assert "INSIDE" in svc.read_file(str(workspace / "inside.txt"))["content"]
    with pytest.raises(WorkspaceError) as exc:
        svc.read_file(str(desktop / ".env"))
    assert exc.value.code == "credential_denied"
    listed = svc.glob_paths("*", root=str(desktop))["paths"]
    assert str((desktop / "notes.txt").resolve()) in listed
    assert str((desktop / ".env").resolve()) not in listed


def test_extra_write_roots_allow_write_replace_and_delete(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    desktop = tmp_path / "Desktop"
    desktop.mkdir()
    target = desktop / "notes.txt"
    target.write_text("old", encoding="utf-8")
    svc = WorkspaceFileService(workspace, extra_write_roots=[desktop])

    svc.write_file(str(desktop / "new.txt"), "fresh")
    svc.replace_in_file(str(target), "old", "new")
    assert (desktop / "new.txt").read_text(encoding="utf-8") == "fresh"
    assert target.read_text(encoding="utf-8") == "new"
    svc.delete_file(str(target))
    assert not target.exists()
    with pytest.raises(WorkspaceError) as exc:
        svc.write_file(str(tmp_path / "elsewhere.txt"), "nope")
    assert exc.value.code == "path_needs_grant"


class TestSingleFileGrepRoots:
    def test_grep_single_file_in_granted_folder(self, tmp_path: Path) -> None:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        desktop = tmp_path / "Desktop"
        desktop.mkdir()
        target = desktop / "notes.txt"
        target.write_text("alpha\nTODO: ship it\nomega\n", encoding="utf-8")
        (desktop / "other.txt").write_text("TODO: do not include\n", encoding="utf-8")
        svc = _svc(workspace, extra_read_roots=[desktop])

        result = svc.grep("TODO", root=str(target))

        assert result["ok"] is True
        assert result["scan_complete"] is True
        assert result["files_scanned"] == 1
        assert result["match_count"] == 1
        assert result["root"] == str(target.resolve())
        assert result["matches"][0]["path"] == str(target.resolve())
        assert result["matches"][0]["line"] == 2

    def test_grep_single_file_tilde_and_abs_with_home_reads(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = tmp_path / "home"
        docs = home / "code" / "monkeyapp" / "docs"
        docs.mkdir(parents=True)
        testing_md = docs / "testing.md"
        testing_md.write_text("Playwright E75\nPlaywright E76\n", encoding="utf-8")
        (docs / "other.md").write_text("Playwright E99\n", encoding="utf-8")
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        svc = WorkspaceFileService(workspace, allow_home_reads=True)

        for root_arg in ("~/code/monkeyapp/docs/testing.md", str(testing_md)):
            result = svc.grep("Playwright", root=root_arg)
            assert result["ok"] is True
            assert result["scan_complete"] is True
            assert result["files_scanned"] == 1
            assert result["match_count"] == 2
            assert {m["path"] for m in result["matches"]} == {str(testing_md.resolve())}

    def test_grep_single_file_abs_inside_mounted_workspace_and_skills(self, tmp_path: Path) -> None:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        skills = tmp_path / "skills"
        (skills / "demo").mkdir(parents=True)
        (workspace / "only.py").write_text("MARKER_WS\n", encoding="utf-8")
        (workspace / ".env").write_text("WORKSPACE_ENV=1\n", encoding="utf-8")
        (skills / "demo" / "SKILL.md").write_text("MARKER_SKILL\n", encoding="utf-8")
        svc = WorkspaceFileService(workspace, skills_root=skills, allow_home_reads=True)

        ws_res = svc.grep("MARKER_WS", root=str(workspace / "only.py"))
        assert ws_res["match_count"] == 1
        assert ws_res["matches"][0]["path"] == "only.py"

        env_res = svc.grep("WORKSPACE_ENV", root=str(workspace / ".env"))
        assert env_res["match_count"] == 1
        assert env_res["matches"][0]["path"] == ".env"

        skill_res = svc.grep("MARKER_SKILL", root=str(skills / "demo" / "SKILL.md"))
        assert skill_res["match_count"] == 1
        assert skill_res["matches"][0]["path"] == "skills/demo/SKILL.md"

    def test_grep_single_file_denies_credentials_and_symlink_escapes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = tmp_path / "home"
        desktop = home / "Desktop"
        ssh_dir = home / ".ssh"
        desktop.mkdir(parents=True)
        ssh_dir.mkdir(parents=True)
        (desktop / ".env").write_text("SECRET=1\n", encoding="utf-8")
        (ssh_dir / "id_rsa").write_text("PRIVATE_KEY\n", encoding="utf-8")
        (desktop / "link_env.txt").symlink_to(desktop / ".env")
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("OUTSIDE\n", encoding="utf-8")
        (desktop / "link_outside.txt").symlink_to(outside / "secret.txt")
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
        workspace = tmp_path / "workspace"
        workspace.mkdir()

        home_svc = WorkspaceFileService(workspace, allow_home_reads=True)
        for cred_root in ("~/Desktop/.env", "~/.ssh/id_rsa", "~/Desktop/link_env.txt"):
            with pytest.raises(WorkspaceError) as exc:
                home_svc.grep(".*", root=cred_root)
            assert exc.value.code == "credential_denied"

        with pytest.raises(WorkspaceError) as exc:
            home_svc.grep("OUTSIDE", root=str(outside / "secret.txt"))
        assert exc.value.code == "path_needs_grant"

        grant_svc = _svc(workspace, extra_read_roots=[desktop])
        with pytest.raises(WorkspaceError) as exc:
            grant_svc.grep("OUTSIDE", root=str(desktop / "link_outside.txt"))
        assert exc.value.code == "path_needs_grant"

    def test_grep_single_file_enforces_max_file_bytes_and_file_glob(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from monkeybot.core.tools.workspace_service import WorkspaceSettings

        home = tmp_path / "home"
        docs = home / "docs"
        docs.mkdir(parents=True)
        big = docs / "big.md"
        big.write_text("NEEDLE\n" + ("x" * 200), encoding="utf-8")
        small = docs / "small.md"
        small.write_text("NEEDLE\n", encoding="utf-8")
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        svc = WorkspaceFileService(
            workspace,
            settings=WorkspaceSettings(WORKSPACE_GREP_MAX_FILE_BYTES=100),
            allow_home_reads=True,
        )

        oversized_res = svc.grep("NEEDLE", root="~/docs/big.md")
        assert oversized_res["ok"] is True
        assert oversized_res["scan_complete"] is False
        assert oversized_res["matches"] == []
        assert oversized_res["incomplete"]["stop_reason"] == "skipped_files"
        assert oversized_res["incomplete"]["files_skipped_oversized"] == 1

        mismatch_res = svc.grep("NEEDLE", root="~/docs/small.md", file_glob="*.ts")
        assert mismatch_res["match_count"] == 0
        assert mismatch_res["files_scanned"] == 0

        match_res = svc.grep("NEEDLE", root="~/docs/small.md", file_glob="*.md")
        assert match_res["match_count"] == 1

    def test_grep_missing_root_raises_not_found(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        svc = WorkspaceFileService(workspace, allow_home_reads=True)

        for missing in ("~/missing.md", str(home / "missing.md"), "missing.py"):
            with pytest.raises(WorkspaceError) as exc:
                svc.grep("needle", root=missing)
            assert exc.value.code == "not_found"

    def test_glob_and_list_dir_reject_file_root_with_not_a_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = tmp_path / "home"
        desktop = home / "Desktop"
        desktop.mkdir(parents=True)
        ext_file = desktop / "notes.txt"
        ext_file.write_text("hi", encoding="utf-8")
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        (workspace / "local.txt").write_text("hi", encoding="utf-8")
        svc = WorkspaceFileService(workspace, allow_home_reads=True)

        for file_path in ("~/Desktop/notes.txt", str(ext_file), "local.txt"):
            with pytest.raises(WorkspaceError) as exc:
                svc.glob_paths("*", root=file_path)
            assert exc.value.code == "not_a_directory"

            with pytest.raises(WorkspaceError) as exc:
                svc.list_directory(file_path)
            assert exc.value.code == "not_a_directory"

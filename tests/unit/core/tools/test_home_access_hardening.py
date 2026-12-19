"""Hardening tests for home-folder access (PR #431 review findings).

One class per review issue; each test pins the behaviour a spike proved broken.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from monkeybot.core.llm.provider import ToolCall
from monkeybot.core.tools.change_recorder import (
    ChangeRevertError,
    ChangeStore,
    capture_preimages,
)
from monkeybot.core.tools.core_tool_executor import CoreToolExecutor
from monkeybot.core.tools.fs_isolation import (
    IsolationSupport,
    JailRoots,
    _seatbelt_jail_profile,
    jailed_argv,
)
from monkeybot.core.tools.inspector import InspectorToolCall
from monkeybot.core.tools.path_grant_inspector import PathGrantInspector
from monkeybot.core.tools.terminal import SecurityError, TerminalExecutor, argv_values
from monkeybot.core.tools.types import unwrap_tool_execution_result
from monkeybot.core.tools.workspace_service import WorkspaceError, WorkspaceFileService
from testkit.context import tool_ctx
from testkit.mcp import NoMCP


def _ctx(write: set[str] | None = None):  # type: ignore[no-untyped-def]
    ctx = tool_ctx()
    ctx.turn_write_path_grants.update(write or ())
    return ctx


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("MONKEYBOT_WORKSPACE_ROOT", raising=False)
    return fake_home


@pytest.fixture
def workspace(home: Path) -> Path:
    ws = home / "agent" / "workspace"
    (ws / "skills").mkdir(parents=True)
    return ws


# ---------------------------------------------------------------- Critical #1


class TestHomeSearchDoesNotLeakCredentials:
    def _home_with_secrets(self, home: Path) -> None:
        (home / ".aws").mkdir()
        (home / ".aws" / "credentials").write_text("ZZTOPSECRET\n", encoding="utf-8")
        (home / "Desktop").mkdir()
        (home / "Desktop" / ".env").write_text("KEY=ZZTOPSECRET\n", encoding="utf-8")
        (home / "Desktop" / "note.txt").write_text("hello\n", encoding="utf-8")
        (home / "Library" / "Mail").mkdir(parents=True)
        (home / "Library" / "Mail" / "m.txt").write_text("ZZTOPSECRET\n", encoding="utf-8")

    def test_grep_match_count_reflects_only_visible_matches(
        self, home: Path, workspace: Path
    ) -> None:
        self._home_with_secrets(home)
        svc = WorkspaceFileService(workspace, allow_home_reads=True)

        result = svc.grep("ZZTOPSECRET", root="~")

        assert result["matches"] == []
        assert result["total_match_count"] == 0

    @pytest.mark.skipif(shutil.which("rg") is None, reason="ripgrep not installed")
    def test_rg_is_told_to_skip_credential_globs(
        self, home: Path, workspace: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from monkeybot.core.tools import workspace_service as ws_mod

        self._home_with_secrets(home)
        seen: list[list[str]] = []
        real_spawn = ws_mod._spawn_rg

        def spy(cmd, **kw):  # type: ignore[no-untyped-def]
            seen.append([str(c) for c in cmd])
            return real_spawn(cmd, **kw)

        monkeypatch.setattr(ws_mod, "_spawn_rg", spy)
        svc = WorkspaceFileService(workspace, allow_home_reads=True)
        svc.grep("ZZTOPSECRET", root="~")

        assert seen, "ripgrep was not used"
        assert "!**/.env.*" in seen[0]
        assert "!**/Library/Mail/**" in seen[0]
        # inside the workspace nothing is excluded: its own .env is the agent's
        seen.clear()
        (workspace / ".env").write_text("ZZTOPSECRET\n", encoding="utf-8")
        assert svc.grep("ZZTOPSECRET", root=str(workspace))["matches"]
        assert "--iglob" not in seen[0]

    def test_glob_does_not_descend_into_credential_dirs(
        self, home: Path, workspace: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import os

        self._home_with_secrets(home)
        visited: list[str] = []
        real = os.scandir

        def spy(d="."):  # type: ignore[no-untyped-def]
            visited.append(str(d))
            return real(d)

        monkeypatch.setattr(os, "scandir", spy)
        svc = WorkspaceFileService(workspace, allow_home_reads=True)
        paths = svc.glob_paths("**/*", root="~")["paths"]

        assert str((home / "Desktop" / "note.txt").resolve()) in paths
        assert not [d for d in visited if ".aws" in d or "/Library/Mail" in d]

    def test_credential_exclude_globs_cover_the_denylist(self) -> None:
        from monkeybot.computer.safety import credential_exclude_globs

        globs = set(credential_exclude_globs())
        assert {"**/.env", "**/.env.*", "**/*.pem"} <= globs
        assert "**/Library/Mail/**" in globs
        assert "**/.ssh/**" in globs or "**/.ssh" in globs


# ---------------------------------------------------------------- Critical #2


class TestMountedRootIsNotACredentialRoot:
    def test_absolute_in_workspace_root_works_when_workspace_root_env_is_set(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = tmp_path / "home"
        ws = home / ".monkeybot" / "workspaces" / "w1"
        (ws / "src").mkdir(parents=True)
        (ws / "src" / "a.py").write_text("needle = 1\n", encoding="utf-8")
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("MONKEYBOT_WORKSPACE_ROOT", str(ws))
        svc = WorkspaceFileService(ws, allow_home_reads=True)

        assert svc.glob_paths("*.py", root=str(ws / "src"))["paths"]
        assert svc.grep("needle", root=str(ws / "src"))["matches"]

    def test_credential_root_outside_mounts_is_still_denied(
        self, home: Path, workspace: Path
    ) -> None:
        (home / ".ssh").mkdir()
        svc = WorkspaceFileService(workspace, allow_home_reads=True)
        with pytest.raises(WorkspaceError) as exc:
            svc.glob_paths("*", root="~/.ssh")
        assert exc.value.code == "credential_denied"


# ---------------------------------------------------------------- Critical #3


class TestRunCommandCredentialsInGrantedFolder:
    @pytest.fixture
    def proj(self, home: Path) -> Path:
        proj = home / "Projects"
        (proj / "repo" / ".ssh").mkdir(parents=True)
        (proj / ".env").write_text("TOPSECRET\n", encoding="utf-8")
        (proj / "repo" / ".ssh" / "id_rsa").write_text("PRIVKEY\n", encoding="utf-8")
        (proj / "server.pem").write_text("PEM\n", encoding="utf-8")
        (proj / "notes.txt").write_text("fine\n", encoding="utf-8")
        return proj

    def test_argv_values_includes_bare_names_and_bash_c_tokens(self) -> None:
        assert argv_values("cat", [".env", "--opt=a/b", "-v"]) == [".env", "a/b"]
        assert "id_rsa" in argv_values("bash", ["-c", "cat id_rsa"])

    @pytest.mark.parametrize("name", [".env", "./.env", "./repo/.ssh/id_rsa", "server.pem"])
    def test_validate_paths_denies_credential_names_in_granted_cwd(
        self, workspace: Path, proj: Path, name: str
    ) -> None:
        term = TerminalExecutor(allowed_path_prefixes=[workspace])
        with pytest.raises(SecurityError):
            term._validate_paths(
                ["cat", name][1:], command="cat", cwd=proj, extra_allowed_paths=[proj]
            )

    def test_validate_paths_allows_ordinary_files_and_workspace_dotenv(
        self, workspace: Path, proj: Path
    ) -> None:
        term = TerminalExecutor(allowed_path_prefixes=[workspace])
        term._validate_paths(["notes.txt"], command="cat", cwd=proj, extra_allowed_paths=[proj])
        (workspace / ".env").write_text("MINE\n", encoding="utf-8")
        term._validate_paths([".env"], command="cat", cwd=workspace, extra_allowed_paths=[])

    def test_validate_paths_allows_mempalace_search_in_dot_monkeybot_workspace(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Desktop workspaces sit under ~/.monkeybot with subtree-only ALLOWED_PATHS.

        ``cwd`` (``"."``) and non-path args like ``mempalace search <query>`` must not
        trip ``Path '.' is a protected credential path`` while non-workspace config
        files and sibling workspaces under ``~/.monkeybot`` stay denied.
        """
        desktop_ws = home / ".monkeybot" / "workspaces" / "aurigaos" / "workspace"
        nested_sub = desktop_ws / "sub"
        nested_sub.mkdir(parents=True)
        other_ws = home / ".monkeybot" / "workspaces" / "other" / "workspace"
        other_ws.mkdir(parents=True)
        (other_ws / "secret.txt").write_text("other\n", encoding="utf-8")
        agent_cfg = home / ".monkeybot" / "agents" / "default" / "monkeybot_config"
        agent_cfg.mkdir(parents=True)
        (agent_cfg / "permissions.yaml").write_text("default: allow\n", encoding="utf-8")
        monkeypatch.setenv("MONKEYBOT_WORKSPACE_ROOT", str(desktop_ws))

        term = TerminalExecutor(workspace_root=desktop_ws)
        for cmd, args in (
            ("ls", ["-la"]),
            ("pwd", []),
            ("git", ["status"]),
            ("mempalace", ["search", "user location US"]),
        ):
            term._validate_paths(args, command=cmd, cwd=desktop_ws, extra_allowed_paths=[])
            term._validate_paths(args, command=cmd, cwd=nested_sub, extra_allowed_paths=[])

        # Sibling agent config and other workspaces under ~/.monkeybot remain denied even
        # when ~/.monkeybot itself is passed as a broad extra_allowed_paths grant.
        for forbidden in (agent_cfg / "permissions.yaml", other_ws / "secret.txt"):
            with pytest.raises(SecurityError, match="protected credential path"):
                term._validate_paths(
                    [str(forbidden)],
                    command="cat",
                    cwd=desktop_ws,
                    extra_allowed_paths=[home / ".monkeybot"],
                )

        # Using a sibling workspace as cwd must also stay denied.
        with pytest.raises(SecurityError, match="protected credential path"):
            term._validate_paths(
                ["-la"],
                command="ls",
                cwd=other_ws,
                extra_allowed_paths=[home / ".monkeybot"],
            )

    @pytest.mark.parametrize(
        "rel_path",
        ["src/.env", "./src/.env", "./code/.ssh/id_rsa", "./tests/server.pem"],
    )
    def test_validate_paths_denies_nested_credentials_in_granted_workspace_like_subdirs(
        self, home: Path, proj: Path, rel_path: str
    ) -> None:
        """Workspace-relative ALLOWED_PATHS (./src/, ./code/, ./tests/) must anchor to
        ``workspace_root``, not to an external granted ``cwd`` — otherwise ``~/Projects/src/.env``
        would be wrongly exempted by ``prefix_roots``."""
        desktop_ws = home / ".monkeybot" / "workspaces" / "aurigaos" / "workspace"
        desktop_ws.mkdir(parents=True)
        for rel_dir in ("src", "code/.ssh", "tests"):
            (proj / rel_dir).mkdir(parents=True, exist_ok=True)
        (proj / "src" / ".env").write_text("SECRET=1\n", encoding="utf-8")
        (proj / "src" / "app.py").write_text("print('ok')\n", encoding="utf-8")
        (proj / "code" / ".ssh" / "id_rsa").write_text("PRIVKEY\n", encoding="utf-8")
        (proj / "tests" / "server.pem").write_text("PEM\n", encoding="utf-8")

        term = TerminalExecutor(
            allowed_path_prefixes=("./src/", "./code/", "./tests/", "../memory/"),
            workspace_root=desktop_ws,
        )
        # Ordinary file in granted folder works.
        term._validate_paths(["./src/app.py"], command="cat", cwd=proj, extra_allowed_paths=[proj])
        # Nested credentials in src/code/tests inside the granted folder stay denied.
        with pytest.raises(SecurityError, match="protected credential path"):
            term._validate_paths([rel_path], command="cat", cwd=proj, extra_allowed_paths=[proj])

    @pytest.mark.asyncio
    async def test_executor_runs_commands_in_dot_monkeybot_workspace_and_blocks_granted_src_env(
        self, home: Path, proj: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """End-to-end CoreToolExecutor regression for Bug A + granted-folder credential screening."""
        desktop_ws = home / ".monkeybot" / "workspaces" / "aurigaos" / "workspace"
        desktop_ws.mkdir(parents=True)
        (desktop_ws / "hello.txt").write_text("hi\n", encoding="utf-8")
        (proj / "src").mkdir(parents=True, exist_ok=True)
        (proj / "src" / ".env").write_text("TOPSECRET=1\n", encoding="utf-8")
        monkeypatch.setenv("MONKEYBOT_WORKSPACE_ROOT", str(desktop_ws))

        ex = CoreToolExecutor(
            workspace_root=desktop_ws,
            memory=None,
            skills_path=desktop_ws / "skills",
            mcp=NoMCP(),
        )
        ctx = tool_ctx()
        out, err = unwrap_tool_execution_result(
            await ex.execute(
                call=ToolCall(call_id="1", name="run_command", args={"argv": ["ls", "-la"]}),
                ctx=ctx,
            )
        )
        assert err is None and out is not None
        assert "hello.txt" in out

        # Granted folder's src/.env must stay blocked even with CoreToolExecutor's default ./src/ prefix.
        ctx.turn_write_path_grants.add(str(proj.resolve()))
        out2, err2 = unwrap_tool_execution_result(
            await ex.execute(
                call=ToolCall(
                    call_id="2",
                    name="run_command",
                    args={"argv": ["cat", "./src/.env"], "cwd": str(proj)},
                ),
                ctx=ctx,
            )
        )
        assert out2 is None and err2 is not None
        assert "protected credential path" in err2

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "argv",
        [["cat", "./.env"], ["cat", ".env"], ["cat", "repo/.ssh/id_rsa"], ["cat", "server.pem"]],
    )
    async def test_inspector_denies_relative_credential_args_with_granted_cwd(
        self, workspace: Path, proj: Path, argv: list[str]
    ) -> None:
        insp = PathGrantInspector(workspace_root=workspace)
        d = await insp.check(
            InspectorToolCall("1", "run_command", {"argv": argv, "cwd": str(proj)}),
            _ctx(write={str(proj)}),
        )
        assert d.kind == "deny"

    @pytest.mark.asyncio
    async def test_inspector_allows_ordinary_relative_arg_with_granted_cwd(
        self, workspace: Path, proj: Path
    ) -> None:
        insp = PathGrantInspector(workspace_root=workspace)
        d = await insp.check(
            InspectorToolCall("1", "run_command", {"argv": ["cat", "notes.txt"], "cwd": str(proj)}),
            _ctx(write={str(proj)}),
        )
        assert d.kind == "allow"

    @pytest.mark.asyncio
    async def test_executor_rejects_credential_cwd_under_a_broad_grant(
        self, home: Path, workspace: Path
    ) -> None:
        keychains = home / "Library" / "Keychains"
        keychains.mkdir(parents=True)
        ex = CoreToolExecutor(
            workspace_root=workspace, memory=None, skills_path=workspace / "skills", mcp=NoMCP()
        )
        ctx = tool_ctx()
        ctx.turn_write_path_grants.add(str((home / "Library").resolve()))
        out, err = unwrap_tool_execution_result(
            await ex.execute(
                call=ToolCall(
                    call_id="1",
                    name="run_command",
                    args={"argv": ["ls"], "cwd": str(keychains)},
                ),
                ctx=ctx,
            )
        )
        assert out is None and err is not None
        assert "credential_denied" in err or "protected" in err

    def test_seatbelt_profile_carries_credential_name_rules(self, tmp_path: Path) -> None:
        proj = tmp_path / "Projects"
        proj.mkdir()
        profile = _seatbelt_jail_profile(JailRoots(read_write=(proj,), credential_scopes=(proj,)))
        assert "(regex" in profile
        # case-insensitive character classes for the filename patterns
        assert "[eE][nN][vV]" in profile
        # no scopes -> no rules (the workspace is deliberately not a scope)
        plain = _seatbelt_jail_profile(JailRoots(read_write=(proj,)))
        assert "(regex" not in plain

    def test_jail_roots_lists_granted_folders_as_credential_scopes(
        self, home: Path, workspace: Path
    ) -> None:
        proj = home / "Projects"
        proj.mkdir()
        ex = CoreToolExecutor(
            workspace_root=workspace, memory=None, skills_path=workspace / "skills", mcp=NoMCP()
        )
        ctx = tool_ctx()
        ctx.turn_write_path_grants.add(str(proj.resolve()))
        roots = ex._jail_roots(ctx, "cat")
        assert proj.resolve() in roots.credential_scopes
        assert workspace.resolve() not in roots.credential_scopes

    @pytest.mark.skipif(sys.platform != "darwin", reason="seatbelt jail is macOS-only")
    @pytest.mark.parametrize(
        ("script", "secret"),
        [
            ('cat "$(printf ".e%s" nv)"', "TOPSECRET"),
            ("cat .e[n]v", "TOPSECRET"),
            ('cat repo/"$(printf ".s%s" sh)"/id_rsa', "PRIVKEY"),
        ],
    )
    def test_seatbelt_hides_runtime_built_credential_names(
        self, tmp_path: Path, script: str, secret: str
    ) -> None:
        proj = tmp_path / "Projects"
        (proj / "repo" / ".ssh").mkdir(parents=True)
        (proj / ".env").write_text("TOPSECRET\n", encoding="utf-8")
        (proj / "repo" / ".ssh" / "id_rsa").write_text("PRIVKEY\n", encoding="utf-8")
        roots = JailRoots(read_write=(proj,), credential_scopes=(proj,))
        exe, args = jailed_argv(
            "/bin/bash", ["-c", script], roots, support=IsolationSupport("sandbox-exec", "test")
        )
        proc = subprocess.run(
            [exe, *args], capture_output=True, text=True, timeout=30, cwd=str(proj)
        )
        assert secret not in proc.stdout


# ------------------------------------------------------------------- High #1


class TestChangeStoreIgnoresOutOfWorkspaceWrites:
    def test_capture_skips_granted_home_files(self, home: Path, workspace: Path) -> None:
        desk = home / "Desktop"
        desk.mkdir()
        target = desk / "note.txt"
        target.write_text("ORIGINAL", encoding="utf-8")
        svc = WorkspaceFileService(workspace, extra_write_roots=[desk])

        pre = capture_preimages(svc, "write_file", {"path": str(target), "content": "X"})

        assert pre == []

    def test_commit_filters_absolute_paths_from_other_callers(
        self, home: Path, workspace: Path
    ) -> None:
        from monkeybot.core.tools.change_recorder import Preimage

        store = ChangeStore(workspace)
        pre = Preimage(
            path="/etc/hosts", before_sha=None, before=None, too_large=False, is_text=True
        )
        assert store.commit("s1", [pre], request_id="r", call_id="c") == ()

    def test_restore_fails_closed_for_legacy_absolute_paths(
        self, home: Path, workspace: Path
    ) -> None:
        store = ChangeStore(workspace)
        with pytest.raises(ChangeRevertError):
            store._restore("s1", "/etc/hosts", {"action": "modify", "before_sha": "x"})


# ------------------------------------------------------------------- High #2


class TestSharedTildeExpansion:
    def test_expand_user_tilde_only_accepts_own_home_forms(self, home: Path) -> None:
        from monkeybot.computer.safety import expand_user_tilde

        assert expand_user_tilde("~") == home
        assert expand_user_tilde("~/Desktop") == home / "Desktop"
        assert expand_user_tilde("/abs/x") == Path("/abs/x")
        assert expand_user_tilde("rel/x") == Path("rel/x")
        for bad in ("~bob", "~bob/x", "~nosuchuser/../../etc/hosts", "~\\x"):
            with pytest.raises(ValueError):
                expand_user_tilde(bad)

    def test_tilde_grants_expand_against_home_not_cwd(
        self, home: Path, workspace: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(workspace)
        (home / "Desktop").mkdir()
        want = (home / "Desktop").resolve()
        svc = WorkspaceFileService(
            workspace, extra_read_roots=["~/Desktop"], extra_write_roots=["~/Desktop"]
        )
        assert svc._extra_read_roots == (want,)
        assert svc._extra_write_roots == (want,)
        svc.sync_extra_read_roots(["~/Desktop", "~bob/x"])
        svc.sync_extra_write_roots(["~/Desktop", "~bob/x"])
        assert svc._extra_read_roots == (want,)
        assert svc._extra_write_roots == (want,)
        svc.write_file("~/Desktop/out.txt", "ok")
        assert (home / "Desktop" / "out.txt").read_text(encoding="utf-8") == "ok"

    def test_jail_roots_mount_the_expanded_grant(
        self, home: Path, workspace: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(workspace)
        (home / "Desktop").mkdir()
        ex = CoreToolExecutor(
            workspace_root=workspace, memory=None, skills_path=workspace / "skills", mcp=NoMCP()
        )
        ctx = _ctx(write={"~/Desktop", "~bob/x"})
        ctx.turn_path_grants.add("~/Desktop")
        roots = ex._jail_roots(ctx, "cat")
        want = (home / "Desktop").resolve()
        assert want in roots.read_write
        assert want in roots.credential_scopes
        assert want not in roots.read_only  # read grant covered by the write grant
        assert not [p for p in roots.read_write if "~" in str(p)]

    @pytest.mark.parametrize("raw", ["~nosuchuser/x.txt", "~nosuchuser/../../etc/hosts"])
    def test_workspace_service_rejects_other_user_tilde_cleanly(
        self, home: Path, workspace: Path, raw: str
    ) -> None:
        svc = WorkspaceFileService(workspace, allow_home_reads=True)
        for call in (
            lambda: svc.read_file(raw),
            lambda: svc.write_file(raw, "x"),
            lambda: svc.glob_paths("*", root=raw),
        ):
            with pytest.raises(WorkspaceError) as exc:
                call()
            assert exc.value.code == "invalid_path"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tool", ["read_file", "write_file", "glob"])
    async def test_inspector_denies_other_user_tilde(
        self, home: Path, workspace: Path, tool: str
    ) -> None:
        insp = PathGrantInspector(workspace_root=workspace)
        key = "root" if tool == "glob" else "path"
        d = await insp.check(
            InspectorToolCall("1", tool, {key: "~nosuchuser/../../etc/hosts", "pattern": "*"}),
            _ctx(),
        )
        assert d.kind == "deny"

    @pytest.mark.asyncio
    async def test_inspector_denies_other_user_tilde_cwd_for_run_command(
        self, home: Path, workspace: Path
    ) -> None:
        insp = PathGrantInspector(workspace_root=workspace)
        d = await insp.check(
            InspectorToolCall("1", "run_command", {"argv": ["ls"], "cwd": "~nosuchuser/x"}),
            _ctx(),
        )
        assert d.kind == "deny"

    def test_terminal_treats_other_user_tilde_arg_as_a_plain_name(
        self, home: Path, workspace: Path
    ) -> None:
        term = TerminalExecutor(allowed_path_prefixes=[workspace])
        term._validate_paths(["~nosuchuser"], command="echo", cwd=workspace, extra_allowed_paths=[])


# ------------------------------------------------------------------- High #3


class TestInspectorSeesEveryArgumentAlias:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("tool", "key"),
        [
            ("write_file", "path"),
            ("write_file", "file_path"),
            ("write_file", "file"),
            ("replace_in_file", "file_path"),
            ("replace_in_file", "file"),
        ],
    )
    async def test_write_aliases_ask_for_the_folder(
        self, home: Path, workspace: Path, tool: str, key: str
    ) -> None:
        (home / "Desktop").mkdir()
        insp = PathGrantInspector(workspace_root=workspace)
        d = await insp.check(
            InspectorToolCall("1", tool, {key: "~/Desktop/out.txt", "content": "x"}), _ctx()
        )
        assert d.kind == "confirm"
        assert d.grant_key == str((home / "Desktop").resolve())

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("tool", "key"),
        [
            ("read_file", "file_path"),
            ("read_file", "file"),
            ("load_file", "file_path"),
            ("load_file", "file"),
            ("glob", "root"),
            ("glob", "dir"),
            ("grep", "path"),
            ("grep", "root"),
        ],
    )
    async def test_read_aliases_are_screened_for_credentials_and_outside_home(
        self, home: Path, workspace: Path, tool: str, key: str
    ) -> None:
        (home / ".ssh").mkdir()
        insp = PathGrantInspector(workspace_root=workspace)
        for target in ("~/.ssh/id_rsa", "/etc/hosts"):
            d = await insp.check(
                InspectorToolCall("1", tool, {key: target, "pattern": "x"}), _ctx()
            )
            assert d.kind == "deny", (tool, key, target)

    @pytest.mark.asyncio
    async def test_write_alias_inside_workspace_is_still_allowed(
        self, home: Path, workspace: Path
    ) -> None:
        insp = PathGrantInspector(workspace_root=workspace)
        d = await insp.check(
            InspectorToolCall("1", "write_file", {"file_path": str(workspace / "a.txt")}), _ctx()
        )
        assert d.kind == "allow"


# ------------------------------------------------------------------- High #6


class TestListDirHomeAndGrants:
    @pytest.fixture
    def tree(self, home: Path, workspace: Path) -> Path:
        desktop = home / "Desktop"
        (desktop / "sub").mkdir(parents=True)
        (desktop / "a.txt").write_text("x", encoding="utf-8")
        (desktop / ".env").write_text("SECRET=1", encoding="utf-8")
        (desktop / "id_rsa").write_text("K", encoding="utf-8")
        (home / ".ssh").mkdir()
        (workspace / "w.txt").write_text("w", encoding="utf-8")
        return desktop

    def test_lists_a_non_credential_home_folder_without_credential_children(
        self, tree: Path, workspace: Path
    ) -> None:
        svc = WorkspaceFileService(workspace, allow_home_reads=True)
        listed = {e["name"]: e for e in svc.list_directory("~/Desktop")}
        assert set(listed) == {"sub", "a.txt"}
        assert listed["a.txt"]["path"] == str((tree / "a.txt").resolve())

    def test_listing_home_hides_credential_directories(
        self, tree: Path, workspace: Path, home: Path
    ) -> None:
        svc = WorkspaceFileService(workspace, allow_home_reads=True)
        names = {e["name"] for e in svc.list_directory("~")}
        assert "Desktop" in names
        assert ".ssh" not in names

    def test_credential_directory_is_refused(self, tree: Path, workspace: Path) -> None:
        svc = WorkspaceFileService(workspace, allow_home_reads=True)
        with pytest.raises(WorkspaceError) as exc:
            svc.list_directory("~/.ssh")
        assert exc.value.code == "credential_denied"

    def test_granted_folder_outside_home_is_listable_and_ungranted_is_not(
        self, tmp_path: Path, workspace: Path
    ) -> None:
        granted = tmp_path / "granted"
        granted.mkdir()
        (granted / "z.txt").write_text("z", encoding="utf-8")
        (granted / ".env").write_text("S", encoding="utf-8")
        other = tmp_path / "other"
        other.mkdir()
        svc = WorkspaceFileService(workspace, extra_read_roots=[granted])
        assert [e["name"] for e in svc.list_directory(str(granted))] == ["z.txt"]
        with pytest.raises(WorkspaceError) as exc:
            svc.list_directory(str(other))
        assert exc.value.code == "path_needs_grant"

    def test_a_service_without_home_reads_stays_workspace_only(
        self, tree: Path, workspace: Path
    ) -> None:
        """What ``/api/workspace/list`` builds: no home reads, no grants."""
        svc = WorkspaceFileService(workspace)
        assert {e["name"] for e in svc.list_directory(None)} == {"skills", "w.txt"}
        for raw in ("~/Desktop", str(tree), "../.."):
            with pytest.raises(WorkspaceError):
                svc.list_directory(raw)

    def test_workspace_listing_is_unfiltered(self, workspace: Path) -> None:
        (workspace / ".env").write_text("MINE", encoding="utf-8")
        svc = WorkspaceFileService(workspace, allow_home_reads=True)
        assert ".env" in {e["name"] for e in svc.list_directory(None)}

    def test_symlink_to_a_credential_dir_is_not_listed(
        self, tree: Path, workspace: Path, home: Path
    ) -> None:
        (tree / "link_ssh").symlink_to(home / ".ssh")
        svc = WorkspaceFileService(workspace, allow_home_reads=True)
        assert "link_ssh" not in {e["name"] for e in svc.list_directory("~/Desktop")}

    @pytest.mark.asyncio
    async def test_inspector_screens_list_dir_like_the_other_read_tools(
        self, tree: Path, workspace: Path, home: Path, tmp_path: Path
    ) -> None:
        insp = PathGrantInspector(workspace_root=workspace)
        ok = await insp.check(InspectorToolCall("1", "list_dir", {"path": "~/Desktop"}), _ctx())
        assert ok.kind == "allow"
        for key, target in (
            ("path", "~/.ssh"),
            ("dir", "~/.ssh"),
            ("root", str(tmp_path / "elsewhere")),
        ):
            d = await insp.check(InspectorToolCall("1", "list_dir", {key: target}), _ctx())
            assert d.kind == "deny", (key, target)

    @pytest.mark.asyncio
    async def test_executor_lists_home_and_reports_credential_denied(
        self, tree: Path, workspace: Path, home: Path
    ) -> None:
        import json

        ex = CoreToolExecutor(
            workspace_root=workspace, memory=None, skills_path=workspace / "skills", mcp=NoMCP()
        )

        async def run(path: str) -> tuple[str | None, str | None]:
            return unwrap_tool_execution_result(
                await ex.execute(
                    call=ToolCall(call_id="1", name="list_dir", args={"path": path}), ctx=_ctx()
                )
            )

        out, err = await run("~/Desktop")
        assert err is None and out is not None
        payload = json.loads(out)
        assert payload["files"] == ["a.txt"] and payload["dirs"] == ["sub"]
        out, err = await run("~/.ssh")
        assert out is None and err is not None
        assert "credential_denied" in err


# ---------------------------------------------------------------- Medium #1


class TestOpenSandboxRunCommandPaths:
    @pytest.mark.asyncio
    async def test_host_folder_path_is_denied_not_prompted_when_sandbox_is_active(
        self, home: Path, workspace: Path
    ) -> None:
        (home / "Desktop").mkdir()
        call = InspectorToolCall("1", "run_command", {"argv": ["ls", str(home / "Desktop")]})
        active = PathGrantInspector(workspace_root=workspace, sandbox_active=lambda: True)
        d = await active.check(call, _ctx())
        assert d.kind == "deny"
        assert "OpenSandbox" in (d.message or "")
        # Host mode (and the default) still asks for the folder.
        host = PathGrantInspector(workspace_root=workspace, sandbox_active=lambda: False)
        assert (await host.check(call, _ctx())).kind == "confirm"
        assert (await PathGrantInspector(workspace_root=workspace).check(call, _ctx())).kind == (
            "confirm"
        )

    @pytest.mark.asyncio
    async def test_workspace_paths_and_file_tools_are_unaffected_by_sandbox(
        self, home: Path, workspace: Path
    ) -> None:
        (home / "Desktop").mkdir()
        insp = PathGrantInspector(workspace_root=workspace, sandbox_active=lambda: True)
        inside = InspectorToolCall("1", "run_command", {"argv": ["ls", str(workspace)]})
        assert (await insp.check(inside, _ctx())).kind == "allow"
        # File tools run on the host even with a sandbox: they still ask per folder.
        write = InspectorToolCall("1", "write_file", {"path": "~/Desktop/a.txt"})
        assert (await insp.check(write, _ctx())).kind == "confirm"

    def test_granted_host_folder_is_not_an_accepted_cwd_under_sandbox(
        self, home: Path, workspace: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from monkeybot.core.tools.sandbox_executor import SandboxExecutor

        desktop = home / "Desktop"
        desktop.mkdir()
        monkeypatch.setenv("SANDBOX_ENABLED", "true")
        # pytest's tmp_path lives under the OS temp dir, which is always an allowed cwd.
        elsewhere = home.parent / "os-temp"
        elsewhere.mkdir()
        monkeypatch.setattr("tempfile.gettempdir", lambda: str(elsewhere))
        ex = CoreToolExecutor(
            workspace_root=workspace, memory=None, skills_path=workspace / "skills", mcp=NoMCP()
        )
        assert isinstance(ex._terminal, SandboxExecutor)
        ctx = _ctx(write={str(desktop)})
        with pytest.raises(WorkspaceError) as exc:
            ex._resolve_run_command_cwd({"cwd": str(desktop)}, ctx)
        assert exc.value.code == "invalid_cwd"

    def test_prompt_no_longer_contradicts_itself_in_sandbox_mode(self) -> None:
        from monkeybot.core.prompts.harness_prompt import harness_fixed_context

        text = harness_fixed_context(
            include_task_tool=False, workspace_root="/ws", run_command_opensandbox=True
        )
        assert "or a folder the user has granted" not in text
        assert "granted home folders are not mounted" in text


# ---------------------------------------------------------------- Medium #2


class TestAbsoluteGrantedSymlinks:
    @pytest.fixture
    def tree(self, home: Path, workspace: Path) -> tuple[Path, Path]:
        desk, other = home / "Desktop", home / "Other"
        desk.mkdir()
        other.mkdir()
        (desk / "important.txt").write_text("KEEP", encoding="utf-8")
        (desk / "link").symlink_to(desk / "important.txt")
        (other / "secret.txt").write_text("OTHER", encoding="utf-8")
        (desk / "link_other").symlink_to(other / "secret.txt")
        (desk / "link_cred").symlink_to(desk / "important.txt")
        return desk, other

    def test_delete_unlinks_the_link_not_its_target(
        self, tree: tuple[Path, Path], workspace: Path
    ) -> None:
        desk, _ = tree
        svc = WorkspaceFileService(workspace, extra_write_roots=[desk])
        result = svc.delete_file(str(desk / "link"))
        assert not (desk / "link").is_symlink()
        assert (desk / "important.txt").read_text(encoding="utf-8") == "KEEP"
        assert result["path"] == str(desk.resolve() / "link")

    def test_delete_through_a_link_to_an_ungranted_target_is_refused(
        self, tree: tuple[Path, Path], workspace: Path
    ) -> None:
        desk, other = tree
        svc = WorkspaceFileService(workspace, extra_write_roots=[desk])
        with pytest.raises(WorkspaceError) as exc:
            svc.delete_file(str(desk / "link_other"))
        assert exc.value.code == "path_needs_grant"
        assert (desk / "link_other").is_symlink()
        assert (other / "secret.txt").exists()

    def test_write_through_a_link_out_of_the_grant_is_refused(
        self, tree: tuple[Path, Path], workspace: Path
    ) -> None:
        desk, other = tree
        svc = WorkspaceFileService(workspace, extra_write_roots=[desk])
        with pytest.raises(WorkspaceError) as exc:
            svc.write_file(str(desk / "link_other"), "WIDENED")
        assert exc.value.code == "path_needs_grant"
        assert (other / "secret.txt").read_text(encoding="utf-8") == "OTHER"

    def test_delete_without_a_grant_is_still_refused(
        self, tree: tuple[Path, Path], workspace: Path
    ) -> None:
        desk, _ = tree
        svc = WorkspaceFileService(workspace)
        with pytest.raises(WorkspaceError) as exc:
            svc.delete_file(str(desk / "link"))
        assert exc.value.code == "path_needs_grant"
        assert (desk / "link").is_symlink()

    def test_absolute_in_workspace_symlink_behaves_like_a_relative_one(
        self, workspace: Path
    ) -> None:
        (workspace / "real.txt").write_text("W", encoding="utf-8")
        (workspace / "wlink").symlink_to(workspace / "real.txt")
        svc = WorkspaceFileService(workspace)
        svc.delete_file(str(workspace / "wlink"))
        assert not (workspace / "wlink").is_symlink()
        assert (workspace / "real.txt").exists()

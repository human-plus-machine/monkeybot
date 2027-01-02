from __future__ import annotations

from pathlib import Path

import pytest

from monkeybot.core.context import TurnContext
from monkeybot.core.tools.grant_store import add_path_grant
from monkeybot.core.tools.inspector import InspectorToolCall
from monkeybot.core.tools.path_grant_inspector import PathGrantInspector
from monkeybot.core.tools.permission import grant_session_access, seed_turn_grants


def _ctx(
    *,
    turn_path_grants: set[str] | None = None,
    turn_write_path_grants: set[str] | None = None,
) -> TurnContext:
    return TurnContext(
        thread_id="t",
        request_id="r",
        agent_md="",
        memory_index=[],
        skills=[],
        tools=[],
        user_id=None,
        parent_run_id=None,
        model="gemini-2.5-flash",
        turn_path_grants=turn_path_grants if turn_path_grants is not None else set(),
        turn_write_path_grants=(
            turn_write_path_grants if turn_write_path_grants is not None else set()
        ),
    )


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setenv("HOME", str(fake_home))
    return fake_home


@pytest.fixture
def workspace(home: Path) -> Path:
    ws = home / "agent" / "workspace"
    ws.mkdir(parents=True)
    return ws


class TestNonApplicableCalls:
    @pytest.mark.asyncio
    async def test_ignores_other_tools(self, workspace: Path) -> None:
        insp = PathGrantInspector(workspace_root=workspace)
        d = await insp.check(InspectorToolCall("1", "write_file", {"path": "a.txt"}), _ctx())
        assert d.kind == "allow"

    @pytest.mark.asyncio
    async def test_ignores_relative_path(self, workspace: Path) -> None:
        insp = PathGrantInspector(workspace_root=workspace)
        d = await insp.check(InspectorToolCall("1", "read_file", {"path": "README.md"}), _ctx())
        assert d.kind == "allow"

    @pytest.mark.asyncio
    async def test_ignores_missing_path_arg(self, workspace: Path) -> None:
        insp = PathGrantInspector(workspace_root=workspace)
        d = await insp.check(InspectorToolCall("1", "glob", {"pattern": "*.py"}), _ctx())
        assert d.kind == "allow"


class TestWorkspacePathsAllowed:
    @pytest.mark.asyncio
    async def test_absolute_path_inside_workspace_is_allowed(self, workspace: Path) -> None:
        insp = PathGrantInspector(workspace_root=workspace)
        target = workspace / "notes.txt"
        d = await insp.check(InspectorToolCall("1", "read_file", {"path": str(target)}), _ctx())
        assert d.kind == "allow"


class TestDenylist:
    @pytest.mark.asyncio
    async def test_credential_dir_is_hard_denied(self, home: Path, workspace: Path) -> None:
        ssh = home / ".ssh"
        ssh.mkdir()
        insp = PathGrantInspector(workspace_root=workspace)
        d = await insp.check(
            InspectorToolCall("1", "read_file", {"path": str(ssh / "id_rsa")}), _ctx()
        )
        assert d.kind == "deny"
        assert d.grant_key is None

    @pytest.mark.asyncio
    async def test_credential_filename_is_hard_denied(self, home: Path, workspace: Path) -> None:
        desktop = home / "Desktop"
        desktop.mkdir()
        insp = PathGrantInspector(workspace_root=workspace)
        d = await insp.check(
            InspectorToolCall("1", "read_file", {"path": str(desktop / ".env")}), _ctx()
        )
        assert d.kind == "deny"

    @pytest.mark.asyncio
    async def test_outside_home_is_denied(self, tmp_path: Path, workspace: Path) -> None:
        outside = tmp_path / "elsewhere"
        outside.mkdir()
        insp = PathGrantInspector(workspace_root=workspace)
        d = await insp.check(
            InspectorToolCall("1", "read_file", {"path": str(outside / "x.txt")}), _ctx()
        )
        assert d.kind == "deny"


class TestOpenHomeReads:
    @pytest.mark.asyncio
    async def test_ungranted_desktop_file_is_readable(self, home: Path, workspace: Path) -> None:
        desktop = home / "Desktop"
        desktop.mkdir()
        insp = PathGrantInspector(workspace_root=workspace)
        d = await insp.check(
            InspectorToolCall("1", "read_file", {"path": str(desktop / "report.pdf")}), _ctx()
        )
        assert d.kind == "allow"
        assert d.grant_key is None

    @pytest.mark.asyncio
    async def test_load_file_and_glob_and_grep_read_home_without_asking(
        self, home: Path, workspace: Path
    ) -> None:
        desktop = home / "Desktop"
        desktop.mkdir()
        insp = PathGrantInspector(workspace_root=workspace)
        for name, args in (
            ("load_file", {"path": str(desktop / "x.pdf")}),
            ("glob", {"pattern": "*.pdf", "root": str(desktop)}),
            ("grep", {"pattern": "TODO", "root": str(desktop)}),
        ):
            d = await insp.check(InspectorToolCall("1", name, args), _ctx())
            assert d.kind == "allow", name

    @pytest.mark.asyncio
    async def test_tilde_read_is_allowed(self, home: Path, workspace: Path) -> None:
        desktop = home / "Desktop"
        desktop.mkdir()
        insp = PathGrantInspector(workspace_root=workspace)
        d = await insp.check(
            InspectorToolCall("1", "read_file", {"path": "~/Desktop/x.pdf"}), _ctx()
        )
        assert d.kind == "allow"

    @pytest.mark.asyncio
    async def test_symlink_to_credentials_is_denied(self, home: Path, workspace: Path) -> None:
        desktop = home / "Desktop"
        desktop.mkdir()
        ssh = home / ".ssh"
        ssh.mkdir()
        link = desktop / "key"
        link.symlink_to(ssh / "id_rsa")
        insp = PathGrantInspector(workspace_root=workspace)
        d = await insp.check(InspectorToolCall("1", "read_file", {"path": str(link)}), _ctx())
        assert d.kind == "deny"
        assert d.error_code == "credential_denied"


class TestWriteGrants:
    @pytest.mark.asyncio
    async def test_write_outside_workspace_asks_for_the_folder(
        self, home: Path, workspace: Path
    ) -> None:
        desktop = home / "Desktop"
        desktop.mkdir()
        insp = PathGrantInspector(workspace_root=workspace)
        d = await insp.check(
            InspectorToolCall("1", "write_file", {"path": str(desktop / "a.txt")}), _ctx()
        )
        assert d.kind == "confirm"
        assert d.grant_kind == "path_write"
        assert d.grant_key == str(desktop.resolve())

    @pytest.mark.asyncio
    async def test_write_grant_covers_later_files_in_the_folder(
        self, home: Path, workspace: Path
    ) -> None:
        desktop = home / "Desktop"
        desktop.mkdir()
        insp = PathGrantInspector(workspace_root=workspace)
        ctx = _ctx(turn_write_path_grants={str(desktop.resolve())})
        d = await insp.check(
            InspectorToolCall("1", "replace_in_file", {"path": str(desktop / "b.txt")}), ctx
        )
        assert d.kind == "allow"

    @pytest.mark.asyncio
    async def test_read_grant_does_not_allow_a_write(self, home: Path, workspace: Path) -> None:
        desktop = home / "Desktop"
        desktop.mkdir()
        insp = PathGrantInspector(workspace_root=workspace)
        ctx = _ctx(turn_path_grants={str(desktop.resolve())})
        d = await insp.check(
            InspectorToolCall("1", "delete_file", {"path": str(desktop / "a.txt")}), ctx
        )
        assert d.kind == "confirm"
        assert d.grant_kind == "path_write"

    @pytest.mark.asyncio
    async def test_refuses_to_grant_the_home_directory_itself(
        self, home: Path, workspace: Path
    ) -> None:
        insp = PathGrantInspector(workspace_root=workspace)
        d = await insp.check(
            InspectorToolCall("1", "write_file", {"path": str(home / "loose.txt")}), _ctx()
        )
        assert d.kind == "deny"
        assert d.grant_key is None

    @pytest.mark.asyncio
    async def test_run_command_home_path_asks_for_write(self, home: Path, workspace: Path) -> None:
        desktop = home / "Desktop"
        desktop.mkdir()
        insp = PathGrantInspector(workspace_root=workspace)
        d = await insp.check(
            InspectorToolCall("1", "run_command", {"argv": ["cat", str(desktop / "a.txt")]}),
            _ctx(),
        )
        assert d.kind == "confirm"
        assert d.grant_kind == "path_write"
        assert d.grant_key == str(desktop.resolve())

    @pytest.mark.asyncio
    async def test_session_write_grant_lets_a_later_turn_write(
        self, home: Path, workspace: Path
    ) -> None:
        desktop = home / "Desktop"
        desktop.mkdir()
        bus = type(
            "Bus",
            (),
            {"path_grants": set(), "write_path_grants": set(), "command_grants": set()},
        )()
        first = TurnContext(
            thread_id="t",
            request_id="r",
            agent_md="",
            memory_index=[],
            skills=[],
            tools=[],
            user_id=None,
            parent_run_id=None,
            model="gemini-2.5-flash",
            sse_bus=bus,  # type: ignore[arg-type]
        )
        grant_session_access(first, kind="path_write", resource=str(desktop.resolve()))
        later = _ctx()
        seed_turn_grants(later, bus)
        insp = PathGrantInspector(workspace_root=workspace)
        d = await insp.check(
            InspectorToolCall("2", "write_file", {"path": str(desktop / "later.txt")}), later
        )
        assert d.kind == "allow"

    @pytest.mark.asyncio
    async def test_durable_write_grant_allows_without_asking(
        self, home: Path, workspace: Path, tmp_path: Path
    ) -> None:
        desktop = home / "Desktop"
        desktop.mkdir()
        grants_path = tmp_path / "grants.json"
        add_path_grant(
            grants_path,
            folder=str(desktop.resolve()),
            mode="write",
            created_at="2026-01-01T00:00:00+00:00",
        )
        insp = PathGrantInspector(workspace_root=workspace, grants_path=grants_path)
        d = await insp.check(
            InspectorToolCall("1", "write_file", {"path": str(desktop / "x.txt")}), _ctx()
        )
        assert d.kind == "allow"

    @pytest.mark.asyncio
    async def test_credential_file_stays_denied_with_code(
        self, home: Path, workspace: Path
    ) -> None:
        desktop = home / "Desktop"
        desktop.mkdir()
        (desktop / ".env").write_text("SECRET=not-a-real-secret", encoding="utf-8")
        insp = PathGrantInspector(workspace_root=workspace)
        d = await insp.check(
            InspectorToolCall("1", "read_file", {"path": str(desktop / ".env")}), _ctx()
        )
        assert d.kind == "deny"
        assert d.error_code == "credential_denied"
        assert "not-a-real-secret" not in (d.message or "")

    @pytest.mark.asyncio
    async def test_injected_home_dir_overrides_process_home(self, tmp_path: Path) -> None:
        custom_home = tmp_path / "custom-home"
        custom_home.mkdir()
        workspace = custom_home / "ws"
        workspace.mkdir()
        outside = tmp_path / "elsewhere"
        outside.mkdir()
        (custom_home / "notes.txt").write_text("ok", encoding="utf-8")
        (outside / "notes.txt").write_text("no", encoding="utf-8")

        insp = PathGrantInspector(workspace_root=workspace, home_dir=custom_home)
        allowed = await insp.check(
            InspectorToolCall("1", "read_file", {"path": str(custom_home / "notes.txt")}), _ctx()
        )
        denied = await insp.check(
            InspectorToolCall("2", "read_file", {"path": str(outside / "notes.txt")}), _ctx()
        )
        assert allowed.kind == "allow"
        assert denied.kind == "deny"

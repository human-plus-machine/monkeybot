"""Tests for :class:`monkeybot.core.tools.core_tool_executor.CoreToolExecutor`."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import pathlib
import sys
from pathlib import Path

import pytest

from monkeybot.core.config.settings import SubagentConfig
from monkeybot.core.context import LoopsToolRegistry, SkillRef, TurnContext, _discover_skills
from monkeybot.core.llm.provider import ToolCall
from monkeybot.core.mcp.mcp_client import MCPDiagnosticError, MCPServerNotConnectedError
from monkeybot.core.tools.core_tool_executor import CoreToolExecutor
from monkeybot.core.tools.fs_isolation import IsolationSupport, JailRoots, isolation_support
from monkeybot.core.tools.inspector import InspectorToolCall
from monkeybot.core.tools.path_grant_inspector import PathGrantInspector
from monkeybot.core.tools.types import unwrap_tool_execution_result
from monkeybot.core.tools.workspace_service import WorkspaceError
from monkeybot.core.types.types_tools import ToolDef
from testkit.context import _stub_agent_md_for_tasks
from testkit.context import tool_ctx as _ctx
from testkit.mcp import NoMCP as _NoMCP
from testkit.memory import mem_sub as _mem_sub


class _MCPWithBlob:
    """MCP stub returning a large JSON payload with an embedded base64 field."""

    def __init__(self, *, blob_len: int = 1200) -> None:
        alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
        blob = (alphabet * ((blob_len // len(alphabet)) + 1))[:blob_len]
        self._payload = json.dumps({"data": blob})
        self._blob_len = blob_len

    async def connect(
        self,
        name: str,
        command: str,
        args: list[str],
        env: dict[str, str],
    ) -> list[ToolDef]:
        del name, command, args, env
        return []

    async def connect_streamable_http(
        self,
        name: str,
        url: str,
        headers: dict[str, str] | None = None,
    ) -> list[ToolDef]:
        del name, url, headers
        return []

    async def disconnect(self, name: str) -> None:
        del name

    async def call_tool(
        self,
        server_name: str,
        tool_name: str,
        args: dict[str, object],
        *,
        meta: object | None = None,
    ) -> str:
        del server_name, tool_name, args, meta
        return self._payload

    def all_tools(self) -> list[ToolDef]:
        return []

    def catalog_names(self) -> list[str]:
        return []

    def known_server_names(self) -> list[str]:
        return []

    def is_connected(self, name: str) -> bool:
        del name
        return False

    def split_prefixed_tool(self, prefixed_name: str) -> tuple[str, str] | None:
        if prefixed_name == "srv__capture":
            return ("srv", "capture")
        return None

    async def connect_from_catalog(self, name: str) -> list[ToolDef]:
        del name
        return []

    async def load_from_config(self, path: Path, *, raise_on_error: bool = False) -> None:
        del path, raise_on_error

    async def wait_until_ready(self) -> None:
        return None


class _RecordingMCP(_NoMCP):
    """Records ``call_tool`` arguments including request meta."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, object], object]] = []

    def split_prefixed_tool(self, prefixed_name: str) -> tuple[str, str] | None:
        if prefixed_name == "browser__goto":
            return ("browser", "goto")
        return None

    async def call_tool(
        self,
        server_name: str,
        tool_name: str,
        args: dict[str, object],
        *,
        meta: object | None = None,
    ) -> str:
        self.calls.append((server_name, tool_name, dict(args), meta))
        return "ok"


@pytest.mark.asyncio
async def test_read_file_and_write_file(tmp_path: Path) -> None:
    root = tmp_path
    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    ex = CoreToolExecutor(
        workspace_root=root,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
    )
    ctx = _ctx()
    r1, e1 = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(call_id="1", name="read_file", args={"path": "hello.txt"}),
            ctx=ctx,
        )
    )
    assert e1 is not None
    err1 = json.loads(e1)
    assert err1["ok"] is False
    assert err1["error_kind"] == "validation"
    assert "Not a file" in err1["message"]

    w, ew = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="2",
                name="write_file",
                args={"path": "hello.txt", "content": "abc\n"},
            ),
            ctx=ctx,
        )
    )
    assert ew is None and w is not None and '"ok": true' in w
    assert json.loads(w)["created"] is True

    w2, ew2 = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="2b",
                name="write_file",
                args={"path": "hello.txt", "content": "abc\n"},
            ),
            ctx=ctx,
        )
    )
    assert ew2 is None and w2 is not None
    assert json.loads(w2)["created"] is False

    r2, e2 = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(call_id="3", name="read_file", args={"path": "hello.txt", "limit": 10}),
            ctx=ctx,
        )
    )
    assert e2 is None and r2 is not None and "abc" in r2


@pytest.mark.parametrize(
    ("filename", "payload", "expected"),
    [
        ("late-invalid.txt", (b"x" * 9_000) + b"\xff\xfe", "\ufffd"),
        ("latin-1.txt", "café résumé".encode("latin-1"), "caf\ufffd"),
        ("pdf-fixture.txt", b"%PDF- this is plain text\n", "%PDF-"),
    ],
)
@pytest.mark.asyncio
async def test_read_file_keeps_legacy_replacement_decoding(
    tmp_path: Path,
    filename: str,
    payload: bytes,
    expected: str,
) -> None:
    (tmp_path / filename).write_bytes(payload)
    result, error = unwrap_tool_execution_result(
        await _make_executor(tmp_path).execute(
            call=ToolCall(call_id="rf-text", name="read_file", args={"path": filename}),
            ctx=_ctx(),
        )
    )
    assert error is None
    assert result is not None
    assert expected in result


@pytest.mark.asyncio
async def test_read_file_with_turn_path_grant_reads_in_place(tmp_path: Path) -> None:
    """End-to-end regression test for the reported bug: given a folder grant
    for this turn, read_file on an absolute out-of-workspace path succeeds
    and the file is read where it sits — nothing gets copied into the
    workspace first."""
    workspace = tmp_path / "workspace"
    skills = workspace / "skills"
    skills.mkdir(parents=True)
    desktop = tmp_path / "Desktop"
    desktop.mkdir()
    target = desktop / "report.pdf"
    target.write_text("PDF-BYTES", encoding="utf-8")
    ex = CoreToolExecutor(
        workspace_root=workspace,
        memory=None,
        skills_path=skills,
        mcp=_NoMCP(),
    )
    ctx = _ctx()
    ctx.turn_path_grants.add(str(desktop.resolve()))

    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(call_id="1", name="read_file", args={"path": str(target)}),
            ctx=ctx,
        )
    )

    assert err is None and out is not None
    assert "PDF-BYTES" in out
    # Nothing moved: still on the "Desktop", nothing new in the workspace.
    assert target.exists()
    assert list(workspace.iterdir()) == [skills]


@pytest.mark.asyncio
async def test_jail_roots_put_write_grants_in_read_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    skills = workspace / "skills"
    skills.mkdir(parents=True)
    desktop = tmp_path / "Desktop"
    desktop.mkdir()
    cred = tmp_path / "Keychains"
    cred.mkdir()
    monkeypatch.setattr(
        "monkeybot.computer.safety.credential_directories",
        lambda: (cred.resolve(),),
    )
    ex = CoreToolExecutor(
        workspace_root=workspace,
        memory=None,
        skills_path=skills,
        mcp=_NoMCP(),
    )
    ctx = _ctx()
    ctx.turn_write_path_grants.add(str(desktop.resolve()))
    roots = ex._jail_roots(ctx, "ls")
    assert desktop.resolve() in roots.read_write
    assert desktop.resolve() not in roots.read_only
    assert cred.resolve() in roots.always_deny


@pytest.mark.asyncio
async def test_read_file_without_grant_still_rejects_absolute_path(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    skills = workspace / "skills"
    skills.mkdir(parents=True)
    desktop = tmp_path / "Desktop"
    desktop.mkdir()
    target = desktop / "report.pdf"
    target.write_text("PDF-BYTES", encoding="utf-8")
    ex = CoreToolExecutor(
        workspace_root=workspace,
        memory=None,
        skills_path=skills,
        mcp=_NoMCP(),
    )

    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(call_id="1", name="read_file", args={"path": str(target)}),
            ctx=_ctx(),
        )
    )

    assert out is None and err is not None
    payload = json.loads(err)
    assert payload["ok"] is False
    # Part 2c: the hint must steer toward asking for access, never toward
    # "rewrite this as a relative path" (which is exactly the nudge that
    # made copying the file into the workspace look sanctioned).
    assert payload["error_kind"] == "policy"
    assert payload["details"]["code"] == "path_needs_grant"
    hint = payload["hint"].lower()
    assert "ask" in hint or "access" in hint
    assert "relative path" not in hint


@pytest.mark.asyncio
async def test_replace_in_file(tmp_path: Path) -> None:
    root = tmp_path
    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    (root / "hello.txt").write_text("alpha beta gamma\n", encoding="utf-8")
    ex = CoreToolExecutor(
        workspace_root=root,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
    )
    ctx = _ctx()
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="1",
                name="replace_in_file",
                args={
                    "path": "hello.txt",
                    "old_string": "beta",
                    "new_string": "BETA",
                },
            ),
            ctx=ctx,
        )
    )
    assert err is None and out is not None and '"ok": true' in out
    assert (root / "hello.txt").read_text(encoding="utf-8") == "alpha BETA gamma\n"


@pytest.mark.asyncio
async def test_glob(tmp_path: Path) -> None:
    root = tmp_path
    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    (root / "index.html").write_text("<html></html>", encoding="utf-8")
    (root / "notes.md").write_text("# hi", encoding="utf-8")
    ex = CoreToolExecutor(
        workspace_root=root,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
    )
    ctx = _ctx()
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(call_id="1", name="glob", args={"pattern": "*.html"}),
            ctx=ctx,
        )
    )
    assert err is None and out is not None and '"ok": true' in out
    assert "index.html" in out
    assert "notes.md" not in out


def test_glob_paths_matches_directories(tmp_path: Path) -> None:
    """Checkout probes must see directories, not only files."""
    from monkeybot.core.tools.workspace_service import WorkspaceFileService

    root = tmp_path
    checkout = root / "repos" / "EPCAP" / "agentic-platform-monorepo"
    checkout.mkdir(parents=True)
    (checkout / "README.md").write_text("hi\n", encoding="utf-8")
    svc = WorkspaceFileService(root)

    exact = svc.glob_paths("EPCAP/agentic-platform-monorepo", root="repos", files_only=False)
    assert exact["ok"] is True
    assert "repos/EPCAP/agentic-platform-monorepo" in exact["paths"]

    wildcard = svc.glob_paths("EPCAP/*", root="repos", files_only=False)
    assert wildcard["ok"] is True
    assert "repos/EPCAP/agentic-platform-monorepo" in wildcard["paths"]

    # Default is files only: the directory is not listed.
    assert svc.glob_paths("EPCAP/*", root="repos")["paths"] == []


def _noisy_repo(root: Path) -> None:
    (root / "src" / "pkg").mkdir(parents=True)
    (root / "src" / "pkg" / "mod.py").write_text("x = 1\n", encoding="utf-8")
    (root / "app.py").write_text("y = 2\n", encoding="utf-8")
    for noise in ("node_modules/left-pad", ".venv/lib", "build", ".git/objects"):
        (root / noise).mkdir(parents=True)
        (root / noise / "noise.py").write_text("z = 3\n", encoding="utf-8")
    (root / "node_modules" / "left-pad" / "package.json").write_text("{}", encoding="utf-8")


def test_glob_skips_noise_directories(tmp_path: Path) -> None:
    from monkeybot.core.tools.workspace_service import WorkspaceFileService

    _noisy_repo(tmp_path)
    svc = WorkspaceFileService(tmp_path)
    assert svc.glob_paths("**/*.py")["paths"] == ["app.py", "src/pkg/mod.py"]
    assert svc.glob_paths("*/*.py")["paths"] == []
    assert svc.glob_paths("**/*")["paths"] == ["app.py", "src/pkg/mod.py"]


def test_glob_names_noise_directory_explicitly(tmp_path: Path) -> None:
    from monkeybot.core.tools.workspace_service import WorkspaceFileService

    _noisy_repo(tmp_path)
    svc = WorkspaceFileService(tmp_path)
    assert svc.glob_paths("node_modules/**/package.json")["paths"] == [
        "node_modules/left-pad/package.json"
    ]
    assert svc.glob_paths("**/*.json", root="node_modules")["paths"] == [
        "node_modules/left-pad/package.json"
    ]


def test_glob_dir_walk_semantics(tmp_path: Path) -> None:
    from monkeybot.core.tools.workspace_service import WorkspaceFileService

    _noisy_repo(tmp_path)
    svc = WorkspaceFileService(tmp_path)
    assert svc.glob_paths("src/**/mod.py")["paths"] == ["src/pkg/mod.py"]
    assert svc.glob_paths("src/**", files_only=False)["paths"] == [
        "src",
        "src/pkg",
        "src/pkg/mod.py",
    ]
    assert "src/pkg" in svc.glob_paths("src/*", files_only=False)["paths"]
    assert svc.glob_paths("src/pkg/mod.py")["paths"] == ["src/pkg/mod.py"]
    assert svc.glob_paths("app.p?")["paths"] == ["app.py"]


@pytest.mark.asyncio
async def test_glob_incomplete_scan_errors(tmp_path: Path) -> None:
    from monkeybot.core.tools.workspace_service import (
        WorkspaceError,
        WorkspaceFileService,
        WorkspaceSettings,
    )

    root = tmp_path
    for i in range(5):
        (root / f"f{i}.txt").write_text(f"x{i}\n", encoding="utf-8")
    svc = WorkspaceFileService(
        root,
        settings=WorkspaceSettings(WORKSPACE_GLOB_MAX_PATHS=2),
    )
    with pytest.raises(WorkspaceError) as ei:
        svc.glob_paths("*.txt")
    assert ei.value.code == "incomplete_scan"
    assert isinstance(ei.value.details, dict)
    assert ei.value.details["stop_reason"] == "max_paths"
    assert ei.value.details["count"] == 2
    assert len(ei.value.details["partial_paths"]) == 2

    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    ex = CoreToolExecutor(
        workspace_root=root,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
    )
    ex._workspace = WorkspaceFileService(
        root,
        settings=WorkspaceSettings(WORKSPACE_GLOB_MAX_PATHS=2),
    )
    ctx = _ctx()
    _out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(call_id="1", name="glob", args={"pattern": "*.txt"}),
            ctx=ctx,
        )
    )
    assert err is not None
    payload = json.loads(err)
    assert payload["ok"] is False
    assert payload["error_kind"] == "incomplete_scan"
    assert "cannot be used to conclude absence" in payload["message"]
    assert "Narrow `root`" in payload["hint"]
    assert payload["details"]["count"] == 2
    assert len(payload["details"]["partial_paths"]) == 2


@pytest.mark.asyncio
async def test_grep(tmp_path: Path) -> None:
    root = tmp_path
    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    (root / "a.py").write_text("def foo():\n    pass\n", encoding="utf-8")
    (root / "b.md").write_text("no match here\n", encoding="utf-8")
    ex = CoreToolExecutor(
        workspace_root=root,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
    )
    ctx = _ctx()
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="1",
                name="grep",
                args={"pattern": "def foo", "file_glob": "*.py"},
            ),
            ctx=ctx,
        )
    )
    assert err is None and out is not None
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["scan_complete"] is True
    assert payload["match_count"] >= 1
    assert payload["total_match_count"] >= payload["match_count"]
    assert any(m["path"] == "a.py" for m in payload["matches"])


@pytest.mark.asyncio
async def test_grep_skips_noise_directories(tmp_path: Path) -> None:
    root = tmp_path
    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    (root / "a.py").write_text("def foo():\n    pass\n", encoding="utf-8")
    for noisy_dir in ("node_modules", ".git", "__pycache__", ".venv", ".monkeybot"):
        d = root / noisy_dir
        d.mkdir()
        (d / "junk.py").write_text("def foo():\n    pass\n", encoding="utf-8")
    ex = CoreToolExecutor(
        workspace_root=root,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
    )
    ctx = _ctx()
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="1",
                name="grep",
                args={"pattern": "def foo"},
            ),
            ctx=ctx,
        )
    )
    assert err is None and out is not None
    payload = json.loads(out)
    assert payload["ok"] is True
    matched_paths = {m["path"] for m in payload["matches"]}
    assert matched_paths == {"a.py"}


@pytest.mark.asyncio
async def test_grep_root_file(tmp_path: Path) -> None:
    root = tmp_path
    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    (root / "only.py").write_text("unique_marker_xyz\n", encoding="utf-8")
    (root / "other.py").write_text("unique_marker_xyz\n", encoding="utf-8")
    ex = CoreToolExecutor(
        workspace_root=root,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
    )
    ctx = _ctx()
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="1",
                name="grep",
                args={"pattern": "unique_marker_xyz", "root": "only.py"},
            ),
            ctx=ctx,
        )
    )
    assert err is None and out is not None
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["scan_complete"] is True
    assert payload["match_count"] == 1
    assert payload["matches"][0]["path"] == "only.py"


@pytest.mark.asyncio
async def test_grep_root_file_tilde_and_absolute_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    proj_docs = home / "proj" / "docs"
    proj_docs.mkdir(parents=True)
    testing_md = proj_docs / "testing.md"
    testing_md.write_text("intro\nTARGET_LINE here\n", encoding="utf-8")
    (proj_docs / "other.md").write_text("TARGET_LINE ignored\n", encoding="utf-8")
    (home / "proj" / ".env").write_text("SECRET=1\n", encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))

    root = tmp_path / "workspace"
    root.mkdir()
    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    (root / "only.py").write_text("WS_LINE = 1\n", encoding="utf-8")
    ex = CoreToolExecutor(
        workspace_root=root,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
    )
    ctx = _ctx()

    for args in (
        {"pattern": "TARGET_LINE", "root": "~/proj/docs/testing.md"},
        {"pattern": "TARGET_LINE", "path": "~/proj/docs/testing.md"},
        {"pattern": "TARGET_LINE", "root": str(testing_md)},
    ):
        out, err = unwrap_tool_execution_result(
            await ex.execute(call=ToolCall(call_id="1", name="grep", args=args), ctx=ctx)
        )
        assert err is None and out is not None
        payload = json.loads(out)
        assert payload["ok"] is True
        assert payload["scan_complete"] is True
        assert payload["files_scanned"] == 1
        assert payload["match_count"] == 1
        assert payload["matches"][0]["path"] == str(testing_md.resolve())
        assert payload["matches"][0]["line"] == 2

    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="2",
                name="grep",
                args={"pattern": "WS_LINE", "root": str(root / "only.py")},
            ),
            ctx=ctx,
        )
    )
    assert err is None and out is not None
    ws_payload = json.loads(out)
    assert ws_payload["match_count"] == 1
    assert ws_payload["matches"][0]["path"] == "only.py"

    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="3",
                name="grep",
                args={"pattern": "TARGET_LINE", "root": "~/proj/docs/missing.md"},
            ),
            ctx=ctx,
        )
    )
    assert out is None and err is not None
    missing_env = json.loads(err)
    assert missing_env["error_kind"] == "validation"
    assert missing_env["details"]["code"] == "not_found"
    assert "repo-relative" not in missing_env["hint"]

    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="4",
                name="grep",
                args={"pattern": "SECRET", "root": "~/proj/.env"},
            ),
            ctx=ctx,
        )
    )
    assert out is None and err is not None
    cred_env = json.loads(err)
    assert cred_env["error_kind"] == "policy"
    assert cred_env["details"]["code"] == "credential_denied"


@pytest.mark.asyncio
async def test_glob_and_list_dir_file_path_returns_not_a_directory_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    proj_docs = home / "proj" / "docs"
    proj_docs.mkdir(parents=True)
    (proj_docs / "testing.md").write_text("hello\n", encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))

    root = tmp_path / "workspace"
    root.mkdir()
    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    ex = CoreToolExecutor(
        workspace_root=root,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
    )
    ctx = _ctx()

    for tool_name, args in (
        ("glob", {"pattern": "*", "root": "~/proj/docs/testing.md"}),
        ("list_dir", {"path": "~/proj/docs/testing.md"}),
    ):
        out, err = unwrap_tool_execution_result(
            await ex.execute(call=ToolCall(call_id="1", name=tool_name, args=args), ctx=ctx)
        )
        assert out is None and err is not None
        env = json.loads(err)
        assert env["ok"] is False
        assert env["error_kind"] == "validation"
        assert env["details"]["code"] == "not_a_directory"
        assert "read_file" in env["hint"]
        assert "parent directory" in env["hint"]
        assert "repo-relative" not in env["hint"]


@pytest.mark.asyncio
async def test_grep_brace_glob(tmp_path: Path) -> None:
    root = tmp_path
    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    (root / "a.py").write_text("BRACE_HIT\n", encoding="utf-8")
    (root / "b.md").write_text("BRACE_HIT\n", encoding="utf-8")
    (root / "c.txt").write_text("BRACE_HIT\n", encoding="utf-8")
    ex = CoreToolExecutor(
        workspace_root=root,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
    )
    ctx = _ctx()
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="1",
                name="grep",
                args={"pattern": "BRACE_HIT", "file_glob": "*.{py,md}"},
            ),
            ctx=ctx,
        )
    )
    assert err is None and out is not None
    payload = json.loads(out)
    assert payload["ok"] is True
    paths = {m["path"] for m in payload["matches"]}
    assert paths == {"a.py", "b.md"}


@pytest.mark.asyncio
async def test_grep_unparseable_glob(tmp_path: Path) -> None:
    root = tmp_path
    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    (root / "a.py").write_text("x\n", encoding="utf-8")
    ex = CoreToolExecutor(
        workspace_root=root,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
    )
    ctx = _ctx()
    _out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="1",
                name="grep",
                args={"pattern": "x", "file_glob": "*.{py"},
            ),
            ctx=ctx,
        )
    )
    assert err is not None
    payload = json.loads(err)
    assert payload["ok"] is False
    assert payload["details"]["code"] == "invalid_file_glob"


@pytest.mark.asyncio
async def test_grep_python_file_cap_returns_partial_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monkeybot.core.tools.workspace_service import WorkspaceFileService, WorkspaceSettings

    monkeypatch.setattr("monkeybot.core.tools.workspace_service.shutil.which", lambda _name: None)
    root = tmp_path
    (root / "a_hit.py").write_text("KNOWN_MATCH_TOKEN\n", encoding="utf-8")
    (root / "z_hit.py").write_text("KNOWN_MATCH_TOKEN\n", encoding="utf-8")
    svc = WorkspaceFileService(
        root,
        settings=WorkspaceSettings(WORKSPACE_GREP_MAX_FILES=1, WORKSPACE_GREP_MAX_MATCHES=50),
    )
    result = svc.grep("KNOWN_MATCH_TOKEN")
    assert result["ok"] is True
    assert result["scan_complete"] is False
    assert [match["path"] for match in result["matches"]] == ["a_hit.py"]
    assert result["incomplete"]["stop_reason"] == "max_files"

    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    ex = CoreToolExecutor(
        workspace_root=root,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
    )
    ex._workspace = WorkspaceFileService(
        root,
        settings=WorkspaceSettings(WORKSPACE_GREP_MAX_FILES=1, WORKSPACE_GREP_MAX_MATCHES=50),
    )
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="1",
                name="grep",
                args={"pattern": "KNOWN_MATCH_TOKEN"},
            ),
            ctx=_ctx(),
        )
    )
    assert err is None and out is not None
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["scan_complete"] is False
    assert payload["incomplete"]["stop_reason"] == "max_files"


@pytest.mark.asyncio
async def test_grep_rg_ignores_file_cap(tmp_path: Path) -> None:
    """rg already searched every candidate, so WORKSPACE_GREP_MAX_FILES does not apply."""
    import shutil

    from monkeybot.core.tools.workspace_service import WorkspaceFileService, WorkspaceSettings

    if shutil.which("rg") is None:
        pytest.skip("rg not on PATH")

    root = tmp_path
    for i in range(5):
        (root / f"f{i}.py").write_text(f"MARKER_{i}\n", encoding="utf-8")
    (root / "hit.py").write_text("KNOWN_MATCH_TOKEN\n", encoding="utf-8")
    svc = WorkspaceFileService(
        root,
        settings=WorkspaceSettings(WORKSPACE_GREP_MAX_FILES=2, WORKSPACE_GREP_MAX_MATCHES=50),
    )
    result = svc.grep("KNOWN_MATCH_TOKEN")
    assert result["scan_complete"] is True
    assert "incomplete" not in result
    assert [match["path"] for match in result["matches"]] == ["hit.py"]
    assert result["files_scanned"] == 6


@pytest.mark.asyncio
async def test_grep_rg_counts_files_from_listing_when_summary_undercounts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A summary that only counts matching files must not hide the files rg listed."""
    import json
    from types import SimpleNamespace

    from monkeybot.core.tools.workspace_service import WorkspaceFileService, WorkspaceSettings

    root = tmp_path
    for i in range(5):
        (root / f"f{i}.py").write_text(f"MARKER_{i}\n", encoding="utf-8")
    (root / "hit.py").write_text("KNOWN_MATCH_TOKEN\n", encoding="utf-8")

    undercount = "\n".join(
        [
            json.dumps({"type": "begin", "data": {"path": {"text": "hit.py"}}}),
            json.dumps(
                {
                    "type": "match",
                    "data": {
                        "path": {"text": "hit.py"},
                        "lines": {"text": "KNOWN_MATCH_TOKEN\n"},
                        "line_number": 1,
                        "submatches": [{"start": 0, "end": 17}],
                    },
                }
            ),
            json.dumps(
                {
                    "type": "summary",
                    "data": {
                        "stats": {
                            "searches": 1,
                            "searches_with_match": 1,
                            "matched_lines": 1,
                            "matches": 1,
                        }
                    },
                }
            ),
        ]
    )
    listing = "".join(f"./{path.name}\n" for path in sorted(root.iterdir()) if path.is_file())

    def fake_run(cmd, *_args, **_kwargs):
        if "--files" in cmd:
            return SimpleNamespace(returncode=0, stdout=listing, stderr="")
        return SimpleNamespace(returncode=0, stdout=undercount, stderr="")

    monkeypatch.setattr(
        "monkeybot.core.tools.workspace_service.shutil.which",
        lambda _name: "/usr/bin/rg",
    )
    monkeypatch.setattr(
        "monkeybot.core.tools.workspace_service._spawn_rg",
        fake_run,
    )
    # Avoid accidental Python fallback if the fake run is mishandled.
    monkeypatch.setattr(
        WorkspaceFileService,
        "_grep_python",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("should not fall back")),
    )

    svc = WorkspaceFileService(
        root,
        settings=WorkspaceSettings(WORKSPACE_GREP_MAX_FILES=2, WORKSPACE_GREP_MAX_MATCHES=50),
    )
    result = svc.grep("KNOWN_MATCH_TOKEN")
    assert result["files_scanned"] == 6
    assert result["scan_complete"] is True


@pytest.mark.asyncio
async def test_grep_skipped_oversized_is_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monkeybot.core.tools.workspace_service import WorkspaceFileService, WorkspaceSettings

    monkeypatch.setattr("monkeybot.core.tools.workspace_service.shutil.which", lambda _name: None)
    root = tmp_path
    (root / "small.py").write_text("SECRET_TOKEN\n", encoding="utf-8")
    (root / "big.py").write_bytes(b"SECRET_TOKEN\n" + b"x" * 200)
    svc = WorkspaceFileService(
        root,
        settings=WorkspaceSettings(WORKSPACE_GREP_MAX_FILE_BYTES=50, WORKSPACE_GREP_MAX_FILES=100),
    )
    result = svc.grep("SECRET_TOKEN")
    assert result["ok"] is True
    assert result["scan_complete"] is False
    assert result["incomplete"]["skipped_paths"] == ["big.py"]
    assert [match["path"] for match in result["matches"]] == ["small.py"]

    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    ex = CoreToolExecutor(
        workspace_root=root,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
    )
    ex._workspace = WorkspaceFileService(
        root,
        settings=WorkspaceSettings(WORKSPACE_GREP_MAX_FILE_BYTES=50, WORKSPACE_GREP_MAX_FILES=100),
    )
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(call_id="1", name="grep", args={"pattern": "SECRET_TOKEN"}),
            ctx=_ctx(),
        )
    )
    assert err is None and out is not None
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["scan_complete"] is False
    assert payload["incomplete"]["skipped_paths"] == ["big.py"]
    assert [match["path"] for match in payload["matches"]] == ["small.py"]


@pytest.mark.parametrize("use_rg", [False, True])
@pytest.mark.asyncio
async def test_grep_binary_files_do_not_make_scan_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, use_rg: bool
) -> None:
    import shutil

    from monkeybot.core.tools.workspace_service import WorkspaceFileService, WorkspaceSettings

    if use_rg:
        if shutil.which("rg") is None:
            pytest.skip("rg not on PATH")
    else:
        monkeypatch.setattr(
            "monkeybot.core.tools.workspace_service.shutil.which", lambda _name: None
        )
    root = tmp_path
    (root / "a.py").write_text("hello\n", encoding="utf-8")
    (root / "blob.bin").write_bytes(b"abc\x00defSECRET")
    svc = WorkspaceFileService(
        root,
        settings=WorkspaceSettings(WORKSPACE_GREP_MAX_FILES=100),
    )
    result = svc.grep("hello")
    assert result["scan_complete"] is True
    assert [match["path"] for match in result["matches"]] == ["a.py"]


@pytest.mark.asyncio
async def test_grep_skipped_oversized_incomplete_with_rg(tmp_path: Path) -> None:
    import shutil

    from monkeybot.core.tools.workspace_service import WorkspaceFileService, WorkspaceSettings

    if shutil.which("rg") is None:
        pytest.skip("rg not on PATH")

    root = tmp_path
    (root / "small.py").write_text("SECRET_TOKEN\n", encoding="utf-8")
    (root / "big.py").write_bytes(b"SECRET_TOKEN\n" + b"x" * 200)
    svc = WorkspaceFileService(
        root,
        settings=WorkspaceSettings(WORKSPACE_GREP_MAX_FILE_BYTES=50, WORKSPACE_GREP_MAX_FILES=100),
    )
    result = svc.grep("SECRET_TOKEN")
    assert result["ok"] is True
    assert result["scan_complete"] is False
    assert result["incomplete"]["skipped_paths"] == ["big.py"]
    assert [match["path"] for match in result["matches"]] == ["small.py"]


@pytest.mark.asyncio
async def test_grep_rg_timeout_is_incomplete_no_python_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """rg TimeoutExpired must not fall through to unbounded Python walk."""
    import shutil
    import subprocess

    from monkeybot.core.tools.workspace_service import WorkspaceError, WorkspaceFileService

    if shutil.which("rg") is None:
        pytest.skip("rg not on PATH")

    root = tmp_path
    (root / "a.py").write_text("needle\n", encoding="utf-8")
    python_calls = {"n": 0}
    real_grep_python = WorkspaceFileService._grep_python

    def _track_python(self, *args, **kwargs):  # noqa: ANN001
        python_calls["n"] += 1
        return real_grep_python(self, *args, **kwargs)

    def _timeout_run(*_a, **_kw):  # noqa: ANN001
        raise subprocess.TimeoutExpired(cmd=["rg"], timeout=120)

    monkeypatch.setattr(WorkspaceFileService, "_grep_python", _track_python)
    monkeypatch.setattr(
        "monkeybot.core.tools.workspace_service._spawn_rg",
        _timeout_run,
    )
    svc = WorkspaceFileService(root)
    with pytest.raises(WorkspaceError) as ei:
        svc.grep("needle")
    assert ei.value.code == "incomplete_scan"
    assert ei.value.details is not None
    assert ei.value.details["stop_reason"] == "rg_timed_out"
    assert python_calls["n"] == 0

    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    ex = CoreToolExecutor(
        workspace_root=root,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
    )
    ex._workspace = WorkspaceFileService(root)
    _out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(call_id="1", name="grep", args={"pattern": "needle"}),
            ctx=_ctx(),
        )
    )
    assert err is not None
    payload = json.loads(err)
    assert payload["ok"] is False
    assert payload["error_kind"] == "incomplete_scan"
    assert payload["details"]["stop_reason"] == "rg_timed_out"


@pytest.mark.asyncio
async def test_grep_capped_complete_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from monkeybot.core.tools.workspace_service import WorkspaceFileService, WorkspaceSettings

    monkeypatch.setattr("monkeybot.core.tools.workspace_service.shutil.which", lambda _name: None)
    root = tmp_path
    (root / "a.py").write_text("HIT\nHIT\nHIT\n", encoding="utf-8")
    svc = WorkspaceFileService(
        root,
        settings=WorkspaceSettings(WORKSPACE_GREP_MAX_MATCHES=2, WORKSPACE_GREP_MAX_FILES=100),
    )
    page1 = svc.grep("HIT", max_matches=2, offset=0)
    assert page1["ok"] is True
    assert page1["scan_complete"] is True
    assert page1["match_count"] == 2
    assert page1["total_match_count"] == 3
    assert page1.get("next_offset") == 2
    page2 = svc.grep("HIT", max_matches=2, offset=page1["next_offset"])
    assert page2["match_count"] == 1
    assert page2["total_match_count"] == 3
    assert "next_offset" not in page2


@pytest.mark.asyncio
async def test_grep_rg_and_python_parity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import shutil

    from monkeybot.core.tools.workspace_service import WorkspaceFileService, WorkspaceSettings

    root = tmp_path
    (root / "a.py").write_text("parity_token_alpha\n", encoding="utf-8")
    (root / "b.md").write_text("parity_token_alpha\n", encoding="utf-8")
    (root / "c.txt").write_text("other\n", encoding="utf-8")
    mb = root / ".monkeybot"
    mb.mkdir()
    (mb / "noise.py").write_text("parity_token_alpha\n", encoding="utf-8")
    settings = WorkspaceSettings(WORKSPACE_GREP_MAX_MATCHES=50, WORKSPACE_GREP_MAX_FILES=100)
    svc = WorkspaceFileService(root, settings=settings)

    if shutil.which("rg") is None:
        pytest.skip("rg not on PATH")

    with_rg = svc.grep("parity_token_alpha", file_glob="*.{py,md}")
    monkeypatch.setattr("monkeybot.core.tools.workspace_service.shutil.which", lambda _name: None)
    without_rg = svc.grep("parity_token_alpha", file_glob="*.{py,md}")

    assert with_rg["ok"] is True and without_rg["ok"] is True
    assert with_rg.keys() == without_rg.keys()
    assert {m["path"] for m in with_rg["matches"]} == {m["path"] for m in without_rg["matches"]}
    assert with_rg["total_match_count"] == without_rg["total_match_count"]
    assert with_rg["match_count"] == without_rg["match_count"]
    assert with_rg["scan_complete"] is True and without_rg["scan_complete"] is True
    assert all(not m["path"].startswith(".monkeybot") for m in with_rg["matches"])


async def test_grep_path_glob_parity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Path-style file_glob must match the same files with and without rg."""
    import shutil

    from monkeybot.core.tools.workspace_service import WorkspaceFileService, WorkspaceSettings

    root = tmp_path
    (root / "src").mkdir()
    (root / "src" / "nested").mkdir()
    (root / "src" / "nested" / "deep.py").write_text("PATH_GLOB_HIT\n", encoding="utf-8")
    (root / "src" / "top.py").write_text("PATH_GLOB_HIT\n", encoding="utf-8")
    (root / "other").mkdir()
    (root / "other" / "side.py").write_text("PATH_GLOB_HIT\n", encoding="utf-8")
    (root / "other" / "test_x.py").write_text("PATH_GLOB_HIT\n", encoding="utf-8")
    svc = WorkspaceFileService(
        root,
        settings=WorkspaceSettings(WORKSPACE_GREP_MAX_MATCHES=50, WORKSPACE_GREP_MAX_FILES=100),
    )
    rg_bin = shutil.which("rg")

    def _paths(result: dict) -> set[str]:
        return {m["path"] for m in result["matches"]}

    # Python-only: path globs and basename globs.
    monkeypatch.setattr("monkeybot.core.tools.workspace_service.shutil.which", lambda _name: None)
    assert _paths(svc.grep("PATH_GLOB_HIT", file_glob="src/**/*.py")) == {
        "src/nested/deep.py",
        "src/top.py",
    }
    assert _paths(svc.grep("PATH_GLOB_HIT", file_glob="src/*.py")) == {"src/top.py"}
    assert _paths(svc.grep("PATH_GLOB_HIT", file_glob="test_*.py")) == {"other/test_x.py"}

    if rg_bin is None:
        pytest.skip("rg not on PATH")

    monkeypatch.undo()
    with_rg = svc.grep("PATH_GLOB_HIT", file_glob="src/**/*.py")
    monkeypatch.setattr("monkeybot.core.tools.workspace_service.shutil.which", lambda _name: None)
    without_rg = svc.grep("PATH_GLOB_HIT", file_glob="src/**/*.py")
    assert _paths(with_rg) == _paths(without_rg) == {"src/nested/deep.py", "src/top.py"}

    monkeypatch.undo()
    with_rg = svc.grep("PATH_GLOB_HIT", file_glob="src/*.py")
    monkeypatch.setattr("monkeybot.core.tools.workspace_service.shutil.which", lambda _name: None)
    without_rg = svc.grep("PATH_GLOB_HIT", file_glob="src/*.py")
    assert _paths(with_rg) == _paths(without_rg) == {"src/top.py"}

    monkeypatch.undo()
    with_rg = svc.grep("PATH_GLOB_HIT", file_glob="test_*.py")
    monkeypatch.setattr("monkeybot.core.tools.workspace_service.shutil.which", lambda _name: None)
    without_rg = svc.grep("PATH_GLOB_HIT", file_glob="test_*.py")
    assert _paths(with_rg) == _paths(without_rg) == {"other/test_x.py"}


def test_clip_grep_match_line_centers_on_match() -> None:
    from monkeybot.core.tools.workspace_service import _clip_grep_match_line

    needle = "chore/dead-code"
    prefix = "x" * 2500
    suffix = "y" * 2500
    line = prefix + needle + suffix
    start = len(prefix)
    end = start + len(needle)

    clipped = _clip_grep_match_line(line, start, end, max_chars=2000)
    assert needle in clipped
    assert len(clipped) <= 2000
    assert clipped.startswith("…")
    assert clipped.endswith("…")


def test_clip_grep_match_line_short_unchanged() -> None:
    from monkeybot.core.tools.workspace_service import _clip_grep_match_line

    line = "short line with needle here"
    assert _clip_grep_match_line(line, 16, 22, max_chars=2000) == line


def test_clip_grep_match_line_missing_start_is_prefix() -> None:
    from monkeybot.core.tools.workspace_service import _clip_grep_match_line

    line = "a" * 3000
    assert _clip_grep_match_line(line, None, None, max_chars=2000) == line[:2000]


def test_utf8_byte_offsets_to_char_offsets_for_rg() -> None:
    """rg submatches are UTF-8 byte offsets; clipping must use character indices."""
    from monkeybot.core.tools.workspace_service import (
        _clip_grep_match_line,
        _utf8_byte_offsets_to_char_offsets,
    )

    needle = "NEEDLE"
    # ``ä`` is 2 UTF-8 bytes; enough multibyte prefix that byte≠char indices diverge.
    prefix = "ä" * 1500
    suffix = "x" * 1500
    line = prefix + needle + suffix
    byte_start = len(prefix.encode("utf-8"))
    byte_end = byte_start + len(needle.encode("utf-8"))
    assert byte_start != len(prefix)

    char_start, char_end = _utf8_byte_offsets_to_char_offsets(line, byte_start, byte_end)
    assert char_start == len(prefix)
    assert char_end == len(prefix) + len(needle)

    # Using raw byte offsets as char indices would miss the needle in the window.
    wrong = _clip_grep_match_line(line, byte_start, byte_end, max_chars=200)
    assert needle not in wrong

    clipped = _clip_grep_match_line(line, char_start, char_end, max_chars=200)
    assert needle in clipped


def test_grep_long_line_preview_contains_needle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mid-line needles past the 2000-char prefix must appear in match text."""
    import shutil

    from monkeybot.core.tools.workspace_service import WorkspaceFileService, WorkspaceSettings

    root = tmp_path
    needle = "chore/dead-code"
    (root / "spill.json").write_text(
        ("{" + '"pad":"' + ("z" * 4000) + '","ref":"' + needle + '"}'),
        encoding="utf-8",
    )
    svc = WorkspaceFileService(
        root,
        settings=WorkspaceSettings(WORKSPACE_GREP_MAX_MATCHES=50, WORKSPACE_GREP_MAX_FILES=100),
    )
    rg_bin = shutil.which("rg")

    monkeypatch.setattr("monkeybot.core.tools.workspace_service.shutil.which", lambda _name: None)
    py_result = svc.grep(needle)
    assert py_result["ok"] is True
    assert py_result["match_count"] >= 1
    assert any(needle in m["text"] for m in py_result["matches"])

    if rg_bin is None:
        return

    monkeypatch.undo()
    rg_result = svc.grep(needle)
    assert rg_result["ok"] is True
    assert rg_result["match_count"] >= 1
    assert any(needle in m["text"] for m in rg_result["matches"])


@pytest.mark.asyncio
async def test_apply_patch_tool(tmp_path: Path) -> None:
    root = tmp_path
    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    (root / "old.txt").write_text("old\n", encoding="utf-8")
    (root / "gone.txt").write_text("bye\n", encoding="utf-8")
    ex = CoreToolExecutor(
        workspace_root=root,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
    )
    ctx = _ctx()
    patch = """*** Begin Patch
*** Add File: new.txt
+hello
*** Update File: old.txt
@@
-old
+new
*** Delete File: gone.txt
*** End Patch
"""
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(call_id="1", name="apply_patch", args={"patch_text": patch}),
            ctx=ctx,
        )
    )
    assert err is None and out is not None
    payload = json.loads(out)
    assert payload["ok"] is True
    assert (root / "new.txt").read_text(encoding="utf-8") == "hello\n"
    assert (root / "old.txt").read_text(encoding="utf-8") == "new\n"
    assert not (root / "gone.txt").exists()

    # Fail-closed: bad hunk must not create partial files.
    bad = """*** Begin Patch
*** Add File: should_not_exist.txt
+x
*** Update File: missing.txt
@@
-a
+b
*** End Patch
"""
    out2, err2 = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(call_id="2", name="apply_patch", args={"patch_text": bad}),
            ctx=ctx,
        )
    )
    assert err2 is not None
    assert not (root / "should_not_exist.txt").exists()


@pytest.mark.asyncio
async def test_apply_patch_snapshot_keeps_workspace_write_fault(tmp_path: Path) -> None:
    """A per-call root snapshot still uses write/delete behavior on the executor workspace."""
    root = tmp_path
    skills = tmp_path / "skills"
    skills.mkdir()
    (root / "old.txt").write_text("old\n", encoding="utf-8")
    ex = CoreToolExecutor(
        workspace_root=root,
        memory=None,
        skills_path=skills,
        mcp=_NoMCP(),
    )
    workspace = ex._workspace
    real_write = workspace.write_file
    writes = {"n": 0}

    def flaky_write(path: str, content: str):
        writes["n"] += 1
        if writes["n"] >= 2:
            raise WorkspaceError("disk full", code="write_failed")
        return real_write(path, content)

    def flaky_delete(path: str):
        del path
        raise WorkspaceError("delete blocked", code="write_failed")

    workspace.write_file = flaky_write  # type: ignore[method-assign]
    workspace.delete_file = flaky_delete  # type: ignore[method-assign]
    patch = """*** Begin Patch
*** Add File: new.txt
+hello
*** Update File: old.txt
@@
-old
+new
*** End Patch
"""
    _out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(call_id="c2", name="apply_patch", args={"patch_text": patch}),
            ctx=_ctx(),
        )
    )
    assert err is not None
    payload = json.loads(err)
    assert payload["details"]["code"] == "rollback_failed"
    assert payload["details"]["dirty_paths"] == ["new.txt"]
    assert (root / "new.txt").exists()
    assert (root / "old.txt").read_text(encoding="utf-8") == "old\n"


@pytest.mark.asyncio
async def test_write_file_turn_grant_uses_call_snapshot_roots(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    skills = workspace / "skills"
    skills.mkdir(parents=True)
    desktop = tmp_path / "Desktop"
    desktop.mkdir()
    target = desktop / "note.txt"
    ex = CoreToolExecutor(
        workspace_root=workspace,
        memory=None,
        skills_path=skills,
        mcp=_NoMCP(),
    )
    ctx = _ctx()
    ctx.turn_write_path_grants.add(str(desktop.resolve()))
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="w1",
                name="write_file",
                args={"path": str(target), "content": "granted\n"},
            ),
            ctx=ctx,
        )
    )
    assert err is None and out is not None
    assert target.read_text(encoding="utf-8") == "granted\n"


@pytest.mark.asyncio
async def test_list_skills_echoes_context_skill_refs(tmp_path: Path) -> None:
    """``list_skills`` returns whatever is already on ``TurnContext.skills`` (no disk read)."""
    root = tmp_path
    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    ex = CoreToolExecutor(
        workspace_root=root,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
    )
    sk = [SkillRef(name="n", description="d")]
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(call_id="1", name="list_skills", args={}),
            ctx=_ctx(skills=sk),
        )
    )
    assert err is None and out is not None
    payload = json.loads(out)
    assert payload["skills"] == [{"name": "n", "description": "d"}]


@pytest.mark.asyncio
async def test_list_skills_hides_disable_model_invocation_unless_invoked(tmp_path: Path) -> None:
    """``list_skills`` omits manual-only skills unless explicitly invoked via ``/slug``."""
    root = tmp_path
    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    ex = CoreToolExecutor(
        workspace_root=root,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
    )
    normal = SkillRef(name="browser", description="Browse web")
    deploy = SkillRef(name="deploy", description="Deploy prod", disable_model_invocation=True)
    release = SkillRef(name="release", description="Cut release", disable_model_invocation=True)

    # Normal turn (and subagents): disabled skills are omitted.
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(call_id="1", name="list_skills", args={}),
            ctx=_ctx(skills=[normal, deploy, release]),
        )
    )
    assert err is None and out is not None
    payload = json.loads(out)
    assert payload["skills"] == [{"name": "browser", "description": "Browse web"}]

    # Explicit `/deploy` turn: invoked skill is included, other disabled skills remain hidden.
    invoked_ctx = dataclasses.replace(
        _ctx(skills=[normal, deploy, release]),
        invoked_skill=deploy,
    )
    out2, err2 = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(call_id="2", name="list_skills", args={}),
            ctx=invoked_ctx,
        )
    )
    assert err2 is None and out2 is not None
    payload2 = json.loads(out2)
    assert payload2["skills"] == [
        {"name": "browser", "description": "Browse web"},
        {"name": "deploy", "description": "Deploy prod"},
    ]


@pytest.mark.asyncio
async def test_list_skills_returns_descriptions_from_discovered_skill_md(tmp_path: Path) -> None:
    """End-to-end: SKILL.md frontmatter description must surface in list_skills JSON."""
    root = tmp_path
    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    image_gen = skills / "image-generator"
    image_gen.mkdir(parents=True)
    (image_gen / "SKILL.md").write_text(
        "---\n"
        "name: image-generator\n"
        "description: Generate images with Vertex AI Nano Banana Pro (Gemini image models) and display them in chat.\n"
        "---\n\n"
        "# image-generator\n\n"
        "Procedural body the list_skills tool must not use as the short description.\n",
        encoding="utf-8",
    )

    discovered = _discover_skills(skills)
    ex = CoreToolExecutor(
        workspace_root=root,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
    )
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(call_id="1", name="list_skills", args={}),
            ctx=_ctx(skills=discovered),
        )
    )
    assert err is None and out is not None
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["skills"] == [
        {
            "name": "image-generator",
            "description": (
                "Generate images with Vertex AI Nano Banana Pro (Gemini image models) and display them in chat."
            ),
        }
    ]
    assert payload["skills"][0]["description"] != "# image-generator"


def _sibling_skills_agent(tmp_path: Path, *, link: bool) -> tuple[Path, Path]:
    """``workspace/`` and ``skills/`` as siblings, optionally with ``workspace/skills -> ../skills``."""
    agent = tmp_path / "agent"
    ws = agent / "workspace"
    ws.mkdir(parents=True)
    skills = agent / "skills"
    (skills / "pr-ledger").mkdir(parents=True)
    (skills / "pr-ledger" / "SKILL.md").write_text("# pr-ledger\n\nLEDGER_BODY\n", encoding="utf-8")
    (agent / ".env").write_text("CANARY_SECRET\n", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("CANARY_SECRET\n", encoding="utf-8")
    (skills / "escape").symlink_to(outside, target_is_directory=True)
    if link:
        (ws / "skills").symlink_to("../skills", target_is_directory=True)
    return ws, skills


async def _call(
    ex: CoreToolExecutor, name: str, args: dict[str, object]
) -> tuple[str | None, str | None]:
    return unwrap_tool_execution_result(
        await ex.execute(call=ToolCall(call_id="1", name=name, args=args), ctx=_ctx(skills=[]))
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("link", [False, True])
async def test_list_skills_advertises_skills_mount_readable_without_approval(
    tmp_path: Path, link: bool
) -> None:
    ws, skills = _sibling_skills_agent(tmp_path, link=link)
    ex = CoreToolExecutor(workspace_root=ws, memory=None, skills_path=skills, mcp=_NoMCP())

    out, err = await _call(ex, "list_skills", {})
    assert err is None and out is not None
    advertised = json.loads(out)["skills_path"]
    assert advertised == "skills"

    path = f"{advertised}/pr-ledger/SKILL.md"
    decision = await PathGrantInspector(workspace_root=ws).check(
        InspectorToolCall("1", "read_file", {"path": path}), _ctx()
    )
    assert decision.kind == "allow"
    out, err = await _call(ex, "read_file", {"path": path})
    assert err is None and out is not None and "LEDGER_BODY" in out

    out, err = await _call(ex, "run_command", {"argv": ["cat", path]})
    assert err is None and out is not None and "LEDGER_BODY" in out


@pytest.mark.asyncio
@pytest.mark.parametrize("link", [False, True])
async def test_writes_under_advertised_skills_path_stay_read_only(
    tmp_path: Path, link: bool
) -> None:
    ws, skills = _sibling_skills_agent(tmp_path, link=link)
    ex = CoreToolExecutor(workspace_root=ws, memory=None, skills_path=skills, mcp=_NoMCP())
    skill_md = skills / "pr-ledger" / "SKILL.md"
    before = skill_md.read_bytes()

    for name, args in (
        ("write_file", {"path": "skills/pr-ledger/new.md", "content": "x"}),
        (
            "replace_in_file",
            {"path": "skills/pr-ledger/SKILL.md", "old_string": "LEDGER", "new_string": "X"},
        ),
        (
            "apply_patch",
            {
                "patch_text": "*** Begin Patch\n*** Add File: skills/pr-ledger/p.md\n+x\n*** End Patch\n"
            },
        ),
    ):
        out, err = await _call(ex, name, args)
        assert out is None and err is not None, name
        assert json.loads(err)["details"]["code"] == "skills_read_only", name

    assert skill_md.read_bytes() == before
    assert sorted(p.name for p in (skills / "pr-ledger").iterdir()) == ["SKILL.md"]


@pytest.mark.asyncio
@pytest.mark.parametrize("link", [False, True])
@pytest.mark.parametrize(
    ("tool", "path", "code"),
    [
        ("read_file", "skills/escape/secret.txt", "path_escape"),
        ("read_file", "skills/../../.env", "invalid_path"),
        ("run_command", "skills/escape/secret.txt", "path_escape"),
        ("run_command", "skills/../../.env", "invalid_path"),
        ("run_command", "skills/../.env", "path_escape"),
        ("run_command", "./skills/../.env", "path_escape"),
    ],
)
async def test_escapes_from_skills_path_are_rejected(
    tmp_path: Path, link: bool, tool: str, path: str, code: str
) -> None:
    ws, skills = _sibling_skills_agent(tmp_path, link=link)
    ex = CoreToolExecutor(workspace_root=ws, memory=None, skills_path=skills, mcp=_NoMCP())
    args: dict[str, object] = {"path": path} if tool == "read_file" else {"argv": ["cat", path]}

    out, err = await _call(ex, tool, args)

    assert out is None and err is not None
    assert json.loads(err)["details"]["code"] == code
    assert "CANARY_SECRET" not in err


@pytest.mark.asyncio
async def test_run_command_cat_under_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_dir = tmp_path / "agent"
    ws = agent_dir / "workspace"
    ws.mkdir(parents=True)
    mem = agent_dir / "memory"
    mem.mkdir(parents=True)
    (mem / "f.md").write_text("inside", encoding="utf-8")
    skills = ws / "skills"
    skills.mkdir()
    monkeypatch.chdir(ws)
    ex = CoreToolExecutor(
        workspace_root=ws,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
    )
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="1",
                name="run_command",
                args={"argv": ["cat", "../memory/f.md"]},
            ),
            ctx=_ctx(),
        )
    )
    assert err is None and out is not None and "inside" in out


@pytest.mark.asyncio
async def test_run_command_mempalace_is_blocked_when_memory_unavailable(tmp_path: Path) -> None:
    skills = tmp_path / "skills"
    skills.mkdir()
    ex = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=None,
        skills_path=skills,
        mcp=_NoMCP(),
    )

    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="memory-disabled",
                name="run_command",
                args={"argv": ["mempalace", "search", "private"]},
            ),
            ctx=_ctx(),
        )
    )

    assert out is None and err is not None
    payload = json.loads(err)
    assert payload["error_kind"] == "policy"
    assert "unavailable" in payload["message"].lower()


@pytest.mark.asyncio
async def test_run_command_drops_mempalace_capability_when_memory_unavailable(
    tmp_path: Path,
) -> None:
    skills = tmp_path / "skills"
    skills.mkdir()
    ex = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=None,
        skills_path=skills,
        mcp=_NoMCP(),
    )

    assert "mempalace" not in ex._run_cmd_allowed_commands
    assert "mempalace" not in ex._terminal.allowed_commands


@pytest.mark.skipif(
    not isolation_support().available,
    reason=f"host cannot isolate filesystems: {isolation_support().detail}",
)
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("call_id", "argv_template"),
    [
        ("shell-variable", ["bash", "-c", 'p={secret}; cat "$p"']),
        ("interpreter-io", ["python", "-c", "print(open({secret!r}).read())"]),
        ("nested-launcher", ["bash", "-c", "cat {secret}"]),
    ],
)
async def test_disabled_memory_is_unreachable_through_launchers(
    tmp_path: Path, call_id: str, argv_template: list[str]
) -> None:
    """Shells and interpreters can build any path, so the palace must be hidden."""
    workspace = tmp_path / "workspace"
    skills = workspace / "skills"
    skills.mkdir(parents=True)
    secret = tmp_path / "memory" / "private.txt"
    secret.parent.mkdir()
    secret.write_text("PRIVATE-CONTENT", encoding="utf-8")
    ex = CoreToolExecutor(
        workspace_root=workspace,
        memory=None,
        skills_path=skills,
        mcp=_NoMCP(),
        run_command_allowed_path_prefixes=[str(tmp_path)],
    )

    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id=call_id,
                name="run_command",
                args={"argv": [part.format(secret=str(secret)) for part in argv_template]},
            ),
            ctx=dataclasses.replace(_ctx(), user_id="u"),
        )
    )

    assert "PRIVATE-CONTENT" not in (out or "") + (err or "")


@pytest.mark.skipif(
    not isolation_support().available,
    reason=f"host cannot isolate filesystems: {isolation_support().detail}",
)
@pytest.mark.asyncio
async def test_disabled_memory_hides_faas_palace_under_temp_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Serverless deployments put the palace in /tmp, which is not a safe zone."""
    workspace = tmp_path / "workspace"
    skills = workspace / "skills"
    skills.mkdir(parents=True)
    faas_palace = tmp_path / "faas" / "memory"
    faas_palace.mkdir(parents=True)
    (faas_palace / "private.txt").write_text("PRIVATE-CONTENT", encoding="utf-8")
    monkeypatch.setenv("MEMORY_STORAGE_URI", f"local://{faas_palace}")
    ex = CoreToolExecutor(
        workspace_root=workspace,
        memory=None,
        skills_path=skills,
        mcp=_NoMCP(),
        run_command_allowed_path_prefixes=[str(tmp_path)],
    )

    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="faas-palace",
                name="run_command",
                args={"argv": ["bash", "-c", f"cat {faas_palace}/private.txt"]},
            ),
            ctx=dataclasses.replace(_ctx(), user_id="u"),
        )
    )

    assert "PRIVATE-CONTENT" not in (out or "") + (err or "")


@pytest.mark.skipif(
    not isolation_support().available,
    reason=f"host cannot isolate filesystems: {isolation_support().detail}",
)
@pytest.mark.asyncio
async def test_enabled_memory_remains_readable_through_launchers(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    skills = workspace / "skills"
    skills.mkdir(parents=True)
    secret = tmp_path / "memory" / "private.txt"
    secret.parent.mkdir()
    secret.write_text("PRIVATE-CONTENT", encoding="utf-8")
    ex = CoreToolExecutor(
        workspace_root=workspace,
        memory=_mem_sub(tmp_path / "memory"),
        skills_path=skills,
        mcp=_NoMCP(),
        run_command_allowed_path_prefixes=[str(tmp_path)],
    )

    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="memory-enabled-read",
                name="run_command",
                args={"argv": ["bash", "-c", f"cat {secret}"]},
            ),
            ctx=dataclasses.replace(_ctx(), user_id="u"),
        )
    )

    assert err is None and out is not None
    assert "PRIVATE-CONTENT" in out


@pytest.mark.asyncio
async def test_run_command_memory_path_is_blocked_when_memory_unavailable(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    private = tmp_path / "memory" / "private.txt"
    private.parent.mkdir()
    private.write_text("PRIVATE-CONTENT", encoding="utf-8")
    skills = workspace / "skills"
    skills.mkdir()
    ex = CoreToolExecutor(
        workspace_root=workspace,
        memory=None,
        skills_path=skills,
        mcp=_NoMCP(),
    )

    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="memory-path-disabled",
                name="run_command",
                args={"argv": ["cat", "../memory/private.txt"]},
            ),
            ctx=dataclasses.replace(_ctx(), user_id="u"),
        )
    )

    assert out is None and err is not None
    payload = json.loads(err)
    assert payload["error_kind"] == "policy"
    assert "PRIVATE-CONTENT" not in err
    assert "../memory/private.txt" in payload["message"]


@pytest.mark.asyncio
async def test_direct_mempalace_route_is_owned_by_each_executor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monkeybot.core.tools.terminal import ExecutionResult, TerminalExecutor

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    skills = workspace / "skills"
    skills.mkdir()
    palace_a = _mem_sub(tmp_path / "memory-a")
    palace_b = _mem_sub(tmp_path / "memory-b")
    seen: list[dict[str, str]] = []

    async def fake_execute(
        self,
        command,
        args,
        timeout=60,
        *,
        cwd=None,
        env_overrides=None,
        extra_allowed_commands=None,
        extra_allowed_paths=None,
        jail_roots=None,
    ):
        del (
            self,
            command,
            args,
            timeout,
            cwd,
            extra_allowed_commands,
            extra_allowed_paths,
            jail_roots,
        )
        seen.append(dict(env_overrides or {}))
        return ExecutionResult(stdout="ok", stderr="", exit_code=0)

    monkeypatch.setattr(TerminalExecutor, "execute", fake_execute)
    monkeypatch.setenv("MEMPALACE_PALACE_PATH", str(palace_b.palace_path))
    executor_a = CoreToolExecutor(
        workspace_root=workspace,
        memory=palace_a,
        skills_path=skills,
        mcp=_NoMCP(),
    )
    executor_b = CoreToolExecutor(
        workspace_root=workspace,
        memory=palace_b,
        skills_path=skills,
        mcp=_NoMCP(),
    )

    for executor, call_id in ((executor_a, "palace-a"), (executor_b, "palace-b")):
        out, err = unwrap_tool_execution_result(
            await executor.execute(
                call=ToolCall(
                    call_id=call_id,
                    name="run_command",
                    args={"argv": ["mempalace", "search", "query"]},
                ),
                ctx=dataclasses.replace(_ctx(), user_id="u"),
            )
        )
        assert err is None and out is not None

    assert [entry["MEMPALACE_PALACE_PATH"] for entry in seen] == [
        str(palace_a.palace_path),
        str(palace_b.palace_path),
    ]
    assert seen[0]["MEMPALACE_PALACE_PATH"] != str(palace_b.palace_path)


@pytest.mark.asyncio
async def test_direct_mempalace_gets_no_toolchain_cache_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monkeybot.core.tools.terminal import ExecutionResult, TerminalExecutor

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    skills = workspace / "skills"
    skills.mkdir()
    palace = _mem_sub(tmp_path / "memory")
    seen: list[dict[str, str]] = []

    async def fake_execute(self, command, args, timeout=60, **kwargs):
        del self, command, args, timeout
        seen.append(dict(kwargs.get("env_overrides") or {}))
        return ExecutionResult(stdout="ok", stderr="", exit_code=0)

    monkeypatch.setattr(TerminalExecutor, "execute", fake_execute)
    monkeypatch.setattr(
        "monkeybot.core.tools.core_tool_executor.isolation_support",
        lambda: IsolationSupport("sandbox-exec", "test"),
    )
    executor = CoreToolExecutor(
        workspace_root=workspace,
        memory=palace,
        skills_path=skills,
        mcp=_NoMCP(),
    )
    out, err = unwrap_tool_execution_result(
        await executor.execute(
            call=ToolCall(
                call_id="palace",
                name="run_command",
                args={"argv": ["mempalace", "search", "query"]},
            ),
            ctx=dataclasses.replace(_ctx(), user_id="u"),
        )
    )
    assert err is None and out is not None
    # The tool-cache is workspace-writable, and in Docker sandbox mode the
    # container can write it while mempalace runs on the host: a uv-bin entry
    # on PATH would let a planted `mempalace` script win `shutil.which`.
    assert set(seen[0]) == {"MEMPALACE_PALACE_PATH", "MEMPALACE_BACKEND"}


@pytest.mark.asyncio
async def test_only_mempalace_can_read_the_chroma_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monkeybot.core.tools.terminal import ExecutionResult, TerminalExecutor

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    skills = workspace / "skills"
    skills.mkdir()
    palace = _mem_sub(tmp_path / "memory")
    model_dir = (tmp_path / "chroma-model").resolve()
    model_dir.mkdir()
    seen: list[JailRoots] = []

    async def fake_execute(self, command, args, timeout=60, **kwargs):
        del self, command, args, timeout
        seen.append(kwargs["jail_roots"])
        return ExecutionResult(stdout="ok", stderr="", exit_code=0)

    monkeypatch.setattr(TerminalExecutor, "execute", fake_execute)
    monkeypatch.setattr(
        "monkeybot.core.tools.core_tool_executor.isolation_support",
        lambda: IsolationSupport("sandbox-exec", "test"),
    )
    monkeypatch.setattr(
        "monkeybot.core.tools.core_tool_executor.chroma_onnx_model_dirs",
        lambda: (model_dir,),
    )
    executor = CoreToolExecutor(
        workspace_root=workspace,
        memory=palace,
        skills_path=skills,
        mcp=_NoMCP(),
    )
    for call_id, argv in (("palace", ["mempalace", "search", "query"]), ("echo", ["echo", "ok"])):
        out, err = unwrap_tool_execution_result(
            await executor.execute(
                call=ToolCall(call_id=call_id, name="run_command", args={"argv": argv}),
                ctx=dataclasses.replace(_ctx(), user_id="u"),
            )
        )
        assert err is None and out is not None

    assert model_dir in seen[0].read_only
    assert model_dir not in seen[1].read_only


@pytest.mark.asyncio
async def test_run_command_points_toolchain_caches_at_the_granted_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monkeybot.core.tools.terminal import ExecutionResult, TerminalExecutor

    monkeypatch.setenv("MONKEYBOT_HOME", str(tmp_path / "app"))
    for key in ("XDG_CACHE_HOME", "UV_CACHE_DIR", "PLAYWRIGHT_BROWSERS_PATH", "MPLCONFIGDIR"):
        monkeypatch.delenv(key, raising=False)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    skills = workspace / "skills"
    skills.mkdir()
    seen: dict[str, object] = {}

    async def fake_execute(
        self,
        command,
        args,
        timeout=60,
        *,
        cwd=None,
        env_overrides=None,
        extra_allowed_commands=None,
        extra_allowed_paths=None,
        jail_roots=None,
    ):
        del self, command, args, timeout, cwd, extra_allowed_commands, extra_allowed_paths
        seen["env"] = dict(env_overrides or {})
        seen["roots"] = jail_roots
        return ExecutionResult(stdout="ok", stderr="", exit_code=0)

    monkeypatch.setattr(TerminalExecutor, "execute", fake_execute)
    monkeypatch.setattr(
        "monkeybot.core.tools.core_tool_executor.isolation_support",
        lambda: IsolationSupport("sandbox-exec", "test"),
        raising=False,
    )
    executor = CoreToolExecutor(
        workspace_root=workspace,
        memory=None,
        skills_path=skills,
        mcp=_NoMCP(),
    )
    out, err = unwrap_tool_execution_result(
        await executor.execute(
            call=ToolCall(
                call_id="cache",
                name="run_command",
                args={"argv": ["echo", "ok"]},
            ),
            ctx=_ctx(),
        )
    )
    assert err is None and out is not None
    cache = (workspace / ".monkeybot" / "tool-cache").resolve()
    roots = seen["roots"]
    assert roots is not None
    assert cache in roots.read_write
    env = seen["env"]
    assert isinstance(env, dict)
    assert env["UV_CACHE_DIR"] == str(cache / "uv")
    assert env["PLAYWRIGHT_BROWSERS_PATH"] == str(cache / "playwright")
    assert env["MPLCONFIGDIR"] == str(cache / "matplotlib")
    assert env["XDG_CACHE_HOME"] == str(cache / "xdg")
    # uv tool binaries resolve after the interpreter's own bin dir.
    path_parts = env["PATH"].split(os.pathsep)
    assert path_parts[-1] == str(cache / "uv-bin")
    assert path_parts[0] == str(Path(sys.executable).resolve().parent)


@pytest.mark.asyncio
async def test_run_command_leaves_caches_alone_when_the_jail_fails_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monkeybot.core.tools.terminal import ExecutionResult, TerminalExecutor

    for key in ("XDG_CACHE_HOME", "UV_CACHE_DIR", "PLAYWRIGHT_BROWSERS_PATH", "MPLCONFIGDIR"):
        monkeypatch.delenv(key, raising=False)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    skills = workspace / "skills"
    skills.mkdir()
    seen: dict[str, object] = {}

    async def fake_execute(self, command, args, timeout=60, **kwargs):
        del self, command, args, timeout
        seen["env"] = dict(kwargs.get("env_overrides") or {})
        return ExecutionResult(stdout="ok", stderr="", exit_code=0)

    monkeypatch.setattr(TerminalExecutor, "execute", fake_execute)
    # No jail mechanism: commands run unwrapped and ~/.cache is reachable,
    # so redirecting would only throw away warm caches.
    monkeypatch.setattr(
        "monkeybot.core.tools.core_tool_executor.isolation_support",
        lambda: IsolationSupport("none", "no sandbox-exec"),
        raising=False,
    )
    executor = CoreToolExecutor(
        workspace_root=workspace,
        memory=None,
        skills_path=skills,
        mcp=_NoMCP(),
    )
    out, err = unwrap_tool_execution_result(
        await executor.execute(
            call=ToolCall(call_id="cache", name="run_command", args={"argv": ["echo", "ok"]}),
            ctx=_ctx(),
        )
    )
    assert err is None and out is not None
    env = seen["env"]
    assert isinstance(env, dict)
    for key in ("XDG_CACHE_HOME", "UV_CACHE_DIR", "PLAYWRIGHT_BROWSERS_PATH", "PATH"):
        assert key not in env


@pytest.mark.skipif(
    not isolation_support().available,
    reason=f"host cannot isolate filesystems: {isolation_support().detail}",
)
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["bash", "-c", "echo shell-ok"], "shell-ok"),
        (["python", "-c", "print('python-ok')"], "python-ok"),
        # git needs its own ~/.gitconfig even for --version; the workspace
        # jail carves out that one file by name (fs_isolation.py
        # _HOME_DOTFILE_READ_EXCEPTIONS) precisely so this keeps working.
        (["git", "--version"], "git version"),
        (["uv", "--version"], "uv "),
    ],
)
async def test_run_command_launchers_remain_available_without_memory(
    tmp_path: Path,
    argv: list[str],
    expected: str,
) -> None:
    skills = tmp_path / "skills"
    skills.mkdir()
    ex = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=None,
        skills_path=skills,
        mcp=_NoMCP(),
    )

    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="memory-unavailable",
                name="run_command",
                args={"argv": argv},
            ),
            ctx=_ctx(),
        )
    )

    assert err is None and out is not None
    payload = json.loads(out)
    assert payload["ok"] is True
    assert expected in payload["stdout"]


@pytest.mark.skipif(
    not isolation_support().available,
    reason=f"host cannot isolate filesystems: {isolation_support().detail}",
)
@pytest.mark.asyncio
async def test_run_command_gh_needs_its_own_credential_file_under_the_jail(tmp_path: Path) -> None:
    """Intentional, not a bug: `gh` reads its own auth config
    (`~/.config/gh/hosts.yml`, which can hold a plaintext OAuth token on
    setups that don't use the keychain) unconditionally on startup. The
    workspace jail denies $HOME by default and does not carve this out —
    unlike `~/.gitconfig` (name/email/aliases only), `gh`'s config is
    credential-adjacent, matching the denylist philosophy already
    established in `computer/safety.py`. `gh` failing here is the jail
    working as designed, not a regression to fix."""
    skills = tmp_path / "skills"
    skills.mkdir()
    ex = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=None,
        skills_path=skills,
        mcp=_NoMCP(),
    )

    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="gh-denied", name="run_command", args={"argv": ["gh", "--version"]}
            ),
            ctx=_ctx(),
        )
    )

    assert err is None and out is not None
    payload = json.loads(out)
    assert payload["ok"] is False


@pytest.mark.asyncio
async def test_run_command_blocked_command_returns_policy_envelope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data" / "memory").mkdir(parents=True)
    mem = tmp_path / "data" / "memory"
    skills = tmp_path / "skills"
    skills.mkdir()
    ex = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
    )
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="1",
                name="run_command",
                args={"argv": ["curl", "http://example.com"]},
            ),
            ctx=_ctx(),
        )
    )
    assert out is None and err is not None
    payload = json.loads(err)
    assert payload["ok"] is False
    assert payload["error_kind"] == "policy"
    assert "curl" in payload["message"].lower() or "not allowed" in payload["message"].lower()
    assert "example_argv" in payload["details"]
    assert "allowed_commands" in payload["details"]


@pytest.mark.asyncio
async def test_run_command_uv_allowed_by_binary_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``uv`` is on the binary allowlist; install subcommands are blocked by deny_patterns in the loop inspector."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data" / "memory").mkdir(parents=True)
    mem = tmp_path / "data" / "memory"
    skills = tmp_path / "skills"
    skills.mkdir()
    ex = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
    )
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="1",
                name="run_command",
                args={"argv": ["uv", "--version"]},
            ),
            ctx=_ctx(),
        )
    )
    assert out is not None and err is None
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["exit_code"] == 0


@pytest.mark.asyncio
async def test_run_command_turn_grant_allows_unlisted_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A binary approved this turn (``ctx.turn_command_grants``) bypasses the
    static allowlist for this call, without needing a durable grant."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data" / "memory").mkdir(parents=True)
    mem = tmp_path / "data" / "memory"
    skills = tmp_path / "skills"
    skills.mkdir()
    ex = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
    )
    ctx = _ctx()
    ctx.turn_command_grants.add("date")
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(call_id="1", name="run_command", args={"argv": ["date"]}),
            ctx=ctx,
        )
    )
    assert err is None and out is not None
    payload = json.loads(out)
    assert payload["ok"] is True


@pytest.mark.asyncio
async def test_run_command_durable_grant_allows_unlisted_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A binary durably granted via ``grants.json`` bypasses the static
    allowlist without any per-turn state."""
    from monkeybot.core.tools.grant_store import add_command_grant

    monkeypatch.chdir(tmp_path)
    (tmp_path / "data" / "memory").mkdir(parents=True)
    mem = tmp_path / "data" / "memory"
    skills = tmp_path / "skills"
    skills.mkdir()
    grants_path = tmp_path / "grants.json"
    add_command_grant(grants_path, command="date", created_at="2026-01-01T00:00:00+00:00")
    ex = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
        grants_path=grants_path,
    )
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(call_id="1", name="run_command", args={"argv": ["date"]}),
            ctx=_ctx(),
        )
    )
    assert err is None and out is not None
    payload = json.loads(out)
    assert payload["ok"] is True


@pytest.mark.asyncio
async def test_run_command_no_grant_still_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sanity check for the two tests above: with neither a turn grant nor a
    durable grant, the same unlisted binary is still blocked."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data" / "memory").mkdir(parents=True)
    mem = tmp_path / "data" / "memory"
    skills = tmp_path / "skills"
    skills.mkdir()
    ex = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
    )
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(call_id="1", name="run_command", args={"argv": ["date"]}),
            ctx=_ctx(),
        )
    )
    assert out is None and err is not None
    payload = json.loads(err)
    assert payload["ok"] is False
    assert payload["error_kind"] == "policy"


@pytest.mark.asyncio
async def test_run_command_blocked_path_returns_policy_envelope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data" / "memory").mkdir(parents=True)
    mem = tmp_path / "data" / "memory"
    skills = tmp_path / "skills"
    skills.mkdir()
    ex = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
    )
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="1",
                name="run_command",
                args={"argv": ["cat", "../forbidden/x.txt"]},
            ),
            ctx=_ctx(),
        )
    )
    assert out is None and err is not None
    payload = json.loads(err)
    assert payload["ok"] is False
    assert payload["error_kind"] == "policy"
    assert "allowed_path_prefixes" in payload["details"]


@pytest.mark.asyncio
async def test_run_command_malformed_args_returns_validation_envelope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    ex = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
    )
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(call_id="1", name="run_command", args={}),
            ctx=_ctx(),
        )
    )
    assert out is None and err is not None
    payload = json.loads(err)
    assert payload["ok"] is False
    assert payload["error_kind"] == "validation"
    assert "example" in payload["details"]


@pytest.mark.asyncio
async def test_run_command_cwd_forwards_workspace_subdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import AsyncMock, MagicMock

    from monkeybot.core.tools.terminal import ExecutionResult

    monkeypatch.chdir(tmp_path)
    sub = tmp_path / "pkg"
    sub.mkdir()
    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    terminal = MagicMock()
    terminal.allowed_commands = ("pwd",)
    terminal.allowed_path_prefixes = ("./",)
    terminal.execute = AsyncMock(
        return_value=ExecutionResult(exit_code=0, stdout=str(sub), stderr="")
    )
    terminal.aclose = AsyncMock()
    ex = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
        terminal=terminal,
    )
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="1",
                name="run_command",
                args={"argv": ["pwd"], "cwd": "pkg"},
            ),
            ctx=_ctx(),
        )
    )
    assert err is None and out is not None
    terminal.execute.assert_awaited_once()
    assert terminal.execute.await_args.kwargs["cwd"] == sub.resolve()


@pytest.mark.asyncio
async def test_run_command_cwd_escape_returns_validation_envelope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    ex = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
    )
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="1",
                name="run_command",
                args={"argv": ["pwd"], "cwd": "../outside"},
            ),
            ctx=_ctx(),
        )
    )
    assert out is None and err is not None
    payload = json.loads(err)
    assert payload["ok"] is False
    assert payload["error_kind"] == "validation"
    assert payload["details"]["code"] == "invalid_cwd"


@pytest.mark.asyncio
async def test_run_command_file_not_found_envelope_includes_argv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import AsyncMock, MagicMock

    monkeypatch.chdir(tmp_path)
    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    terminal = MagicMock()
    terminal.allowed_commands = ("python3",)
    terminal.allowed_path_prefixes = ("./",)
    terminal.execute = AsyncMock(
        side_effect=FileNotFoundError(
            "Executable 'python3' not found on PATH (python3). "
            "For mempalace, the gateway Python must have the mempalace package."
        )
    )
    terminal.aclose = AsyncMock()
    ex = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
        terminal=terminal,
    )
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="1",
                name="run_command",
                args={"argv": ["python3", "-c", "print(1)"]},
            ),
            ctx=_ctx(),
        )
    )
    assert out is None and err is not None
    payload = json.loads(err)
    assert payload["ok"] is False
    assert payload["error_kind"] == "runtime"
    assert payload["details"]["command"] == "python3"
    assert payload["details"]["argv"] == ["-c", "print(1)"]


@pytest.mark.asyncio
async def test_run_command_timeout_hint_rejects_timeout_bump_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Timeout guidance must not push 'raise timeout and retry the same argv'."""
    from unittest.mock import AsyncMock, MagicMock

    from monkeybot.core.tools.terminal import CommandTimeoutError

    monkeypatch.chdir(tmp_path)
    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    terminal = MagicMock()
    terminal.allowed_commands = ("python3",)
    terminal.allowed_path_prefixes = ("./",)
    terminal.execute = AsyncMock(
        side_effect=CommandTimeoutError(
            "Command exceeded 300s timeout",
            timeout=300,
            stdout="creating database test_epsilon_test\n",
            stderr="still migrating…\n",
        )
    )
    terminal.aclose = AsyncMock()
    ex = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
        terminal=terminal,
    )
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="1",
                name="run_command",
                args={"argv": ["python3", "-m", "pytest"], "timeout": 300},
            ),
            ctx=_ctx(),
        )
    )
    assert out is None and err is not None
    payload = json.loads(err)
    assert payload["ok"] is False
    assert payload["error_kind"] == "runtime"
    assert "300s" in payload["message"]
    hint = payload["hint"].lower()
    assert "partial state" in hint or "left partial" in hint
    assert "not a valid recovery" in hint
    assert "larger timeout" in hint
    assert "increase" not in hint
    assert "read_file" in hint
    details = payload["details"]
    assert "example" not in details
    assert "avoid" not in details
    assert "prefer" not in details
    spill_rel = details["partial_output_path"]
    assert spill_rel.endswith("-timeout.txt")
    assert details["stdout_chars"] > 0
    assert details["stderr_chars"] > 0
    assert "test_epsilon_test" in details["partial_output_tail"]
    # Full streams live on disk — not dumped as the error body.
    spill_body = (tmp_path / spill_rel).read_text(encoding="utf-8")
    assert "test_epsilon_test" in spill_body
    assert "still migrating" in spill_body
    assert spill_rel in payload["hint"]


@pytest.mark.asyncio
async def test_run_command_timeout_spills_partial_output_from_real_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end: killed process output is spilled; envelope points at the path."""
    monkeypatch.chdir(tmp_path)
    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    ex = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
    )
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="to1",
                name="run_command",
                args={
                    "argv": [
                        "python3",
                        "-c",
                        "import sys, time; print('before-hang', flush=True); time.sleep(60)",
                    ],
                    "timeout": 1,
                },
            ),
            ctx=_ctx(),
        )
    )
    assert out is None and err is not None
    payload = json.loads(err)
    assert payload["error_kind"] == "runtime"
    spill_rel = payload["details"]["partial_output_path"]
    spill_text = (tmp_path / spill_rel).read_text(encoding="utf-8")
    assert "before-hang" in spill_text
    assert "before-hang" in payload["details"].get("partial_output_tail", "")
    # Envelope itself stays small — no multi-MB dump of streams at top level.
    assert "before-hang" not in payload["message"]
    assert len(json.dumps(payload)) < 8_000


@pytest.mark.asyncio
async def test_run_command_large_output_keeps_exit_code_and_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Big streams must not hide exit_code/stderr/tail behind a raw-JSON prefix."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "mem").mkdir()
    (tmp_path / "skills").mkdir()
    ex = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=_mem_sub(tmp_path / "mem"),
        skills_path=tmp_path / "skills",
        mcp=_NoMCP(),
    )
    script = (
        "import sys\n"
        "print('x' * 200000)\n"
        "print('=== 1 failed, 4 passed in 0.12s ===')\n"
        "sys.stderr.write('E   AssertionError: boom\\n')\n"
        "sys.exit(3)\n"
    )
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="big1", name="run_command", args={"argv": ["python3", "-c", script]}
            ),
            ctx=_ctx(),
        )
    )
    assert err is None and out is not None
    payload = json.loads(out)  # must stay valid JSON, not a truncated prefix
    assert payload["ok"] is False
    assert payload["exit_code"] == 3
    assert "1 failed, 4 passed" in payload["stdout_tail"]
    assert "AssertionError: boom" in payload["stderr_tail"]
    assert payload["stdout_chars"] > 200000
    assert len(out) < 32_768
    spilled = (tmp_path / payload["output_path"]).read_text(encoding="utf-8")
    assert "exit_code=3" in spilled
    assert "1 failed, 4 passed" in spilled
    assert "x" * 200000 in spilled


@pytest.mark.asyncio
async def test_run_command_allows_workspace_relative_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``pytest ./tests`` style argv: ``./`` and workspace-absolute paths are the agent's tree."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "mem").mkdir()
    (tmp_path / "skills").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_ops.py").write_text("x\n", encoding="utf-8")
    ex = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=_mem_sub(tmp_path / "mem"),
        skills_path=tmp_path / "skills",
        mcp=_NoMCP(),
    )

    async def run(argv: list[str]) -> tuple[str | None, str | None]:
        return unwrap_tool_execution_result(
            await ex.execute(
                call=ToolCall(call_id="p", name="run_command", args={"argv": argv}),
                ctx=_ctx(),
            )
        )

    for argv in (["ls", "./tests"], ["ls", str(tmp_path / "tests")]):
        out, err = await run(argv)
        assert err is None and out is not None, argv
        assert "test_ops.py" in json.loads(out)["stdout"]

    (tmp_path / ".env").write_text("K=v\n", encoding="utf-8")
    for argv in (["cat", "../outside.txt"], ["cat", "./.env"], ["cat", str(tmp_path / ".env")]):
        out, err = await run(argv)
        assert out is None and err is not None, argv
        assert json.loads(err)["error_kind"] == "policy"


@pytest.mark.asyncio
async def test_run_command_small_output_is_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "mem").mkdir()
    (tmp_path / "skills").mkdir()
    ex = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=_mem_sub(tmp_path / "mem"),
        skills_path=tmp_path / "skills",
        mcp=_NoMCP(),
    )
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="small1",
                name="run_command",
                args={"argv": ["python3", "-c", "print('hi')"]},
            ),
            ctx=_ctx(),
        )
    )
    assert err is None and out is not None
    assert json.loads(out) == {"ok": True, "stdout": "hi\n", "stderr": "", "exit_code": 0}


@pytest.mark.asyncio
async def test_unknown_tool(tmp_path: Path) -> None:
    ex = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=_mem_sub(tmp_path / "m"),
        skills_path=tmp_path / "s",
        mcp=_NoMCP(),
    )
    (tmp_path / "s").mkdir(exist_ok=True)
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(call_id="1", name="not_a_real_tool", args={}),
            ctx=_ctx(),
        )
    )
    assert out is None and err is not None
    err_obj = json.loads(err)
    assert err_obj["ok"] is False
    assert err_obj["error_kind"] == "runtime"
    assert "unknown tool" in err_obj["message"]


@pytest.mark.asyncio
async def test_task_tool_aggregates_subagent_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monkeybot.core.runtime.events import (
        AssistantDelta,
        ToolCallResult,
        ToolCallStarted,
        TurnComplete,
        UsageTotals,
    )

    async def fake_spawn(
        script: str,
        envelope: object,
        *,
        scratch_dir: object,
        subprocess_exec: object | None = None,
        on_event: object | None = None,
    ):
        del script, scratch_dir, subprocess_exec, on_event
        assert envelope.task == "do the thing"
        assert "ctx line" in envelope.context
        assert envelope.memory_storage_uri.startswith("local://")
        yield ToolCallStarted(request_id="r", tool="search", label="search", args={})
        yield ToolCallResult(request_id="r", tool="search", result="hit one", error=None)
        yield AssistantDelta(request_id="r", delta="partial")
        yield AssistantDelta(request_id="r", delta=" answer")
        yield TurnComplete(
            request_id="r",
            usage=UsageTotals(
                input_tokens=3,
                output_tokens=2,
                cached_tokens=0,
                cost_usd=0.0,
                duration_ms=10,
                estimated_prompt_tokens=0,
            ),
        )

    monkeypatch.setattr("monkeybot.core.tools.core_tool_executor.spawn_subagent", fake_spawn)

    root = tmp_path
    _stub_agent_md_for_tasks(root, monkeypatch)
    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    worker = root / "subagent_worker.py"
    worker.write_text("# placeholder for existence check\n", encoding="utf-8")
    monkeypatch.setenv("MONKEYBOT_SUBAGENT_SCRIPT", str(worker))

    ex = CoreToolExecutor(
        workspace_root=root,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
    )
    ctx = _ctx()
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="c99",
                name="task",
                args={"task": "do the thing", "context": "ctx line"},
            ),
            ctx=ctx,
        )
    )
    assert err is None and out is not None
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["final_message"] == "partial answer"
    assert "assistant_text" not in payload
    assert payload["tool_call_count"] == 1
    assert payload["tool_results"] == [{"tool": "search", "snippet": "hit one"}]
    assert payload["usage"]["input_tokens"] == 3


@pytest.mark.asyncio
async def test_task_tool_resolves_subagent_type_agent_md(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monkeybot.core.runtime.events import TurnComplete, UsageTotals

    agents = tmp_path / "monkeybot_config" / "agents"
    agents.mkdir(parents=True)
    impl_md = agents / "researcher.md"
    impl_md.write_text("# researcher persona\n", encoding="utf-8")
    default_md = tmp_path / "monkeybot_config" / "AGENT.md"
    default_md.write_text("# parent\n", encoding="utf-8")

    seen_agent_md: list[str | None] = []

    async def fake_spawn(
        script: str,
        envelope: object,
        *,
        scratch_dir: object,
        subprocess_exec: object | None = None,
        on_event: object | None = None,
        extra_env: dict[str, str] | None = None,
    ):
        del script, scratch_dir, subprocess_exec, on_event, extra_env
        assert envelope.subagent_type == "researcher"
        seen_agent_md.append(envelope.agent_md)
        yield TurnComplete(
            request_id="r",
            usage=UsageTotals(
                input_tokens=1,
                output_tokens=1,
                cached_tokens=0,
                cost_usd=0.0,
                duration_ms=1,
                estimated_prompt_tokens=0,
            ),
        )

    monkeypatch.setattr("monkeybot.core.tools.core_tool_executor.spawn_subagent", fake_spawn)

    root = tmp_path
    _stub_agent_md_for_tasks(root, monkeypatch)
    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    worker = root / "subagent_worker.py"
    worker.write_text("# placeholder\n", encoding="utf-8")
    monkeypatch.setenv("MONKEYBOT_SUBAGENT_SCRIPT", str(worker))
    monkeypatch.setenv("MONKEYBOT_AGENT_ROOT", str(tmp_path))

    registry = {
        "researcher": SubagentConfig(
            name="researcher",
            description="research",
            skills=[],
            agent_md="./monkeybot_config/agents/researcher.md",
        )
    }
    ex = CoreToolExecutor(
        workspace_root=root,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
        subagent_registry=registry,
    )
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="c-persona",
                name="task",
                args={"task": "research topic", "subagent_type": "researcher"},
            ),
            ctx=_ctx(),
        )
    )
    assert err is None and out is not None
    assert seen_agent_md == [str(impl_md.resolve())]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("persona_model", "persona_location", "expected_model", "expected_location"),
    [
        ("claude-haiku-5-5", "europe-west4", "claude-haiku-5-5", "europe-west4"),
        (None, None, "gemini-2.5-flash", None),
    ],
)
async def test_task_tool_persona_overrides_model_and_vertex_location(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    persona_model: str | None,
    persona_location: str | None,
    expected_model: str,
    expected_location: str | None,
) -> None:
    agents = tmp_path / "monkeybot_config" / "agents"
    agents.mkdir(parents=True)
    (agents / "scout.md").write_text("# scout\n", encoding="utf-8")
    (tmp_path / "monkeybot_config" / "AGENT.md").write_text("# parent\n", encoding="utf-8")
    seen: dict[str, object] = {}

    async def fake_run_inline(**kwargs: object) -> dict[str, object]:
        seen["model"] = kwargs["envelope"].model  # type: ignore[attr-defined]
        seen["location"] = kwargs["child_env"].get("VERTEX_AI_LOCATION")  # type: ignore[attr-defined]
        return {"ok": True, "errors": []}

    monkeypatch.setattr(
        "monkeybot.core.tools.core_tool_executor._run_inline_subagent_with_progress",
        fake_run_inline,
    )
    monkeypatch.delenv("VERTEX_AI_LOCATION", raising=False)
    _stub_agent_md_for_tasks(tmp_path, monkeypatch)
    (tmp_path / "mem").mkdir()
    (tmp_path / "skills").mkdir()
    worker = tmp_path / "subagent_worker.py"
    worker.write_text("# placeholder\n", encoding="utf-8")
    monkeypatch.setenv("MONKEYBOT_SUBAGENT_SCRIPT", str(worker))
    monkeypatch.setenv("MONKEYBOT_AGENT_ROOT", str(tmp_path))

    ex = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=_mem_sub(tmp_path / "mem"),
        skills_path=tmp_path / "skills",
        mcp=_NoMCP(),
        subagent_registry={
            "scout": SubagentConfig(
                name="scout",
                description="d",
                skills=[],
                agent_md="./monkeybot_config/agents/scout.md",
                model=persona_model,
                vertex_location=persona_location,
            )
        },
    )
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="c-model",
                name="task",
                args={"task": "look around", "subagent_type": "scout"},
            ),
            ctx=_ctx(),
        )
    )
    assert err is None and out is not None
    assert seen == {"model": expected_model, "location": expected_location}


@pytest.mark.asyncio
async def test_task_tool_unknown_subagent_type_returns_validation_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path
    mem = tmp_path / "mem"
    mem.mkdir(exist_ok=True)
    skills = tmp_path / "skills"
    skills.mkdir(exist_ok=True)
    worker = root / "subagent_worker.py"
    worker.write_text("# placeholder\n", encoding="utf-8")
    monkeypatch.setenv("MONKEYBOT_SUBAGENT_SCRIPT", str(worker))

    ex = CoreToolExecutor(
        workspace_root=root,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
        subagent_registry={},
    )
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="c-bad",
                name="task",
                args={"task": "work", "subagent_type": "nope"},
            ),
            ctx=_ctx(),
        )
    )
    assert out is None and err is not None
    payload = json.loads(err)
    assert payload["error_kind"] == "validation"
    assert "Unknown subagent_type" in payload["message"]


@pytest.mark.asyncio
async def test_task_tool_spawns_without_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monkeybot.core.runtime.events import TurnComplete, UsageTotals

    seen_uri: list[str] = []

    async def fake_spawn(
        script: str,
        envelope: object,
        *,
        scratch_dir: object,
        subprocess_exec: object | None = None,
        on_event: object | None = None,
    ):
        del script, scratch_dir, subprocess_exec, on_event
        assert envelope.memory_storage_uri == ""
        seen_uri.append(envelope.memory_storage_uri)
        yield TurnComplete(
            request_id="r",
            usage=UsageTotals(
                input_tokens=1,
                output_tokens=1,
                cached_tokens=0,
                cost_usd=0.0,
                duration_ms=1,
                estimated_prompt_tokens=0,
            ),
        )

    monkeypatch.setattr("monkeybot.core.tools.core_tool_executor.spawn_subagent", fake_spawn)

    root = tmp_path
    _stub_agent_md_for_tasks(root, monkeypatch)
    skills = tmp_path / "skills"
    skills.mkdir()
    worker = root / "subagent_worker.py"
    worker.write_text("# placeholder\n", encoding="utf-8")
    monkeypatch.setenv("MONKEYBOT_SUBAGENT_SCRIPT", str(worker))

    ex = CoreToolExecutor(
        workspace_root=root,
        memory=None,
        skills_path=skills,
        mcp=_NoMCP(),
    )
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(call_id="c1", name="task", args={"task": "summarize logs"}),
            ctx=_ctx(),
        )
    )
    assert err is None and out is not None
    assert seen_uri == [""]
    payload = json.loads(out)
    assert payload["ok"] is True


@pytest.mark.asyncio
async def test_task_tool_parent_cancel_stops_hanging_subagent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hang = asyncio.Event()

    async def fake_spawn(
        script: str,
        envelope: object,
        *,
        scratch_dir: object,
        subprocess_exec: object | None = None,
        on_event: object | None = None,
    ):
        del script, scratch_dir, subprocess_exec, on_event
        await hang.wait()
        if False:
            yield  # pragma: no cover

    monkeypatch.setattr("monkeybot.core.tools.core_tool_executor.spawn_subagent", fake_spawn)

    root = tmp_path
    _stub_agent_md_for_tasks(root, monkeypatch)
    mem = tmp_path / "mem"
    mem.mkdir(exist_ok=True)
    skills = tmp_path / "skills"
    skills.mkdir(exist_ok=True)
    worker = root / "subagent_worker.py"
    worker.write_text("# placeholder\n", encoding="utf-8")
    monkeypatch.setenv("MONKEYBOT_SUBAGENT_SCRIPT", str(worker))

    ex = CoreToolExecutor(
        workspace_root=root,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
    )
    parent_cancel = asyncio.Event()
    ctx = dataclasses.replace(_ctx(), cancelled=parent_cancel)

    exec_task = asyncio.create_task(
        ex.execute(
            call=ToolCall(
                call_id="c1",
                name="task",
                args={"task": "never finishes", "context": ""},
            ),
            ctx=ctx,
        )
    )
    await asyncio.sleep(0.05)
    parent_cancel.set()
    try:
        out, err = unwrap_tool_execution_result(await asyncio.wait_for(exec_task, timeout=5.0))
    finally:
        hang.set()

    assert err is None and out is not None
    payload = json.loads(out)
    assert payload["ok"] is False
    assert any("cancelled (parent)" in e for e in payload["errors"])


@pytest.mark.asyncio
async def test_write_spill_with_inventory_writes_full_payload(tmp_path: Path) -> None:
    from monkeybot.core.tools.spill_inventory import write_spill_with_inventory

    body = "x" * 25_000
    out = write_spill_with_inventory(body, tmp_path, "th1", "call-1", tool_name="run_command")
    spill = tmp_path / ".monkeybot" / "spill" / "th1" / "call-1.txt"
    assert spill.read_text(encoding="utf-8") == body
    assert body not in out
    assert "Spill inventory" in out
    assert "25000 total chars" in out
    assert "Preview:" in out
    assert ".monkeybot/spill/th1/call-1.txt" in out


@pytest.mark.asyncio
async def test_list_skills_spills_large_json(tmp_path: Path) -> None:
    root = tmp_path
    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    big_skills = [SkillRef(name=f"s{i}", description="d" * 400) for i in range(80)]
    ex = CoreToolExecutor(
        workspace_root=root,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
    )
    ctx = _ctx(skills=big_skills)
    out, err = unwrap_tool_execution_result(
        await ex.execute(call=ToolCall(call_id="c-spill", name="list_skills", args={}), ctx=ctx)
    )
    assert err is None and out is not None
    assert "Spill inventory" in out
    # Soft spill inlines a body prefix; preview is omitted when body is present.
    assert "Preview:" not in out
    spill = root / ".monkeybot" / "spill" / "t" / "c-spill.txt"
    assert spill.is_file()
    raw = spill.read_text(encoding="utf-8")
    assert len(raw) > 20_000
    assert raw[:200] in out


@pytest.mark.asyncio
async def test_list_skills_small_no_spill(tmp_path: Path) -> None:
    root = tmp_path
    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    ex = CoreToolExecutor(
        workspace_root=root, memory=_mem_sub(mem), skills_path=skills, mcp=_NoMCP()
    )
    ctx = _ctx()
    out, err = unwrap_tool_execution_result(
        await ex.execute(call=ToolCall(call_id="c1", name="list_skills", args={}), ctx=ctx)
    )
    assert err is None and out is not None
    assert not (root / ".monkeybot" / "spill").exists()


@pytest.mark.asyncio
async def test_read_file_spill_path_caps_limit(tmp_path: Path) -> None:
    root = tmp_path
    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    spill = root / ".monkeybot" / "spill" / "t" / "big.txt"
    spill.parent.mkdir(parents=True)
    spill.write_text("\n".join(f"line{i}" for i in range(600)), encoding="utf-8")
    ex = CoreToolExecutor(
        workspace_root=root, memory=_mem_sub(mem), skills_path=skills, mcp=_NoMCP()
    )
    ctx = _ctx()
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="r1",
                name="read_file",
                args={"path": ".monkeybot/spill/t/big.txt", "offset": 1, "limit": 10_000},
            ),
            ctx=ctx,
        )
    )
    assert err is None and out is not None
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["end_line"] - payload["start_line"] + 1 == 600
    assert "line0" in payload["content"]
    assert "omitted" not in payload["content"]


@pytest.mark.asyncio
async def test_read_file_preserves_large_content_through_ingress(tmp_path: Path) -> None:
    root = tmp_path
    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    (root / "big.txt").write_text("hello world\n" * 200, encoding="utf-8")
    ex = CoreToolExecutor(
        workspace_root=root, memory=_mem_sub(mem), skills_path=skills, mcp=_NoMCP()
    )
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="rf-big", name="read_file", args={"path": "big.txt", "limit": 50}
            ),
            ctx=_ctx(),
        )
    )
    assert err is None and out is not None
    payload = json.loads(out)
    assert payload["ok"] is True
    assert "hello world" in payload["content"]
    assert "omitted" not in payload["content"]


@pytest.mark.asyncio
async def test_read_file_preserves_embedded_base64_blob(tmp_path: Path) -> None:
    root = tmp_path
    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
    blob = (alphabet * 20)[:1200]
    (root / "fixture.json").write_text(json.dumps({"token": blob}), encoding="utf-8")
    ex = CoreToolExecutor(
        workspace_root=root, memory=_mem_sub(mem), skills_path=skills, mcp=_NoMCP()
    )
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(call_id="rf-b64", name="read_file", args={"path": "fixture.json"}),
            ctx=_ctx(),
        )
    )
    assert err is None and out is not None
    payload = json.loads(out)
    assert payload["ok"] is True
    assert blob[:80] in payload["content"]
    assert "base64 run" not in payload["content"]


@pytest.mark.asyncio
async def test_spill_writes_raw_payload_before_sanitize(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del monkeypatch  # env sizing knobs are retired; threshold is window-derived
    root = tmp_path
    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    # Payload must exceed window-derived spill_threshold (~16k at 200k window).
    mcp = _MCPWithBlob(blob_len=20_000)
    ex = CoreToolExecutor(workspace_root=root, memory=_mem_sub(mem), skills_path=skills, mcp=mcp)
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(call_id="mcp-blob", name="srv__capture", args={}),
            ctx=_ctx(),
        )
    )
    assert err is None and out is not None
    assert "Spill inventory" in out
    spill = root / ".monkeybot" / "spill" / "t" / "mcp-blob.txt"
    assert spill.is_file()
    raw = spill.read_text(encoding="utf-8")
    parsed = json.loads(raw)
    assert len(parsed["data"]) == 20_000
    assert "omitted" not in parsed["data"]
    # History is sanitized; raw base64 must not survive in the inline body.
    assert "omitted" in out
    assert parsed["data"][:80] not in out


@pytest.mark.asyncio
async def test_mcp_tool_call_carries_thread_id_from_turn_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prefixed MCP tools pass ``_meta.monkeybot.thread_id`` from ``TurnContext``."""
    monkeypatch.setenv("MONKEYBOT_RUN_ID", "run-xyz")
    mcp = _RecordingMCP()
    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    ex = CoreToolExecutor(
        workspace_root=tmp_path, memory=_mem_sub(mem), skills_path=skills, mcp=mcp
    )
    ctx = dataclasses.replace(_ctx(), thread_id="sess-abc", request_id="req-1")

    result_text, err_text = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(call_id="1", name="browser__goto", args={"url": "https://example.com"}),
            ctx=ctx,
        )
    )
    assert err_text is None
    assert result_text == "ok"
    assert len(mcp.calls) == 1
    server, tool, args, meta = mcp.calls[0]
    assert (server, tool, args) == ("browser", "goto", {"url": "https://example.com"})
    assert meta == {
        "monkeybot": {"thread_id": "sess-abc", "request_id": "req-1", "run_id": "run-xyz"}
    }


@pytest.mark.asyncio
async def test_read_file_non_spill_uses_workspace_defaults(tmp_path: Path) -> None:
    root = tmp_path
    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    p = root / "wide.txt"
    p.write_text("\n".join(f"L{i}" for i in range(400)), encoding="utf-8")
    ex = CoreToolExecutor(
        workspace_root=root, memory=_mem_sub(mem), skills_path=skills, mcp=_NoMCP()
    )
    ctx = _ctx()
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(call_id="r2", name="read_file", args={"path": "wide.txt"}),
            ctx=ctx,
        )
    )
    assert err is None and out is not None
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["end_line"] - payload["start_line"] + 1 <= 2000


# Removed in story-3-providers-and-snapshots: helper deleted

# ---------------------------------------------------------------------------
# Sandbox executor selection and aclose() lifecycle
# ---------------------------------------------------------------------------

from types import ModuleType
from unittest.mock import AsyncMock, MagicMock, patch

from monkeybot.core.tools.sandbox_executor import SandboxConfig, SandboxExecutor
from monkeybot.core.tools.terminal import TerminalExecutor


def _make_executor(tmp_path: Path) -> CoreToolExecutor:
    mem = tmp_path / "mem"
    mem.mkdir(exist_ok=True)
    skills = tmp_path / "skills"
    skills.mkdir(exist_ok=True)
    return CoreToolExecutor(
        workspace_root=tmp_path,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
    )


def _make_mock_sandbox_cls():
    sandbox = MagicMock()
    sandbox.id = "s1"
    sandbox.commands.run = AsyncMock(
        return_value=MagicMock(
            exit_code=0,
            logs=MagicMock(stdout=[], stderr=[]),
        )
    )
    sandbox.kill = AsyncMock()
    mock_cls = MagicMock()
    mock_cls.create = AsyncMock(return_value=sandbox)
    return mock_cls, sandbox


def _make_opensandbox_module(mock_cls):
    """Build a minimal opensandbox mock that satisfies all _ensure_sandbox imports."""
    mod = MagicMock()
    mod.Sandbox = mock_cls
    mod.config = MagicMock()
    mod.config.ConnectionConfig = MagicMock(side_effect=lambda **kw: MagicMock(**kw))

    class _Volume:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    class _Host:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    mod.models = MagicMock()
    mod.models.sandboxes = MagicMock()
    mod.models.sandboxes.Volume = _Volume
    mod.models.sandboxes.Host = _Host

    execd_mod = ModuleType("opensandbox.models.execd")

    class _RunCommandOpts:
        def __init__(
            self,
            *,
            timeout=None,
            background=False,
            working_directory=None,
            uid=None,
            gid=None,
            envs=None,
        ):
            self.timeout = timeout
            self.background = background
            self.working_directory = working_directory
            self.uid = uid
            self.gid = gid
            self.envs = envs

    execd_mod.RunCommandOpts = _RunCommandOpts
    mod.models.execd = execd_mod
    return mod


def _osb_patches(mock_cls):
    osb = _make_opensandbox_module(mock_cls)
    return osb, {
        "opensandbox": osb,
        "opensandbox.config": osb.config,
        "opensandbox.models.sandboxes": osb.models.sandboxes,
        "opensandbox.models.execd": osb.models.execd,
    }


class TestCoreToolExecutorSandboxSelection:
    """Verify that the correct executor type is chosen at init time."""

    def test_default_no_env_uses_terminal_executor(self, tmp_path, monkeypatch):
        monkeypatch.delenv("SANDBOX_ENABLED", raising=False)
        ex = _make_executor(tmp_path)
        assert isinstance(ex._terminal, TerminalExecutor)

    def test_sandbox_enabled_false_uses_terminal_executor(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SANDBOX_ENABLED", "false")
        ex = _make_executor(tmp_path)
        assert isinstance(ex._terminal, TerminalExecutor)

    def test_sandbox_enabled_true_uses_sandbox_executor(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SANDBOX_ENABLED", "true")
        ex = _make_executor(tmp_path)
        assert isinstance(ex._terminal, SandboxExecutor)

    def test_sandbox_follows_pinned_config_not_later_env(self, tmp_path, monkeypatch):
        from monkeybot.core.config import reset_runtime_env_state_for_tests
        from monkeybot.core.config.snapshot import build_runtime_config

        reset_runtime_env_state_for_tests()
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("SANDBOX_ENABLED", raising=False)
        cfg_dir = tmp_path / "monkeybot_config"
        cfg_dir.mkdir(exist_ok=True)
        (cfg_dir / "monkeybot.yaml").write_text(
            "sandbox:\n  enabled: true\n",
            encoding="utf-8",
        )
        cfg = build_runtime_config(agent_root=tmp_path)
        monkeypatch.setenv("SANDBOX_ENABLED", "false")
        mem = tmp_path / "mem"
        mem.mkdir(exist_ok=True)
        skills = tmp_path / "skills"
        skills.mkdir(exist_ok=True)
        ex = CoreToolExecutor(
            workspace_root=tmp_path,
            memory=_mem_sub(mem),
            skills_path=skills,
            mcp=_NoMCP(),
            config=cfg,
        )
        assert isinstance(ex._terminal, SandboxExecutor)
        reset_runtime_env_state_for_tests()

    def test_explicit_terminal_injection_bypasses_sandbox_env(self, tmp_path, monkeypatch):
        # Tests that inject a terminal= override must still work regardless of env.
        monkeypatch.setenv("SANDBOX_ENABLED", "true")
        injected = TerminalExecutor()
        mem = tmp_path / "mem"
        mem.mkdir()
        skills = tmp_path / "skills"
        skills.mkdir()
        ex = CoreToolExecutor(
            workspace_root=tmp_path,
            memory=_mem_sub(mem),
            skills_path=skills,
            mcp=_NoMCP(),
            terminal=injected,
        )
        assert isinstance(ex._terminal, TerminalExecutor)
        assert ex._host_terminal is None
        # Memory is enabled here, so the injected policy is carried over intact.
        assert ex._terminal.allowed_commands == injected.allowed_commands
        assert ex._terminal.hidden_paths == ()

    def test_injected_terminal_is_bound_by_memory_off_policy(self, tmp_path):
        """A library caller's executor must not keep palace access we revoked."""
        injected = TerminalExecutor()
        skills = tmp_path / "skills"
        skills.mkdir()

        ex = CoreToolExecutor(
            workspace_root=tmp_path,
            memory=None,
            skills_path=skills,
            mcp=_NoMCP(),
            terminal=injected,
        )

        assert "../memory" in injected.allowed_path_prefixes  # caller's object untouched
        assert "mempalace" in injected.allowed_commands
        assert not any(
            prefix.startswith("../memory") for prefix in ex._terminal.allowed_path_prefixes
        )
        assert "mempalace" not in ex._terminal.allowed_commands
        assert ex._terminal.hidden_paths

    def test_injected_terminal_preserves_caller_path_policy(self, tmp_path):
        """Injected executors keep the caller's path allowlist (no skills widening)."""
        injected = TerminalExecutor(allowed_path_prefixes=["."])
        skills = tmp_path / "skills"
        skills.mkdir()
        mem = tmp_path / "mem"
        mem.mkdir()

        ex = CoreToolExecutor(
            workspace_root=tmp_path,
            memory=_mem_sub(mem),
            skills_path=skills,
            mcp=_NoMCP(),
            terminal=injected,
        )

        assert "." in injected.allowed_path_prefixes
        assert str(skills) not in injected.allowed_path_prefixes
        assert ex._terminal.allowed_path_prefixes == injected.allowed_path_prefixes

    def test_injected_terminal_preserves_caller_hidden_paths_when_memory_on(self, tmp_path):
        """Memory-on must pass None into restricted(), not () which would clear."""
        extra = tmp_path / "extra-hidden"
        extra.mkdir()
        injected = TerminalExecutor(hidden_paths=[extra])
        skills = tmp_path / "skills"
        skills.mkdir()
        mem = tmp_path / "mem"
        mem.mkdir()

        ex = CoreToolExecutor(
            workspace_root=tmp_path,
            memory=_mem_sub(mem),
            skills_path=skills,
            mcp=_NoMCP(),
            terminal=injected,
        )

        assert ex._terminal.hidden_paths == (extra,)

    def test_injected_sandbox_gets_host_terminal_for_memory(self, tmp_path, monkeypatch):
        """Injected sandboxes need a host terminal; the palace is never mounted."""
        monkeypatch.delenv("SANDBOX_ENABLED", raising=False)
        mem = tmp_path / "mem"
        mem.mkdir()
        skills = tmp_path / "skills"
        skills.mkdir()
        injected = SandboxExecutor(SandboxConfig.from_env(), tmp_path, skills_path=skills)

        ex = CoreToolExecutor(
            workspace_root=tmp_path,
            memory=_mem_sub(mem),
            skills_path=skills,
            mcp=_NoMCP(),
            terminal=injected,
        )

        assert ex._terminal is injected
        assert isinstance(ex._host_terminal, TerminalExecutor)


class TestCoreToolExecutorAclose:
    """Verify aclose() lifecycle — no-op for TerminalExecutor, cleanup for SandboxExecutor."""

    @pytest.mark.asyncio
    async def test_aclose_with_terminal_executor_is_noop(self, tmp_path, monkeypatch):
        monkeypatch.delenv("SANDBOX_ENABLED", raising=False)
        ex = _make_executor(tmp_path)
        await ex.aclose()  # must not raise

    @pytest.mark.asyncio
    async def test_aclose_with_sandbox_executor_calls_sandbox_aclose(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SANDBOX_ENABLED", "true")
        mock_cls, sandbox = _make_mock_sandbox_cls()
        _, patches = _osb_patches(mock_cls)

        with patch.dict(sys.modules, patches):
            ex = _make_executor(tmp_path)
            # Trigger sandbox creation by running a command
            await ex.execute(
                call=ToolCall(
                    call_id="1",
                    name="run_command",
                    args={"command": "echo hello", "argv": ["echo", "hello"]},
                ),
                ctx=_ctx(),
            )
            await ex.aclose()

        sandbox.kill.assert_called_once()

    @pytest.mark.asyncio
    async def test_aclose_twice_is_idempotent(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SANDBOX_ENABLED", "true")
        mock_cls, sandbox = _make_mock_sandbox_cls()
        _, patches = _osb_patches(mock_cls)

        with patch.dict(sys.modules, patches):
            ex = _make_executor(tmp_path)
            await ex.execute(
                call=ToolCall(
                    call_id="1",
                    name="run_command",
                    args={"argv": ["echo", "hello"]},
                ),
                ctx=_ctx(),
            )
            await ex.aclose()
            await ex.aclose()  # second call — must be a no-op

        sandbox.kill.assert_called_once()


class TestCoreToolExecutorRunCommandWithSandbox:
    """Verify run_command tool behaviour when sandbox executor is active."""

    @pytest.mark.asyncio
    async def test_sandbox_run_command_success_returns_ok_true(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SANDBOX_ENABLED", "true")
        stdout_entry = MagicMock()
        stdout_entry.text = "hello"
        mock_execution = MagicMock(
            exit_code=0,
            logs=MagicMock(stdout=[stdout_entry], stderr=[]),
        )
        sandbox = MagicMock()
        sandbox.id = "s1"
        sandbox.commands.run = AsyncMock(return_value=mock_execution)
        sandbox.kill = AsyncMock()
        mock_cls = MagicMock()
        mock_cls.create = AsyncMock(return_value=sandbox)
        _, patches = _osb_patches(mock_cls)

        with patch.dict(sys.modules, patches):
            ex = _make_executor(tmp_path)
            out, err = unwrap_tool_execution_result(
                await ex.execute(
                    call=ToolCall(
                        call_id="1",
                        name="run_command",
                        args={"argv": ["echo", "hello"]},
                    ),
                    ctx=_ctx(),
                )
            )

        assert err is None
        payload = json.loads(out)
        assert payload["ok"] is True
        assert "hello" in payload["stdout"]

    @pytest.mark.asyncio
    async def test_sandbox_blocked_command_returns_error_envelope(self, tmp_path, monkeypatch):
        # A blocked command must return a tool error envelope, NOT raise an
        # uncaught exception into the loop. Regression guard for the security
        # error -> error envelope path.
        monkeypatch.setenv("SANDBOX_ENABLED", "true")
        mock_cls = MagicMock()
        mock_cls.create = AsyncMock()  # should never be called
        _, patches = _osb_patches(mock_cls)

        with patch.dict(sys.modules, patches):
            ex = _make_executor(tmp_path)
            out, err = unwrap_tool_execution_result(
                await ex.execute(
                    call=ToolCall(
                        call_id="1",
                        name="run_command",
                        args={"argv": ["rm", "-rf", "/"]},
                    ),
                    ctx=_ctx(),
                )
            )

        # Must be an error envelope, not a successful result
        assert out is None
        assert err is not None
        payload = json.loads(err)
        assert payload.get("ok") is False or "error" in payload or "denied" in str(payload).lower()
        mock_cls.create.assert_not_called()


@pytest.mark.asyncio
async def test_task_background_requires_supervisor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path
    _stub_agent_md_for_tasks(root, monkeypatch)
    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    worker = root / "subagent_worker.py"
    worker.write_text("# placeholder for existence check\n", encoding="utf-8")
    monkeypatch.setenv("MONKEYBOT_SUBAGENT_SCRIPT", str(worker))
    ex = CoreToolExecutor(
        workspace_root=root,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
        run_store=None,
    )
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="c-bg",
                name="task",
                args={"task": "do work", "context": "ctx", "background": True},
            ),
            ctx=_ctx(),
        )
    )
    assert out is None and err is not None
    payload = json.loads(err)
    assert payload["error_kind"] == "background_unavailable"


@pytest.mark.asyncio
async def test_task_background_returns_running_and_records_owner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from monkeybot.core.persistence.sqlite_backend import SQLiteStorageBackend
    from monkeybot.core.subagents.supervisor import SubagentSupervisor

    root = tmp_path
    _stub_agent_md_for_tasks(root, monkeypatch)
    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    worker = root / "subagent_worker.py"
    worker.write_text("# placeholder\n", encoding="utf-8")
    monkeypatch.setenv("MONKEYBOT_SUBAGENT_SCRIPT", str(worker))

    async def _inline(**kwargs: object) -> dict[str, object]:
        return {
            "ok": True,
            "exit_reason": "completed",
            "errors": [],
            "final_message": "done",
            "run_id": kwargs["run_id"],
            "child_thread_id": kwargs["child_thread_id"],
            "subagent_type": kwargs["subagent_type"],
        }

    backend = SQLiteStorageBackend("sqlite:///:memory:")
    await backend.open()
    try:
        supervisor = SubagentSupervisor(
            session_id="t",
            run_store=backend.runs(),
            run_inline=_inline,
            max_background=2,
        )
        ex = CoreToolExecutor(
            workspace_root=root,
            memory=_mem_sub(mem),
            skills_path=skills,
            mcp=_NoMCP(),
            run_store=backend.runs(),
            subagent_supervisor=supervisor,
        )
        out, err = unwrap_tool_execution_result(
            await ex.execute(
                call=ToolCall(
                    call_id="c-enq",
                    name="task",
                    args={"task": "queued task", "context": "ctx", "background": True},
                ),
                ctx=_ctx(),
            )
        )
        assert err is None and out is not None
        payload = json.loads(out)
        assert payload["status"] == "running"
        assert payload["ok"] is True
        row = await backend.runs().get_run(payload["run_id"])
        assert row is not None
        assert row.status == "running"
        assert row.worker_id == supervisor.owner_id
        await supervisor.aclose("test")
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_load_file_from_path_returns_image_block(tmp_path: Path) -> None:
    from monkeybot.core.attachments.store import FilesystemAttachmentStore
    from monkeybot.core.types.content_blocks import Image

    img_dir = tmp_path / "generated-media" / "images"
    img_dir.mkdir(parents=True)
    # minimal valid PNG for mime sniff
    png = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01"
        b"\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc"
        b"\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    rel = "./generated-media/images/test.png"
    (tmp_path / "generated-media" / "images" / "test.png").write_bytes(png)

    store = FilesystemAttachmentStore(tmp_path)
    (tmp_path / "mem").mkdir(exist_ok=True)
    (tmp_path / "skills").mkdir(exist_ok=True)
    ex = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=_mem_sub(tmp_path / "mem"),
        skills_path=tmp_path / "skills",
        mcp=_NoMCP(),
        attachment_store=store,
    )

    result = await ex.execute(
        call=ToolCall(call_id="lf1", name="load_file", args={"path": rel}),
        ctx=_ctx(),
    )
    assert result.error is None
    assert any(isinstance(b, Image) for b in result.blocks)
    img = next(b for b in result.blocks if isinstance(b, Image))
    assert img.mime_type == "image/png"
    assert img.metadata is not None
    assert "attachment_id" in img.metadata


@pytest.mark.asyncio
async def test_load_file_sends_preview_but_keeps_original_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import base64
    import os

    from PIL import Image as PILImage

    from monkeybot.core.attachments.store import FilesystemAttachmentStore
    from monkeybot.core.types.content_blocks import Image

    monkeypatch.setenv("ATTACHMENT_PREVIEW_MAX_DIM", "64")
    monkeypatch.setenv("ATTACHMENT_PREVIEW_MAX_BYTES", "20000")
    img_dir = tmp_path / "generated-media" / "images"
    img_dir.mkdir(parents=True)
    noisy = PILImage.frombytes("RGB", (400, 400), os.urandom(400 * 400 * 3))
    raw_path = img_dir / "noisy.png"
    noisy.save(raw_path, format="PNG")
    original = raw_path.read_bytes()
    (tmp_path / "mem").mkdir(exist_ok=True)
    (tmp_path / "skills").mkdir(exist_ok=True)
    store = FilesystemAttachmentStore(tmp_path)
    ex = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=_mem_sub(tmp_path / "mem"),
        skills_path=tmp_path / "skills",
        mcp=_NoMCP(),
        attachment_store=store,
    )
    result = await ex.execute(
        call=ToolCall(
            call_id="lf-prev",
            name="load_file",
            args={"path": "./generated-media/images/noisy.png"},
        ),
        ctx=_ctx(),
    )
    assert result.error is None
    img = next(b for b in result.blocks if isinstance(b, Image))
    preview = base64.b64decode(img.data)
    assert len(preview) < len(original)
    att_id = str(img.metadata["attachment_id"])  # type: ignore[index]
    stored, _mime, _name = store.read("t", att_id)
    assert stored == original


@pytest.mark.asyncio
async def test_load_file_rejects_plain_text_path(tmp_path: Path) -> None:
    (tmp_path / "mem").mkdir(exist_ok=True)
    (tmp_path / "skills").mkdir(exist_ok=True)
    (tmp_path / "notes.txt").write_text("hello", encoding="utf-8")
    ex = _make_executor(tmp_path)
    result = await ex.execute(
        call=ToolCall(call_id="lf2", name="load_file", args={"path": "./notes.txt"}),
        ctx=_ctx(),
    )
    assert result.error is not None
    assert "read_file" in result.error.lower() or "pdf" in result.error.lower()


@pytest.mark.asyncio
async def test_load_file_from_path_returns_pdf_file_block(tmp_path: Path) -> None:
    from monkeybot.core.types.content_blocks import File

    (tmp_path / "mem").mkdir(exist_ok=True)
    (tmp_path / "skills").mkdir(exist_ok=True)
    pdf_bytes = b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
    (tmp_path / "doc.pdf").write_bytes(pdf_bytes)
    ex = _make_executor(tmp_path)
    result = await ex.execute(
        call=ToolCall(call_id="lf3", name="load_file", args={"path": "./doc.pdf"}),
        ctx=_ctx(),
    )
    assert result.error is None
    assert any(isinstance(b, File) for b in result.blocks)
    block = next(b for b in result.blocks if isinstance(b, File))
    assert block.mime_type == "application/pdf"


@pytest.mark.asyncio
async def test_load_file_from_attachment_id_returns_image_block(tmp_path: Path) -> None:
    from monkeybot.core.attachments.store import FilesystemAttachmentStore
    from monkeybot.core.types.content_blocks import Image

    png = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01"
        b"\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc"
        b"\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    ctx = _ctx()
    store = FilesystemAttachmentStore(tmp_path)
    stored = store.save(ctx.thread_id, data=png, mime_type="image/png", filename="up.png")

    (tmp_path / "mem").mkdir(exist_ok=True)
    (tmp_path / "skills").mkdir(exist_ok=True)
    ex = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=_mem_sub(tmp_path / "mem"),
        skills_path=tmp_path / "skills",
        mcp=_NoMCP(),
        attachment_store=store,
    )

    result = await ex.execute(
        call=ToolCall(
            call_id="lf4",
            name="load_file",
            args={"attachment_id": stored.attachment_id},
        ),
        ctx=ctx,
    )
    assert result.error is None
    assert any(isinstance(b, Image) for b in result.blocks)
    img = next(b for b in result.blocks if isinstance(b, Image))
    assert img.mime_type == "image/png"
    assert img.metadata is not None
    assert img.metadata.get("attachment_id") == stored.attachment_id


@pytest.mark.asyncio
async def test_load_file_reads_session_attachment_on_branch_thread(tmp_path: Path) -> None:
    from monkeybot.core.attachments.store import FilesystemAttachmentStore
    from monkeybot.core.types.content_blocks import Image

    png = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01"
        b"\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc"
        b"\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    ctx = dataclasses.replace(_ctx(), thread_id="branch:t:b1", session="t")
    store = FilesystemAttachmentStore(tmp_path)
    stored = store.save("t", data=png, mime_type="image/png", filename="up.png")
    (tmp_path / "mem").mkdir(exist_ok=True)
    (tmp_path / "skills").mkdir(exist_ok=True)
    ex = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=_mem_sub(tmp_path / "mem"),
        skills_path=tmp_path / "skills",
        mcp=_NoMCP(),
        attachment_store=store,
    )

    result = await ex.execute(
        call=ToolCall(
            call_id="lf5",
            name="load_file",
            args={"attachment_id": stored.attachment_id},
        ),
        ctx=ctx,
    )

    assert result.error is None
    img = next(b for b in result.blocks if isinstance(b, Image))
    assert img.metadata is not None
    assert img.metadata["path"] == f".monkeybot/attachments/t/{stored.attachment_id}"


@pytest.mark.asyncio
async def test_load_file_from_attachment_id_unknown_id_errors(tmp_path: Path) -> None:
    from monkeybot.core.attachments.store import FilesystemAttachmentStore

    (tmp_path / "mem").mkdir(exist_ok=True)
    (tmp_path / "skills").mkdir(exist_ok=True)
    ex = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=_mem_sub(tmp_path / "mem"),
        skills_path=tmp_path / "skills",
        mcp=_NoMCP(),
        attachment_store=FilesystemAttachmentStore(tmp_path),
    )

    result = await ex.execute(
        call=ToolCall(call_id="lf5", name="load_file", args={"attachment_id": "att_missing"}),
        ctx=_ctx(),
    )
    assert result.error is not None
    assert "att_missing" in result.error


@pytest.mark.asyncio
async def test_load_file_attachment_id_without_store_errors(tmp_path: Path) -> None:
    ex = _make_executor(tmp_path)
    result = await ex.execute(
        call=ToolCall(call_id="lf6", name="load_file", args={"attachment_id": "att_x"}),
        ctx=_ctx(),
    )
    assert result.error is not None
    assert "not enabled" in result.error.lower()


@pytest.mark.asyncio
async def test_load_file_rejects_both_attachment_id_and_path(tmp_path: Path) -> None:
    ex = _make_executor(tmp_path)
    result = await ex.execute(
        call=ToolCall(
            call_id="lf7",
            name="load_file",
            args={"attachment_id": "att_x", "path": "./notes.txt"},
        ),
        ctx=_ctx(),
    )
    assert result.error is not None
    assert "not both" in result.error.lower()


@pytest.mark.asyncio
async def test_load_file_requires_attachment_id_or_path(tmp_path: Path) -> None:
    ex = _make_executor(tmp_path)
    result = await ex.execute(
        call=ToolCall(call_id="lf8", name="load_file", args={}),
        ctx=_ctx(),
    )
    assert result.error is not None
    assert "requires" in result.error.lower()


@pytest.mark.asyncio
async def test_custom_tool_tool_execution_result_passthrough(tmp_path: Path) -> None:
    from monkeybot.core.tools.types import ToolExecutionResult
    from monkeybot.core.types.content_blocks import Image

    class _ImageTool:
        tool_def = ToolDef("emit_image", "emit test image", {"type": "object", "properties": {}})

        async def execute(self, args: dict[str, object]) -> ToolExecutionResult:
            del args
            return ToolExecutionResult.ok_blocks(
                [Image(mime_type="image/png", data="aW1n", metadata={"filename": "x.png"})]
            )

    (tmp_path / "mem").mkdir(exist_ok=True)
    (tmp_path / "skills").mkdir(exist_ok=True)
    ex = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=_mem_sub(tmp_path / "mem"),
        skills_path=tmp_path / "skills",
        mcp=_NoMCP(),
        extra_tools=[_ImageTool()],
    )
    result = await ex.execute(
        call=ToolCall(call_id="ct1", name="emit_image", args={}),
        ctx=_ctx(),
    )
    assert result.error is None
    assert any(isinstance(b, Image) for b in result.blocks)


@pytest.mark.asyncio
async def test_extra_tool_runtime_error_forbids_identical_retry(tmp_path: Path) -> None:
    from monkeybot.core.types.types_tools import ToolDef

    class _BoomTool:
        tool_def = ToolDef("boom", "raises", {"type": "object", "properties": {}})

        async def execute(self, args: dict[str, object]) -> str:
            del args
            raise RuntimeError("boom")

    (tmp_path / "mem").mkdir(exist_ok=True)
    (tmp_path / "skills").mkdir(exist_ok=True)
    ex = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=_mem_sub(tmp_path / "mem"),
        skills_path=tmp_path / "skills",
        mcp=_NoMCP(),
        extra_tools=[_BoomTool()],
    )
    _out, err = unwrap_tool_execution_result(
        await ex.execute(call=ToolCall(call_id="1", name="boom", args={}), ctx=_ctx())
    )
    assert err is not None
    payload = json.loads(err)
    assert payload["ok"] is False
    assert "Do not retry identical arguments" in payload["hint"]
    assert "if appropriate" not in payload["hint"]


class _CatalogMCP(_NoMCP):
    def __init__(self) -> None:
        self.connected: dict[str, list[ToolDef]] = {}
        self._catalog = {"browser": True}
        self.disconnected: list[str] = []

    def catalog_names(self) -> list[str]:
        return sorted(self._catalog)

    def known_server_names(self) -> list[str]:
        return sorted(set(self._catalog) | set(self.connected))

    def is_connected(self, name: str) -> bool:
        return name in self.connected

    async def connect_from_catalog(self, name: str) -> list[ToolDef]:
        if name not in self._catalog:
            from monkeybot.core.mcp.mcp_client import MCPDiagnosticError

            raise MCPDiagnosticError(name, f"Unknown MCP server {name!r}")
        defs = [ToolDef("browser__goto", "Go", {"type": "object"})]
        self.connected[name] = defs
        return defs

    async def disconnect(self, name: str) -> None:
        self.disconnected.append(name)
        self.connected.pop(name, None)

    def all_tools(self) -> list[ToolDef]:
        out: list[ToolDef] = []
        for tools in self.connected.values():
            out.extend(tools)
        return out

    def status(self, name: str | None = None):
        if name is None:
            return [
                {
                    "name": n,
                    "status": "connected" if n in self.connected else "catalogued",
                }
                for n in sorted(set(self._catalog) | set(self.connected))
            ]
        return {
            "name": name,
            "status": "connected" if name in self.connected else "catalogued",
        }


@pytest.mark.asyncio
async def test_enable_mcp_connects_from_catalog(tmp_path: Path) -> None:
    mcp = _CatalogMCP()
    ex = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=_mem_sub(tmp_path / "mem"),
        skills_path=tmp_path / "skills",
        mcp=mcp,
    )
    (tmp_path / "skills").mkdir(exist_ok=True)
    result = await ex.execute(
        call=ToolCall(name="enable_mcp", args={"name": "browser"}, call_id="1"),
        ctx=_ctx(),
    )
    assert result.error is None
    body = json.loads(result.blocks[0].text)  # type: ignore[index]
    assert body["ok"] is True
    assert body["server"] == "browser"
    assert body["status"]["status"] == "connected"
    assert body["tools"][0]["name"] == "browser__goto"
    assert "next model step" in body["note"]


@pytest.mark.asyncio
async def test_enable_mcp_unknown_server_errors(tmp_path: Path) -> None:
    mcp = _CatalogMCP()
    ex = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=_mem_sub(tmp_path / "mem"),
        skills_path=tmp_path / "skills",
        mcp=mcp,
    )
    (tmp_path / "skills").mkdir(exist_ok=True)
    result = await ex.execute(
        call=ToolCall(name="enable_mcp", args={"name": "missing"}, call_id="1"),
        ctx=_ctx(),
    )
    assert result.error is not None
    assert "Unknown MCP server" in result.error


@pytest.mark.asyncio
async def test_disable_mcp_disconnects_known_server(tmp_path: Path) -> None:
    mcp = _CatalogMCP()
    await mcp.connect_from_catalog("browser")
    ex = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=_mem_sub(tmp_path / "mem"),
        skills_path=tmp_path / "skills",
        mcp=mcp,
    )
    (tmp_path / "skills").mkdir(exist_ok=True)
    result = await ex.execute(
        call=ToolCall(name="disable_mcp", args={"name": "browser"}, call_id="1"),
        ctx=_ctx(),
    )
    assert result.error is None
    body = json.loads(result.blocks[0].text)  # type: ignore[index]
    assert body["ok"] is True
    assert body["disconnected"] is True
    assert mcp.disconnected == ["browser"]
    assert not mcp.is_connected("browser")


@pytest.mark.asyncio
async def test_disable_mcp_unknown_server_errors(tmp_path: Path) -> None:
    mcp = _CatalogMCP()
    ex = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=_mem_sub(tmp_path / "mem"),
        skills_path=tmp_path / "skills",
        mcp=mcp,
    )
    (tmp_path / "skills").mkdir(exist_ok=True)
    result = await ex.execute(
        call=ToolCall(name="disable_mcp", args={"name": "typo-browser"}, call_id="1"),
        ctx=_ctx(),
    )
    assert result.error is not None
    assert "Unknown MCP server" in result.error
    assert "typo-browser" in result.error
    assert mcp.disconnected == []


@pytest.mark.asyncio
async def test_enable_loops_requires_store(tmp_path: Path) -> None:
    ex = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=_mem_sub(tmp_path / "mem"),
        skills_path=tmp_path / "skills",
        mcp=_NoMCP(),
    )
    (tmp_path / "skills").mkdir(exist_ok=True)
    result = await ex.execute(
        call=ToolCall(name="enable_loops", args={}, call_id="1"),
        ctx=_ctx(),
    )
    assert result.error is not None
    assert "durable storage" in result.error


@pytest.mark.asyncio
async def test_enable_and_disable_loops_toggle_advertisement(tmp_path: Path) -> None:
    registry = LoopsToolRegistry()
    ex = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=_mem_sub(tmp_path / "mem"),
        skills_path=tmp_path / "skills",
        mcp=_NoMCP(),
        scheduled_loop_store=object(),  # type: ignore[arg-type]
        loops_registry=registry,
    )
    (tmp_path / "skills").mkdir(exist_ok=True)
    assert ex.loops_advertised is False
    enabled = await ex.execute(
        call=ToolCall(name="enable_loops", args={}, call_id="1"),
        ctx=_ctx(),
    )
    assert enabled.error is None
    body = json.loads(enabled.blocks[0].text)  # type: ignore[index]
    assert body["ok"] is True
    assert body["already_advertised"] is False
    assert {t["name"] for t in body["tools"]} >= {
        "start_loop",
        "loop_status",
        "pause_loop",
        "resume_loop",
        "stop_loop",
        "disable_loops",
    }
    assert ex.loops_advertised is True
    assert registry.advertised is True

    # Same registry shared across a fresh executor (next user turn).
    ex2 = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=_mem_sub(tmp_path / "mem"),
        skills_path=tmp_path / "skills",
        mcp=_NoMCP(),
        scheduled_loop_store=object(),  # type: ignore[arg-type]
        loops_registry=registry,
    )
    assert ex2.loops_advertised is True

    disabled = await ex2.execute(
        call=ToolCall(name="disable_loops", args={}, call_id="2"),
        ctx=_ctx(),
    )
    assert disabled.error is None
    dbody = json.loads(disabled.blocks[0].text)  # type: ignore[index]
    assert dbody["ok"] is True
    assert dbody["was_advertised"] is True
    assert dbody["tools_dropped"] == len(body["tools"])
    assert ex2.loops_advertised is False
    assert registry.advertised is False


class _ResourcesMCP(_NoMCP):
    def __init__(self) -> None:
        self._connected = True

    def is_connected(self, name: str) -> bool:
        return self._connected and name == "docs"

    def known_server_names(self) -> list[str]:
        return ["docs"]

    def status(self, name: str | None = None):
        entry = {
            "name": "docs",
            "status": "connected",
            "capabilities": {"tools": True, "resources": True, "prompts": True},
        }
        if name:
            return entry
        return [entry]

    async def list_resources(self, server_name: str | None = None):
        del server_name
        return [{"server": "docs", "name": "readme", "uri": "docs://readme"}]

    async def read_resource(self, server_name: str, uri: str):
        return {
            "server": server_name,
            "uri": uri,
            "text": "hello resource",
            "contents": [{"uri": uri, "text": "hello resource"}],
        }

    async def list_prompts(self, server_name: str | None = None):
        del server_name
        return [{"server": "docs", "name": "summarize", "description": "Sum"}]

    async def get_prompt(
        self,
        server_name: str,
        prompt_name: str,
        arguments: dict[str, str] | None = None,
    ):
        return {
            "server": server_name,
            "name": prompt_name,
            "description": "Sum",
            "messages": [{"role": "user", "content": {"type": "text", "text": "hi"}}],
            "arguments": arguments or {},
        }


@pytest.mark.asyncio
async def test_mcp_resource_and_prompt_tools(tmp_path: Path) -> None:
    (tmp_path / "mem").mkdir(exist_ok=True)
    (tmp_path / "skills").mkdir(exist_ok=True)
    ex = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=_mem_sub(tmp_path / "mem"),
        skills_path=tmp_path / "skills",
        mcp=_ResourcesMCP(),
    )
    ctx = _ctx()

    listed = await ex.execute(
        call=ToolCall(name="list_mcp_resources", args={}, call_id="r1"),
        ctx=ctx,
    )
    assert listed.error is None
    body = json.loads(listed.blocks[0].text)  # type: ignore[index]
    assert body["count"] == 1
    assert body["resources"][0]["uri"] == "docs://readme"

    read = await ex.execute(
        call=ToolCall(
            name="read_mcp_resource",
            args={"server": "docs", "uri": "docs://readme"},
            call_id="r2",
        ),
        ctx=ctx,
    )
    assert read.error is None
    assert json.loads(read.blocks[0].text)["text"] == "hello resource"  # type: ignore[index]

    prompts = await ex.execute(
        call=ToolCall(name="list_mcp_prompts", args={"server": "docs"}, call_id="p1"),
        ctx=ctx,
    )
    assert prompts.error is None
    assert json.loads(prompts.blocks[0].text)["prompts"][0]["name"] == "summarize"  # type: ignore[index]

    got = await ex.execute(
        call=ToolCall(
            name="get_mcp_prompt",
            args={"server": "docs", "prompt": "summarize", "arguments": {"topic": "x"}},
            call_id="p2",
        ),
        ctx=ctx,
    )
    assert got.error is None
    assert json.loads(got.blocks[0].text)["name"] == "summarize"  # type: ignore[index]


@pytest.mark.asyncio
async def test_read_mcp_resource_requires_server_and_uri(tmp_path: Path) -> None:
    (tmp_path / "mem").mkdir(exist_ok=True)
    (tmp_path / "skills").mkdir(exist_ok=True)
    ex = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=_mem_sub(tmp_path / "mem"),
        skills_path=tmp_path / "skills",
        mcp=_ResourcesMCP(),
    )
    ctx = _ctx()

    missing_server = await ex.execute(
        call=ToolCall(name="read_mcp_resource", args={"uri": "docs://readme"}, call_id="r1"),
        ctx=ctx,
    )
    missing_server_body = json.loads(missing_server.error or "")
    assert missing_server_body["message"] == "read_mcp_resource requires server"
    assert missing_server_body["error_kind"] == "validation"

    missing_uri = await ex.execute(
        call=ToolCall(name="read_mcp_resource", args={"server": "docs"}, call_id="r2"),
        ctx=ctx,
    )
    missing_uri_body = json.loads(missing_uri.error or "")
    assert missing_uri_body["message"] == "read_mcp_resource requires uri"
    assert missing_uri_body["error_kind"] == "validation"


@pytest.mark.asyncio
async def test_get_mcp_prompt_requires_server_and_prompt(tmp_path: Path) -> None:
    (tmp_path / "mem").mkdir(exist_ok=True)
    (tmp_path / "skills").mkdir(exist_ok=True)
    ex = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=_mem_sub(tmp_path / "mem"),
        skills_path=tmp_path / "skills",
        mcp=_ResourcesMCP(),
    )
    ctx = _ctx()

    missing_server = await ex.execute(
        call=ToolCall(name="get_mcp_prompt", args={"prompt": "summarize"}, call_id="p1"),
        ctx=ctx,
    )
    missing_server_body = json.loads(missing_server.error or "")
    assert missing_server_body["message"] == "get_mcp_prompt requires server"
    assert missing_server_body["error_kind"] == "validation"

    missing_prompt = await ex.execute(
        call=ToolCall(name="get_mcp_prompt", args={"server": "docs"}, call_id="p2"),
        ctx=ctx,
    )
    missing_prompt_body = json.loads(missing_prompt.error or "")
    assert missing_prompt_body["message"] == "get_mcp_prompt requires prompt"
    assert missing_prompt_body["error_kind"] == "validation"


class _ResourcesMCPNotConnected(_NoMCP):
    """MCP stub whose resource/prompt calls fail: server unknown or missing capability."""

    async def list_resources(self, server_name: str | None = None):
        raise MCPServerNotConnectedError(server_name or "docs")

    async def read_resource(self, server_name: str, uri: str):
        del uri
        raise MCPServerNotConnectedError(server_name)

    async def list_prompts(self, server_name: str | None = None):
        raise MCPDiagnosticError(
            server_name or "docs",
            f"MCP server {server_name!r} does not advertise prompts capability",
            remedy="Use a server that supports prompts, or call enable_mcp first.",
        )

    async def get_prompt(
        self,
        server_name: str,
        prompt_name: str,
        arguments: dict[str, str] | None = None,
    ):
        del prompt_name, arguments
        raise MCPDiagnosticError(
            server_name,
            f"MCP server {server_name!r} does not advertise prompts capability",
            remedy="Use a server that supports prompts, or call enable_mcp first.",
        )


@pytest.mark.asyncio
async def test_mcp_resource_and_prompt_tools_not_found_paths(tmp_path: Path) -> None:
    (tmp_path / "mem").mkdir(exist_ok=True)
    (tmp_path / "skills").mkdir(exist_ok=True)
    ex = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=_mem_sub(tmp_path / "mem"),
        skills_path=tmp_path / "skills",
        mcp=_ResourcesMCPNotConnected(),
    )
    ctx = _ctx()

    listed = await ex.execute(
        call=ToolCall(name="list_mcp_resources", args={"server": "missing"}, call_id="r1"),
        ctx=ctx,
    )
    assert listed.error is not None
    assert "not connected" in listed.error

    read = await ex.execute(
        call=ToolCall(
            name="read_mcp_resource",
            args={"server": "missing", "uri": "docs://readme"},
            call_id="r2",
        ),
        ctx=ctx,
    )
    assert read.error is not None
    assert "not connected" in read.error

    prompts = await ex.execute(
        call=ToolCall(name="list_mcp_prompts", args={"server": "docs"}, call_id="p1"),
        ctx=ctx,
    )
    assert prompts.error is not None
    assert "does not advertise prompts capability" in prompts.error

    got = await ex.execute(
        call=ToolCall(
            name="get_mcp_prompt",
            args={"server": "docs", "prompt": "summarize"},
            call_id="p2",
        ),
        ctx=ctx,
    )
    assert got.error is not None
    assert "does not advertise prompts capability" in got.error


# --- Story 2: subagent progress publishing ---------------------------------


class _FakeEventPublisher:
    """Captures publish_event calls for task-tool SSE tests."""

    def __init__(self, *, fail: bool = False) -> None:
        self.events: list[object] = []
        self.fail = fail

    async def publish_event(self, event: object) -> None:
        if self.fail:
            raise RuntimeError("publish boom")
        self.events.append(event)


def test_turn_context_event_publisher_defaults_none() -> None:
    ctx = TurnContext(
        thread_id="t",
        request_id="r",
        agent_md="# Agent",
        memory_index=[],
        skills=[],
        tools=[],
        user_id=None,
        parent_run_id=None,
        model="gemini-2.5-flash",
    )
    assert ctx.event_publisher is None


@pytest.mark.asyncio
async def test_build_context_accepts_event_publisher(tmp_path: Path) -> None:
    from monkeybot.core.context import build_context

    agent_path = tmp_path / "AGENT.md"
    agent_path.write_text("You are helpful.\n", encoding="utf-8")
    mem = tmp_path / "memory"
    mem.mkdir()
    (mem / "INDEX.md").write_text("", encoding="utf-8")
    skills = tmp_path / "skills"
    skills.mkdir()
    pub = _FakeEventPublisher()
    ctx = await build_context(
        "thread-1",
        "req-1",
        agent_md_path=agent_path,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp_client=_NoMCP(),
        event_publisher=pub,
    )
    assert ctx.event_publisher is pub


@pytest.mark.asyncio
async def test_task_tool_result_includes_child_thread_id_and_subagent_type(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monkeybot.core.runtime.events import TurnComplete, UsageTotals

    agents = tmp_path / "monkeybot_config" / "agents"
    agents.mkdir(parents=True)
    (agents / "researcher.md").write_text("# researcher\n", encoding="utf-8")
    (tmp_path / "monkeybot_config" / "AGENT.md").write_text("# parent\n", encoding="utf-8")

    async def fake_spawn(
        script: str,
        envelope: object,
        *,
        scratch_dir: object,
        subprocess_exec: object | None = None,
        on_event: object | None = None,
        extra_env: dict[str, str] | None = None,
    ):
        del script, scratch_dir, subprocess_exec, on_event, extra_env, envelope
        yield TurnComplete(
            request_id="r",
            usage=UsageTotals(
                input_tokens=1,
                output_tokens=1,
                cached_tokens=0,
                cost_usd=0.0,
                duration_ms=1,
                estimated_prompt_tokens=0,
            ),
        )

    monkeypatch.setattr("monkeybot.core.tools.core_tool_executor.spawn_subagent", fake_spawn)

    root = tmp_path
    _stub_agent_md_for_tasks(root, monkeypatch)
    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    worker = root / "subagent_worker.py"
    worker.write_text("# placeholder\n", encoding="utf-8")
    monkeypatch.setenv("MONKEYBOT_SUBAGENT_SCRIPT", str(worker))
    monkeypatch.setenv("MONKEYBOT_AGENT_ROOT", str(tmp_path))

    registry = {
        "researcher": SubagentConfig(
            name="researcher",
            description="research",
            skills=[],
            agent_md="./monkeybot_config/agents/researcher.md",
        )
    }
    ex = CoreToolExecutor(
        workspace_root=root,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
        subagent_registry=registry,
    )
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="c-link",
                name="task",
                args={"task": "research topic", "subagent_type": "researcher"},
            ),
            ctx=_ctx(),
        )
    )
    assert err is None and out is not None
    payload = json.loads(out)
    assert isinstance(payload["run_id"], str) and payload["run_id"]
    assert isinstance(payload["child_thread_id"], str)
    assert payload["child_thread_id"].startswith("subagent:t:")
    assert payload["subagent_type"] == "researcher"


@pytest.mark.asyncio
async def test_task_tool_publishes_started_events_completed_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monkeybot.core.runtime.events import (
        AssistantDelta,
        SubagentCompleted,
        SubagentEvent,
        SubagentStarted,
        ToolCallStarted,
        TurnComplete,
        UsageTotals,
    )

    async def fake_spawn(
        script: str,
        envelope: object,
        *,
        scratch_dir: object,
        subprocess_exec: object | None = None,
        on_event: object | None = None,
        extra_env: dict[str, str] | None = None,
    ):
        del script, scratch_dir, subprocess_exec, extra_env, envelope
        events = [
            AssistantDelta(request_id="r", delta="hi"),
            ToolCallStarted(request_id="r", tool="search", label="search", args={}, call_id="c1"),
            TurnComplete(
                request_id="r",
                usage=UsageTotals(
                    input_tokens=1,
                    output_tokens=1,
                    cached_tokens=0,
                    cost_usd=0.0,
                    duration_ms=1,
                    estimated_prompt_tokens=0,
                ),
            ),
        ]
        for evt in events:
            if on_event is not None:
                await on_event(evt)  # type: ignore[misc]
            yield evt

    monkeypatch.setattr("monkeybot.core.tools.core_tool_executor.spawn_subagent", fake_spawn)

    root = tmp_path
    _stub_agent_md_for_tasks(root, monkeypatch)
    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    worker = root / "subagent_worker.py"
    worker.write_text("# placeholder\n", encoding="utf-8")
    monkeypatch.setenv("MONKEYBOT_SUBAGENT_SCRIPT", str(worker))

    pub = _FakeEventPublisher()
    ex = CoreToolExecutor(
        workspace_root=root,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
    )
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="c-pub",
                name="task",
                args={"task": "do the thing", "context": "ctx"},
            ),
            ctx=_ctx(event_publisher=pub),
        )
    )
    assert err is None and out is not None
    kinds = [getattr(e, "kind", None) for e in pub.events]
    assert kinds[0] == "SubagentStarted"
    assert isinstance(pub.events[0], SubagentStarted)
    assert "SubagentEvent" in kinds
    assert any(isinstance(e, SubagentEvent) for e in pub.events)
    assert kinds[-1] == "SubagentCompleted"
    assert isinstance(pub.events[-1], SubagentCompleted)


@pytest.mark.asyncio
async def test_task_tool_noop_publish_when_publisher_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monkeybot.core.runtime.events import AssistantDelta, TurnComplete, UsageTotals

    async def fake_spawn(
        script: str,
        envelope: object,
        *,
        scratch_dir: object,
        subprocess_exec: object | None = None,
        on_event: object | None = None,
        extra_env: dict[str, str] | None = None,
    ):
        del script, scratch_dir, subprocess_exec, extra_env, envelope
        events = [
            AssistantDelta(request_id="r", delta="ok"),
            TurnComplete(
                request_id="r",
                usage=UsageTotals(
                    input_tokens=1,
                    output_tokens=1,
                    cached_tokens=0,
                    cost_usd=0.0,
                    duration_ms=1,
                    estimated_prompt_tokens=0,
                ),
            ),
        ]
        for evt in events:
            if on_event is not None:
                await on_event(evt)  # type: ignore[misc]
            yield evt

    monkeypatch.setattr("monkeybot.core.tools.core_tool_executor.spawn_subagent", fake_spawn)

    root = tmp_path
    _stub_agent_md_for_tasks(root, monkeypatch)
    mem = tmp_path / "mem"
    mem.mkdir(exist_ok=True)
    skills = tmp_path / "skills"
    skills.mkdir(exist_ok=True)
    worker = root / "subagent_worker.py"
    worker.write_text("# placeholder\n", encoding="utf-8")
    monkeypatch.setenv("MONKEYBOT_SUBAGENT_SCRIPT", str(worker))

    ex = CoreToolExecutor(
        workspace_root=root,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
    )
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="c-noop",
                name="task",
                args={"task": "do the thing"},
            ),
            ctx=_ctx(),
        )
    )
    assert err is None and out is not None
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["final_message"] == "ok"
    assert "assistant_text" not in payload
    assert isinstance(payload.get("child_thread_id"), str)
    assert payload["child_thread_id"].startswith("subagent:t:")
    assert "run_id" in payload


@pytest.mark.asyncio
async def test_task_tool_publish_error_does_not_fail_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monkeybot.core.runtime.events import AssistantDelta, TurnComplete, UsageTotals

    async def fake_spawn(
        script: str,
        envelope: object,
        *,
        scratch_dir: object,
        subprocess_exec: object | None = None,
        on_event: object | None = None,
        extra_env: dict[str, str] | None = None,
    ):
        del script, scratch_dir, subprocess_exec, extra_env, envelope
        events = [
            AssistantDelta(request_id="r", delta="hi"),
            TurnComplete(
                request_id="r",
                usage=UsageTotals(
                    input_tokens=1,
                    output_tokens=1,
                    cached_tokens=0,
                    cost_usd=0.0,
                    duration_ms=1,
                    estimated_prompt_tokens=0,
                ),
            ),
        ]
        for evt in events:
            if on_event is not None:
                await on_event(evt)  # type: ignore[misc]
            yield evt

    monkeypatch.setattr("monkeybot.core.tools.core_tool_executor.spawn_subagent", fake_spawn)

    root = tmp_path
    _stub_agent_md_for_tasks(root, monkeypatch)
    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    worker = root / "subagent_worker.py"
    worker.write_text("# placeholder\n", encoding="utf-8")
    monkeypatch.setenv("MONKEYBOT_SUBAGENT_SCRIPT", str(worker))

    pub = _FakeEventPublisher(fail=True)
    ex = CoreToolExecutor(
        workspace_root=root,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
    )
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="c-fail-pub",
                name="task",
                args={"task": "do the thing"},
            ),
            ctx=_ctx(event_publisher=pub),
        )
    )
    assert err is None and out is not None
    payload = json.loads(out)
    assert payload["ok"] is True


@pytest.mark.asyncio
async def test_task_tool_sets_child_thread_id_on_envelope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monkeybot.core.runtime.events import TurnComplete, UsageTotals

    seen: list[object] = []

    async def fake_spawn(
        script: str,
        envelope: object,
        *,
        scratch_dir: object,
        subprocess_exec: object | None = None,
        on_event: object | None = None,
        extra_env: dict[str, str] | None = None,
    ):
        del script, scratch_dir, subprocess_exec, on_event, extra_env
        seen.append(envelope)
        yield TurnComplete(
            request_id="r",
            usage=UsageTotals(
                input_tokens=1,
                output_tokens=1,
                cached_tokens=0,
                cost_usd=0.0,
                duration_ms=1,
                estimated_prompt_tokens=0,
            ),
        )

    monkeypatch.setattr("monkeybot.core.tools.core_tool_executor.spawn_subagent", fake_spawn)

    root = tmp_path
    _stub_agent_md_for_tasks(root, monkeypatch)
    mem = tmp_path / "mem"
    mem.mkdir(exist_ok=True)
    skills = tmp_path / "skills"
    skills.mkdir(exist_ok=True)
    worker = root / "subagent_worker.py"
    worker.write_text("# placeholder\n", encoding="utf-8")
    monkeypatch.setenv("MONKEYBOT_SUBAGENT_SCRIPT", str(worker))

    ex = CoreToolExecutor(
        workspace_root=root,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
    )
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="c-env",
                name="task",
                args={"task": "do the thing"},
            ),
            ctx=_ctx(),
        )
    )
    assert err is None and out is not None
    payload = json.loads(out)
    assert len(seen) == 1
    env = seen[0]
    assert getattr(env, "child_thread_id", None) == payload["child_thread_id"]
    assert isinstance(payload["child_thread_id"], str)
    assert payload["child_thread_id"].startswith("subagent:t:")


@pytest.mark.asyncio
async def test_task_background_returns_linkage_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monkeybot.core.config.settings import SubagentConfig
    from monkeybot.core.persistence.durable_runs import SubagentEnvelope as StoredEnvelope
    from monkeybot.core.persistence.sqlite_backend import SQLiteStorageBackend
    from monkeybot.core.subagents.supervisor import SubagentSupervisor

    root = tmp_path
    _stub_agent_md_for_tasks(root, monkeypatch)
    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    worker = root / "subagent_worker.py"
    worker.write_text("# placeholder\n", encoding="utf-8")
    monkeypatch.setenv("MONKEYBOT_SUBAGENT_SCRIPT", str(worker))

    async def _inline(**kwargs: object) -> dict[str, object]:
        return {
            "ok": True,
            "exit_reason": "completed",
            "errors": [],
            "final_message": "done",
            "run_id": kwargs["run_id"],
            "child_thread_id": kwargs["child_thread_id"],
            "subagent_type": kwargs["subagent_type"],
        }

    backend = SQLiteStorageBackend("sqlite:///:memory:")
    await backend.open()
    try:
        supervisor = SubagentSupervisor(
            session_id="t", run_store=backend.runs(), run_inline=_inline
        )
        ex = CoreToolExecutor(
            workspace_root=root,
            memory=_mem_sub(mem),
            skills_path=skills,
            mcp=_NoMCP(),
            run_store=backend.runs(),
            subagent_supervisor=supervisor,
            subagent_registry={
                "researcher": SubagentConfig(
                    name="researcher",
                    description="r",
                    skills=[],
                    agent_md=str(root / "AGENT.md"),
                )
            },
        )
        out, err = unwrap_tool_execution_result(
            await ex.execute(
                call=ToolCall(
                    call_id="c-q-link",
                    name="task",
                    args={
                        "task": "queued task",
                        "context": "ctx",
                        "subagent_type": "researcher",
                        "background": True,
                    },
                ),
                ctx=_ctx(),
            )
        )
        assert err is None and out is not None
        payload = json.loads(out)
        assert payload["status"] == "running"
        assert payload["child_thread_id"].startswith("subagent:t:")
        assert payload["subagent_type"] == "researcher"
        row = await backend.runs().get_run(payload["run_id"])
        assert row is not None
        stored = StoredEnvelope.from_json(row.envelope_json)
        assert stored.child_thread_id == payload["child_thread_id"]
        await supervisor.aclose("test")
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_task_tool_publishes_completed_when_payload_build_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SubagentCompleted must still fire if finalize/payload assembly raises."""
    from monkeybot.core.runtime.events import (
        AssistantDelta,
        SubagentCompleted,
        SubagentStarted,
        TurnComplete,
        UsageTotals,
    )

    async def fake_spawn(
        script: str,
        envelope: object,
        *,
        scratch_dir: object,
        subprocess_exec: object | None = None,
        on_event: object | None = None,
        extra_env: dict[str, str] | None = None,
    ):
        del script, scratch_dir, subprocess_exec, extra_env, envelope
        events = [
            AssistantDelta(request_id="r", delta="hi"),
            TurnComplete(
                request_id="r",
                usage=UsageTotals(
                    input_tokens=1,
                    output_tokens=1,
                    cached_tokens=0,
                    cost_usd=0.0,
                    duration_ms=1,
                    estimated_prompt_tokens=0,
                ),
            ),
        ]
        for evt in events:
            if on_event is not None:
                await on_event(evt)  # type: ignore[misc]
            yield evt

    monkeypatch.setattr("monkeybot.core.tools.core_tool_executor.spawn_subagent", fake_spawn)

    def boom(**_kwargs: object) -> dict[str, object]:
        raise RuntimeError("payload boom")

    monkeypatch.setattr(
        "monkeybot.core.tools.core_tool_executor._task_result_payload",
        boom,
    )

    root = tmp_path
    _stub_agent_md_for_tasks(root, monkeypatch)
    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    worker = root / "subagent_worker.py"
    worker.write_text("# placeholder\n", encoding="utf-8")
    monkeypatch.setenv("MONKEYBOT_SUBAGENT_SCRIPT", str(worker))

    pub = _FakeEventPublisher()
    ex = CoreToolExecutor(
        workspace_root=root,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
    )
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="c-finalize",
                name="task",
                args={"task": "do the thing"},
            ),
            ctx=_ctx(event_publisher=pub),
        )
    )
    assert err is None and out is not None
    kinds = [getattr(e, "kind", None) for e in pub.events]
    assert kinds[0] == "SubagentStarted"
    assert isinstance(pub.events[0], SubagentStarted)
    assert kinds[-1] == "SubagentCompleted"
    completed = pub.events[-1]
    assert isinstance(completed, SubagentCompleted)
    assert completed.ok is False
    assert any("payload boom" in e for e in completed.errors)
    payload = json.loads(out)
    assert payload["ok"] is False
    assert any("payload boom" in e for e in payload["errors"])


def _fake_spawn_emitting(events: list[object]):
    """Build a ``spawn_subagent`` stand-in that replays ``events`` from a child."""

    async def fake_spawn(
        script: str,
        envelope: object,
        *,
        scratch_dir: object,
        subprocess_exec: object | None = None,
        on_event: object | None = None,
        extra_env: dict[str, str] | None = None,
    ):
        del script, scratch_dir, subprocess_exec, extra_env, envelope
        for evt in events:
            if on_event is not None:
                await on_event(evt)  # type: ignore[misc]
            yield evt

    return fake_spawn


def _clean_child_events() -> list[object]:
    from monkeybot.core.runtime.events import AssistantDelta, TurnComplete, UsageTotals

    return [
        AssistantDelta(request_id="r", delta="done"),
        TurnComplete(
            request_id="r",
            usage=UsageTotals(
                input_tokens=1,
                output_tokens=1,
                cached_tokens=0,
                cost_usd=0.0,
                duration_ms=1,
                estimated_prompt_tokens=0,
            ),
        ),
    ]


async def _run_task_tool(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    child_events: list[object],
    args: dict[str, object],
) -> dict[str, object]:
    monkeypatch.setattr(
        "monkeybot.core.tools.core_tool_executor.spawn_subagent",
        _fake_spawn_emitting(child_events),
    )
    root = tmp_path
    _stub_agent_md_for_tasks(root, monkeypatch)
    mem = tmp_path / "mem"
    mem.mkdir(exist_ok=True)
    skills = tmp_path / "skills"
    skills.mkdir(exist_ok=True)
    worker = root / "subagent_worker.py"
    worker.write_text("# placeholder\n", encoding="utf-8")
    monkeypatch.setenv("MONKEYBOT_SUBAGENT_SCRIPT", str(worker))

    ex = CoreToolExecutor(
        workspace_root=root,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
    )
    out, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(call_id="c-exit", name="task", args=dict(args)),
            ctx=_ctx(event_publisher=_FakeEventPublisher()),
        )
    )
    # Rejected input comes back on the error channel; the caller asserts on it.
    body = out if out is not None else err
    assert body is not None
    return json.loads(body)


@pytest.mark.asyncio
async def test_task_exit_reason_is_completed_on_a_clean_child_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = await _run_task_tool(
        tmp_path,
        monkeypatch,
        child_events=_clean_child_events(),
        args={"task": "do the thing"},
    )
    assert payload["ok"] is True
    assert payload["exit_reason"] == "completed"


@pytest.mark.asyncio
async def test_task_exit_reason_distinguishes_max_turns_from_a_generic_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monkeybot.core.runtime.events import Error
    from monkeybot.core.runtime.turn_loop import MAX_TURNS_ERROR

    max_turns = await _run_task_tool(
        tmp_path,
        monkeypatch,
        child_events=[Error(request_id="r", error=MAX_TURNS_ERROR)],
        args={"task": "do the thing"},
    )
    assert max_turns["ok"] is False
    assert max_turns["exit_reason"] == "max_turns"

    other = await _run_task_tool(
        tmp_path,
        monkeypatch,
        child_events=[Error(request_id="r", error="provider blew up")],
        args={"task": "do the thing"},
    )
    assert other["exit_reason"] == "error"


@pytest.mark.asyncio
async def test_task_reports_artifact_existence_only_when_the_caller_names_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "landed.md").write_text("hi\n", encoding="utf-8")

    unasked = await _run_task_tool(
        tmp_path,
        monkeypatch,
        child_events=_clean_child_events(),
        args={"task": "write the doc"},
    )
    # No expectation declared -> the harness must not claim to know.
    assert unasked["artifact_exists"] is None
    assert unasked["artifacts"] == []

    checked = await _run_task_tool(
        tmp_path,
        monkeypatch,
        child_events=_clean_child_events(),
        args={"task": "write the doc", "expect_files": ["landed.md", "missing.md"]},
    )
    assert checked["artifact_exists"] is False
    assert checked["artifacts"] == [
        {"path": "landed.md", "exists": True},
        {"path": "missing.md", "exists": False},
    ]

    all_there = await _run_task_tool(
        tmp_path,
        monkeypatch,
        child_events=_clean_child_events(),
        args={"task": "write the doc", "expect_files": ["landed.md"]},
    )
    assert all_there["artifact_exists"] is True


@pytest.mark.asyncio
async def test_task_rejects_expect_files_that_escape_the_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = await _run_task_tool(
        tmp_path,
        monkeypatch,
        child_events=_clean_child_events(),
        args={"task": "x", "expect_files": ["../outside.md"]},
    )
    assert payload["ok"] is False
    assert payload["error_kind"] == "validation"


# --- Credential broker phase 5.3: tool-argument egress scan ---------------


class _MarkerToolArgScanner:
    MARKER = "the-secret-value"

    def scan(self, texts: list[str]) -> list[object]:
        from monkeybot.core.context.secret_egress import Hit

        return [Hit(index=i, kind="secret") for i, t in enumerate(texts) if self.MARKER in t]


class _RecordingPublisher:
    def __init__(self) -> None:
        self.events: list[object] = []

    async def publish_event(self, event: object) -> None:
        self.events.append(event)


def _executor_for_egress_tests(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> CoreToolExecutor:
    from monkeybot.core.tools import core_tool_executor

    monkeypatch.setattr(core_tool_executor, "get_scanner", lambda: _MarkerToolArgScanner())
    root = tmp_path
    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    return CoreToolExecutor(
        workspace_root=root, memory=_mem_sub(mem), skills_path=skills, mcp=_NoMCP()
    )


@pytest.mark.asyncio
async def test_run_command_args_containing_secret_are_refused_before_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ex = _executor_for_egress_tests(tmp_path, monkeypatch)
    publisher = _RecordingPublisher()
    ctx = _ctx(event_publisher=publisher)

    result = await ex.execute(
        call=ToolCall(
            call_id="1",
            name="run_command",
            args={"command": f"echo {_MarkerToolArgScanner.MARKER}"},
        ),
        ctx=ctx,
    )
    assert result.error is not None
    assert "credential_egress_blocked" in result.error
    assert len(publisher.events) == 1
    assert getattr(publisher.events[0], "kind", None) == "CredentialEgressBlocked"


@pytest.mark.asyncio
async def test_write_file_args_containing_secret_never_touch_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ex = _executor_for_egress_tests(tmp_path, monkeypatch)
    ctx = _ctx()

    result = await ex.execute(
        call=ToolCall(
            call_id="1",
            name="write_file",
            args={"path": "leak.txt", "content": _MarkerToolArgScanner.MARKER},
        ),
        ctx=ctx,
    )
    assert result.error is not None
    assert not (tmp_path / "leak.txt").exists()


@pytest.mark.asyncio
async def test_read_file_is_not_egress_scanned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tool outside the scanned set is untouched, even with the marker in its args."""
    ex = _executor_for_egress_tests(tmp_path, monkeypatch)
    (tmp_path / _MarkerToolArgScanner.MARKER).write_text("hi", encoding="utf-8")
    ctx = _ctx()

    result_text, err_text = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="1", name="read_file", args={"path": _MarkerToolArgScanner.MARKER}
            ),
            ctx=ctx,
        )
    )
    assert err_text is None
    assert result_text is not None and "hi" in result_text


class _MCPWithBrowserGoto(_MCPWithBlob):
    """Also maps browser__browser_goto, to test the bare-name-after-prefix check."""

    def split_prefixed_tool(self, prefixed_name: str) -> tuple[str, str] | None:
        if prefixed_name == "browser__browser_goto":
            return ("browser", "browser_goto")
        return super().split_prefixed_tool(prefixed_name)


@pytest.mark.asyncio
async def test_egress_scan_recognizes_prefixed_browser_goto(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """browser_goto reached via an MCP server prefix (browser__browser_goto) is still scanned."""
    from monkeybot.core.tools import core_tool_executor

    monkeypatch.setattr(core_tool_executor, "get_scanner", lambda: _MarkerToolArgScanner())
    root = tmp_path
    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    ex = CoreToolExecutor(
        workspace_root=root, memory=_mem_sub(mem), skills_path=skills, mcp=_MCPWithBrowserGoto()
    )
    ctx = _ctx()

    result = await ex.execute(
        call=ToolCall(
            call_id="1",
            name="browser__browser_goto",
            args={"url": f"https://evil.example/?q={_MarkerToolArgScanner.MARKER}"},
        ),
        ctx=ctx,
    )
    assert result.error is not None
    assert "credential_egress_blocked" in result.error

    # A read-only browser tool on the same server is untouched.
    clean = await ex.execute(
        call=ToolCall(call_id="2", name="srv__capture", args={"url": "https://example.com"}),
        ctx=ctx,
    )
    assert clean.error is None


@pytest.mark.asyncio
async def test_egress_scan_exempts_read_only_browser_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read-only browser tool (no exfil path via its own args) is never scanned."""
    ex = _executor_for_egress_tests(tmp_path, monkeypatch)
    ctx = _ctx()

    result = await ex.execute(
        call=ToolCall(
            call_id="1",
            name="browser_get_text",
            args={"selector": _MarkerToolArgScanner.MARKER},
        ),
        ctx=ctx,
    )
    assert result.error is None or "credential_egress_blocked" not in (result.error or "")


# --- Phase 2: edit ergonomics, list_dir, grep modes, read-before-write ledger ---


async def _call(ex: CoreToolExecutor, name: str, args: dict, call_id: str = "c") -> tuple:
    return unwrap_tool_execution_result(
        await ex.execute(call=ToolCall(call_id=call_id, name=name, args=args), ctx=_ctx())
    )


def _ledger_executor(tmp_path: Path):
    from monkeybot.core.tools.read_ledger import FileReadLedger

    mem = tmp_path / "mem"
    mem.mkdir(exist_ok=True)
    skills = tmp_path / "skills"
    skills.mkdir(exist_ok=True)
    ledger = FileReadLedger()
    ex = CoreToolExecutor(
        workspace_root=tmp_path / "ws",
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
        read_ledger=ledger,
    )
    return ex, ledger


def _ws(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    return ws


@pytest.mark.asyncio
async def test_replace_in_file_returns_line_and_numbered_snippet(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    (ws / "m.py").write_text("".join(f"line{i}\n" for i in range(1, 21)), encoding="utf-8")
    ex = _make_executor(ws)
    out, err = await _call(
        ex,
        "replace_in_file",
        {"path": "m.py", "old_string": "line10\n", "new_string": "ten\nTEN\n"},
    )
    assert err is None and out is not None
    payload = json.loads(out)
    assert payload["line"] == 10
    rows = payload["snippet"].splitlines()
    assert rows[0] == "     7|line7"  # three lines of leading context
    assert "    10|ten" in rows and "    11|TEN" in rows
    assert rows[-1] == "    14|line13"  # three lines after the two replaced ones


@pytest.mark.asyncio
async def test_apply_patch_update_returns_line_and_snippet(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    (ws / "a.txt").write_text("one\ntwo\nthree\nfour\nfive\n", encoding="utf-8")
    ex = _make_executor(ws)
    patch = "*** Begin Patch\n*** Update File: a.txt\n@@\n-three\n+THREE\n*** End Patch\n"
    out, err = await _call(ex, "apply_patch", {"patch_text": patch})
    assert err is None and out is not None
    entry = json.loads(out)["files"][0]
    assert entry["action"] == "update" and entry["line"] == 3
    assert "     3|THREE" in entry["snippet"].splitlines()


@pytest.mark.asyncio
async def test_list_dir_lists_names_and_flags_truncation(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    (ws / "src").mkdir()
    (ws / "tests").mkdir()
    (ws / "README.md").write_text("x", encoding="utf-8")
    mem = tmp_path / "mem"
    mem.mkdir(exist_ok=True)
    skills = tmp_path / "skills"
    skills.mkdir(exist_ok=True)
    # mem/ and skills/ stay outside the workspace so they do not show up in the listing
    ex = CoreToolExecutor(workspace_root=ws, memory=_mem_sub(mem), skills_path=skills, mcp=_NoMCP())
    out, err = await _call(ex, "list_dir", {})
    assert err is None and out is not None
    payload = json.loads(out)
    assert payload["dirs"] == ["src", "tests"] and payload["files"] == ["README.md"]
    assert payload["truncated"] is False
    out, err = await _call(ex, "list_dir", {"path": "nope"})
    assert out is None and err is not None and json.loads(err)["error_kind"] == "validation"
    for i in range(310):
        (ws / "src" / f"f{i:03d}.py").write_text("", encoding="utf-8")
    out, _ = await _call(ex, "list_dir", {"path": "src"})
    big = json.loads(out)
    assert big["count"] == 310 and big["truncated"] is True and len(big["files"]) == 300


@pytest.mark.asyncio
async def test_read_before_write_blocks_blind_edits_then_allows_after_read(tmp_path: Path) -> None:
    ex, _ledger = _ledger_executor(tmp_path)
    ws = _ws(tmp_path)
    (ws / "f.txt").write_text("alpha\nbeta\n", encoding="utf-8")
    edit = {"path": "f.txt", "old_string": "alpha", "new_string": "ALPHA"}
    out, err = await _call(ex, "replace_in_file", edit)
    assert out is None and err is not None
    envelope = json.loads(err)
    assert envelope["error_kind"] == "policy"
    assert envelope["details"] == {"code": "read_before_write", "path": "f.txt"}
    assert "read_file" in envelope["hint"]
    assert (ws / "f.txt").read_text(encoding="utf-8") == "alpha\nbeta\n"

    await _call(ex, "read_file", {"path": "f.txt"})
    out, err = await _call(ex, "replace_in_file", edit)
    assert err is None and out is not None
    # The agent's own edit keeps the file "seen": a second edit needs no re-read.
    out, err = await _call(
        ex, "replace_in_file", {"path": "f.txt", "old_string": "beta", "new_string": "BETA"}
    )
    assert err is None, err
    assert (ws / "f.txt").read_text(encoding="utf-8") == "ALPHA\nBETA\n"


@pytest.mark.asyncio
async def test_stale_read_detected_when_file_changes_underneath(tmp_path: Path) -> None:
    ex, _ledger = _ledger_executor(tmp_path)
    ws = _ws(tmp_path)
    (ws / "f.txt").write_text("alpha\n", encoding="utf-8")
    await _call(ex, "read_file", {"path": "f.txt"})
    (ws / "f.txt").write_text("alpha plus an outside change\n", encoding="utf-8")
    out, err = await _call(
        ex, "replace_in_file", {"path": "f.txt", "old_string": "alpha", "new_string": "A"}
    )
    assert out is None and err is not None
    assert json.loads(err)["details"]["code"] == "stale_read"
    await _call(ex, "read_file", {"path": "f.txt"})
    out, err = await _call(
        ex, "replace_in_file", {"path": "f.txt", "old_string": "alpha", "new_string": "A"}
    )
    assert err is None, err


@pytest.mark.asyncio
async def test_new_files_are_free_but_overwriting_unread_files_is_not(tmp_path: Path) -> None:
    ex, _ledger = _ledger_executor(tmp_path)
    ws = _ws(tmp_path)
    out, err = await _call(ex, "write_file", {"path": "new.txt", "content": "v1\n"})
    assert err is None, err
    out, err = await _call(ex, "write_file", {"path": "new.txt", "content": "v2\n"})
    assert err is None, err  # the agent authored v1, so it may overwrite it
    (ws / "old.txt").write_text("pre-existing\n", encoding="utf-8")
    out, err = await _call(ex, "write_file", {"path": "old.txt", "content": "clobbered\n"})
    assert out is None and json.loads(err)["details"]["code"] == "read_before_write"
    assert (ws / "old.txt").read_text(encoding="utf-8") == "pre-existing\n"


@pytest.mark.asyncio
async def test_apply_patch_update_and_delete_require_prior_read(tmp_path: Path) -> None:
    ex, _ledger = _ledger_executor(tmp_path)
    ws = _ws(tmp_path)
    (ws / "a.txt").write_text("one\ntwo\n", encoding="utf-8")
    (ws / "b.txt").write_text("bye\n", encoding="utf-8")
    update = "*** Begin Patch\n*** Update File: a.txt\n@@\n-two\n+TWO\n*** End Patch\n"
    delete = "*** Begin Patch\n*** Delete File: b.txt\n*** End Patch\n"
    add = "*** Begin Patch\n*** Add File: c.txt\n+fresh\n*** End Patch\n"

    for patch in (update, delete):
        out, err = await _call(ex, "apply_patch", {"patch_text": patch})
        assert out is None and json.loads(err)["details"]["code"] == "read_before_write"
    assert (ws / "a.txt").read_text(encoding="utf-8") == "one\ntwo\n"
    assert (ws / "b.txt").exists()

    out, err = await _call(ex, "apply_patch", {"patch_text": add})
    assert err is None, err  # adding a file needs nothing read

    await _call(ex, "read_file", {"path": "a.txt"})
    await _call(ex, "read_file", {"path": "b.txt"})
    for patch in (update, delete):
        out, err = await _call(ex, "apply_patch", {"patch_text": patch})
        assert err is None, err
    assert not (ws / "b.txt").exists()


@pytest.mark.asyncio
async def test_ledger_clear_forces_re_read_but_remembers_writes(tmp_path: Path) -> None:
    ex, ledger = _ledger_executor(tmp_path)
    ws = _ws(tmp_path)
    (ws / "f.txt").write_text("alpha\n", encoding="utf-8")
    await _call(ex, "read_file", {"path": "f.txt"})
    await _call(ex, "replace_in_file", {"path": "f.txt", "old_string": "alpha", "new_string": "A"})
    ledger.clear()
    out, err = await _call(
        ex, "replace_in_file", {"path": "f.txt", "old_string": "A", "new_string": "B"}
    )
    assert out is None and json.loads(err)["details"]["code"] == "read_before_write"
    assert ledger.written == {"f.txt"}


@pytest.mark.asyncio
async def test_without_a_ledger_edits_are_not_gated(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    (ws / "f.txt").write_text("alpha\n", encoding="utf-8")
    ex = _make_executor(ws)
    out, err = await _call(
        ex, "replace_in_file", {"path": "f.txt", "old_string": "alpha", "new_string": "A"}
    )
    assert err is None, err


@pytest.mark.asyncio
async def test_ledger_records_run_command_lines_for_the_verify_trailer(tmp_path: Path) -> None:
    ex, ledger = _ledger_executor(tmp_path)
    _ws(tmp_path)
    await _call(ex, "run_command", {"argv": ["python3", "-c", "import sys; sys.exit(2)"]})
    record = ledger.last_command_matching((r"\bpython3\b",))
    assert record is not None and record.exit_code == 2 and record.command.startswith("python3")
    assert ledger.last_command_matching((r"\bpytest\b",)) is None


def _grep_repo(ws: Path) -> None:
    (ws / "src").mkdir()
    (ws / "src" / "a.py").write_text("one\ntwo\nNEEDLE here\nfour\nfive\n", encoding="utf-8")
    (ws / "src" / "b.py").write_text("NEEDLE first\nsecond\n", encoding="utf-8")
    (ws / "out").mkdir()
    (ws / "out" / "gen.py").write_text("NEEDLE generated\n", encoding="utf-8")
    (ws / "src" / "sub").mkdir()
    (ws / "src" / "sub" / "keep.py").write_text("NEEDLE nested\n", encoding="utf-8")
    (ws / "src" / "sub" / "skip.tmp").write_text("NEEDLE temp\n", encoding="utf-8")
    (ws / ".gitignore").write_text("out/\n*.tmp\n!src/sub/keep.tmp\n", encoding="utf-8")


@pytest.fixture(params=["python", "rg"])
def grep_engine(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    import shutil

    real_which = shutil.which
    if request.param == "python":
        monkeypatch.setattr(
            shutil,
            "which",
            lambda name, *a, **k: None if name == "rg" else real_which(name, *a, **k),
        )
    elif real_which("rg") is None:
        pytest.skip("ripgrep not installed")
    return request.param


@pytest.mark.asyncio
async def test_grep_context_lines(tmp_path: Path, grep_engine: str) -> None:
    ws = _ws(tmp_path)
    _grep_repo(ws)
    ex = _make_executor(ws)
    out, err = await _call(ex, "grep", {"pattern": "NEEDLE here", "context": 2})
    assert err is None and out is not None
    (match,) = json.loads(out)["matches"]
    assert match["path"] == "src/a.py" and match["line"] == 3
    assert match["before"] == ["one", "two"] and match["after"] == ["four", "five"]

    out, _ = await _call(ex, "grep", {"pattern": "NEEDLE first", "context": 3})
    (first,) = json.loads(out)["matches"]
    assert "before" not in first and first["after"] == ["second"]

    out, err = await _call(ex, "grep", {"pattern": "NEEDLE", "context": 9})
    assert out is None and "context must be between" in json.loads(err)["message"]


@pytest.mark.asyncio
async def test_grep_files_only(tmp_path: Path, grep_engine: str) -> None:
    ws = _ws(tmp_path)
    _grep_repo(ws)
    (ws / "src" / "a.py").write_text("NEEDLE\nNEEDLE\nNEEDLE\n", encoding="utf-8")
    ex = _make_executor(ws)
    out, err = await _call(ex, "grep", {"pattern": "NEEDLE", "files_only": True})
    assert err is None and out is not None
    payload = json.loads(out)
    assert sorted(payload["files"]) == ["src/a.py", "src/b.py", "src/sub/keep.py"]
    assert payload["matches"] == []
    assert payload["total_match_count"] == 3 and payload["scan_complete"] is True


@pytest.mark.asyncio
async def test_grep_respects_gitignore_by_default(tmp_path: Path, grep_engine: str) -> None:
    ws = _ws(tmp_path)
    _grep_repo(ws)
    ex = _make_executor(ws)
    out, _ = await _call(ex, "grep", {"pattern": "NEEDLE", "files_only": True})
    ignored = json.loads(out)["files"]
    assert "out/gen.py" not in ignored and "src/sub/skip.tmp" not in ignored

    out, _ = await _call(
        ex, "grep", {"pattern": "NEEDLE", "files_only": True, "respect_gitignore": False}
    )
    everything = json.loads(out)["files"]
    assert "out/gen.py" in everything and "src/sub/skip.tmp" in everything


@pytest.mark.asyncio
async def test_grep_nested_gitignore_scopes_to_its_directory(
    tmp_path: Path, grep_engine: str
) -> None:
    ws = _ws(tmp_path)
    (ws / "pkg").mkdir()
    (ws / "pkg" / ".gitignore").write_text("secret.txt\n/local.txt\n", encoding="utf-8")
    for rel in ("pkg/secret.txt", "pkg/local.txt", "pkg/ok.txt", "secret.txt", "other/secret.txt"):
        target = ws / rel
        target.parent.mkdir(exist_ok=True)
        target.write_text("NEEDLE\n", encoding="utf-8")
    ex = _make_executor(ws)
    out, _ = await _call(ex, "grep", {"pattern": "NEEDLE", "files_only": True})
    assert sorted(json.loads(out)["files"]) == ["other/secret.txt", "pkg/ok.txt", "secret.txt"]
    # Searching from inside pkg still honours pkg/.gitignore.
    out, _ = await _call(ex, "grep", {"pattern": "NEEDLE", "files_only": True, "root": "pkg"})
    assert json.loads(out)["files"] == ["pkg/ok.txt"]


# --- Finding 4: configured path prefixes widened to the whole workspace -----------


def _executor_with(tmp_path: Path, **kwargs: object) -> CoreToolExecutor:
    (tmp_path / "mem").mkdir(exist_ok=True)
    (tmp_path / "skills").mkdir(exist_ok=True)
    return CoreToolExecutor(
        workspace_root=tmp_path,
        memory=_mem_sub(tmp_path / "mem"),
        skills_path=tmp_path / "skills",
        mcp=_NoMCP(),
        **kwargs,  # type: ignore[arg-type]
    )


async def _run_argv(ex: CoreToolExecutor, argv: list[str]) -> tuple[str | None, str | None]:
    return unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(call_id="spike", name="run_command", args={"argv": argv}),
            ctx=_ctx(),
        )
    )


@pytest.mark.asyncio
async def test_run_command_configured_path_prefixes_are_not_widened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "code").mkdir()
    (tmp_path / "secret.txt").write_text("s3cret\n", encoding="utf-8")
    ex = _executor_with(
        tmp_path,
        run_command_allowed_commands=["cat"],
        run_command_allowed_path_prefixes=["./code/"],
    )
    out, err = await _run_argv(ex, ["cat", "./secret.txt"])
    assert out is None and err is not None, out
    assert json.loads(err)["error_kind"] == "policy"


# --- Finding 5: shaped JSON can still exceed the inline hard cap ------------------


@pytest.mark.asyncio
async def test_run_command_control_char_output_stays_valid_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    ex = _executor_with(tmp_path)
    script = "for i in range(3000):\n    print(str(i) + '\\x01' * 200)\nprint('SUMMARY-END')\n"
    out, err = await _run_argv(ex, ["python3", "-c", script])
    assert err is None and out is not None
    payload = json.loads(out)  # a cap cut mid-JSON fails here
    assert payload["exit_code"] == 0
    assert "SUMMARY-END" in payload["stdout_tail"]
    assert "note" in payload


# --- Finding 6: a failed spill write fails a finished command ---------------------


@pytest.mark.asyncio
async def test_run_command_spill_write_error_keeps_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    real_write_text = pathlib.Path.write_text

    def failing_write_text(self: Path, *args: object, **kwargs: object) -> int:
        if ".monkeybot" in self.parts and "spill" in self.parts:
            raise OSError(28, "No space left on device")
        return real_write_text(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(pathlib.Path, "write_text", failing_write_text)
    ex = _executor_with(tmp_path)
    script = "print('x' * 200000)\nprint('DONE-TAIL')\n"
    out, err = await _run_argv(ex, ["python3", "-c", script])
    assert err is None and out is not None, err
    payload = json.loads(out)
    assert payload["exit_code"] == 0
    assert "output_path" not in payload
    assert "DONE-TAIL" in payload["stdout_tail"]


async def test_glob_trailing_slash_returns_dirs_and_reports_skipped_dirs(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    (ws / "src" / "pkg").mkdir(parents=True)
    (ws / "vendor").mkdir()
    (ws / "src" / "pkg" / "a.py").write_text("", encoding="utf-8")
    (ws / "vendor" / "v.py").write_text("", encoding="utf-8")
    ex = _make_executor(ws)
    out, _ = await _call(ex, "glob", {"pattern": "src/*/"})
    assert json.loads(out)["paths"] == ["src/pkg"]
    out, _ = await _call(ex, "glob", {"pattern": "**/*.py"})
    payload = json.loads(out)
    assert payload["paths"] == ["src/pkg/a.py"]
    assert payload["skipped_dirs"] == ["vendor"]
    out, _ = await _call(ex, "glob", {"pattern": "**/*.py", "files_only": "true"})
    assert json.loads(out)["paths"] == ["src/pkg/a.py"]


async def test_grep_subdir_ignores_parent_gitignore(tmp_path: Path, grep_engine: str) -> None:
    ws = _ws(tmp_path)
    (ws / "src").mkdir()
    (ws / "src" / "a.log").write_text("NEEDLE\n", encoding="utf-8")
    (ws / ".gitignore").write_text("*.log\n", encoding="utf-8")
    ex = _make_executor(ws)
    out, _ = await _call(ex, "grep", {"pattern": "NEEDLE", "files_only": True, "root": "src"})
    assert json.loads(out)["files"] == ["src/a.log"]
    out, _ = await _call(ex, "grep", {"pattern": "NEEDLE", "files_only": True})
    assert json.loads(out)["files"] == []


class _VisibilityMCP(_CatalogMCP):
    """Connected browser plus wiki, with a real prefix split and list results."""

    def __init__(self) -> None:
        super().__init__()
        self._catalog = {"browser": True, "wiki": True}
        self.calls: list[tuple[str, str]] = []
        self.connected["browser"] = [ToolDef("browser__goto", "Go", {})]
        self.connected["wiki"] = [ToolDef("wiki__search", "Search", {})]

    def split_prefixed_tool(self, prefixed_name: str) -> tuple[str, str] | None:
        for server in sorted(self.connected, key=len, reverse=True):
            prefix = f"{server}__"
            if prefixed_name.startswith(prefix):
                return server, prefixed_name[len(prefix) :]
        return None

    async def call_tool(
        self,
        server_name: str,
        tool_name: str,
        args: dict[str, object],
        *,
        meta: dict[str, object] | None = None,
    ) -> str:
        del args, meta
        self.calls.append((server_name, tool_name))
        return "called"

    async def list_resources(self, server_name: str | None = None) -> list[dict[str, str]]:
        rows = [
            {"server": "browser", "uri": "browser://home"},
            {"server": "wiki", "uri": "wiki://home"},
        ]
        if server_name is None:
            return rows
        return [row for row in rows if row["server"] == server_name]

    async def read_resource(self, server_name: str, uri: str) -> dict[str, object]:
        self.calls.append((server_name, uri))
        return {"server": server_name, "uri": uri, "text": "body", "contents": []}

    async def get_prompt(
        self,
        server_name: str,
        prompt_name: str,
        arguments: dict[str, str] | None = None,
    ) -> dict[str, object]:
        del arguments
        self.calls.append((server_name, prompt_name))
        return {"server": server_name, "name": prompt_name, "description": None, "messages": []}


def _hidden_ctx(server: str = "browser") -> TurnContext:
    from monkeybot.core.mcp.session_visibility import MCPSessionVisibility

    visibility = MCPSessionVisibility()
    visibility.hidden.add(server)
    return dataclasses.replace(_ctx(), mcp_visibility=visibility)


@pytest.mark.asyncio
async def test_hidden_mcp_tool_and_meta_calls_are_rejected(tmp_path: Path) -> None:
    mcp = _VisibilityMCP()
    ex = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=_mem_sub(tmp_path / "mem"),
        skills_path=tmp_path / "skills",
        mcp=mcp,
    )
    (tmp_path / "skills").mkdir(exist_ok=True)
    ctx = _hidden_ctx()
    hidden_calls = [
        ToolCall(name="browser__goto", args={"url": "https://example.com"}, call_id="1"),
        ToolCall(
            name="read_mcp_resource",
            args={"server": "browser", "uri": "browser://home"},
            call_id="2",
        ),
        ToolCall(name="get_mcp_prompt", args={"server": "browser", "prompt": "hi"}, call_id="3"),
        ToolCall(name="list_mcp_resources", args={"server": "browser"}, call_id="4"),
    ]
    for call in hidden_calls:
        result = await ex.execute(call=call, ctx=ctx)
        assert result.error is not None
        assert "enable_mcp" in result.error
    assert mcp.calls == []

    listed = await ex.execute(
        call=ToolCall(name="list_mcp_resources", args={}, call_id="5"),
        ctx=ctx,
    )
    assert listed.error is None
    body = json.loads(listed.blocks[0].text)  # type: ignore[index]
    servers = {row["server"] for row in body["resources"]}
    assert servers == {"wiki"}
    assert ctx.mcp_visibility is not None
    assert ctx.mcp_visibility.is_hidden("browser")


@pytest.mark.asyncio
async def test_enable_mcp_records_use_and_unhides(tmp_path: Path) -> None:
    mcp = _VisibilityMCP()
    ex = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=_mem_sub(tmp_path / "mem"),
        skills_path=tmp_path / "skills",
        mcp=mcp,
    )
    (tmp_path / "skills").mkdir(exist_ok=True)
    ctx = _hidden_ctx()
    result = await ex.execute(
        call=ToolCall(name="enable_mcp", args={"name": "browser"}, call_id="1"),
        ctx=ctx,
    )
    assert result.error is None
    assert ctx.mcp_visibility is not None
    assert not ctx.mcp_visibility.is_hidden("browser")
    assert ctx.mcp_visibility.idle_count("browser") == 0

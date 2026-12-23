"""Unit tests for mounted linked roots (links.json + symlinked workspace entries)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from monkeybot.core.context import TurnContext
from monkeybot.core.tools.change_recorder import (
    ChangeRevertError,
    ChangeStore,
    capture_preimages,
    commit_file_changes,
)
from monkeybot.core.tools.inspector import InspectorToolCall
from monkeybot.core.tools.linked_roots import LinkedRootsStore
from monkeybot.core.tools.path_grant_inspector import PathGrantInspector
from monkeybot.core.tools.workspace_service import WorkspaceError, WorkspaceFileService


def _write_links(links_file: Path, entries: list[dict[str, object]]) -> None:
    links_file.parent.mkdir(parents=True, exist_ok=True)
    links_file.write_text(json.dumps(entries), encoding="utf-8")


def _make_setup(tmp_path: Path) -> tuple[Path, Path, Path, Path, WorkspaceFileService]:
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / ".monkeybot" / "plans").mkdir(parents=True)
    (ws / ".monkeybot" / "plans" / "plan.md").write_text("# plan\n", encoding="utf-8")
    (ws / "README.md").write_text("root readme needle\n", encoding="utf-8")

    ext_repo = tmp_path / "aurigaos"
    ext_repo.mkdir()
    (ext_repo / "app.py").write_text("def greet():\n    return 'hello needle'\n", encoding="utf-8")
    (ext_repo / "ignored_sub").mkdir()
    (ext_repo / "ignored_sub" / "secret.txt").write_text("excluded needle\n", encoding="utf-8")

    ext_file = tmp_path / "notes.md"
    ext_file.write_text("linked file needle\n", encoding="utf-8")

    # Symlink into workspace just like Electron does.
    os.symlink(ext_repo, ws / "aurigaos")
    os.symlink(ext_file, ws / "notes.md")

    links_file = tmp_path / "links.json"
    _write_links(
        links_file,
        [
            {
                "linkID": "link_1",
                "rootPath": str(ext_repo.resolve()),
                "displayName": "aurigaos",
                "kind": "folder",
                "excludes": ["ignored_sub"],
            },
            {
                "linkID": "link_2",
                "rootPath": str(ext_file.resolve()),
                "displayName": "notes.md",
                "kind": "file",
                "excludes": [],
            },
        ],
    )
    service = WorkspaceFileService(ws, links_file=links_file, allow_home_reads=True)
    return ws, ext_repo, ext_file, links_file, service


def test_list_dir_hides_dot_monkeybot_and_shows_links(tmp_path: Path) -> None:
    _ws, _ext_repo, _ext_file, _links, service = _make_setup(tmp_path)
    entries = service.list_directory(".")
    names = [e["name"] for e in entries]
    assert ".monkeybot" not in names
    assert "README.md" in names
    assert "aurigaos" in names
    assert "notes.md" in names
    kinds = {e["name"]: e["kind"] for e in entries}
    assert kinds["aurigaos"] == "dir"
    assert kinds["notes.md"] == "file"

    # Explicit path into .monkeybot/plans still works.
    plan_entries = service.list_directory(".monkeybot/plans")
    assert [e["name"] for e in plan_entries] == ["plan.md"]


def test_read_write_replace_across_linked_folder_and_file(tmp_path: Path) -> None:
    _ws, ext_repo, ext_file, _links, service = _make_setup(tmp_path)

    res = service.read_file("aurigaos/app.py")
    assert res["path"] == "aurigaos/app.py"
    assert "hello needle" in res["content"]

    rep = service.replace_in_file("aurigaos/app.py", "hello needle", "world updated")
    assert rep["path"] == "aurigaos/app.py"
    assert "world updated" in (ext_repo / "app.py").read_text(encoding="utf-8")

    wr = service.write_file("aurigaos/new.txt", "created in real repo\n")
    assert wr["path"] == "aurigaos/new.txt"
    assert (ext_repo / "new.txt").read_text(encoding="utf-8") == "created in real repo\n"

    nres = service.read_file("notes.md")
    assert nres["path"] == "notes.md"
    assert "linked file needle" in nres["content"]

    service.write_file("notes.md", "updated linked file\n")
    assert ext_file.read_text(encoding="utf-8") == "updated linked file\n"


def test_glob_and_grep_traverse_links_and_respect_excludes(tmp_path: Path) -> None:
    _ws, _ext_repo, _ext_file, _links, service = _make_setup(tmp_path)

    glob_res = service.glob_paths("**/*")
    paths = set(glob_res["paths"])
    assert "README.md" in paths
    assert "aurigaos/app.py" in paths
    assert "notes.md" in paths
    assert "aurigaos/ignored_sub/secret.txt" not in paths

    grep_res = service.grep("needle")
    match_paths = {m["path"] for m in grep_res["matches"]}
    assert "README.md" in match_paths
    assert "aurigaos/app.py" in match_paths
    assert "notes.md" in match_paths
    assert "aurigaos/ignored_sub/secret.txt" not in match_paths


def test_live_reload_of_links_file(tmp_path: Path) -> None:
    ws, _ext_repo, _ext_file, links_file, service = _make_setup(tmp_path)
    extra = tmp_path / "extra"
    extra.mkdir()
    (extra / "hello.txt").write_text("dynamic\n", encoding="utf-8")
    os.symlink(extra, ws / "extra")

    existing = json.loads(links_file.read_text(encoding="utf-8"))
    existing.append(
        {
            "linkID": "link_3",
            "rootPath": str(extra.resolve()),
            "displayName": "extra",
            "kind": "folder",
            "excludes": [],
        }
    )
    _write_links(links_file, existing)

    assert "dynamic" in service.read_file("extra/hello.txt")["content"]


def test_security_boundaries(tmp_path: Path) -> None:
    _ws, ext_repo, _ext_file, _links, service = _make_setup(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("secret\n", encoding="utf-8")
    os.symlink(outside, ext_repo / "escape.txt")

    # Symlink inside linked folder escaping its root is rejected.
    with pytest.raises(WorkspaceError) as exc:
        service.read_file("aurigaos/escape.txt")
    assert exc.value.code == "path_escape"

    # Excluded path is rejected.
    with pytest.raises(WorkspaceError) as exc2:
        service.read_file("aurigaos/ignored_sub/secret.txt")
    assert exc2.value.code == "not_found"

    # Credential file inside linked folder is rejected.
    (ext_repo / ".env").write_text("SECRET=1\n", encoding="utf-8")
    with pytest.raises(WorkspaceError) as exc3:
        service.read_file("aurigaos/.env")
    assert exc3.value.code == "credential_denied"

    # Deleting top-level linked folder or file is protected.
    with pytest.raises(WorkspaceError) as exc4:
        service.delete_file("aurigaos")
    assert exc4.value.code == "link_protected"

    with pytest.raises(WorkspaceError) as exc5:
        service.delete_file("notes.md")
    assert exc5.value.code == "link_protected"

    # Deleting a file *inside* a linked folder works.
    (ext_repo / "temp.txt").write_text("bye\n", encoding="utf-8")
    del_res = service.delete_file("aurigaos/temp.txt")
    assert del_res == {"ok": True, "path": "aurigaos/temp.txt"}
    assert not (ext_repo / "temp.txt").exists()


def test_change_store_commit_and_inplace_revert_on_linked_file(tmp_path: Path) -> None:
    ws, ext_repo, _ext_file, links_file, service = _make_setup(tmp_path)
    target = ext_repo / "app.py"
    original = target.read_text(encoding="utf-8")

    preimages = capture_preimages(service, "replace_in_file", {"path": "aurigaos/app.py"})
    assert len(preimages) == 1
    assert preimages[0].path == "aurigaos/app.py"

    service.replace_in_file("aurigaos/app.py", "hello needle", "edited text")
    records = commit_file_changes(
        service,
        preimages,
        session_id="sess-1",
        request_id="req-1",
        call_id="call-1",
    )
    assert len(records) == 1
    assert records[0].path == "aurigaos/app.py"

    inode_before_revert = target.stat().st_ino
    store = ChangeStore(ws, links_file=links_file)
    restored = store.revert("sess-1", change_ids=[records[0].change_id])
    assert restored == ["aurigaos/app.py"]
    assert target.read_text(encoding="utf-8") == original
    assert target.stat().st_ino == inode_before_revert

    # Conflict detection when file changed externally after agent edit.
    pre2 = capture_preimages(service, "replace_in_file", {"path": "aurigaos/app.py"})
    service.replace_in_file("aurigaos/app.py", "hello needle", "agent edit 2")
    rec2 = commit_file_changes(
        service, pre2, session_id="sess-2", request_id="req-2", call_id="call-2"
    )
    target.write_text("user edit after agent\n", encoding="utf-8")
    with pytest.raises(ChangeRevertError) as exc:
        store.revert("sess-2", change_ids=[rec2[0].change_id])
    assert exc.value.code == "conflict"


@pytest.mark.asyncio
async def test_path_grant_inspector_auto_allows_linked_roots(tmp_path: Path) -> None:
    ws, ext_repo, _ext_file, links_file, _service = _make_setup(tmp_path)
    inspector = PathGrantInspector(workspace_root=ws, links_file=links_file)
    ctx = TurnContext(
        thread_id="s1",
        request_id="r1",
        agent_md="",
        memory_index=[],
        skills=[],
        tools=[],
        user_id=None,
        parent_run_id=None,
        model="gemini-2.5-flash",
    )

    write_call = InspectorToolCall(
        call_id="c1",
        name="write_file",
        args={"path": str(ext_repo / "app.py"), "content": "x"},
    )
    decision = await inspector.check(write_call, ctx)
    assert decision.kind == "allow"

    env_call = InspectorToolCall(
        call_id="c2",
        name="write_file",
        args={"path": str(ext_repo / ".env"), "content": "x"},
    )
    env_decision = await inspector.check(env_call, ctx)
    assert env_decision.kind == "deny"

    cmd_call = InspectorToolCall(
        call_id="c3",
        name="run_command",
        args={"argv": ["ls", str(ext_repo)]},
    )
    cmd_decision = await inspector.check(cmd_call, ctx)
    assert cmd_decision.kind == "allow"


def test_linked_roots_store_rejects_reserved_names_and_relative_paths(tmp_path: Path) -> None:
    ext = tmp_path / "ext"
    ext.mkdir()
    links_file = tmp_path / "links.json"
    _write_links(
        links_file,
        [
            {"rootPath": str(ext.resolve()), "displayName": ".monkeybot", "kind": "folder"},
            {"rootPath": str(ext.resolve()), "displayName": "../bad", "kind": "folder"},
            {"rootPath": "relative/path", "displayName": "rel", "kind": "folder"},
        ],
    )
    store = LinkedRootsStore(links_file)
    assert store.links() == ()


def test_core_tool_executor_allows_linked_folder_cwd(tmp_path: Path) -> None:
    from monkeybot.core.tools.core_tool_executor import CoreToolExecutor

    ws, ext_repo, _ext_file, links_file, _service = _make_setup(tmp_path)
    os.environ["MONKEYBOT_LINKS_FILE"] = str(links_file)
    try:
        executor = CoreToolExecutor(
            workspace_root=ws,
            memory=None,
            skills_path=ws / "skills",
            mcp=None,  # type: ignore[arg-type]
        )
        ctx = TurnContext(
            thread_id="s1",
            request_id="r1",
            agent_md="",
            memory_index=[],
            skills=[],
            tools=[],
            user_id=None,
            parent_run_id=None,
            model="gemini-2.5-flash",
        )
        assert executor._resolve_run_command_cwd({"cwd": "aurigaos"}, ctx) == ext_repo.resolve()
        assert executor._command_cwd_allowed(ext_repo.resolve(), ctx) is True
    finally:
        os.environ.pop("MONKEYBOT_LINKS_FILE", None)

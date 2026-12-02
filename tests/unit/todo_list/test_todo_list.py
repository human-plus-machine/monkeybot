"""Tests for session-scoped todo_list store, tool, and prompt injection."""

from __future__ import annotations

import gc
import json
import logging
from pathlib import Path

import pytest

from monkeybot.core.context import TurnContext, build_context
from monkeybot.core.hooks import HookEvent, HookManager, HookPayload
from monkeybot.core.prompts.prompt import (
    TODO_LIST_HEADING,
    compose_system_prompt,
    compose_volatile_tail_parts,
)
from monkeybot.core.tools.core_tool_executor import CoreToolExecutor
from monkeybot.core.types.types_tools import ToolDef
from monkeybot.todo_list import (
    TodoListReminder,
    TodoListStore,
    TodoListTool,
    todo_list_enabled_from_env,
    todo_list_mirror_to_disk_from_env,
)


class _FakeMCP:
    def all_tools(self) -> list[ToolDef]:
        return []

    def catalog_names(self) -> list[str]:
        return []

    def known_server_names(self) -> list[str]:
        return []

    def is_connected(self, name: str) -> bool:
        return False

    def split_prefixed_tool(self, name: str) -> tuple[str, str] | None:
        return None

    async def connect(self, name: str, command: str, args: list[str], env: dict) -> list[ToolDef]:
        return []

    async def connect_streamable_http(self, name: str, url: str, headers=None) -> list[ToolDef]:
        return []

    async def disconnect(self, name: str) -> None:
        pass

    async def call_tool(self, server_name: str, tool_name: str, args: dict) -> str:
        return ""

    async def connect_from_catalog(self, name: str) -> list[ToolDef]:
        return []

    async def load_from_config(self, path: Path, *, raise_on_error: bool = False) -> None:
        pass

    async def wait_until_ready(self) -> None:
        return None


def test_todo_list_enabled_defaults_on(monkeypatch: pytest.MonkeyPatch) -> None:
    from monkeybot.core.config.runtime_env import reset_runtime_env_state_for_tests

    reset_runtime_env_state_for_tests()
    monkeypatch.setenv("MONKEYBOT_TODO_LIST_ENABLED", "false")
    assert todo_list_enabled_from_env() is True


@pytest.mark.parametrize("value", ["0", "false", "no", "off", "FALSE"])
def test_todo_list_enabled_opt_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    from monkeybot.core.config import apply_monkeybot_runtime_env, reset_runtime_env_state_for_tests

    monkeypatch.setenv("MONKEYBOT_TODO_LIST_ENABLED", "true")
    cfg_dir = tmp_path / "monkeybot_config"
    cfg_dir.mkdir()
    yaml_path = cfg_dir / "monkeybot.yaml"
    yaml_path.write_text(
        f'model:\n  provider: fake\ntodo_list:\n  enabled: "{value}"\n',
        encoding="utf-8",
    )
    reset_runtime_env_state_for_tests()
    try:
        apply_monkeybot_runtime_env(config_path=yaml_path, agent_root=tmp_path)
        assert todo_list_enabled_from_env() is False
    finally:
        reset_runtime_env_state_for_tests()


def test_todo_list_mirror_to_disk_defaults_on(monkeypatch: pytest.MonkeyPatch) -> None:
    from monkeybot.core.config.runtime_env import reset_runtime_env_state_for_tests

    reset_runtime_env_state_for_tests()
    monkeypatch.setenv("MONKEYBOT_TODO_LIST_MIRROR_TO_DISK", "false")
    assert todo_list_mirror_to_disk_from_env() is True


@pytest.mark.parametrize("value", ["0", "false", "no", "off", "FALSE"])
def test_todo_list_mirror_to_disk_opt_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    from monkeybot.core.config import apply_monkeybot_runtime_env, reset_runtime_env_state_for_tests

    monkeypatch.setenv("MONKEYBOT_TODO_LIST_MIRROR_TO_DISK", "true")
    cfg_dir = tmp_path / "monkeybot_config"
    cfg_dir.mkdir()
    yaml_path = cfg_dir / "monkeybot.yaml"
    yaml_path.write_text(
        f'model:\n  provider: fake\ntodo_list:\n  mirror_to_disk: "{value}"\n',
        encoding="utf-8",
    )
    reset_runtime_env_state_for_tests()
    try:
        apply_monkeybot_runtime_env(config_path=yaml_path, agent_root=tmp_path)
        assert todo_list_mirror_to_disk_from_env() is False
    finally:
        reset_runtime_env_state_for_tests()


@pytest.mark.asyncio
async def test_todo_list_tool_add_complete_remove_and_disk_mirror(tmp_path: Path) -> None:
    store = TodoListStore("sess-1", workspace_root=tmp_path)
    tool = TodoListTool(store)

    added = json.loads(await tool.execute({"action": "add", "text": "Wire gateway"}))
    assert added["ok"] is True
    assert added["item"]["id"] == "t1"
    assert added["item"]["status"] == "pending"
    assert len(added["items"]) == 1

    mirror = list((tmp_path / ".monkeybot" / "transcripts").rglob("todos.json"))
    assert len(mirror) == 1
    disk = json.loads(mirror[0].read_text(encoding="utf-8"))
    assert disk["session_id"] == "sess-1"
    assert disk["items"][0]["text"] == "Wire gateway"

    done = json.loads(await tool.execute({"action": "complete", "id": "t1"}))
    assert done["ok"] is True
    assert done["item"]["status"] == "done"
    assert store.items[0].status == "done"

    removed = json.loads(await tool.execute({"action": "remove", "id": "t1"}))
    assert removed["ok"] is True
    assert removed["items"] == []
    assert store.items == ()
    disk_after = json.loads(mirror[0].read_text(encoding="utf-8"))
    assert disk_after["items"] == []


@pytest.mark.asyncio
async def test_todo_list_mirror_to_disk_false_skips_write(tmp_path: Path) -> None:
    store = TodoListStore("sess-no-mirror", workspace_root=tmp_path, mirror_to_disk=False)
    tool = TodoListTool(store)

    added = json.loads(await tool.execute({"action": "add", "text": "Keep in memory"}))
    assert added["ok"] is True
    assert added["item"]["text"] == "Keep in memory"
    assert "mirror_warning" not in added
    mirrors = list((tmp_path / ".monkeybot" / "transcripts").rglob("todos.json"))
    assert mirrors == []


@pytest.mark.asyncio
async def test_todo_list_store_records_mirror_error_on_disk_failure(tmp_path: Path) -> None:
    """Memory stays authoritative when the debug mirror write fails; the failure
    is recorded on ``mirror_error`` instead of raising or being fully silent."""
    store = TodoListStore("sess-mirror-fail", workspace_root=tmp_path)
    # Point the mirror at a path that cannot be created (parent is a file, not a dir).
    blocker = tmp_path / "blocked"
    blocker.write_text("not a directory", encoding="utf-8")
    store._session_dir = blocker / "session"

    item = await store.add("Ship it")
    assert not isinstance(item, str)
    assert store.mirror_error is not None
    # In-memory state is unaffected by the mirror failure.
    assert store.items[0].text == "Ship it"


@pytest.mark.asyncio
async def test_todo_list_tool_surfaces_mirror_warning_on_disk_failure(tmp_path: Path) -> None:
    store = TodoListStore("sess-mirror-fail-2", workspace_root=tmp_path)
    blocker = tmp_path / "blocked2"
    blocker.write_text("not a directory", encoding="utf-8")
    store._session_dir = blocker / "session"
    tool = TodoListTool(store)

    added = json.loads(await tool.execute({"action": "add", "text": "Ship it"}))
    assert added["ok"] is True
    assert added["item"]["text"] == "Ship it"
    assert "mirror_warning" in added


@pytest.mark.asyncio
async def test_todo_list_tool_validation_errors(tmp_path: Path) -> None:
    tool = TodoListTool(TodoListStore("s", workspace_root=tmp_path, mirror_to_disk=False))
    empty = json.loads(await tool.execute({"action": "add", "text": "  "}))
    assert empty["ok"] is False
    empty_list = json.loads(await tool.execute({"action": "add", "text": []}))
    assert empty_list["ok"] is False
    missing = json.loads(await tool.execute({"action": "complete", "id": "nope"}))
    assert missing["ok"] is False
    bad = json.loads(await tool.execute({"action": "list"}))
    assert bad["ok"] is False


@pytest.mark.asyncio
async def test_todo_list_tool_add_many_atomic(tmp_path: Path) -> None:
    store = TodoListStore("sess-many", workspace_root=tmp_path, mirror_to_disk=False)
    tool = TodoListTool(store)

    added = json.loads(
        await tool.execute(
            {
                "action": "add",
                "text": [
                    "Review PR 473",
                    "Review PR 554",
                    "Review PR 591",
                ],
            }
        )
    )
    assert added["ok"] is True
    assert "item" not in added  # bulk: use added + items, not a misleading first item
    assert [item["text"] for item in added["added"]] == [
        "Review PR 473",
        "Review PR 554",
        "Review PR 591",
    ]
    assert [item["id"] for item in added["items"]] == ["t1", "t2", "t3"]
    assert len(store.items) == 3

    # Capacity checked against the whole batch before any mutation.
    store_full = TodoListStore("sess-cap", workspace_root=tmp_path, mirror_to_disk=False)
    for i in range(49):
        item = await store_full.add(f"keep-{i}")
        assert not isinstance(item, str)
    tool_full = TodoListTool(store_full)
    over = json.loads(await tool_full.execute({"action": "add", "text": ["one-more", "two-more"]}))
    assert over["ok"] is False
    assert "would exceed max" in over["message"]
    assert len(store_full.items) == 49


@pytest.mark.asyncio
async def test_todo_list_add_many_rejects_blank_without_partial_write(tmp_path: Path) -> None:
    store = TodoListStore("sess-blank", workspace_root=tmp_path, mirror_to_disk=False)
    await store.add("already there")
    tool = TodoListTool(store)

    bad = json.loads(await tool.execute({"action": "add", "text": ["ok", "  ", "also"]}))
    assert bad["ok"] is False
    assert [item.text for item in store.items] == ["already there"]


@pytest.mark.asyncio
async def test_volatile_tail_includes_todo_list_when_non_empty(tmp_path: Path) -> None:
    store = TodoListStore("s", workspace_root=tmp_path, mirror_to_disk=False)
    await store.add("First")
    await store.add("Second")
    await store.complete("t1")
    ctx = TurnContext(
        thread_id="t",
        request_id="r",
        agent_md="# Agent",
        memory_index=[],
        skills=[],
        tools=[ToolDef("todo_list", "todos", {"type": "object", "properties": {}})],
        user_id=None,
        parent_run_id=None,
        model="gemini-2.5-flash",
        todo_store=store,
    )
    parts = compose_volatile_tail_parts(ctx)
    assert TODO_LIST_HEADING in parts["todos"]
    assert "- t1 [done] First" in parts["todos"]
    assert "- t2 [pending] Second" in parts["todos"]
    full = compose_system_prompt(ctx)
    assert "## Todo list" in full


def test_volatile_tail_omits_todo_list_when_empty(tmp_path: Path) -> None:
    store = TodoListStore("s", workspace_root=tmp_path, mirror_to_disk=False)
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
        todo_store=store,
    )
    assert compose_volatile_tail_parts(ctx)["todos"] == ""


@pytest.mark.asyncio
async def test_build_context_and_executor_dispatch_todo_list(tmp_path: Path) -> None:
    agent = tmp_path / "AGENT.md"
    agent.write_text("# Agent\n", encoding="utf-8")
    skills = tmp_path / "skills"
    skills.mkdir()
    store = TodoListStore("thread-1", workspace_root=tmp_path, mirror_to_disk=False)
    tool = TodoListTool(store)
    ctx = await build_context(
        "thread-1",
        "req-1",
        agent_md_path=agent,
        memory=None,
        skills_path=skills,
        mcp_client=_FakeMCP(),
        model="gemini-2.5-flash",
        workspace_root=tmp_path,
        include_task_tool=False,
        extra_tools=[tool],
        todo_store=store,
    )
    assert any(t.name == "todo_list" for t in ctx.tools)
    assert ctx.todo_store is store

    executor = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=None,
        skills_path=skills,
        mcp=_FakeMCP(),
        extra_tools=[tool],
    )
    from monkeybot.core.llm.provider import ToolCall
    from monkeybot.core.tools.types import unwrap_tool_execution_result

    result = await executor.execute(
        call=ToolCall(name="todo_list", call_id="c1", args={"action": "add", "text": "Ship it"}),
        ctx=ctx,
    )
    text, err = unwrap_tool_execution_result(result)
    assert err is None
    assert text is not None
    payload = json.loads(text)
    assert payload["ok"] is True
    assert payload["item"]["text"] == "Ship it"


def _ctx(store: TodoListStore | None = None) -> TurnContext:
    return TurnContext(
        thread_id="t",
        request_id="r",
        agent_md="# Agent",
        memory_index=[],
        skills=[],
        tools=[],
        user_id=None,
        parent_run_id=None,
        model="gemini-2.5-flash",
        todo_store=store,
    )


@pytest.mark.asyncio
async def test_todo_list_start_keeps_one_in_progress_and_clear(tmp_path: Path) -> None:
    store = TodoListStore("sess-start", workspace_root=tmp_path, mirror_to_disk=False)
    tool = TodoListTool(store)
    await tool.execute({"action": "add", "text": ["Draft notes", "Run tests", "Ship"]})

    started = json.loads(await tool.execute({"action": "start", "id": "t1"}))
    assert started["ok"] is True
    assert started["item"]["status"] == "in_progress"
    assert [item.status for item in store.items] == ["in_progress", "pending", "pending"]

    switched = json.loads(await tool.execute({"action": "start", "id": "t2"}))
    assert switched["ok"] is True
    assert [item.status for item in store.items] == ["pending", "in_progress", "pending"]
    assert store.format_lines().splitlines()[1] == "- t2 [in_progress] Run tests"

    again = json.loads(await tool.execute({"action": "start", "id": "t2"}))
    assert again["ok"] is True
    assert [item.status for item in store.items] == ["pending", "in_progress", "pending"]

    missing = json.loads(await tool.execute({"action": "start", "id": "t9"}))
    assert missing["ok"] is False

    done = json.loads(await tool.execute({"action": "complete", "id": "t2"}))
    assert done["item"]["status"] == "done"

    cleared = json.loads(await tool.execute({"action": "clear"}))
    assert cleared["ok"] is True
    assert cleared["items"] == []
    assert store.items == ()
    # Issued ids are not reused after a clear.
    added = json.loads(await tool.execute({"action": "add", "text": "Next"}))
    assert added["item"]["id"] == "t4"


@pytest.mark.asyncio
async def test_todo_list_hydrates_in_progress(tmp_path: Path) -> None:
    store = TodoListStore("sess-hydrate", workspace_root=tmp_path)
    await store.add("A")
    await store.add("B")
    await store.start("t2")

    fresh = TodoListStore("sess-hydrate", workspace_root=tmp_path)
    await fresh.hydrate_from_disk()
    assert [(item.id, item.status, item.text) for item in fresh.items] == [
        ("t1", "pending", "A"),
        ("t2", "in_progress", "B"),
    ]
    nxt = await fresh.add("C")
    assert not isinstance(nxt, str)
    assert nxt.id == "t3"


@pytest.mark.asyncio
async def test_ids_survive_clear_remove_and_reconnect(tmp_path: Path) -> None:
    """The id counter is list state. A new store hydrated from disk must not
    reissue an id that clear or remove already retired.
    """
    cleared = TodoListStore("sess-clear", workspace_root=tmp_path)
    await cleared.add("A")
    await cleared.add("B")
    await cleared.clear()
    reconnected = TodoListStore("sess-clear", workspace_root=tmp_path)
    await reconnected.hydrate_from_disk()
    assert reconnected.items == ()
    nxt = await reconnected.add("C")
    assert not isinstance(nxt, str)
    assert nxt.id == "t3"

    removed = TodoListStore("sess-remove", workspace_root=tmp_path)
    await removed.add("A")
    await removed.add("B")
    await removed.remove("t2")
    reconnected_remove = TodoListStore("sess-remove", workspace_root=tmp_path)
    await reconnected_remove.hydrate_from_disk()
    assert [item.id for item in reconnected_remove.items] == ["t1"]
    nxt_remove = await reconnected_remove.add("C")
    assert not isinstance(nxt_remove, str)
    assert nxt_remove.id == "t3"


@pytest.mark.asyncio
async def test_hydrate_collapses_extra_in_progress_and_keeps_next_id(tmp_path: Path) -> None:
    store = TodoListStore("sess-two", workspace_root=tmp_path)
    await store.add("A")
    await store.add("B")
    path = next((tmp_path / ".monkeybot" / "transcripts").rglob("todos.json"))
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["items"][0]["status"] = "in_progress"
    raw["items"][1]["status"] = "in_progress"
    raw["next_n"] = 9
    path.write_text(json.dumps(raw), encoding="utf-8")

    fresh = TodoListStore("sess-two", workspace_root=tmp_path)
    await fresh.hydrate_from_disk()
    assert [(item.id, item.status) for item in fresh.items] == [
        ("t1", "in_progress"),
        ("t2", "pending"),
    ]
    nxt = await fresh.add("C")
    assert not isinstance(nxt, str)
    assert nxt.id == "t9"


@pytest.mark.asyncio
async def test_todo_reminder_nags_once_until_the_list_is_updated(tmp_path: Path) -> None:
    store = TodoListStore("s", workspace_root=tmp_path, mirror_to_disk=False)
    await store.add("Draft notes")
    ctx = _ctx(store)
    reminder = TodoListReminder(stale_after=2)
    mgr = HookManager()
    reminder.register(mgr)

    async def fire(tool: str, thread_id: str = "t") -> HookPayload:
        return await mgr.fire(
            HookPayload(
                event=HookEvent.PRE_TOOL,
                thread_id=thread_id,
                request_id="r",
                ctx=ctx,
                tool_name=tool,
                tool_args={},
            )
        )

    assert (await fire("read_file")).inject_text is None
    nag = await fire("grep")
    assert nag.inject_text is not None
    assert "unchanged for 2 tool calls" in nag.inject_text
    assert "`start`" in nag.inject_text
    assert (await fire("read_file")).inject_text is None

    assert (await fire("todo_list")).inject_text is None
    assert (await fire("read_file")).inject_text is None
    assert (await fire("grep")).inject_text is not None

    await store.complete("t1")
    assert (await fire("read_file")).inject_text is None
    assert (await fire("grep")).inject_text is None


@pytest.mark.asyncio
async def test_todo_reminder_treats_in_progress_as_open(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = TodoListStore("s", workspace_root=tmp_path, mirror_to_disk=False)
    await store.add("Draft notes")
    await store.start("t1")
    reminder = TodoListReminder(stale_after=1)
    mgr = HookManager()
    reminder.register(mgr)

    with caplog.at_level(logging.INFO, logger="monkeybot.todo_list.hook"):
        nag = await mgr.fire(
            HookPayload(
                event=HookEvent.PRE_TOOL,
                thread_id="t",
                request_id="r",
                ctx=_ctx(store),
                tool_name="read_file",
                tool_args={},
            )
        )
    assert nag.inject_text is not None
    assert any(
        record.message.startswith("todo reminder injected") and "count=1" in record.message
        for record in caplog.records
    )

    quiet = await mgr.fire(
        HookPayload(
            event=HookEvent.PRE_TOOL,
            thread_id="t",
            request_id="r",
            ctx=_ctx(store),
            tool_name="read_file",
            tool_args={},
        )
    )
    assert quiet.inject_text is None


@pytest.mark.asyncio
async def test_todo_reminder_ignores_missing_store() -> None:
    reminder = TodoListReminder(stale_after=1)
    mgr = HookManager()
    reminder.register(mgr)
    none_store = await mgr.fire(
        HookPayload(
            event=HookEvent.PRE_TOOL,
            thread_id="other",
            request_id="r",
            ctx=_ctx(),
            tool_name="read_file",
            tool_args={},
        )
    )
    assert none_store.inject_text is None


@pytest.mark.asyncio
async def test_todo_reminder_is_scoped_to_the_store_not_only_the_thread(tmp_path: Path) -> None:
    """Chat and voice keep separate lists on one thread. Touching the empty
    list must not restart the open list's stale count.
    """
    open_store = TodoListStore("chat", workspace_root=tmp_path, mirror_to_disk=False)
    other_store = TodoListStore("voice", workspace_root=tmp_path, mirror_to_disk=False)
    await open_store.add("Draft notes")
    reminder = TodoListReminder(stale_after=2)
    mgr = HookManager()
    reminder.register(mgr)

    async def fire(store: TodoListStore, tool: str) -> HookPayload:
        return await mgr.fire(
            HookPayload(
                event=HookEvent.PRE_TOOL,
                thread_id="same-thread",
                request_id="r",
                ctx=_ctx(store),
                tool_name=tool,
                tool_args={},
            )
        )

    assert (await fire(open_store, "read_file")).inject_text is None
    assert (await fire(other_store, "todo_list")).inject_text is None
    nag = await fire(open_store, "grep")
    assert nag.inject_text is not None
    assert "unchanged for 2 tool calls" in nag.inject_text


@pytest.mark.asyncio
async def test_todo_reminder_starts_over_when_the_store_is_replaced(tmp_path: Path) -> None:
    """A reconnect builds a new store. Its timer must not keep the old count,
    including when the freed store's memory address is reused.
    """
    reminder = TodoListReminder(stale_after=1)
    mgr = HookManager()
    reminder.register(mgr)

    async def fire(store: TodoListStore) -> HookPayload:
        return await mgr.fire(
            HookPayload(
                event=HookEvent.PRE_TOOL,
                thread_id="same-thread",
                request_id="r",
                ctx=_ctx(store),
                tool_name="read_file",
                tool_args={},
            )
        )

    first = TodoListStore("s", workspace_root=tmp_path, mirror_to_disk=False)
    await first.add("Draft notes")
    assert (await fire(first)).inject_text is not None
    del first
    gc.collect()

    second = TodoListStore("s", workspace_root=tmp_path, mirror_to_disk=False)
    await second.add("Next request")
    assert (await fire(second)).inject_text is not None

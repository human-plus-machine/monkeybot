"""Textual ChatApp smoke tests."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from pathlib import Path
from unittest.mock import AsyncMock

from textual.events import Paste

from monkeybot_cli.chat_session import ChatSessionController, ChatUiEvent
from monkeybot_cli.chat_tool_display import format_tool_expand_body, tool_collapsed_title
from monkeybot_cli.chat_tui import (
    AssistantTurn,
    ChatApp,
    Composer,
    HitlCard,
    SystemLine,
    ThinkingTrace,
    ToolCallBlock,
    UserTurn,
    _COMPOSER_PLACEHOLDER,
    cycle_approval_mode,
    filter_slash_commands,
    format_topbar,
    gateway_host_label,
    is_exit_command,
    load_history_lines,
    parse_slash_command,
)
from monkeybot_cli.chat_tui_widgets import ComposerBusySpinner


def test_is_exit_command() -> None:
    assert is_exit_command("/bye")
    assert is_exit_command("  /BYE ")
    assert is_exit_command("/quit")
    assert is_exit_command("/exit")
    assert is_exit_command("/bye.")
    assert not is_exit_command("hello")
    assert not is_exit_command("/help")


def test_parse_slash_command() -> None:
    assert parse_slash_command("/help") == ("help", "")
    assert parse_slash_command("  /export notes  ") == ("export", "notes")
    assert parse_slash_command("hello") is None
    assert parse_slash_command("") is None


def test_filter_slash_commands() -> None:
    assert ("/help", "Show commands and key hints") in filter_slash_commands("/h")
    assert all(cmd.startswith("/e") for cmd, _ in filter_slash_commands("/e"))
    assert filter_slash_commands("help") == []


def test_chat_app_constructs(tmp_path: Path) -> None:
    app = ChatApp(
        base="http://127.0.0.1:9",
        agent_root=tmp_path,
        provider="fake",
        model="fake-model",
        spawned_gateway=False,
    )
    assert app.provider == "fake"
    assert app.model == "fake-model"
    keys = {b.key for b in app.BINDINGS}
    assert "ctrl+c" in keys
    assert "ctrl+u" in keys
    assert "f1" in keys


def test_format_topbar_and_gateway_label() -> None:
    assert gateway_host_label("http://127.0.0.1:8080") == "127.0.0.1:8080"
    line = format_topbar(
        agent_name="demo",
        provider="fake",
        model="m",
        session_id="abcdef12-zzzz",
        gateway="127.0.0.1:8080",
    )
    assert "demo" in line
    assert "fake/m" in line
    assert "abcdef12" in line
    assert "127.0.0.1:8080" in line


def test_filter_slash_includes_resume() -> None:
    assert ("/resume", "Resume a session by id") in filter_slash_commands("/re")


def test_composer_placeholder_and_bindings() -> None:
    assert issubclass(Composer, __import__("textual.widgets", fromlist=["TextArea"]).TextArea)
    keys = {b.key for b in Composer.BINDINGS}
    assert "ctrl+j" in keys
    assert "alt+enter" in keys
    assert "ctrl+r" in keys
    composer = Composer(["alpha", "git status", "git commit"])
    assert composer.placeholder == _COMPOSER_PLACEHOLDER


def test_shift_enter_inserts_newline_and_does_not_send(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        app._load_file_index = lambda: None  # type: ignore[method-assign]
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("h", "i", "shift+enter", "t")
            await pilot.pause()
            composer = app.query_one("#prompt", Composer)
            assert composer.text == "hi\nt"
            assert composer.cursor_location == (1, 1)
            assert not list(app.query(UserTurn))

            await pilot.press("ctrl+j", "x")
            await pilot.pause()
            assert composer.text == "hi\nt\nx"

            sent: list[str] = []
            app._submit_message = lambda value: sent.append(value)  # type: ignore[method-assign]
            await pilot.press("enter")
            await pilot.pause()
            assert sent == ["hi\nt\nx"]
            assert composer.text == ""

    asyncio.run(_run())


def test_misreported_shift_enter_inserts_newline(tmp_path: Path) -> None:
    """modifyOtherKeys labels Shift+Enter as shift+CR, which used to do nothing."""
    from textual.events import Key

    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        app._load_file_index = lambda: None  # type: ignore[method-assign]
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("h", "i")
            await pilot.pause()
            event = Key("shift+\r", "\r")
            event.set_sender(app)
            app._driver.send_message(event)
            await pilot.pause()
            composer = app.query_one("#prompt", Composer)
            assert composer.text == "hi\n"
            assert not list(app.query(UserTurn))

    asyncio.run(_run())


def test_terminal_enter_chords_parse_as_newline_keys() -> None:
    import time

    from textual._xterm_parser import XTermParser

    shift = list(XTermParser().feed("\x1b[27;2;13~"))
    assert [event.key for event in shift] == ["shift+enter"]

    kitty = list(XTermParser().feed("\x1b[13;2u"))
    assert [event.key for event in kitty] == ["shift+enter"]

    parser = XTermParser()
    alt = list(parser.feed("\x1b\r"))
    time.sleep(0.15)
    alt += list(parser.tick())
    assert [event.key for event in alt] == ["alt+enter"]


def test_composer_prefix_history() -> None:
    composer = Composer(["alpha", "git status", "git commit", "hello"])
    composer.load_text("git")
    composer.action_history_up()
    assert composer.text == "git commit"
    composer.action_history_up()
    assert composer.text == "git status"
    composer.action_history_down()
    assert composer.text == "git commit"
    composer.action_history_down()
    assert composer.text == "git"


def test_tool_collapsed_title_shell() -> None:
    assert tool_collapsed_title("run_command", "run_command", {"command": "ls"}) == "Shell  ls"


def test_format_tool_expand_body_sections() -> None:
    text = format_tool_expand_body(
        "run_command",
        {"command": "ls"},
        result="a\nb",
    )
    assert "**Command**" in text
    assert "`ls`" in text
    assert "**Result**" in text
    assert "```" in text
    assert "a" in text


def test_format_tool_expand_body_read_fenced() -> None:
    text = format_tool_expand_body(
        "read_file",
        {"path": "src/foo.py"},
        result="def x():\n    pass\n",
    )
    assert "```python" in text
    assert "def x()" in text


def test_format_tool_expand_body_diff() -> None:
    diff = "--- a/x\n+++ b/x\n@@ -1 +1 @@\n-old\n+new\n"
    text = format_tool_expand_body("edit_file", {"path": "x"}, result=diff)
    assert "```diff" in text


def test_load_history_lines(tmp_path: Path) -> None:
    hist = tmp_path / "data" / "chat_history"
    hist.parent.mkdir(parents=True)
    hist.write_text("one\ntwo\n", encoding="utf-8")
    assert load_history_lines(tmp_path) == ["one", "two"]


def test_tool_and_turn_flow(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
            show_usage=True,
        )

        def skip() -> None:
            return None

        app._connect_session = skip  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            app._handle_event(ChatUiEvent("turn_started", {}))
            app._handle_event(ChatUiEvent("assistant_start", {}))
            # No assistant widget until first delta
            assert list(app.query(AssistantTurn)) == []
            app._handle_event(ChatUiEvent("assistant_delta", {"delta": "Checking.\n"}))
            await pilot.pause()
            assert len(list(app.query(AssistantTurn))) == 1
            app._handle_event(
                ChatUiEvent(
                    "tool_started",
                    {
                        "tool": "run_command",
                        "args": {"command": "ls"},
                        "display": "run_command — ls",
                        "call_id": "c1",
                    },
                )
            )
            app._handle_event(
                ChatUiEvent(
                    "tool_finished",
                    {
                        "tool": "run_command",
                        "result": "README.md\n",
                        "error": None,
                        "call_id": "c1",
                    },
                )
            )
            app._handle_event(ChatUiEvent("assistant_start", {}))
            app._handle_event(ChatUiEvent("assistant_delta", {"delta": "Done."}))
            app._handle_event(
                ChatUiEvent(
                    "turn_complete",
                    {
                        "usage": {
                            "input_tokens": 10,
                            "output_tokens": 5,
                            "cost_usd": 0.001,
                            "duration_ms": 42,
                        }
                    },
                )
            )
            await pilot.pause()
            tools = list(app.query(ToolCallBlock))
            assert len(tools) == 1
            assert tools[0].status == "ok"
            assert "Shell" in tools[0].display_label
            assert tools[0].collapsed is True
            assistants = list(app.query(AssistantTurn))
            assert len(assistants) == 2
            assert "in=10" in app._usage_text
            assert app._last_assistant_text == "Done."
            app._mount_user("hi")
            await pilot.pause()
            assert list(app.query(UserTurn))

            app._handle_event(
                ChatUiEvent(
                    "hitl_required",
                    {
                        "prompt": "Approve rm?",
                        "hitl_kind": "confirm",
                        "tool_name": "run_command",
                        "arguments": {"command": "rm -rf /tmp/x"},
                        "timeout_sec": 300,
                    },
                )
            )
            await pilot.pause()
            cards = list(app.query(HitlCard))
            assert len(cards) == 1
            assert cards[0].hitl_kind == "confirm"
            assert cards[0].tool_name == "run_command"
            rendered = str(cards[0].render())
            assert "approval needed" in rendered
            assert "y approve" in rendered
            assert "Enter approve" not in rendered

    asyncio.run(_run())


def test_hitl_elicit_schema_and_empty_enter(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        answers: list = []
        app._controller.provide_hitl_answer = answers.append  # type: ignore[method-assign]

        async with app.run_test() as pilot:
            app._handle_event(
                ChatUiEvent(
                    "hitl_required",
                    {
                        "prompt": "Pick a city",
                        "hitl_kind": "elicit",
                        "schema": {
                            "properties": {
                                "city": {"type": "string", "description": "City name"},
                            }
                        },
                        "timeout_sec": 300,
                    },
                )
            )
            await pilot.pause()
            cards = list(app.query(HitlCard))
            assert cards
            rendered = str(cards[0].render())
            assert "input needed" in rendered
            assert "city (string)" in rendered
            assert app._hitl_active is True

            # Empty Enter must not resolve elicitation
            app._resolve_hitl("")
            assert app._hitl_active is True
            assert answers == []

            app._resolve_hitl("Paris")
            assert app._hitl_active is False
            assert len(answers) == 1
            assert answers[0].text == "Paris"

    asyncio.run(_run())


def test_hitl_confirm_empty_enter_and_yn_keys(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        answers: list = []
        app._controller.provide_hitl_answer = answers.append  # type: ignore[method-assign]

        async with app.run_test() as pilot:
            app._handle_event(
                ChatUiEvent(
                    "hitl_required",
                    {"prompt": "Approve?", "hitl_kind": "confirm", "timeout_sec": 300},
                )
            )
            await pilot.pause()
            assert app._hitl_active is True

            app._resolve_hitl("")
            assert app._hitl_active is True
            assert answers == []
            assert app._hitl_status_flash == "press y or n"

            app.action_hitl_approve()
            assert app._hitl_active is False
            assert len(answers) == 1
            assert answers[0].approved is True

            answers.clear()
            app._handle_event(
                ChatUiEvent(
                    "hitl_required",
                    {"prompt": "Approve again?", "hitl_kind": "confirm"},
                )
            )
            await pilot.pause()
            app.action_hitl_deny()
            assert answers[0].approved is False

    asyncio.run(_run())


def test_hitl_timeout_cancels(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        answers: list = []
        app._controller.provide_hitl_answer = answers.append  # type: ignore[method-assign]

        async with app.run_test() as pilot:
            app._handle_event(
                ChatUiEvent(
                    "hitl_required",
                    {
                        "prompt": "Approve?",
                        "hitl_kind": "confirm",
                        "timeout_sec": 0.05,
                    },
                )
            )
            await pilot.pause()
            assert app._hitl_active is True
            # Force expiry via card tick path
            card = app._hitl_card
            assert card is not None
            card.mounted_at = card.mounted_at.replace(year=2000)
            card._tick_timeout()
            await pilot.pause()
            assert app._hitl_active is False
            assert answers and answers[0].cancelled is True
            systems = [s.body for s in app.query(SystemLine)]
            assert any("timed out" in body for body in systems)

    asyncio.run(_run())


def test_tool_finish_matches_call_id(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            app._handle_event(ChatUiEvent("turn_started", {}))
            app._handle_event(
                ChatUiEvent(
                    "tool_started",
                    {"tool": "task", "label": "task", "args": {"task": "a"}, "call_id": "a1"},
                )
            )
            app._handle_event(
                ChatUiEvent(
                    "tool_started",
                    {"tool": "task", "label": "task", "args": {"task": "b"}, "call_id": "b1"},
                )
            )
            app._handle_event(
                ChatUiEvent(
                    "tool_finished",
                    {"tool": "task", "result": "b-done", "error": None, "call_id": "b1"},
                )
            )
            await pilot.pause()
            tools = list(app.query(ToolCallBlock))
            assert len(tools) == 2
            by_id = {t.call_id: t for t in tools}
            assert by_id["a1"].status == "running"
            assert by_id["b1"].status == "ok"
            app._handle_event(
                ChatUiEvent(
                    "tool_finished",
                    {"tool": "task", "result": "a-done", "error": None, "call_id": "a1"},
                )
            )
            await pilot.pause()
            assert by_id["a1"].status == "ok"

    asyncio.run(_run())


def test_assistant_stream_accumulates(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            app._handle_event(ChatUiEvent("turn_started", {}))
            for i in range(20):
                app._handle_event(ChatUiEvent("assistant_delta", {"delta": f"w{i} "}))
            await pilot.pause()
            turns = list(app.query(AssistantTurn))
            assert len(turns) == 1
            assert turns[0]._raw.startswith("w0 ")
            assert "w19 " in turns[0]._raw
            app._handle_event(ChatUiEvent("turn_complete", {}))
            await pilot.pause()
            assert turns[0].has_class("-done")

    asyncio.run(_run())


def test_timestamps_toggle(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            app._mount_user("hello")
            await pilot.pause()
            user = list(app.query(UserTurn))[0]
            assert user.show_timestamp is False
            app.query_one("#prompt", Composer).post_message(Composer.Submitted("/timestamps"))
            await pilot.pause()
            assert app.show_timestamps is True
            assert user.show_timestamp is True

    asyncio.run(_run())


def test_grounding_mounts_markdown_links(tmp_path: Path) -> None:
    async def _run() -> None:
        from monkeybot_cli.chat_tui import GroundingBlock

        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            app._handle_event(
                ChatUiEvent(
                    "grounding",
                    {
                        "search_queries": ["monkeys"],
                        "sources": [{"title": "Docs", "uri": "https://example.com"}],
                    },
                )
            )
            await pilot.pause()
            blocks = list(app.query(GroundingBlock))
            assert len(blocks) == 1
            assert blocks[0].collapsed is True
            assert "Web" in str(blocks[0].title)
            assert "monkeys" in str(blocks[0].title)
            assert "1 source" in str(blocks[0].title)
            assert "https://example.com" in blocks[0].markdown
            assert "[Docs]" in blocks[0].markdown

    asyncio.run(_run())


def test_trim_earlier_turns(tmp_path: Path) -> None:
    async def _run() -> None:
        from monkeybot_cli import chat_tui as mod
        from monkeybot_cli.chat_tui import EarlierTurns

        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        old = mod._MAX_MOUNTED_TURNS
        mod._MAX_MOUNTED_TURNS = 5
        try:
            async with app.run_test() as pilot:
                for i in range(8):
                    app._mount_user(f"msg-{i}")
                await pilot.pause()
                earlier = list(app.query(EarlierTurns))
                assert len(earlier) == 1
                assert earlier[0].omitted >= 3
                assert app._count_mounted_turns() <= 5
        finally:
            mod._MAX_MOUNTED_TURNS = old

    asyncio.run(_run())


def test_empty_hint_shows_welcome(tmp_path: Path) -> None:
    async def _run() -> None:
        from monkeybot_cli.chat_tui import EmptyHint

        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            hints = list(app.query(EmptyHint))
            assert len(hints) == 1
            await pilot.pause()
            assert "Welcome to monkeybot" in str(hints[0].render())

    asyncio.run(_run())


def test_slash_help_and_unknown(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            composer = app.query_one("#prompt", Composer)
            composer.post_message(Composer.Submitted("/help"))
            await pilot.pause()
            systems = [w.body for w in app.query(SystemLine)]
            assert any("Commands:" in body for body in systems)
            assert any("/copy" in body for body in systems)

            composer.post_message(Composer.Submitted("/foo"))
            await pilot.pause()
            systems = [w.body for w in app.query(SystemLine)]
            assert any("Unknown command" in body for body in systems)

    asyncio.run(_run())


def test_slash_export(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            app._mount_user("hello")
            app._last_assistant_text = "world"
            block = AssistantTurn()
            block._raw = "world"
            app._mount(block)
            await pilot.pause()
            app.query_one("#prompt", Composer).post_message(Composer.Submitted("/export"))
            await pilot.pause()
            exports = list((tmp_path / "data").glob("chat_export_*.md"))
            assert len(exports) == 1
            content = exports[0].read_text(encoding="utf-8")
            assert "## You" in content
            assert "hello" in content
            assert "## Assistant" in content
            assert "world" in content

    asyncio.run(_run())


def test_slash_export_trace_no_session(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            app.query_one("#prompt", Composer).post_message(Composer.Submitted("/export-trace"))
            await pilot.pause()
            assert not list((tmp_path / "data").glob("trace_export_*"))

    asyncio.run(_run())


def test_slash_export_trace_copies_ndjson(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            app._session_id = "sess-123"
            session_dir = (
                tmp_path / "workspace" / ".monkeybot" / "transcripts" / "20260101T000000Z_sess-123"
            )
            session_dir.mkdir(parents=True)
            (session_dir / "transcript.ndjson").write_text(
                '{"seq":1,"type":"SessionManifest"}\n', encoding="utf-8"
            )
            child = session_dir / "subagents" / "child-1"
            child.mkdir(parents=True)
            (child / "transcript.ndjson").write_text(
                '{"seq":1,"type":"UserMessage"}\n', encoding="utf-8"
            )
            app.query_one("#prompt", Composer).post_message(Composer.Submitted("/export-trace"))
            await pilot.pause()
            exports = list((tmp_path / "data").glob("trace_export_*"))
            assert len(exports) == 1
            assert exports[0].is_dir()
            assert (exports[0] / "transcript.ndjson").read_text(encoding="utf-8") == (
                '{"seq":1,"type":"SessionManifest"}\n'
            )
            assert (exports[0] / "subagents" / "child-1" / "transcript.ndjson").is_file()

    asyncio.run(_run())


def test_queue_while_busy(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        sent: list[str] = []

        def capture(message: str) -> None:
            sent.append(message)

        app._submit_message = capture  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            app._turn_active = True
            app.query_one("#prompt", Composer).post_message(Composer.Submitted("queued one"))
            await pilot.pause()
            assert app._pending == ["queued one"]
            assert "queued · 1 waiting" in app._status_line()
            assert sent == []

            app._handle_event(ChatUiEvent("turn_complete", {}))
            await pilot.pause()
            await pilot.pause()
            assert app._pending == []
            assert sent == ["queued one"]
            assert list(app.query(UserTurn))

    asyncio.run(_run())


def test_composer_busy_spinner_tracks_turn(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            spinner = app.query_one("#composer-busy", ComposerBusySpinner)
            assert spinner.busy is False
            assert "working" not in app._status_line()

            app._handle_event(ChatUiEvent("turn_started", {}))
            await pilot.pause()
            assert spinner.busy is True
            assert "working · Esc interrupt" in app._status_line()

            app._handle_event(ChatUiEvent("turn_complete", {}))
            await pilot.pause()
            assert spinner.busy is False
            assert "working" not in app._status_line()

    asyncio.run(_run())


def test_paste_inserts_without_submit(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        submitted: list[str] = []

        async with app.run_test() as pilot:
            composer = app.query_one("#prompt", Composer)
            composer.focus()

            def on_submitted(event: Composer.Submitted) -> None:
                submitted.append(event.text)

            composer.Submitted  # noqa: B018 — keep reference for type checkers
            app._send_user_message = lambda value: submitted.append(value)  # type: ignore[method-assign]

            await composer._on_paste(Paste("line1\nline2\nline3"))
            assert composer._paste_guard is True
            assert "line1\nline2\nline3" in composer.text
            assert submitted == []
            await pilot.pause()
            # Timer may clear the guard during pause; paste must still not submit.
            assert "line1\nline2\nline3" in composer.text
            assert submitted == []

    asyncio.run(_run())


def test_session_ready_updates_topbar(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:8080",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )

        def skip() -> None:
            return None

        app._connect_session = skip  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            app._handle_event(ChatUiEvent("session_ready", {"session_id": "abcdefgh-1234"}))
            await pilot.pause()
            assert app._session_id == "abcdefgh-1234"
            line = format_topbar(
                agent_name=tmp_path.name,
                provider="fake",
                model="m",
                session_id=app._session_id,
                gateway=gateway_host_label(app.base),
            )
            assert "abcdefgh" in line
            assert "fake/m" in line

    asyncio.run(_run())


def test_connection_state_in_status(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )

        def skip() -> None:
            return None

        app._connect_session = skip  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            app._handle_event(
                ChatUiEvent("connection_state", {"state": "reconnecting", "attempt": 2})
            )
            await pilot.pause()
            assert "reconnecting" in app._status_line()
            app._handle_event(ChatUiEvent("connection_state", {"state": "connected"}))
            await pilot.pause()
            assert "reconnecting" not in app._status_line()

    asyncio.run(_run())


def test_transcript_backfill_mounts_turns(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )

        def skip() -> None:
            return None

        app._connect_session = skip  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            app._handle_event(
                ChatUiEvent(
                    "transcript_backfill",
                    {
                        "messages": [
                            {"role": "user", "text": "hello"},
                            {"role": "assistant", "text": "hi there"},
                        ]
                    },
                )
            )
            await pilot.pause()
            assert len(list(app.query(UserTurn))) == 1
            assert len(list(app.query(AssistantTurn))) == 1
            assert app._last_assistant_text == "hi there"

    asyncio.run(_run())


def test_f1_hints_toggle_during_turn(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )

        def skip() -> None:
            return None

        app._connect_session = skip  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            app._turn_active = True
            assert app.show_hints is False
            app.action_toggle_hints()
            await pilot.pause()
            assert app.show_hints is True

    asyncio.run(_run())


def test_turn_aborted_honest_message(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )

        def skip() -> None:
            return None

        app._connect_session = skip  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            app._turn_active = True
            app._handle_event(ChatUiEvent("turn_aborted", {"cancel_ok": True}))
            await pilot.pause()
            lines = [w.body for w in app.query(SystemLine)]
            assert any("cancel sent" in line for line in lines)

    asyncio.run(_run())


def test_restart_session_controller() -> None:
    async def _run() -> None:
        events: list[ChatUiEvent] = []
        controller = ChatSessionController(
            base="http://localhost:8080",
            emit=events.append,
            model_provider="fake",
            model_name="fake-model",
        )
        client = AsyncMock()
        create_resp = AsyncMock()
        create_resp.raise_for_status = lambda: None
        create_resp.json = lambda: {"session_id": "sess-2"}
        client.post = AsyncMock(return_value=create_resp)
        controller._client = client
        controller.session_id = "sess-1"
        controller._stream_task = asyncio.create_task(asyncio.sleep(60))
        controller._active_request_id = "req-1"
        controller._abandoned.append("old")

        await controller.restart_session()

        assert controller.session_id == "sess-2"
        assert controller._active_request_id is None
        assert list(controller._abandoned) == []
        assert controller.stream_alive is True
        client.post.assert_awaited()
        assert any(
            e.kind == "session_ready" and e.payload.get("session_id") == "sess-2" for e in events
        )
        assert any(
            e.kind == "connection_state" and e.payload.get("state") == "connected" for e in events
        )
        if controller._stream_task is not None:
            controller._stream_task.cancel()
            with __import__("contextlib").suppress(asyncio.CancelledError):
                await controller._stream_task

    asyncio.run(_run())


def test_assistant_flush_timer_lazy_and_paused(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="fake-model",
            spawned_gateway=False,
            animations_enabled=True,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            await pilot.pause()
            turn = AssistantTurn()
            app._mount(turn)
            await pilot.pause()
            assert turn._flush_timer is None
            turn.append_delta("hello")
            await pilot.pause()
            assert turn._flush_timer is not None
            # Drain pending via flush; timer should stop when empty.
            turn._flush_markdown()
            assert turn._flush_timer is None
            assert turn._raw == "hello"

    asyncio.run(_run())


def test_no_animations_immediate_flush_and_static_tool(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="fake-model",
            spawned_gateway=False,
            animations_enabled=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            await pilot.pause()
            turn = AssistantTurn()
            app._mount(turn)
            await pilot.pause()
            turn.append_delta("hi")
            await pilot.pause()
            assert turn._flush_timer is None
            assert turn._pending == ""
            assert turn._raw == "hi"

            tool = ToolCallBlock("read x", tool="read_file", args={})
            app._mount(tool)
            await pilot.pause()
            assert tool._spin_timer is None
            title_text = str(tool.title)
            assert "read" in title_text or "x" in title_text

            # Tool argv JSON / globs must not crash Textual markup parsing in titles.
            shell = ToolCallBlock(
                'Shell  argv: ["grep", "-r", "getIdToken", "--include=*.ts"]',
                tool="run_command",
                args={
                    "argv": [
                        "grep",
                        "-r",
                        "getIdToken",
                        "auriga-web/src",
                        "--include=*.ts",
                        "--include=*.tsx",
                    ]
                },
            )
            app._mount(shell)
            await pilot.pause()
            shell.mark_finished(result="ok")
            await pilot.pause()
            assert "*.ts" in str(shell.title) and "grep" in str(shell.title)

    asyncio.run(_run())


def test_tool_call_block_title_survives_markup_chars() -> None:
    """Regression: argv JSON brackets previously raised MarkupError in Collapsible titles."""
    title = 'Shell  argv: ["grep", "-r", "x", "--include=*.ts" --include=*.tsx"]'
    # Crash was on __init__ / Collapsible title parse — constructing is enough.
    block = ToolCallBlock(title, tool="run_command", args={"argv": '["grep", "--include=*.ts"]'})
    assert "[" in str(block.title)
    assert "*.ts" in str(block.title)
    assert block.display_label == title


def test_realtime_barge_in_skips_queue(monkeypatch) -> None:
    """When turn_based is False, active turn should not queue composer submits."""
    from pathlib import Path
    from unittest.mock import MagicMock

    from monkeybot_cli.chat_tui import ChatApp, Composer

    aborted = {"n": 0}

    class FakeCtrl:
        turn_based = False
        stream_alive = True
        reconnecting = False
        stream_error = False
        show_usage = False
        usage = MagicMock(usage=None)
        session_id = "s1"

        def abort_turn(self) -> None:
            aborted["n"] += 1

        async def submit(self, message: str) -> None:
            return None

        async def connect(self, resume_session_id=None) -> None:
            return None

        async def close(self) -> None:
            return None

        def provide_hitl_answer(self, answer) -> None:
            return None

        def set_emit(self, emit) -> None:
            return None

        async def restart_session(self) -> None:
            return None

        async def resume_session(self, session_id: str) -> None:
            return None

        async def refresh_usage(self) -> None:
            return None

    app = ChatApp(
        base="http://127.0.0.1:8080",
        agent_root=Path("."),
        provider="fake",
        model="m",
        spawned_gateway=False,
        controller=FakeCtrl(),
    )
    app._turn_active = True
    sent: list[str] = []
    monkeypatch.setattr(app, "_send_user_message", lambda v: sent.append(v))
    monkeypatch.setattr(app, "_mount_system", lambda *a, **k: None)
    monkeypatch.setattr(app, "_close_assistant", lambda: None)
    monkeypatch.setattr(app, "_clear_thinking", lambda: None)
    monkeypatch.setattr(app, "_hide_slash_palette", lambda: None)
    event = Composer.Submitted("barge in now")
    app.on_composer_submitted(event)
    assert aborted["n"] == 1
    assert sent == ["barge in now"]
    assert app._pending == []


def test_thinking_trace_streams_and_finishes(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="fake-model",
            spawned_gateway=False,
            animations_enabled=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app._ev_thinking_block_delta({"text": "The user said hello"})
            await pilot.pause()
            assert app._thinking_trace is not None
            assert "The user said hello" in app._thinking_trace._raw
            assert app._thinking_trace.collapsed is True
            assert "Thinking" in str(app._thinking_trace.title)
            assert not app._thinking_trace.has_class("-done")

            app._ev_thinking_block_delta({"text": " — reply briefly."})
            await pilot.pause()
            assert "reply briefly" in app._thinking_trace._raw
            assert app._thinking_trace.collapsed is True

            app._ev_thinking_block_complete({})
            await pilot.pause()
            # Finished block stays mounted and collapsed; pointer kept for late re-entry.
            assert app._thinking_trace is not None
            assert app._thinking_trace.has_class("-done")
            assert app._thinking_trace.collapsed is True
            assert "Thought" in str(app._thinking_trace.title)
            assert "hello" in str(app._thinking_trace.title)
            assert app._thinking_trace._title.collapsed_symbol == "▸"
            traces = list(app.query(ThinkingTrace))
            assert len(traces) == 1
            assert traces[0].has_class("-done")
            assert traces[0].collapsed is True
            assert "The user said hello — reply briefly." in traces[0]._raw

            await pilot.click(traces[0].children[0])
            await pilot.pause()
            assert traces[0].collapsed is False
            body = traces[0].query_one(".thinking-body")
            assert "The user said hello — reply briefly." in str(body.render())

            app._ev_turn_complete({})
            await pilot.pause()
            assert app._thinking_trace is None

    asyncio.run(_run())


def test_late_thinking_delta_reopens_same_block(tmp_path: Path) -> None:
    """Thinking that re-enters after assistant text must not mount below the reply."""

    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="fake-model",
            spawned_gateway=False,
            animations_enabled=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app._ev_thinking_block_delta({"text": "ask what they'd like me to"})
            app._ev_thinking_block_complete({})
            await pilot.pause()
            assert app._thinking_trace is not None
            assert app._thinking_trace.has_class("-done")

            app._ev_assistant_start({})
            app._ev_assistant_delta({"delta": "Yes, I can write code."})
            await pilot.pause()
            assert app._assistant is not None

            # Late fragment that belongs to the earlier thought.
            app._ev_thinking_block_delta({"text": " build."})
            app._ev_thinking_block_complete({})
            await pilot.pause()

            traces = list(app.query(ThinkingTrace))
            assert len(traces) == 1
            assert "ask what they'd like me to build." in traces[0]._raw
            assert traces[0].has_class("-done")
            assert traces[0].collapsed is True

            # Thinking block must still sit above the assistant turn.
            children = list(app._transcript().children)
            assert children.index(traces[0]) < children.index(app._assistant)

    asyncio.run(_run())


def test_scrollbar_thumb_tracks_scroll_position(tmp_path: Path) -> None:
    """TranscriptPane must update the scrollbar thumb when scroll_y changes."""

    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="fake-model",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            for i in range(40):
                app._mount(SystemLine(f"line {i} " + ("x" * 40)))
            await pilot.pause()
            transcript = app._transcript()
            assert transcript.is_vertical_scroll_end
            assert transcript.vertical_scrollbar.position == transcript.scroll_y

            transcript.scroll_relative(y=-20, animate=False, immediate=True)
            await pilot.pause()
            assert not transcript.is_vertical_scroll_end
            assert app._auto_scroll is False
            assert transcript.vertical_scrollbar.position == transcript.scroll_y

    asyncio.run(_run())


def test_jump_to_bottom_reenables_auto_scroll(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="fake-model",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            for i in range(40):
                app._mount(SystemLine(f"line {i} " + ("x" * 40)))
            await pilot.pause()
            transcript = app._transcript()
            assert transcript.max_scroll_y > 0
            assert app._auto_scroll is True
            assert transcript.is_vertical_scroll_end

            transcript.scroll_home(animate=False)
            await pilot.pause()
            assert app._auto_scroll is False
            btn = app.query_one("#jump-bottom")
            assert btn.display is True

            await pilot.click("#jump-bottom")
            await pilot.pause()
            assert app._auto_scroll is True
            assert transcript.is_vertical_scroll_end
            assert btn.display is False

            # Streaming follow stays on while auto-scroll is enabled.
            app._mount(SystemLine("newest"))
            await pilot.pause()
            assert app._auto_scroll is True
            app._scroll_to_latest()
            await pilot.pause()
            assert transcript.is_vertical_scroll_end

    asyncio.run(_run())


def test_batch_mount_sticks_to_bottom(tmp_path: Path) -> None:
    """Rapid mounts must land at the true bottom after a single refresh."""

    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="fake-model",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            for i in range(40):
                app._mount(SystemLine(f"line {i} " + ("x" * 40)))
            await pilot.pause()
            transcript = app._transcript()
            assert transcript.max_scroll_y > 0
            assert app._auto_scroll is True
            assert transcript.is_vertical_scroll_end
            assert transcript.scroll_y == transcript.max_scroll_y

    asyncio.run(_run())


def test_follow_scroll_does_not_yank_after_scroll_up(tmp_path: Path) -> None:
    """Deferred follow must not jump back down after the user scrolls up."""

    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="fake-model",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            for i in range(40):
                app._mount(SystemLine(f"line {i} " + ("x" * 40)))
            await pilot.pause()
            transcript = app._transcript()
            assert transcript.is_vertical_scroll_end

            # Schedule follow while still at bottom (auto=True), then scroll up
            # before the refresh callback runs — the old scroll_end path yanked.
            app._follow_scroll()
            transcript.scroll_relative(y=-20, animate=False, immediate=True)
            await pilot.pause()
            y_after_user = float(transcript.scroll_y)
            assert app._auto_scroll is False
            assert not transcript.is_vertical_scroll_end

            app._mount(SystemLine("new content while reading history"))
            app._follow_scroll()
            await pilot.pause()
            await pilot.pause()
            assert app._auto_scroll is False
            assert float(transcript.scroll_y) <= y_after_user + 0.5

    asyncio.run(_run())


def test_esc_interrupts_active_turn(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        app._controller.abort_turn = AsyncMock()  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            app._handle_event(ChatUiEvent("turn_started", {}))
            await pilot.pause()
            assert app._turn_active is True

            await pilot.press("escape")
            await pilot.pause()
            app._controller.abort_turn.assert_called_once()

    asyncio.run(_run())


def test_esc_cancels_search_not_turn(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        app._controller.abort_turn = AsyncMock()  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            app._handle_event(ChatUiEvent("turn_started", {}))
            await pilot.pause()
            composer = app.query_one("#prompt", Composer)
            composer.push_history("earlier message")
            composer.action_history_search()
            assert composer.in_search is True

            await pilot.press("escape")
            await pilot.pause()
            assert composer.in_search is False
            app._controller.abort_turn.assert_not_called()

    asyncio.run(_run())


def test_esc_dismisses_open_slash_palette(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            composer = app.query_one("#prompt", Composer)
            composer.load_text("/he")
            app._update_slash_palette("/he")
            await pilot.pause()
            assert app._palette().display is True

            await pilot.press("escape")
            await pilot.pause()
            assert app._palette().display is False

    asyncio.run(_run())


def test_double_esc_recalls_last_message(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            composer = app.query_one("#prompt", Composer)
            composer.push_history("hello there")

            await pilot.press("escape")
            await pilot.pause()
            assert composer.text == ""
            assert app._hitl_status_flash == "Esc again to edit previous message"

            await pilot.press("escape")
            await pilot.pause()
            assert composer.text == "hello there"

    asyncio.run(_run())


def test_cycle_approval_mode_round_trip() -> None:
    assert cycle_approval_mode("normal") == "auto-approve"
    assert cycle_approval_mode("auto-approve") == "deny-confirms"
    assert cycle_approval_mode("deny-confirms") == "normal"
    assert cycle_approval_mode("bogus") == "auto-approve"


def test_shift_tab_cycles_mode_and_status_line(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            assert app.approval_mode == "normal"

            await pilot.press("shift+tab")
            await pilot.pause()
            assert app.approval_mode == "auto-approve"
            assert "auto-approve" in app._status_line()

            await pilot.press("shift+tab")
            await pilot.pause()
            assert app.approval_mode == "deny-confirms"
            assert "deny-confirms" in app._status_line()

            await pilot.press("shift+tab")
            await pilot.pause()
            assert app.approval_mode == "normal"
            assert "auto-approve" not in app._status_line()
            assert "deny-confirms" not in app._status_line()

    asyncio.run(_run())


def test_auto_approve_mode_answers_confirm_without_card(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        answers: list = []
        app._controller.provide_hitl_answer = answers.append  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            app.approval_mode = "auto-approve"
            app._handle_event(
                ChatUiEvent(
                    "hitl_required",
                    {
                        "prompt": "Approve?",
                        "hitl_kind": "confirm",
                        "tool_name": "shell",
                        "arguments": {"command": "ls"},
                    },
                )
            )
            await pilot.pause()

            assert app._hitl_active is False
            assert app._hitl_card is None
            assert len(answers) == 1
            assert answers[0].approved is True

    asyncio.run(_run())


def test_deny_confirms_mode_answers_confirm_with_denial(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        answers: list = []
        app._controller.provide_hitl_answer = answers.append  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            app.approval_mode = "deny-confirms"
            app._handle_event(
                ChatUiEvent(
                    "hitl_required",
                    {"prompt": "Approve?", "hitl_kind": "confirm", "tool_name": "shell"},
                )
            )
            await pilot.pause()

            assert app._hitl_active is False
            assert len(answers) == 1
            assert answers[0].approved is False

    asyncio.run(_run())


def test_auto_approve_mode_still_shows_elicit_card(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        answers: list = []
        app._controller.provide_hitl_answer = answers.append  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            app.approval_mode = "auto-approve"
            app._handle_event(
                ChatUiEvent(
                    "hitl_required",
                    {"prompt": "What's your name?", "hitl_kind": "elicit"},
                )
            )
            await pilot.pause()

            assert app._hitl_active is True
            assert app._hitl_card is not None
            assert answers == []

    asyncio.run(_run())


def test_slash_clear_behaves_like_new(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        app._controller.restart_session = AsyncMock()  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            app.query_one("#prompt", Composer).post_message(Composer.Submitted("/clear"))
            await pilot.pause()
            app._controller.restart_session.assert_awaited_once()
            systems = [w.body for w in app.query(SystemLine)]
            assert any("New session" in body for body in systems)

    asyncio.run(_run())


def test_slash_new_blocked_while_submit_in_flight(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        app._controller.restart_session = AsyncMock()  # type: ignore[method-assign]
        app._turn_active = False
        app._submit_in_flight = True
        async with app.run_test() as pilot:
            app.query_one("#prompt", Composer).post_message(Composer.Submitted("/new"))
            await pilot.pause()
            app._controller.restart_session.assert_not_awaited()
            systems = [w.body for w in app.query(SystemLine)]
            assert any("Wait for the current turn" in body for body in systems)

    asyncio.run(_run())


def test_send_user_message_sets_submit_in_flight_before_worker(tmp_path: Path) -> None:
    """Regression: flag must be set synchronously before @work schedules."""
    app = ChatApp(
        base="http://127.0.0.1:9",
        agent_root=tmp_path,
        provider="fake",
        model="m",
        spawned_gateway=False,
    )
    app._connect_session = lambda: None  # type: ignore[method-assign]
    scheduled: list[str] = []

    def _capture_submit(message: str) -> None:
        scheduled.append(message)
        assert app._submit_in_flight is True

    app._submit_message = _capture_submit  # type: ignore[method-assign]
    app._mount_user = lambda _t: None  # type: ignore[method-assign]

    # Avoid Textual widget lookups outside run_test.
    class _Composer:
        def push_history(self, _line: str) -> None:
            return None

    app.query_one = lambda *_a, **_k: _Composer()  # type: ignore[method-assign]
    app._send_user_message("hello")
    assert scheduled == ["hello"]
    assert app._submit_in_flight is True


def test_slash_model_no_arg_shows_current(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            app.query_one("#prompt", Composer).post_message(Composer.Submitted("/model"))
            await pilot.pause()
            systems = [w.body for w in app.query(SystemLine)]
            assert any("model: fake/m" in body for body in systems)

    asyncio.run(_run())


def test_slash_model_switch_updates_topbar(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        app._controller.restart_session = AsyncMock()  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            app.query_one("#prompt", Composer).post_message(
                Composer.Submitted("/model anthropic/claude-x")
            )
            await pilot.pause()
            app._controller.restart_session.assert_awaited_once()
            assert app.provider == "anthropic"
            assert app.model == "claude-x"
            assert app._controller.model_provider == "anthropic"
            assert app._controller.model_name == "claude-x"
            systems = [w.body for w in app.query(SystemLine)]
            assert any("Model set to anthropic/claude-x" in body for body in systems)

    asyncio.run(_run())


def test_slash_model_switch_failure_restores_previous(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        app._controller.model_provider = "fake"
        app._controller.model_name = "m"
        calls = {"n": 0}

        async def flaky_restart() -> None:
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("MODEL_UNAVAILABLE")

        app._controller.restart_session = flaky_restart  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            app.query_one("#prompt", Composer).post_message(Composer.Submitted("/model bogus/nope"))
            await pilot.pause()
            assert app.provider == "fake"
            assert app.model == "m"
            assert app._controller.model_provider == "fake"
            assert app._controller.model_name == "m"
            assert calls["n"] == 2
            systems = [w.body for w in app.query(SystemLine)]
            assert any("Model switch failed" in body for body in systems)

    asyncio.run(_run())


def test_slash_status_mounts_summary(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            app.query_one("#prompt", Composer).post_message(Composer.Submitted("/status"))
            await pilot.pause()
            systems = [w.body for w in app.query(SystemLine)]
            assert any(
                "session" in body and "model" in body and "fake/m" in body for body in systems
            )

    asyncio.run(_run())


def test_slash_config_reads_yaml(tmp_path: Path) -> None:
    async def _run() -> None:
        config_dir = tmp_path / "monkeybot_config"
        config_dir.mkdir()
        (config_dir / "monkeybot.yaml").write_text(
            "model:\n  provider: nvidia\n  name: meta/llama\nruntime:\n  port: 8080\n"
            "sandbox:\n  enabled: false\n",
            encoding="utf-8",
        )
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            app.query_one("#prompt", Composer).post_message(Composer.Submitted("/config"))
            await pilot.pause()
            systems = [w.body for w in app.query(SystemLine)]
            assert any("nvidia" in body and "meta/llama" in body for body in systems)

    asyncio.run(_run())


def test_slash_config_uses_explicit_config_path(tmp_path: Path) -> None:
    async def _run() -> None:
        default_dir = tmp_path / "monkeybot_config"
        default_dir.mkdir()
        (default_dir / "monkeybot.yaml").write_text(
            "model:\n  provider: default\n  name: wrong\n",
            encoding="utf-8",
        )
        custom = tmp_path / "custom.yaml"
        custom.write_text(
            "model:\n  provider: custom-provider\n  name: custom-model\n"
            "runtime:\n  port: 9090\n"
            "sandbox:\n  enabled: false\n",
            encoding="utf-8",
        )
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
            config_path=custom,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            app.query_one("#prompt", Composer).post_message(Composer.Submitted("/config"))
            await pilot.pause()
            systems = [w.body for w in app.query(SystemLine)]
            assert any(
                str(custom.resolve()) in body
                and "custom-provider" in body
                and "custom-model" in body
                for body in systems
            )
            assert not any("default" in body and "wrong" in body for body in systems)

    asyncio.run(_run())


def test_slash_config_edit_uses_explicit_config_path(tmp_path: Path, monkeypatch) -> None:
    async def _run() -> None:
        custom = tmp_path / "elsewhere" / "monkeybot.yaml"
        custom.parent.mkdir()
        custom.write_text("model:\n  provider: nvidia\n", encoding="utf-8")
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
            config_path=custom,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        app.suspend = contextlib.nullcontext  # type: ignore[method-assign]
        monkeypatch.setenv("EDITOR", "code --wait")
        calls: list[list[str]] = []
        monkeypatch.setattr(
            "monkeybot_cli.chat_tui.subprocess.call",
            lambda argv: calls.append(list(argv)),
        )
        async with app.run_test() as pilot:
            app.query_one("#prompt", Composer).post_message(Composer.Submitted("/config edit"))
            await pilot.pause()
            assert calls == [["code", "--wait", str(custom.resolve())]]

    asyncio.run(_run())


def test_slash_config_edit_splits_editor_with_args(tmp_path: Path, monkeypatch) -> None:
    async def _run() -> None:
        config_dir = tmp_path / "monkeybot_config"
        config_dir.mkdir()
        config_path = config_dir / "monkeybot.yaml"
        config_path.write_text("model:\n  provider: nvidia\n", encoding="utf-8")
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        app.suspend = contextlib.nullcontext  # type: ignore[method-assign]
        monkeypatch.setenv("EDITOR", "code --wait")
        calls: list[list[str]] = []
        monkeypatch.setattr(
            "monkeybot_cli.chat_tui.subprocess.call",
            lambda argv: calls.append(list(argv)),
        )
        async with app.run_test() as pilot:
            app.query_one("#prompt", Composer).post_message(Composer.Submitted("/config edit"))
            await pilot.pause()
            assert calls == [["code", "--wait", str(config_path)]]

    asyncio.run(_run())


def test_bang_disabled_in_deny_confirms_mode(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            app.approval_mode = "deny-confirms"
            app.query_one("#prompt", Composer).post_message(Composer.Submitted("!echo hi"))
            await pilot.pause()
            assert not list(app.query(ToolCallBlock))
            systems = [w.body for w in app.query(SystemLine)]
            assert any("deny-confirms mode" in body for body in systems)

    asyncio.run(_run())


def test_at_completion_returns_text_and_cursor_tuple(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        app._load_file_index = lambda: None  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            app._file_index = ["readme.md"]
            app._file_index_loaded_at = time.monotonic()
            composer = app.query_one("#prompt", Composer)
            composer.load_text("@rea")
            composer.move_cursor(composer.document.end)
            app._update_palette(composer)
            await pilot.pause()

            result = app.complete_at_from_palette()
            assert result == ("readme.md ", (0, len("readme.md ")))

    asyncio.run(_run())


def test_at_mention_reloads_stale_file_index(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        reload_calls = {"n": 0}

        def fake_reload() -> None:
            reload_calls["n"] += 1
            app._file_index = ["fresh.md"]
            app._file_index_loaded_at = time.monotonic()

        app._load_file_index = fake_reload  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            # Never loaded (loaded_at is None) -> triggers a reload.
            composer = app.query_one("#prompt", Composer)
            composer.load_text("@fre")
            composer.move_cursor(composer.document.end)
            app._update_palette(composer)
            await pilot.pause()
            assert reload_calls["n"] == 1
            assert app._file_index == ["fresh.md"]

            # Fresh index -> no reload on the next keystroke.
            composer.load_text("@fres")
            composer.move_cursor(composer.document.end)
            app._update_palette(composer)
            await pilot.pause()
            assert reload_calls["n"] == 1

    asyncio.run(_run())


def test_config_edit_reports_editor_launch_failure(tmp_path: Path, monkeypatch) -> None:
    async def _run() -> None:
        config_dir = tmp_path / "monkeybot_config"
        config_dir.mkdir()
        (config_dir / "monkeybot.yaml").write_text("model:\n  provider: nvidia\n", encoding="utf-8")
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        app.suspend = contextlib.nullcontext  # type: ignore[method-assign]
        monkeypatch.setenv("EDITOR", "does-not-exist-anywhere")

        def _raise(argv: list[str]) -> None:
            raise FileNotFoundError(argv[0])

        monkeypatch.setattr("monkeybot_cli.chat_tui.subprocess.call", _raise)
        async with app.run_test() as pilot:
            app.query_one("#prompt", Composer).post_message(Composer.Submitted("/config edit"))
            await pilot.pause()
            systems = [w.body for w in app.query(SystemLine)]
            assert any("Could not launch $EDITOR" in body for body in systems)

    asyncio.run(_run())


def test_file_palette_refreshes_when_async_index_load_completes(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        app._load_file_index = lambda: None  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            composer = app.query_one("#prompt", Composer)
            # Index isn't loaded yet, so with no matches to show the palette
            # hides itself even though the cursor is still on an @ token.
            composer.load_text("@rea")
            composer.move_cursor(composer.document.end)
            app._update_palette(composer)
            await pilot.pause()
            assert app._palette_mode is None

            # Simulate the background worker finishing after the keystroke.
            app._file_index = ["readme.md"]
            app._file_index_loaded_at = time.monotonic()
            app._refresh_file_palette()
            await pilot.pause()
            assert app._palette_mode == "file"
            palette = app._palette()
            assert palette.option_count == 1

    asyncio.run(_run())


def test_filter_slash_commands_includes_new_commands() -> None:
    matches = dict(filter_slash_commands("/c"))
    assert "/clear" in matches
    assert "/config" in matches
    assert "/copy" in matches


def test_question_mark_on_empty_composer_shows_shortcuts(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            await pilot.press("question_mark")
            await pilot.pause()
            assert len(app.screen_stack) == 2

            await pilot.press("escape")
            await pilot.pause()
            assert len(app.screen_stack) == 1

    asyncio.run(_run())


def test_question_mark_with_text_types_normally(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            composer = app.query_one("#prompt", Composer)
            composer.load_text("is this real")
            composer.move_cursor(composer.document.end)
            await pilot.press("question_mark")
            await pilot.pause()
            assert len(app.screen_stack) == 1
            assert composer.text == "is this real?"

    asyncio.run(_run())


def test_at_mention_shows_file_options_and_tab_inserts_without_submit(tmp_path: Path) -> None:
    async def _run() -> None:
        (tmp_path / "readme.md").write_text("x")
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        app._load_file_index = lambda: None  # type: ignore[method-assign]
        submitted: list[str] = []
        app._controller.submit = AsyncMock(  # type: ignore[method-assign]
            side_effect=lambda m: submitted.append(m)
        )
        async with app.run_test() as pilot:
            app._file_index = ["readme.md", "src/main.py"]
            composer = app.query_one("#prompt", Composer)
            composer.load_text("@rea")
            composer.move_cursor(composer.document.end)
            app._update_palette(composer)
            await pilot.pause()
            assert app.palette_mode == "file"
            assert app._palette().option_count >= 1

            await pilot.press("tab")
            await pilot.pause()
            assert composer.text == "readme.md "
            assert not submitted
            assert not list(app.query(UserTurn))

    asyncio.run(_run())


def test_at_completion_failure_is_logged_not_swallowed_silently(tmp_path: Path, caplog) -> None:
    async def _run() -> None:
        (tmp_path / "readme.md").write_text("x")
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        app._load_file_index = lambda: None  # type: ignore[method-assign]
        app.complete_at_from_palette = lambda: (_ for _ in ()).throw(  # type: ignore[method-assign]
            RuntimeError("boom")
        )
        async with app.run_test() as pilot:
            app._file_index = ["readme.md"]
            composer = app.query_one("#prompt", Composer)
            composer.load_text("@rea")
            composer.move_cursor(composer.document.end)
            app._update_palette(composer)
            await pilot.pause()
            assert app.palette_mode == "file"

            with caplog.at_level(logging.ERROR, logger="monkeybot_cli.chat_tui_widgets"):
                result = composer._apply_at_completion()

            # Fails closed (no crash, no silent no-op) with a diagnostic logged,
            # instead of the broad `suppress(Exception)` that hid this before.
            assert result is False
            assert composer.text == "@rea"
            assert any("@ file completion failed" in rec.message for rec in caplog.records)

    asyncio.run(_run())


def test_at_mention_enter_inserts_path_not_submit(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        app._load_file_index = lambda: None  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            app._file_index = ["readme.md"]
            composer = app.query_one("#prompt", Composer)
            composer.load_text("look at @rea")
            composer.move_cursor(composer.document.end)
            app._update_palette(composer)
            await pilot.pause()
            assert app.palette_mode == "file"

            await pilot.press("enter")
            await pilot.pause()
            assert composer.text == "look at readme.md "
            assert not list(app.query(UserTurn))

    asyncio.run(_run())


def test_email_like_text_does_not_open_file_palette(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        app._load_file_index = lambda: None  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            app._file_index = ["readme.md"]
            composer = app.query_one("#prompt", Composer)
            composer.load_text("contact a@b.com")
            composer.move_cursor(composer.document.end)
            app._update_palette(composer)
            await pilot.pause()
            assert app.palette_mode is None
            assert app._palette().display is False

    asyncio.run(_run())


def test_at_palette_never_opens_during_hitl(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        app._load_file_index = lambda: None  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            app._file_index = ["readme.md"]
            app._handle_event(
                ChatUiEvent("hitl_required", {"prompt": "Approve?", "hitl_kind": "confirm"})
            )
            await pilot.pause()
            composer = app.query_one("#prompt", Composer)
            composer.load_text("@rea")
            composer.move_cursor(composer.document.end)
            app._update_palette(composer)
            await pilot.pause()
            assert app.palette_mode is None
            assert app._palette().display is False

    asyncio.run(_run())


def test_bang_command_mounts_tool_block_and_never_submits(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        app._controller.submit = AsyncMock()  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            app.query_one("#prompt", Composer).post_message(Composer.Submitted("!echo hi"))
            await pilot.pause()
            blocks = list(app.query(ToolCallBlock))
            assert len(blocks) == 1
            assert blocks[0].tool_name == "local_shell"
            assert "echo hi" in blocks[0].display_label

            for _ in range(20):
                await pilot.pause()
                if blocks[0].status != "running":
                    break
            assert blocks[0].status == "ok"
            app._controller.submit.assert_not_called()
            assert not list(app.query(UserTurn))

    asyncio.run(_run())


def test_bang_command_timeout_marks_error(tmp_path: Path, monkeypatch) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        monkeypatch.setattr(
            "monkeybot_cli.chat_tui.run_local_shell",
            lambda command, cwd, **kwargs: ("(timed out after 120s)", None),
        )
        async with app.run_test() as pilot:
            app.query_one("#prompt", Composer).post_message(Composer.Submitted("!sleep 999"))
            await pilot.pause()
            blocks = list(app.query(ToolCallBlock))
            assert len(blocks) == 1
            for _ in range(20):
                await pilot.pause()
                if blocks[0].status != "running":
                    break
            assert blocks[0].status == "error"
            assert "timed out" in str(blocks[0]._detail._markdown or blocks[0].title)

    asyncio.run(_run())


def test_bang_command_during_hitl_still_resolves_hitl(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        answers: list = []
        app._controller.provide_hitl_answer = answers.append  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            app._handle_event(
                ChatUiEvent(
                    "hitl_required",
                    {"prompt": "What's your name?", "hitl_kind": "elicit"},
                )
            )
            await pilot.pause()
            app.query_one("#prompt", Composer).post_message(Composer.Submitted("!echo hi"))
            await pilot.pause()
            assert len(answers) == 1
            assert answers[0].text == "!echo hi"
            assert not list(app.query(ToolCallBlock))

    asyncio.run(_run())


def test_bang_empty_shows_usage_hint(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            app.query_one("#prompt", Composer).post_message(Composer.Submitted("!"))
            await pilot.pause()
            systems = [w.body for w in app.query(SystemLine)]
            assert any("Usage: !<command>" in body for body in systems)

    asyncio.run(_run())


def test_single_esc_idle_does_not_clear_draft(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            composer = app.query_one("#prompt", Composer)
            composer.push_history("previous message")
            composer.load_text("draft in progress")

            await pilot.press("escape")
            await pilot.pause()
            assert composer.text == "draft in progress"

    asyncio.run(_run())


def test_bye_prints_continue_hint_when_session_started(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            app._session_id = "sess-123"
            app.query_one("#prompt", Composer).post_message(Composer.Submitted("/bye"))
            await pilot.pause()
            systems = [w.body for w in app.query(SystemLine)]
            assert any("Goodbye" in body for body in systems)
            assert any("monkeybot chat --continue" in body for body in systems)

    asyncio.run(_run())


def test_bye_omits_continue_hint_without_session(tmp_path: Path) -> None:
    async def _run() -> None:
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            app._session_id = None
            app.query_one("#prompt", Composer).post_message(Composer.Submitted("/bye"))
            await pilot.pause()
            systems = [w.body for w in app.query(SystemLine)]
            assert any("Goodbye" in body for body in systems)
            assert not any("monkeybot chat --continue" in body for body in systems)

    asyncio.run(_run())


def test_slash_mode_list_switch_busy_guard_and_badge(tmp_path: Path) -> None:
    from monkeybot_cli.chat_session import ChatUiEvent
    from monkeybot_cli.chat_tui import _SLASH_SPECS

    async def _run() -> None:
        assert any(cmd == "/mode" for cmd, _desc in _SLASH_SPECS)
        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        app._controller.get_mode = AsyncMock(  # type: ignore[method-assign]
            return_value={
                "mode": "agent",
                "available_modes": [
                    {"name": "agent", "description": "Full execution"},
                    {"name": "plan", "description": "Read-only planner"},
                ],
            }
        )
        app._controller.set_mode = AsyncMock(  # type: ignore[method-assign]
            return_value={"mode": "plan", "available_modes": []}
        )

        async with app.run_test() as pilot:
            app.query_one("#prompt", Composer).post_message(Composer.Submitted("/mode"))
            await pilot.pause()
            app._controller.get_mode.assert_awaited_once()
            systems = [w.body for w in app.query(SystemLine)]
            assert any(
                "Active mode: agent" in body and "plan — Read-only planner" in body
                for body in systems
            )

            # Busy turn blocks /mode <name>
            app._turn_active = True
            app.query_one("#prompt", Composer).post_message(Composer.Submitted("/mode plan"))
            await pilot.pause()
            app._controller.set_mode.assert_not_awaited()
            assert any(
                "Wait for the current turn to finish before /mode" in w.body
                for w in app.query(SystemLine)
            )

            # Idle /mode plan switches and updates status bar badge
            app._turn_active = False
            app.query_one("#prompt", Composer).post_message(Composer.Submitted("/mode plan"))
            await pilot.pause()
            app._controller.set_mode.assert_awaited_once_with("plan")
            assert app._session_mode == "plan"
            assert "◆ plan" in app._status_line()

            # Reactive SSE mode_changed event updates badge
            app._handle_event(ChatUiEvent("mode_changed", {"mode": "agent"}))
            assert app._session_mode == "agent"
            assert "◆ agent" in app._status_line()

    asyncio.run(_run())


def test_plans_and_dynamic_server_commands_tui(tmp_path: Path) -> None:
    import asyncio
    from unittest.mock import AsyncMock

    from monkeybot_cli.chat_session import ChatUiEvent
    from monkeybot_cli.chat_tui import (
        _SLASH_SPECS,
        Composer,
        SystemLine,
        UserTurn,
        filter_slash_commands,
    )

    async def _run() -> None:
        assert any(cmd == "/plans" for cmd, _desc in _SLASH_SPECS)
        merged = filter_slash_commands("/st", extra=[("/start-work", "Run plan [agent]")])
        assert ("/status", "Session, model, connection, usage") in merged
        assert ("/start-work", "Run plan [agent]") in merged

        app = ChatApp(
            base="http://127.0.0.1:9",
            agent_root=tmp_path,
            provider="fake",
            model="m",
            spawned_gateway=False,
        )
        app._connect_session = lambda: None  # type: ignore[method-assign]
        app._controller.list_plans = AsyncMock(  # type: ignore[method-assign]
            return_value={
                "enabled": True,
                "plans_dir": ".monkeybot/plans",
                "active_plan_path": ".monkeybot/plans/feature.md",
                "plans": [
                    {
                        "path": ".monkeybot/plans/feature.md",
                        "title": "Feature Plan",
                        "completed_items": 1,
                        "total_items": 3,
                    }
                ],
            }
        )
        app._controller.set_active_plan = AsyncMock(  # type: ignore[method-assign]
            return_value={"active_plan_path": ".monkeybot/plans/feature.md"}
        )
        app._controller.run_command_slash = AsyncMock()  # type: ignore[method-assign]

        async with app.run_test() as pilot:
            app._handle_event(
                ChatUiEvent(
                    "commands_updated",
                    {
                        "commands": [
                            {
                                "name": "start-work",
                                "description": "Execute plan",
                                "mode": "agent",
                            }
                        ]
                    },
                )
            )

            # /plans lists workspace plans with progress
            app.query_one("#prompt", Composer).post_message(Composer.Submitted("/plans"))
            await pilot.pause()
            app._controller.list_plans.assert_awaited_once()
            systems = [w.body for w in app.query(SystemLine)]
            assert any(
                "Active plan: .monkeybot/plans/feature.md" in body and "(1/3)" in body
                for body in systems
            )

            # /plans <path> pins active plan
            app.query_one("#prompt", Composer).post_message(
                Composer.Submitted("/plans .monkeybot/plans/feature.md")
            )
            await pilot.pause()
            app._controller.set_active_plan.assert_awaited_once_with(".monkeybot/plans/feature.md")

            # Dynamic slash command /start-work appears in /help and executes via controller
            app.query_one("#prompt", Composer).post_message(Composer.Submitted("/help"))
            await pilot.pause()
            assert any("/start-work" in w.body for w in app.query(SystemLine))

            app.query_one("#prompt", Composer).post_message(
                Composer.Submitted("/start-work finish step 2")
            )
            await pilot.pause()
            app._controller.run_command_slash.assert_awaited_once_with(
                "start-work", "finish step 2"
            )
            assert any("/start-work finish step 2" in w.body for w in app.query(UserTurn))

    asyncio.run(_run())

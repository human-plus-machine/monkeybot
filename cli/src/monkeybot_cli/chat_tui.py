"""Textual TUI for ``monkeybot chat``."""

from __future__ import annotations

import contextlib
import logging
import os
import re
import shlex
import shutil
import subprocess
import time
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from monkeybot.core.layout import resolve_workspace_root
from monkeybot.core.persistence.transcript import resolve_session_artifact_dir
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.css.query import NoMatches
from textual.reactive import reactive
from textual.widgets import Button, OptionList, Static, TextArea
from textual.widgets.option_list import Option

from monkeybot_cli.chat_file_index import detect_at_token, fuzzy_filter_files, list_workspace_files
from monkeybot_cli.chat_local_shell import run_local_shell, truncate_output
from monkeybot_cli.chat_renderer import SessionController
from monkeybot_cli.chat_session import (
    ChatSessionController,
    ChatUiEvent,
    HitlAnswer,
    format_args_preview,
)
from monkeybot_cli.chat_status_bar import (
    SessionUsageView,
    format_context_ring_markup,
    format_mode_badge,
    format_voice_status,
)
from monkeybot_cli.chat_theme import MONKEYBOT_DARK, MONKEYBOT_LIGHT, resolve_theme_name
from monkeybot_cli.chat_tool_display import tool_collapsed_title
from monkeybot_cli.chat_tui_widgets import (
    _COMPOSER_PLACEHOLDER,
    AssistantTurn,
    Composer,
    ComposerBusySpinner,
    EarlierTurns,
    EmptyHint,
    GroundingBlock,
    HitlCard,
    ShortcutsScreen,
    SystemLine,
    ThinkingLine,
    ThinkingTrace,
    ToolCallBlock,
    TranscriptPane,
    UserTurn,
    activity_label,
    write_osc52_clipboard,
)
from monkeybot_cli.config_resolve import load_config_doc, resolve_config
from monkeybot_cli.exit_commands import is_exit_command

logger = logging.getLogger(__name__)

_HISTORY_LIMIT = 500
_PENDING_LIMIT = 5
_MAX_MOUNTED_TURNS = 200
_SLASH_PREFIX_RE = re.compile(r"^/\S*$")
_ESC_RECALL_WINDOW = 1.5
_FILE_INDEX_TTL_SEC = 30.0

_APPROVAL_MODES: tuple[str, ...] = ("normal", "auto-approve", "deny-confirms")

_APPROVAL_MODE_EXPLANATIONS: dict[str, str] = {
    "auto-approve": (
        "mode: auto-approve — tool confirmation prompts are answered yes "
        "automatically; input requests (elicitations) still ask"
    ),
    "deny-confirms": (
        "mode: deny-confirms — tool confirmation prompts are answered no "
        "automatically; input requests (elicitations) still ask"
    ),
}


def cycle_approval_mode(mode: str) -> str:
    """Return the next approval mode in the cycle, wrapping around."""
    try:
        idx = _APPROVAL_MODES.index(mode)
    except ValueError:
        idx = 0
    return _APPROVAL_MODES[(idx + 1) % len(_APPROVAL_MODES)]


_SLASH_SPECS: tuple[tuple[str, str], ...] = (
    ("/help", "Show commands and key hints"),
    ("/new", "Start a fresh session"),
    ("/clear", "Start a fresh session (alias of /new)"),
    ("/resume", "Resume a session by id"),
    ("/model", "Show or switch model — starts a new session"),
    ("/mode", "Show or switch session mode"),
    ("/plans", "List workspace plans or pin active plan"),
    ("/status", "Session, model, connection, usage"),
    ("/config", "Show agent monkeybot.yaml (edit: /config edit)"),
    ("/usage", "Toggle token/cost usage line (Ctrl+U)"),
    ("/timestamps", "Toggle turn timestamps"),
    ("/copy", "Copy last assistant reply"),
    ("/export", "Export transcript to a markdown file"),
    ("/export-trace", "Export the debug trace directory (ndjson + subagents)"),
    ("/bye", "Exit chat"),
)


def gateway_host_label(base: str) -> str:
    """Short host:port label from a gateway base URL."""
    parsed = urlparse(base)
    host = parsed.hostname or parsed.netloc or base
    if parsed.port:
        return f"{host}:{parsed.port}"
    return host or base


def format_topbar(
    *,
    agent_name: str,
    provider: str,
    model: str,
    session_id: str | None,
    gateway: str,
    width: int = 120,
) -> str:
    """Build top-bar text; prefer agent + short session id when truncating."""
    short = (session_id or "")[:8]
    parts = [agent_name, f"{provider}/{model}"]
    if short:
        parts.append(short)
    parts.append(gateway)
    line = " · ".join(parts)
    if width > 20 and len(line) > width:
        compact = [agent_name]
        if short:
            compact.append(short)
        compact.append(gateway)
        line = " · ".join(compact)
    return line


def parse_slash_command(line: str) -> tuple[str, str] | None:
    """Return ``(name, arg)`` for a leading slash command, else ``None``."""
    text = line.strip()
    if not text.startswith("/"):
        return None
    parts = text.split(None, 1)
    name = parts[0][1:].lower()
    arg = parts[1] if len(parts) > 1 else ""
    return name, arg


def filter_slash_commands(
    prefix: str,
    extra: Sequence[tuple[str, str]] = (),
) -> list[tuple[str, str]]:
    text = prefix.strip()
    if not text.startswith("/"):
        return []
    lower = text.lower()
    builtin_cmds = {cmd for cmd, _ in _SLASH_SPECS}
    merged = list(_SLASH_SPECS) + [(cmd, desc) for cmd, desc in extra if cmd not in builtin_cmds]
    return [(cmd, desc) for cmd, desc in merged if cmd.startswith(lower)]


def ensure_history_file(agent_root: Path) -> Path:
    path = agent_root / "data" / "chat_history"
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.touch()
    return path


def load_history_lines(agent_root: Path, *, limit: int = _HISTORY_LIMIT) -> list[str]:
    path = ensure_history_file(agent_root)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    return [line for line in lines if line.strip()][-limit:]


def append_history(agent_root: Path, line: str) -> None:
    path = ensure_history_file(agent_root)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line.rstrip("\n") + "\n")


class ChatApp(App[int]):
    """Claude Code–style single-column chat TUI."""

    CSS = """
    Screen {
        layout: vertical;
        background: $background;
    }
    #topbar {
        dock: top;
        height: 1;
        padding: 0 1;
        background: $background;
        color: $muted;
        text-style: dim;
    }
    #transcript {
        height: 1fr;
        padding: 0 1 1 1;
        background: $background;
        scrollbar-background: $background;
        scrollbar-color: $scrollbar;
    }
    #empty-hint {
        width: 100%;
        height: 100%;
        content-align: center middle;
        color: $disabled;
        text-style: dim;
    }
    #jump-bottom {
        height: 1;
        min-height: 1;
        width: 100%;
        border: none;
        background: $surface;
        color: $secondary;
        text-align: center;
        display: none;
    }
    #jump-bottom:hover {
        color: $foreground;
    }
    #jump-bottom:focus {
        border: none;
        text-style: bold;
    }
    #composer-wrap {
        height: auto;
        max-height: 16;
        min-height: 1;
        padding: 0 1;
        border-top: solid $border;
        background: $surface;
    }
    #composer-wrap.hitl {
        border-top: solid $warning;
    }
    #composer-row {
        height: auto;
        min-height: 1;
        width: 1fr;
        align: left middle;
    }
    #composer-busy {
        width: 2;
        height: 1;
        min-height: 1;
    }
    #slash-palette {
        height: auto;
        max-height: 8;
        background: $surface;
        color: $secondary;
        border: none;
        padding: 0;
        display: none;
    }
    #prompt {
        height: 1;
        min-height: 1;
        max-height: 8;
        width: 1fr;
        background: $surface;
        color: $foreground;
        border: none;
        padding: 0 1;
    }
    #prompt:focus {
        border: none;
    }
    #statusbar {
        dock: bottom;
        height: 1;
        padding: 0 1;
        background: $surface;
        color: $disabled;
    }
    """

    BINDINGS = [
        Binding("ctrl+c", "ctrl_c", "Cancel/Exit", show=False, priority=True),
        Binding("escape", "esc_key", "Interrupt/Recall", show=False, priority=True),
        Binding("f1", "toggle_hints", "Hints", show=False),
        Binding("ctrl+u", "toggle_usage", "Usage", show=False),
        Binding("pageup", "transcript_page_up", "Scroll up", show=False),
        Binding("pagedown", "transcript_page_down", "Scroll down", show=False),
        Binding("y", "hitl_approve", "Approve", show=False, priority=True),
        Binding("n", "hitl_deny", "Deny", show=False, priority=True),
        Binding("space", "toggle_ptt", "PTT", show=False),
        Binding("shift+tab", "cycle_approval_mode", "Mode", show=False, priority=True),
    ]

    show_hints: reactive[bool] = reactive(False)
    approval_mode: reactive[str] = reactive("normal")

    def __init__(
        self,
        *,
        base: str,
        agent_root: Path,
        provider: str,
        model: str,
        spawned_gateway: bool,
        model_provider: str | None = None,
        model_name: str | None = None,
        show_thinking: bool = False,
        verbose: bool = False,
        show_usage: bool = False,
        resume_session_id: str | None = None,
        animations_enabled: bool = True,
        theme_choice: str = "auto",
        controller: SessionController | None = None,
        config_path: Path | None = None,
    ) -> None:
        super().__init__()
        self.register_theme(MONKEYBOT_DARK)
        self.register_theme(MONKEYBOT_LIGHT)
        self.theme = resolve_theme_name(theme_choice)
        self.base = base
        self.agent_root = agent_root
        self.config_path = config_path.expanduser().resolve() if config_path is not None else None
        self.provider = provider
        self.model = model
        self.spawned_gateway = spawned_gateway
        self.show_usage = show_usage
        self.animations_enabled = animations_enabled
        self.theme_choice = theme_choice
        self._resume_session_id = resume_session_id
        if controller is not None:
            self._controller = controller
            self._controller.set_emit(self._on_controller_event)
        else:
            self._controller = ChatSessionController(
                base=base,
                model_provider=model_provider,
                model_name=model_name,
                show_thinking=show_thinking,
                verbose=verbose,
                show_usage=show_usage,
                emit=self._on_controller_event,
                resume_session_id=resume_session_id,
            )
        self._hitl_active = False
        self._hitl_kind: str | None = None
        self._turn_active = False
        self._submit_in_flight = False
        self._open_tools: dict[str, ToolCallBlock] = {}
        self._anon_tools: list[ToolCallBlock] = []
        self._exit_code = 0
        self._assistant: AssistantTurn | None = None
        self._thinking: ThinkingLine | None = None
        self._thinking_trace: ThinkingTrace | None = None
        self._status_note = ""
        self._hitl_card: HitlCard | None = None
        self._hitl_status_flash: str | None = None
        self._ring_text = "[dim]○ 0%[/]"
        self._session_mode: str | None = None
        self._server_commands: list[dict[str, Any]] = []
        self._usage_text = ""
        self._session_cost_text = ""
        self._conn_text = ""
        self._voice_text = ""
        self._voice_level: float | None = None
        self._tui_ptt_held = False
        self._last_assistant_text = ""
        self._pending: list[str] = []
        self.show_timestamps = False
        self._turn_count = 0
        self._auto_scroll = True
        self._session_id: str | None = resume_session_id
        self._last_esc: float | None = None
        self._palette_mode: str | None = None
        self._file_index: list[str] | None = None
        self._file_index_loaded_at: float | None = None
        self.title = "monkeybot chat"

    def compose(self) -> ComposeResult:
        yield Static(
            format_topbar(
                agent_name=self.agent_root.name,
                provider=self.provider,
                model=self.model,
                session_id=self._session_id,
                gateway=gateway_host_label(self.base),
            ),
            id="topbar",
        )
        with TranscriptPane(id="transcript"):
            yield self._make_empty_hint()
        yield Button("↓ Jump to latest", id="jump-bottom", compact=True, flat=True)
        with Vertical(id="composer-wrap"):
            yield OptionList(id="slash-palette", compact=True)
            with Horizontal(id="composer-row"):
                yield ComposerBusySpinner(id="composer-busy")
                yield Composer(load_history_lines(self.agent_root))
        yield Static(self._status_line(), id="statusbar", markup=True)

    def _make_empty_hint(self) -> EmptyHint:
        return EmptyHint()

    def watch_show_hints(self, _value: bool) -> None:
        with contextlib.suppress(NoMatches):
            self.query_one("#statusbar", Static).update(self._status_line())

    def _status_line(self) -> str:
        parts = [self._ring_text]
        mode_badge = format_mode_badge(self._session_mode)
        if mode_badge:
            parts.append(mode_badge)
        if self.approval_mode == "auto-approve":
            parts.append("[yellow]⏵⏵ auto-approve[/]")
        elif self.approval_mode == "deny-confirms":
            parts.append("[red]⛔ deny-confirms[/]")
        if self._conn_text:
            parts.append(self._conn_text)
        if self._voice_text:
            parts.append(self._voice_text)
        if self._usage_text:
            parts.append(self._usage_text)
        elif self._session_cost_text:
            parts.append(self._session_cost_text)
        with contextlib.suppress(NoMatches):
            composer = self.query_one("#prompt", Composer)
            if composer.in_search:
                parts.append(f"bck-i-search: {composer.search_query}")
                return "  ·  ".join(parts)
        if self._pending:
            parts.append(f"queued · {len(self._pending)} waiting")
        if self._hitl_status_flash:
            parts.append(self._hitl_status_flash)
        if self._turn_active and not self._hitl_active:
            if self._status_note:
                parts.append(f"{self._status_note} · Esc interrupt")
            else:
                parts.append("working · Esc interrupt")
        elif self._hitl_active:
            if self._hitl_kind == "elicit":
                parts.append("Enter submit · Ctrl-C cancel")
            else:
                parts.append("y approve · n deny · Ctrl-C cancel")
        elif self.show_hints:
            parts.append("Enter send · Ctrl+J newline · ↑ history · / commands · Ctrl+U usage")
        else:
            parts.append("F1 hints")
        return "  ·  ".join(parts)

    def _set_composer_busy(self, busy: bool) -> None:
        with contextlib.suppress(NoMatches):
            self.query_one("#composer-busy", ComposerBusySpinner).set_busy(busy)

    def _refresh_status(self) -> None:
        with contextlib.suppress(NoMatches):
            self.query_one("#statusbar", Static).update(self._status_line())
        self._set_composer_busy(self._turn_active and not self._hitl_active)

    def _set_ring(self, text: str) -> None:
        self._ring_text = text
        self._refresh_status()

    def _refresh_topbar(self) -> None:
        with contextlib.suppress(NoMatches):
            width = self.size.width if self.size.width else 120
            self.query_one("#topbar", Static).update(
                format_topbar(
                    agent_name=self.agent_root.name,
                    provider=self.provider,
                    model=self.model,
                    session_id=self._session_id,
                    gateway=gateway_host_label(self.base),
                    width=width,
                )
            )

    def _set_usage_line(self, usage: dict[str, object]) -> None:
        try:
            cost = float(usage.get("cost_usd") or 0)
            ms = int(usage.get("duration_ms") or 0)
            inp = usage.get("input_tokens")
            out = usage.get("output_tokens")
            self._usage_text = f"in={inp} out={out} ${cost:.4f} {ms}ms"
            if cost > 0:
                self._session_cost_text = f"${cost:.4f}"
        except (TypeError, ValueError):
            self._usage_text = ""
        self._refresh_status()

    def _update_session_cost_from_view(self, usage: SessionUsageView) -> None:
        if usage.cost_usd > 0:
            self._session_cost_text = f"${usage.cost_usd:.4f}"
        if self.show_usage:
            self._usage_text = (
                f"in={usage.input_tokens} out={usage.output_tokens} ${usage.cost_usd:.4f}"
            )

    def _hide_empty_hint(self) -> None:
        with contextlib.suppress(NoMatches):
            self.query_one("#empty-hint").remove()

    def _transcript(self) -> TranscriptPane:
        return self.query_one("#transcript", TranscriptPane)

    def _should_follow(self) -> bool:
        return self._auto_scroll

    def _set_transcript_follow(self, enabled: bool) -> None:
        """Enable/disable sticky bottom follow via Textual scroll anchoring."""
        self._auto_scroll = enabled
        with contextlib.suppress(NoMatches):
            transcript = self._transcript()
            if enabled:
                # anchor() scrolls to end with immediate=True (no deferred yank race).
                transcript.anchor(True)
            else:
                transcript.release_anchor()

    def _scroll_to_latest(self) -> None:
        """Stick to the bottom if follow is still enabled (re-checks at call time)."""
        if not self._auto_scroll:
            return
        with contextlib.suppress(NoMatches):
            transcript = self._transcript()
            # If the user has released the anchor, never call scroll_end/anchor —
            # Textual's scroll_end clears _anchor_released and yanks back to bottom.
            if transcript._anchor_released:
                self._auto_scroll = False
                self._refresh_jump_button()
                return
            # immediate=True avoids nesting an unconditional call_after_refresh.
            transcript.scroll_end(animate=False, immediate=True)

    def _follow_scroll(self) -> None:
        if not self._auto_scroll:
            return
        # Defer one frame so on_mount sizing / markdown layout are reflected in
        # max_scroll_y; the callback re-checks _auto_scroll before scrolling.
        self.call_after_refresh(self._scroll_to_latest)

    def _on_transcript_scroll(self) -> None:
        """Enable auto-scroll at the bottom; pause it when the user scrolls up."""
        transcript = self._transcript()
        at_end = transcript.is_vertical_scroll_end
        self._auto_scroll = at_end
        if at_end:
            # Re-engage compositor stickiness when the user returns to the bottom.
            if transcript.is_anchored and transcript._anchor_released:
                transcript._anchor_released = False
        else:
            # Ensure growth / follow cannot fight the user while reading history.
            if transcript.is_anchored and not transcript._anchor_released:
                transcript.release_anchor()
        self._refresh_jump_button()

    def _refresh_jump_button(self) -> None:
        with contextlib.suppress(NoMatches):
            btn = self.query_one("#jump-bottom", Button)
            btn.display = (not self._auto_scroll) and self._transcript().max_scroll_y > 0

    def action_jump_bottom(self) -> None:
        """Scroll to the latest turn and re-enable sticky auto-scroll."""
        self._set_transcript_follow(True)
        self._refresh_jump_button()

    def action_transcript_page_up(self) -> None:
        """Page the transcript up (composer keeps focus)."""
        with contextlib.suppress(NoMatches):
            self._transcript().action_page_up()

    def action_transcript_page_down(self) -> None:
        """Page the transcript down (composer keeps focus)."""
        with contextlib.suppress(NoMatches):
            self._transcript().action_page_down()

    @on(Button.Pressed, "#jump-bottom")
    def on_jump_bottom_pressed(self) -> None:
        self.action_jump_bottom()

    def _count_mounted_turns(self) -> int:
        return self._turn_count

    def _is_counted_turn(self, widget: object) -> bool:
        return isinstance(
            widget,
            (
                UserTurn,
                AssistantTurn,
                ToolCallBlock,
                SystemLine,
                HitlCard,
                GroundingBlock,
                ThinkingTrace,
            ),
        )

    def _turn_digest(self, widget: object) -> str:
        if isinstance(widget, UserTurn):
            preview = widget.body.strip().replace("\n", " ")[:60]
            return f"you: {preview}"
        if isinstance(widget, AssistantTurn):
            preview = widget._raw.strip().replace("\n", " ")[:60]
            return f"assistant: {preview}"
        if isinstance(widget, ThinkingTrace):
            preview = widget._raw.strip().replace("\n", " ")[:60]
            return f"thinking: {preview}"
        if isinstance(widget, ToolCallBlock):
            return f"tool: {widget.display_label}"
        if isinstance(widget, SystemLine):
            return f"system: {widget.body.strip().replace(chr(10), ' ')[:60]}"
        if isinstance(widget, GroundingBlock):
            return "grounding"
        if isinstance(widget, HitlCard):
            return "hitl"
        return "…"

    def _trim_old_turns(self) -> None:
        # Maintain a local counter — Textual remove() is deferred so DOM counts lag.
        while self._turn_count >= _MAX_MOUNTED_TURNS:
            transcript = self._transcript()
            earlier: EarlierTurns | None = None
            victim = None
            for child in transcript.children:
                if isinstance(child, EarlierTurns):
                    earlier = child
                    continue
                if (
                    child is self._assistant
                    or child is self._thinking
                    or child is self._thinking_trace
                    or child is self._hitl_card
                ):
                    continue
                if isinstance(child, ToolCallBlock) and (
                    child in self._open_tools.values() or child in self._anon_tools
                ):
                    continue
                if self._is_counted_turn(child) and not getattr(child, "_trimmed", False):
                    victim = child
                    break
            if victim is None:
                break
            victim._trimmed = True  # type: ignore[attr-defined]
            digest = self._turn_digest(victim)
            victim.remove()
            self._turn_count = max(0, self._turn_count - 1)
            if earlier is None:
                earlier = EarlierTurns()
                transcript.mount(earlier, before=0)
            earlier.absorb(digest)

    def _mark_activity_lead(self, widget: object) -> None:
        """First row of a thought/tool/search stack gets the gap above it."""
        if not isinstance(widget, (ThinkingTrace, ToolCallBlock, GroundingBlock)):
            return
        prev = None
        for child in reversed(self._transcript().children):
            if child is widget or getattr(child, "id", None) == "empty-hint":
                continue
            if isinstance(child, ThinkingTrace) and not child._raw.strip():
                continue
            prev = child
            break
        if not isinstance(prev, (ThinkingTrace, ToolCallBlock, GroundingBlock)):
            widget.add_class("-lead")

    def _mount(self, widget: object) -> None:
        self._hide_empty_hint()
        self._mark_activity_lead(widget)
        if self._is_counted_turn(widget):
            self._trim_old_turns()
            self._turn_count += 1
        follow = self._should_follow()
        self._transcript().mount(widget)  # type: ignore[arg-type]
        if follow:
            self._follow_scroll()
        else:
            self._refresh_jump_button()

    def _show_thinking(self, text: str = "thinking…") -> None:
        if self._thinking is not None and self._thinking.is_attached:
            self._thinking.set_text(text)
            self._follow_scroll()
            return
        line = ThinkingLine(text)
        self._thinking = line
        self._mount(line)

    def _clear_thinking(self) -> None:
        if self._thinking is not None and self._thinking.is_attached:
            self._thinking.remove()
        self._thinking = None

    def _drop_empty_thinking(self) -> None:
        trace = self._thinking_trace
        if trace is None or not trace.is_attached or trace._raw.strip():
            return
        already = bool(getattr(trace, "_trimmed", False))
        trace._trimmed = True  # type: ignore[attr-defined]
        trace.remove()
        self._thinking_trace = None
        if not already:
            self._turn_count = max(0, self._turn_count - 1)

    def _ensure_live_thinking(self) -> None:
        trace = self._thinking_trace
        if trace is not None and trace.is_attached and not trace.has_class("-done"):
            return
        self._clear_thinking()
        block = ThinkingTrace()
        self._thinking_trace = block
        self._mount(block)

    def _finish_thinking_trace(self, *, clear: bool = False) -> None:
        trace = self._thinking_trace
        if trace is not None and trace.is_attached:
            if not trace._raw.strip():
                self._drop_empty_thinking()
            elif not trace.has_class("-done"):
                trace.finish()
        if clear:
            self._thinking_trace = None

    def _seal_thinking_trace(self) -> None:
        """Finish the current thinking block and start fresh on the next delta."""
        self._finish_thinking_trace(clear=True)

    def _mount_user(self, body: str) -> None:
        self._mount(UserTurn(body, show_timestamp=self.show_timestamps))

    def _mount_system(self, body: str, *, error: bool = False) -> None:
        self._mount(SystemLine(body, error=error))

    def _ensure_assistant(self) -> AssistantTurn:
        if self._assistant is None:
            self._clear_thinking()
            block = AssistantTurn(show_timestamp=self.show_timestamps)
            self._assistant = block
            self._mount(block)
        return self._assistant

    def _close_assistant(self) -> None:
        if self._assistant is not None:
            if self._assistant._raw:
                self._last_assistant_text = self._assistant._raw
            self._assistant.finish()
        self._assistant = None

    def _mount_tool(
        self,
        title: str,
        *,
        tool: str = "",
        args: dict[str, object] | None = None,
        call_id: str = "",
    ) -> ToolCallBlock:
        block = ToolCallBlock(title, tool=tool, args=args, call_id=call_id)
        self._mount(block)
        return block

    def _clear_open_tools(self) -> None:
        self._open_tools.clear()
        self._anon_tools.clear()

    def _register_open_tool(self, block: ToolCallBlock) -> None:
        if block.call_id:
            self._open_tools[block.call_id] = block
        else:
            self._anon_tools.append(block)

    def _pop_open_tool(self, call_id: str) -> ToolCallBlock | None:
        if call_id and call_id in self._open_tools:
            return self._open_tools.pop(call_id)
        if self._anon_tools:
            return self._anon_tools.pop(0)
        return None

    def _apply_timestamps(self) -> None:
        for child in self._transcript().children:
            if isinstance(child, UserTurn):
                child.show_timestamp = self.show_timestamps
                child.refresh_label()
            elif isinstance(child, AssistantTurn):
                child.show_timestamp = self.show_timestamps
                child.refresh_label()

    def _clear_hitl_card(self) -> None:
        if self._hitl_card is not None and self._hitl_card.is_attached:
            self._hitl_card.remove()
        self._hitl_card = None

    def _palette(self) -> OptionList:
        return self.query_one("#slash-palette", OptionList)

    def _hide_slash_palette(self) -> None:
        self._palette_mode = None
        with contextlib.suppress(NoMatches):
            palette = self._palette()
            palette.display = False
            palette.clear_options()

    def _server_command_specs(self) -> list[tuple[str, str]]:
        specs: list[tuple[str, str]] = []
        for cmd in self._server_commands:
            name = str(cmd.get("name") or "").strip().lower()
            if not name:
                continue
            desc = str(cmd.get("description") or "").strip() or "Configured command"
            mode = cmd.get("mode")
            if isinstance(mode, str) and mode.strip():
                desc = f"{desc} [{mode.strip()}]"
            specs.append((f"/{name}", desc))
        return specs

    def _update_slash_palette(self, text: str) -> None:
        palette = self._palette()
        if self._hitl_active or not _SLASH_PREFIX_RE.match(text):
            palette.display = False
            palette.clear_options()
            return
        matches = filter_slash_commands(text, extra=self._server_command_specs())
        if not matches:
            palette.display = False
            palette.clear_options()
            return
        palette.set_options([Option(f"{cmd}  {desc}", id=cmd) for cmd, desc in matches])
        palette.highlighted = 0
        palette.display = True

    def slash_submit_text(self, text: str) -> str | None:
        """If the slash palette is open, return the highlighted command."""
        with contextlib.suppress(NoMatches):
            palette = self._palette()
            if not palette.display or palette.option_count == 0:
                return None
            idx = palette.highlighted if palette.highlighted is not None else 0
            option = palette.get_option_at_index(idx)
            if option.id:
                return str(option.id)
        return None

    def complete_slash_from_palette(self) -> str | None:
        return self.slash_submit_text(self.query_one("#prompt", Composer).text)

    @property
    def palette_mode(self) -> str | None:
        return self._palette_mode

    def _update_palette(self, composer: Composer) -> None:
        text = composer.text
        if self._hitl_active:
            self._hide_slash_palette()
            return
        if _SLASH_PREFIX_RE.match(text):
            self._update_slash_palette(text)
            self._palette_mode = "slash" if self._palette().display else None
            return
        row, col = composer.cursor_location
        line = composer.document.get_line(row)
        token = detect_at_token(line, col)
        if token is None:
            self._hide_slash_palette()
            return
        _start, query = token
        if (
            self._file_index_loaded_at is None
            or time.monotonic() - self._file_index_loaded_at > _FILE_INDEX_TTL_SEC
        ):
            self._load_file_index()
        matches = fuzzy_filter_files(self._file_index or [], query)
        palette = self._palette()
        if not matches:
            palette.display = False
            palette.clear_options()
            self._palette_mode = None
            return
        palette.set_options([Option(path, id=path) for path in matches])
        palette.highlighted = 0
        palette.display = True
        self._palette_mode = "file"

    def complete_at_from_palette(self) -> tuple[str, tuple[int, int]] | None:
        """If the @ file palette is open, splice the selected path over the token.

        Returns ``(new_text, cursor_location)`` so the caller never needs to reach
        into app-private state to know where the cursor should land.
        """
        if self._palette_mode != "file":
            return None
        with contextlib.suppress(NoMatches):
            palette = self._palette()
            if not palette.display or palette.option_count == 0:
                return None
            idx = palette.highlighted if palette.highlighted is not None else 0
            option = palette.get_option_at_index(idx)
            if not option.id:
                return None
            composer = self.query_one("#prompt", Composer)
            row, col = composer.cursor_location
            line = composer.document.get_line(row)
            token = detect_at_token(line, col)
            if token is None:
                return None
            start, _query = token
            inserted = f"{option.id} "
            new_line = line[:start] + inserted + line[col:]
            lines = composer.text.split("\n")
            lines[row] = new_line
            return "\n".join(lines), (row, start + len(inserted))
        return None

    @work(thread=True, exclusive=True, group="file-index")
    def _load_file_index(self) -> None:
        files = list_workspace_files(self.agent_root)
        self._file_index = files
        self._file_index_loaded_at = time.monotonic()
        self.call_from_thread(self._refresh_file_palette)

    def _refresh_file_palette(self) -> None:
        """Re-run palette matching once a background file-index load completes.

        Without this, typing ``@`` while the index is still loading leaves the
        picker empty (no matches yet, so the palette hides itself) until the
        user makes another edit. This re-checks the cursor position directly
        rather than trusting ``_palette_mode``, since a still-loading index
        means the palette was never shown as "file" mode in the first place.
        """
        with contextlib.suppress(NoMatches):
            composer = self.query_one("#prompt", Composer)
            row, col = composer.cursor_location
            line = composer.document.get_line(row)
            if detect_at_token(line, col) is not None:
                self._update_palette(composer)

    def slash_palette_move(self, delta: int) -> bool:
        with contextlib.suppress(NoMatches):
            palette = self._palette()
            if not palette.display or palette.option_count == 0:
                return False
            idx = palette.highlighted if palette.highlighted is not None else 0
            idx = max(0, min(palette.option_count - 1, idx + delta))
            palette.highlighted = idx
            return True
        return False

    async def on_mount(self) -> None:
        self.query_one("#prompt", Composer).focus()
        self._hide_slash_palette()
        # Native Textual anchoring keeps the transcript at the bottom as content
        # grows, until the user scrolls away (see _on_transcript_scroll).
        self._set_transcript_follow(True)
        self._connect_session()
        self._load_file_index()

    @on(TextArea.Changed, "#prompt")
    def on_prompt_changed(self, event: TextArea.Changed) -> None:
        if isinstance(event.text_area, Composer) and not event.text_area.in_search:
            self._update_palette(event.text_area)

    @work(exclusive=True, group="session")
    async def _connect_session(self) -> None:
        try:
            await self._controller.connect()
        except RuntimeError as exc:
            self._mount_system(str(exc), error=True)
            self._exit_code = 1
            self.exit(self._exit_code)
            return

    def _on_controller_event(self, event: ChatUiEvent) -> None:
        self.call_later(self._handle_event, event)

    def _handle_event(self, event: ChatUiEvent) -> None:
        handler = _TUI_EVENT_HANDLERS.get(event.kind)
        if handler is not None:
            handler(self, event.payload)

    def _ev_usage_updated(self, p: dict) -> None:
        usage = p.get("usage")
        if isinstance(usage, SessionUsageView):
            self._set_ring(format_context_ring_markup(usage))
            self._update_session_cost_from_view(usage)
            self._refresh_status()
        else:
            view = self._controller.usage.usage
            self._set_ring(format_context_ring_markup(view))
            if view is not None:
                self._update_session_cost_from_view(view)
                self._refresh_status()

    def _ev_session_ready(self, p: dict) -> None:
        sid = str(p.get("session_id") or "") or None
        self._session_id = sid
        self._refresh_topbar()

    def _ev_mode_changed(self, p: dict) -> None:
        raw = p.get("mode")
        self._session_mode = str(raw) if isinstance(raw, str) and raw else None
        self._refresh_status()

    def _ev_commands_updated(self, p: dict) -> None:
        raw = p.get("commands") or []
        self._server_commands = [item for item in raw if isinstance(item, dict)]

    def _ev_connection_state(self, p: dict) -> None:
        state = str(p.get("state") or "")
        if state == "reconnecting":
            attempt = p.get("attempt")
            self._conn_text = (
                f"[yellow]reconnecting…[/] ({attempt})" if attempt else "[yellow]reconnecting…[/]"
            )
        elif state == "connected":
            self._conn_text = ""
        self._refresh_status()

    def _ev_transcript_backfill(self, p: dict) -> None:
        messages = p.get("messages") or []
        if not isinstance(messages, list) or not messages:
            return
        self._hide_empty_hint()
        for item in messages:
            if not isinstance(item, dict):
                continue
            role = str(item.get("role") or "")
            text = str(item.get("text") or "")
            if not text:
                continue
            if role == "user":
                self._mount(UserTurn(text, show_timestamp=self.show_timestamps))
            elif role == "assistant":
                turn = AssistantTurn(show_timestamp=self.show_timestamps)
                self._mount(turn)
                turn.append_delta(text)
                turn.finish()
                self._last_assistant_text = text
        self._follow_scroll()

    def _ev_thinking(self, p: dict) -> None:
        text = str(p.get("text") or "thinking…")
        if text.strip().lower() in {"thinking…", "thinking...", "thinking"}:
            self._ensure_live_thinking()
            return
        self._show_thinking(text)

    def _ev_thinking_clear(self, _p: dict) -> None:
        self._clear_thinking()

    def _ev_turn_started(self, _p: dict) -> None:
        self._turn_active = True
        self._assistant = None
        self._status_note = ""
        self._seal_thinking_trace()
        self._clear_open_tools()
        self._clear_thinking()
        self._ensure_live_thinking()
        self._refresh_status()

    def _ev_assistant_start(self, _p: dict) -> None:
        self._clear_thinking()
        self._drop_empty_thinking()

    def _ev_assistant_delta(self, p: dict) -> None:
        delta = str(p.get("delta", ""))
        if not delta:
            return
        self._ensure_assistant().append_delta(delta)
        self._follow_scroll()

    def _ev_tool_started(self, p: dict) -> None:
        self._close_assistant()
        self._clear_thinking()
        # Next thinking phase (e.g. after tools) should open a new block.
        self._seal_thinking_trace()
        raw_args = p.get("args")
        args = dict(raw_args) if isinstance(raw_args, dict) else {}
        tool = str(p.get("tool") or "tool")
        label = str(p.get("label") or tool)
        call_id = str(p.get("call_id") or "")
        title = tool_collapsed_title(tool, label, args)
        block = self._mount_tool(title, tool=tool, args=args, call_id=call_id)
        self._register_open_tool(block)

    def _ev_tool_finished(self, p: dict) -> None:
        err = p.get("error")
        result = str(p.get("result") or "")
        call_id = str(p.get("call_id") or "")
        block = self._pop_open_tool(call_id)
        if block is None:
            tool = str(p.get("tool") or "tool")
            block = self._mount_tool(
                tool_collapsed_title(tool, tool, {}),
                tool=tool,
                call_id=call_id,
            )
        block.mark_finished(error=err, result=result)
        self._follow_scroll()

    def _ev_summarizing(self, p: dict) -> None:
        tokens = int(p.get("tokens") or 0)
        self._drop_empty_thinking()
        self._clear_thinking()
        self._status_note = f"summarizing context ({tokens:,} tokens)"
        self._refresh_status()

    def _ev_summarized(self, p: dict) -> None:
        turns = int(p.get("turns") or 0)
        noun = "turn" if turns == 1 else "turns"
        self._status_note = f"summarized {turns} {noun}"
        self._refresh_status()

    def _ev_grounding(self, p: dict) -> None:
        self._clear_thinking()
        self._drop_empty_thinking()
        queries = p.get("search_queries") or []
        raw_sources = p.get("sources") or []
        sources = [source for source in raw_sources if isinstance(source, dict)]
        lines: list[str] = []
        shown = 0
        linked = 0
        for source in sources:
            title = str(source.get("title") or "").strip()
            uri = str(source.get("uri") or "").strip()
            if not uri:
                continue
            linked += 1
            if shown >= 5:
                continue
            shown += 1
            label = title or uri
            lines.append(f"- [{label}]({uri})")
        query_text = ", ".join(str(query).strip() for query in queries if str(query).strip())
        if query_text and linked:
            noun = "source" if linked == 1 else "sources"
            hint = f"{query_text} · {linked} {noun}"
        elif query_text:
            hint = query_text
        elif linked:
            noun = "source" if linked == 1 else "sources"
            hint = f"{linked} {noun}"
        else:
            hint = ""
        self._mount(GroundingBlock("\n".join(lines), title=activity_label("Web", hint)))

    def _ev_turn_error(self, p: dict) -> None:
        self._close_assistant()
        self._finish_thinking_trace(clear=True)
        self._clear_thinking()
        self._mount_system(f"Error: {p.get('error')}", error=True)
        self._finish_turn_ui()

    def _ev_turn_complete(self, p: dict) -> None:
        self._close_assistant()
        self._finish_thinking_trace(clear=True)
        self._clear_thinking()
        usage = p.get("usage")
        if isinstance(usage, dict) and self.show_usage:
            self._set_usage_line(usage)
        self._finish_turn_ui()

    def _ev_turn_aborted(self, p: dict) -> None:
        self._close_assistant()
        self._finish_thinking_trace(clear=True)
        self._clear_thinking()
        cancel_ok = p.get("cancel_ok")
        if cancel_ok is True:
            msg = "Turn aborted — cancel sent; server may still finish"
        elif cancel_ok is False:
            msg = "Turn aborted locally (cancel failed)"
        else:
            msg = "Turn aborted — cancel sent; server may still finish"
        self._mount_system(msg)
        self._hitl_active = False
        self._hitl_kind = None
        self._hitl_status_flash = None
        self.query_one("#composer-wrap").remove_class("hitl")
        self._clear_hitl_card()
        self._finish_turn_ui()

    def _ev_hitl_required(self, p: dict) -> None:
        kind = str(p.get("hitl_kind") or "confirm")
        if kind == "confirm" and self.approval_mode in ("auto-approve", "deny-confirms"):
            approved = self.approval_mode == "auto-approve"
            tool_name = str(p.get("tool_name") or "")
            raw_args = p.get("arguments")
            arguments = dict(raw_args) if isinstance(raw_args, dict) else {}
            verb = "auto-approved" if approved else "auto-denied"
            preview = f" {format_args_preview(arguments)}" if arguments else ""
            self._mount_system(f"{verb}: {tool_name}{preview}".rstrip())
            self._controller.provide_hitl_answer(
                HitlAnswer(approved=approved, text="y" if approved else "n")
            )
            return
        self._hitl_active = True
        self._hitl_kind = kind
        self._hitl_status_flash = None
        wrap = self.query_one("#composer-wrap")
        wrap.add_class("hitl")
        self._clear_hitl_card()
        raw_schema = p.get("schema")
        schema = dict(raw_schema) if isinstance(raw_schema, dict) else None
        raw_args = p.get("arguments")
        arguments = dict(raw_args) if isinstance(raw_args, dict) else {}
        timeout_raw = p.get("timeout_sec")
        timeout_sec: float | None
        try:
            timeout_sec = float(timeout_raw) if timeout_raw is not None else None
        except (TypeError, ValueError):
            timeout_sec = None
        card = HitlCard(
            str(p.get("prompt") or "Waiting for input…"),
            hitl_kind=kind,
            tool_name=str(p.get("tool_name") or ""),
            arguments=arguments,
            schema=schema,
            timeout_sec=timeout_sec,
        )
        self._hitl_card = card
        self._mount(card)
        self._hide_slash_palette()
        self._refresh_status()
        self.query_one("#prompt", Composer).focus()

    def _ev_hitl_failed(self, p: dict) -> None:
        self._mount_system(str(p.get("message") or "HITL failed"), error=True)
        self._clear_hitl_ui()

    def _ev_hitl_frontend_unsupported(self, p: dict) -> None:
        self._mount_system(
            f"Frontend tool '{p.get('name')}' requires a UI — not supported here",
            error=True,
        )

    def _ev_session_busy(self, _p: dict) -> None:
        self._mount_system("Session busy — wait for the current turn to finish")
        self._finish_turn_ui()

    def _ev_error(self, p: dict) -> None:
        self._mount_system(str(p.get("message") or "Error"), error=True)

    def _ev_stream_failed(self, p: dict) -> None:
        self._mount_system(str(p.get("message") or "Stream failed"), error=True)
        if p.get("fatal", True):
            self._exit_code = 1
            self.exit(self._exit_code)

    def _ev_stream_ended(self, _p: dict) -> None:
        self._exit_code = 1 if self._controller.stream_error else self._exit_code

    def _ev_thinking_trace(self, _p: dict) -> None:
        # thinking_block_* owns the collapsed row. This legacy event would
        # print the trace inline.
        return

    def _ev_thinking_block_delta(self, p: dict) -> None:
        text = str(p.get("text") or "")
        if not text:
            return
        self._clear_thinking()
        if self._thinking_trace is not None and self._thinking_trace.is_attached:
            # Provider may reopen thinking after text started; append to the same
            # block above the reply instead of mounting a stray card below it.
            if self._thinking_trace.has_class("-done"):
                self._thinking_trace.reopen()
        else:
            block = ThinkingTrace()
            self._thinking_trace = block
            self._mount(block)
        self._thinking_trace.append_delta(text)
        self._follow_scroll()

    def _ev_thinking_block_complete(self, _p: dict) -> None:
        # Keep the pointer so late re-entered deltas can reopen this block.
        self._finish_thinking_trace(clear=False)
        self._follow_scroll()

    def _ev_voice_state(self, p: dict) -> None:
        state = str(p.get("state") or "")
        level = p.get("level_db")
        level_f = float(level) if isinstance(level, (int, float)) else None
        self._voice_level = level_f
        self._voice_text = format_voice_status(state, level_f) if state else ""
        self._refresh_status()

    def _ev_audio_chunk(self, p: dict) -> None:
        level = p.get("level_db")
        if isinstance(level, (int, float)) and self._voice_text:
            state = "listening"
            if "PTT" in self._voice_text:
                state = "ptt_held"
            elif "speaking" in self._voice_text:
                state = "speaking"
            elif "muted" in self._voice_text:
                state = "muted"
            self._voice_text = format_voice_status(state, float(level))
            self._refresh_status()

    def _ev_device_error(self, p: dict) -> None:
        msg = str(p.get("message") or "Audio device error")
        hint = p.get("hint")
        body = msg if not hint else f"{msg}\n{hint}"
        self._mount_system(body, error=True)

    def _ev_user_transcript(self, p: dict) -> None:
        text = str(p.get("text") or "").strip()
        if not text:
            return
        if p.get("is_final", True):
            self._mount_user(text)
            self._clear_thinking()

    def _toggle_tui_ptt(self) -> None:
        if getattr(self._controller, "turn_based", True):
            return
        self._tui_ptt_held = not self._tui_ptt_held
        setter = getattr(self._controller, "set_ptt_held", None)
        if callable(setter):
            setter(self._tui_ptt_held)
        self._refresh_status()

    def _finish_turn_ui(self) -> None:
        self._turn_active = False
        self._assistant = None
        self._status_note = ""
        self._clear_open_tools()
        self._refresh_status()
        self.query_one("#prompt", Composer).focus()
        self.call_later(self._try_drain_pending)

    def _try_drain_pending(self) -> None:
        if self._turn_active or self._hitl_active or not self._pending:
            return
        value = self._pending.pop(0)
        self._refresh_status()
        self._send_user_message(value)

    def _clear_hitl_ui(self) -> None:
        self._hitl_active = False
        self._hitl_kind = None
        self._hitl_status_flash = None
        wrap = self.query_one("#composer-wrap")
        wrap.remove_class("hitl")
        self._clear_hitl_card()
        self._refresh_status()

    def _flash_status(self, message: str) -> None:
        self._hitl_status_flash = message
        self._refresh_status()
        self.set_timer(1.5, self._clear_hitl_status_flash)

    def _flash_hitl_status(self, message: str) -> None:
        self._flash_status(message)

    def _clear_hitl_status_flash(self) -> None:
        self._hitl_status_flash = None
        self._refresh_status()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action in ("hitl_approve", "hitl_deny"):
            return bool(self._hitl_active and self._hitl_kind == "confirm")
        return True

    def action_hitl_approve(self) -> None:
        if self._hitl_active and self._hitl_kind == "confirm":
            self._finish_hitl_answer(HitlAnswer(approved=True, text="y"))

    def action_hitl_deny(self) -> None:
        if self._hitl_active and self._hitl_kind == "confirm":
            self._finish_hitl_answer(HitlAnswer(approved=False, text="n"))

    def _run_local_shell_cmd(self, raw: str, command: str) -> None:
        if not command:
            self._mount_system("Usage: !<command> — runs locally, not sent to the agent")
            return
        if self.approval_mode == "deny-confirms":
            self._mount_system(
                "! shell is disabled in deny-confirms mode — Shift+Tab to switch mode",
                error=True,
            )
            return
        append_history(self.agent_root, raw)
        composer = self.query_one("#prompt", Composer)
        composer.push_history(raw)
        block = self._mount_tool(f"$ {command}", tool="local_shell", args={"command": command})
        self._exec_local_shell(block, command)

    @work(thread=True, group="local-shell")
    def _exec_local_shell(self, block: ToolCallBlock, command: str) -> None:
        output, code = run_local_shell(command, self.agent_root)
        if code is None:
            error: str | None = "timed out"
        elif code != 0:
            error = f"exit {code}"
        else:
            error = None
        result = truncate_output(output)
        self.call_from_thread(block.mark_finished, error=error, result=result)

    def _send_user_message(self, value: str) -> None:
        append_history(self.agent_root, value)
        composer = self.query_one("#prompt", Composer)
        composer.push_history(value)
        self._mount_user(value.strip())
        # Set before scheduling the @work worker so /new|/resume|/model cannot
        # race the gap between dispatch and worker start.
        self._submit_in_flight = True
        self._submit_message(value)

    @on(Composer.Submitted)
    def on_composer_submitted(self, event: Composer.Submitted) -> None:
        value = event.text
        self._hide_slash_palette()
        if self._hitl_active:
            self._resolve_hitl(value)
            return
        if not value.strip():
            return
        if value.lstrip().startswith("!"):
            self._run_local_shell_cmd(value.strip(), value.lstrip()[1:].strip())
            return
        parsed = parse_slash_command(value)
        if parsed is not None:
            self._dispatch_slash(parsed[0], parsed[1])
            return
        if self._turn_active:
            if not getattr(self._controller, "turn_based", True):
                # Realtime barge-in: interrupt then send immediately.
                self._controller.abort_turn()
                self._turn_active = False
                self._close_assistant()
                self._clear_thinking()
            else:
                if len(self._pending) >= _PENDING_LIMIT:
                    self._mount_system(
                        f"Queue full ({_PENDING_LIMIT}) — wait for the current turn",
                        error=True,
                    )
                    return
                self._pending.append(value)
                self._refresh_status()
                return
        if self._controller.reconnecting or not self._controller.stream_alive:
            self._mount_system("Not connected — wait for reconnect", error=True)
            self._refresh_status()
            return
        self._send_user_message(value)

    def _dispatch_slash(self, name: str, arg: str) -> None:
        if name == "bye":
            self._goodbye_and_exit()
            return
        if name == "help":
            self._cmd_help()
            return
        if name == "new":
            self._cmd_new()
            return
        if name == "clear":
            self._cmd_new()
            return
        if name == "resume":
            self._cmd_resume(arg)
            return
        if name == "model":
            self._cmd_model(arg)
            return
        if name == "mode":
            self._cmd_mode(arg)
            return
        if name == "plans":
            self._cmd_plans(arg)
            return
        if name == "status":
            self._cmd_status()
            return
        if name == "config":
            self._cmd_config(arg)
            return
        if name == "usage":
            self._cmd_usage()
            return
        if name == "timestamps":
            self._cmd_timestamps()
            return
        if name == "copy":
            self._cmd_copy()
            return
        if name == "export":
            self._cmd_export()
            return
        if name == "export-trace":
            self._cmd_export_trace()
            return
        server_cmd = next(
            (
                cmd
                for cmd in self._server_commands
                if str(cmd.get("name") or "").strip().lower() == name.lower()
            ),
            None,
        )
        if server_cmd is not None:
            cmd_name = str(server_cmd.get("name") or name).strip().lower()
            if self._session_mutating_blocked():
                self._mount_system(f"Wait for the current turn to finish before /{cmd_name}")
                return
            if self._controller.reconnecting or not self._controller.stream_alive:
                self._mount_system("Not connected — wait for reconnect", error=True)
                self._refresh_status()
                return
            display_text = f"/{cmd_name} {arg}".strip() if arg.strip() else f"/{cmd_name}"
            append_history(self.agent_root, display_text)
            with contextlib.suppress(NoMatches):
                self.query_one("#prompt", Composer).push_history(display_text)
            self._mount_user(display_text)
            self._submit_in_flight = True
            self._run_server_command(cmd_name, arg)
            return
        self._mount_system("Unknown command — try /help", error=True)

    def _cmd_help(self) -> None:
        lines = ["Commands:"]
        for cmd, desc in _SLASH_SPECS:
            lines.append(f"  {cmd}  —  {desc}")
        if self._server_commands:
            lines.append("Configured commands:")
            for cmd, desc in self._server_command_specs():
                lines.append(f"  {cmd}  —  {desc}")
        lines.append(
            "Keys: Enter send · Ctrl+J / Alt+Enter / Shift+Enter newline · "
            "↑ history · Ctrl+R search · Ctrl+U usage · F1 hints · "
            "Esc interrupt/recall (double-tap) · Shift+Tab mode · ? shortcuts"
        )
        lines.append("Type @ to fuzzy-pick a file, or !<command> to run a local shell command.")
        self._mount_system("\n".join(lines))

    def _session_mutating_blocked(self) -> bool:
        """True while a turn is active or a reply submission is still in flight.

        ``_turn_active`` is only set after the reply POST succeeds, so slash
        commands that tear down the session must also gate on in-flight submit.
        """
        return self._turn_active or self._submit_in_flight

    def _cmd_new(self) -> None:
        if self._session_mutating_blocked():
            self._mount_system("Wait for the current turn to finish before /new")
            return
        self._pending.clear()
        self._restart_session()

    def _cmd_resume(self, arg: str) -> None:
        sid = arg.strip()
        if not sid:
            self._mount_system("Usage: /resume <session_id>", error=True)
            return
        if self._session_mutating_blocked():
            self._mount_system("Wait for the current turn to finish before /resume")
            return
        self._pending.clear()
        self._resume_session(sid)

    @work(exclusive=True, group="session")
    async def _restart_session(self) -> None:
        try:
            await self._controller.restart_session()
        except RuntimeError as exc:
            self._mount_system(str(exc), error=True)
            return
        await self._reset_transcript_ui()
        self._mount_system("New session")
        self._refresh_status()
        self.query_one("#prompt", Composer).focus()

    @work(exclusive=True, group="session")
    async def _resume_session(self, session_id: str) -> None:
        try:
            await self._controller.resume_session(session_id)
        except RuntimeError as exc:
            self._mount_system(str(exc), error=True)
            return
        await self._reset_transcript_ui(keep_empty_hint=False)
        self._mount_system(f"Resumed session {session_id[:8]}")
        self._refresh_status()
        self.query_one("#prompt", Composer).focus()

    def _cmd_model(self, arg: str) -> None:
        spec = arg.strip()
        if not spec:
            self._mount_system(
                f"model: {self.provider}/{self.model}\n"
                "Usage: /model <name> | <provider>/<name> — starts a NEW session "
                "(context is cleared)"
            )
            return
        if self._session_mutating_blocked():
            self._mount_system("Wait for the current turn to finish before /model")
            return
        if "/" in spec:
            provider, _, name = spec.partition("/")
        else:
            provider, name = self.provider, spec
        provider = provider.strip()
        name = name.strip()
        if not name:
            self._mount_system("Usage: /model <name> | <provider>/<name>", error=True)
            return
        self._pending.clear()
        self._change_model(provider, name)

    @work(exclusive=True, group="session")
    async def _change_model(self, provider: str, name: str) -> None:
        controller = self._controller
        prev_provider = getattr(controller, "model_provider", None)
        prev_name = getattr(controller, "model_name", None)
        if hasattr(controller, "model_provider"):
            setattr(controller, "model_provider", provider)
        if hasattr(controller, "model_name"):
            setattr(controller, "model_name", name)
        try:
            await controller.restart_session()
        except RuntimeError as exc:
            if hasattr(controller, "model_provider"):
                setattr(controller, "model_provider", prev_provider)
            if hasattr(controller, "model_name"):
                setattr(controller, "model_name", prev_name)
            with contextlib.suppress(RuntimeError):
                await controller.restart_session()
            self._mount_system(f"Model switch failed: {exc}", error=True)
            return
        self.provider = provider
        self.model = name
        self._refresh_topbar()
        await self._reset_transcript_ui()
        self._mount_system(
            f"Model set to {provider}/{name} — new session started (context cleared)"
        )
        self._refresh_status()
        self.query_one("#prompt", Composer).focus()

    def _cmd_mode(self, arg: str) -> None:
        spec = arg.strip()
        if not spec:
            self._show_modes()
            return
        if self._session_mutating_blocked():
            self._mount_system("Wait for the current turn to finish before /mode")
            return
        self._switch_mode(spec)

    @work(exclusive=True, group="session")
    async def _show_modes(self) -> None:
        get_mode = getattr(self._controller, "get_mode", None)
        if get_mode is None:
            self._mount_system("Session modes are not supported by this controller")
            return
        try:
            data = await get_mode()
        except RuntimeError as exc:
            self._mount_system(f"Could not read modes: {exc}", error=True)
            return
        active = data.get("mode")
        available = data.get("available_modes") or []
        if not available:
            self._mount_system("No session modes configured in monkeybot.yaml")
            return
        lines = [f"Active mode: {active or '(none)'}", "Available modes:"]
        for item in available:
            if not isinstance(item, dict):
                continue
            mname = str(item.get("name") or "")
            desc = str(item.get("description") or "").strip()
            marker = "*" if mname == active else " "
            lines.append(f"  {marker} {mname}" + (f" — {desc}" if desc else ""))
        self._mount_system("\n".join(lines))

    @work(exclusive=True, group="session")
    async def _switch_mode(self, mode: str) -> None:
        set_mode = getattr(self._controller, "set_mode", None)
        if set_mode is None:
            self._mount_system("Session modes are not supported by this controller")
            return
        try:
            data = await set_mode(mode)
        except RuntimeError as exc:
            self._mount_system(f"Mode switch failed: {exc}", error=True)
            return
        new_mode = data.get("mode") or mode
        self._session_mode = str(new_mode)
        self._refresh_status()
        self._mount_system(f"Switched mode to {new_mode}")
        self.query_one("#prompt", Composer).focus()

    def _cmd_plans(self, arg: str) -> None:
        spec = arg.strip()
        if not spec:
            self._show_plans()
            return
        if spec.lower() in {"clear", "none"}:
            self._select_plan(None)
            return
        self._select_plan(spec)

    @work(exclusive=True, group="session")
    async def _show_plans(self) -> None:
        list_plans = getattr(self._controller, "list_plans", None)
        if list_plans is None:
            self._mount_system("Workspace plans are not supported by this controller")
            return
        try:
            data = await list_plans()
        except RuntimeError as exc:
            self._mount_system(f"Could not read plans: {exc}", error=True)
            return
        if not data.get("enabled", True):
            self._mount_system("Workspace plans are disabled in monkeybot.yaml")
            return
        active = data.get("active_plan_path")
        plans = data.get("plans") or []
        plans_dir = str(data.get("plans_dir") or ".monkeybot/plans")
        if not plans:
            self._mount_system(f"No markdown plans found under {plans_dir}")
            return
        lines = [f"Active plan: {active or '(none)'}", "Workspace plans:"]
        for item in plans:
            if not isinstance(item, dict):
                continue
            path = str(item.get("path") or "")
            title = str(item.get("title") or "").strip()
            done = int(item.get("completed_items") or 0)
            total = int(item.get("total_items") or 0)
            marker = "*" if path == active else " "
            title_suffix = f" — {title}" if title else ""
            lines.append(f"  {marker} {path} ({done}/{total}){title_suffix}")
        self._mount_system("\n".join(lines))

    @work(exclusive=True, group="session")
    async def _select_plan(self, path: str | None) -> None:
        set_active_plan = getattr(self._controller, "set_active_plan", None)
        if set_active_plan is None:
            self._mount_system("Workspace plans are not supported by this controller")
            return
        try:
            data = await set_active_plan(path)
        except RuntimeError as exc:
            self._mount_system(f"Plan update failed: {exc}", error=True)
            return
        active = data.get("active_plan_path")
        if active:
            self._mount_system(f"Active plan set to {active}")
        else:
            self._mount_system("Cleared active plan selection")
        with contextlib.suppress(NoMatches):
            self.query_one("#prompt", Composer).focus()

    def _cmd_status(self) -> None:
        usage = self._controller.usage.usage
        lines = [
            "Status:",
            f"  session   {self._session_id or '(none)'}",
            f"  model     {self.provider}/{self.model}",
            f"  gateway   {gateway_host_label(self.base)}"
            f" ({'spawned' if self.spawned_gateway else 'attached'})",
            f"  agent     {self.agent_root}",
            f"  mode      {self.approval_mode}",
        ]
        if self._session_mode:
            lines.append(f"  session_mode {self._session_mode}")
        if self._controller.reconnecting:
            conn = "reconnecting"
        elif not self._controller.stream_alive:
            conn = "disconnected"
        else:
            conn = "connected"
        lines.append(f"  connection {conn}")
        if self._pending:
            lines.append(f"  queued    {len(self._pending)} waiting")
        if usage is not None:
            lines.append(
                f"  usage     in={usage.input_tokens} out={usage.output_tokens} "
                f"${usage.cost_usd:.4f}"
            )
        self._mount_system("\n".join(lines))

    def _resolved_config_path(self) -> Path:
        if self.config_path is not None:
            return self.config_path
        return self.agent_root / "monkeybot_config" / "monkeybot.yaml"

    def _cmd_config(self, arg: str) -> None:
        path = self._resolved_config_path()
        if arg.strip().lower() == "edit":
            editor = os.environ.get("EDITOR")
            if not editor:
                self._mount_system("Set $EDITOR to use /config edit", error=True)
                return
            try:
                with self.suspend():
                    subprocess.call([*shlex.split(editor), str(path)])
            except (OSError, ValueError) as exc:
                self._mount_system(f"Could not launch $EDITOR ({editor}): {exc}", error=True)
                return
            self._mount_system(
                "Config edited — restart the gateway (a fresh `monkeybot chat`) to apply changes"
            )
            return
        try:
            _resolved_path, doc = load_config_doc(path if path.is_file() else None)
        except Exception as exc:  # noqa: BLE001 - surface any YAML/parse error to the user
            self._mount_system(f"Could not read config: {exc}", error=True)
            return

        def _section(key: str) -> dict[str, object]:
            value = doc.get(key)
            return value if isinstance(value, dict) else {}

        model = _section("model")
        runtime = _section("runtime")
        sandbox = _section("sandbox")
        lines = [
            f"Config: {path}",
            f"  model.provider   {model.get('provider', '(unset)')}",
            f"  model.name       {model.get('name', '(unset)')}",
            f"  runtime.port     {runtime.get('port', '(unset)')}",
            f"  sandbox.enabled  {sandbox.get('enabled', False)}",
            "Config changes apply only after restarting the gateway.",
        ]
        self._mount_system("\n".join(lines))

    async def _reset_transcript_ui(self, *, keep_empty_hint: bool = True) -> None:
        transcript = self._transcript()
        await transcript.remove_children()
        self._assistant = None
        self._thinking = None
        self._thinking_trace = None
        self._hitl_card = None
        self._clear_open_tools()
        self._last_assistant_text = ""
        self._usage_text = ""
        self._session_cost_text = ""
        self._ring_text = "[dim]○ 0%[/]"
        self._turn_count = 0
        if keep_empty_hint:
            transcript.mount(self._make_empty_hint())

    def _cmd_usage(self) -> None:
        self.show_usage = not self.show_usage
        self._controller.show_usage = self.show_usage
        if self.show_usage:
            self._mount_system("Usage display on")
            self._refresh_usage()
        else:
            self._usage_text = ""
            self._mount_system("Usage display off")
            self._refresh_status()

    def _cmd_timestamps(self) -> None:
        self.show_timestamps = not self.show_timestamps
        self._apply_timestamps()
        state = "on" if self.show_timestamps else "off"
        self._mount_system(f"Timestamps {state}")

    @work
    async def _refresh_usage(self) -> None:
        await self._controller.refresh_usage()

    def _cmd_copy(self) -> None:
        text = self._last_assistant_text
        if not text.strip():
            self._mount_system("Nothing to copy — no assistant reply yet")
            return
        if write_osc52_clipboard(self, text):
            self._mount_system("Copied last assistant reply")
        else:
            self._mount_system("Clipboard write failed (OSC 52 unavailable)", error=True)

    def _cmd_export(self) -> None:
        try:
            path = self._write_transcript_export()
        except OSError as exc:
            self._mount_system(f"Export failed: {exc}", error=True)
            return
        self._mount_system(f"Exported transcript to {path}")

    def _write_transcript_export(self) -> Path:
        lines: list[str] = ["# monkeybot chat export", ""]
        for child in self._transcript().children:
            if isinstance(child, EarlierTurns):
                lines.extend(
                    [
                        f"## Earlier ({child.omitted} turns)",
                        "",
                        *child.digest_lines,
                        "",
                    ]
                )
            elif isinstance(child, UserTurn):
                lines.extend(["## You", "", child.body, ""])
            elif isinstance(child, AssistantTurn):
                lines.extend(["## Assistant", "", child._raw, ""])
            elif isinstance(child, ThinkingTrace):
                lines.extend(["## Thinking", "", child._raw, ""])
            elif isinstance(child, SystemLine):
                lines.extend([f"*{child.body}*", ""])
            elif isinstance(child, GroundingBlock):
                lines.extend([child.markdown, ""])
            elif isinstance(child, ToolCallBlock):
                lines.extend([f"### Tool: {child.display_label}", ""])
            elif isinstance(child, HitlCard):
                lines.extend([f"*HITL: {child.prompt}*", ""])
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = self.agent_root / "data" / f"chat_export_{ts}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
        return path

    def _cmd_export_trace(self) -> None:
        if not self._session_id:
            self._mount_system("No active session to export a trace for", error=True)
            return
        config_path = self.config_path or resolve_config(None, cwd=self.agent_root)
        workspace_root = resolve_workspace_root(agent_root=self.agent_root, config_path=config_path)
        session_dir = resolve_session_artifact_dir(workspace_root, self._session_id)
        src = session_dir / "transcript.ndjson"
        if not src.is_file():
            self._mount_system(
                "No trace file found — set runtime.transcript_enabled: true in monkeybot.yaml "
                "and restart the gateway",
                error=True,
            )
            return
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        dest = self.agent_root / "data" / f"trace_export_{ts}"
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(session_dir, dest)
        except OSError as exc:
            self._mount_system(f"Trace export failed: {exc}", error=True)
            return
        self._mount_system(f"Exported trace to {dest}")

    def _finish_hitl_answer(self, answer: HitlAnswer) -> None:
        self._clear_hitl_ui()
        with contextlib.suppress(NoMatches):
            composer = self.query_one("#prompt", Composer)
            composer.clear()
            composer._sync_height()
        self._controller.provide_hitl_answer(answer)

    def _resolve_hitl(self, value: str) -> None:
        text = value.strip()
        lower = text.lower()
        kind = self._hitl_kind or "confirm"
        if kind == "confirm":
            if not text:
                self._flash_hitl_status("press y or n")
                return
            if lower in ("y", "yes"):
                self._finish_hitl_answer(HitlAnswer(approved=True, text=text))
            elif lower in ("n", "no"):
                self._finish_hitl_answer(HitlAnswer(approved=False, text=text))
            else:
                self._finish_hitl_answer(HitlAnswer(approved=False, text=text))
            return
        if not text:
            return
        self._finish_hitl_answer(HitlAnswer(text=text))

    def _resolve_hitl_timeout(self) -> None:
        if not self._hitl_active:
            return
        self._clear_hitl_ui()
        self._mount_system("confirmation timed out")
        self._controller.provide_hitl_answer(HitlAnswer(cancelled=True))

    @work(exclusive=True, group="submit")
    async def _submit_message(self, message: str) -> None:
        self._submit_in_flight = True
        try:
            await self._controller.submit(message)
            if not self._controller.stream_alive:
                self._exit_code = 1
                self.exit(self._exit_code)
        finally:
            self._submit_in_flight = False

    @work(exclusive=True, group="submit")
    async def _run_server_command(self, name: str, arg: str) -> None:
        self._submit_in_flight = True
        try:
            run_command_slash = getattr(self._controller, "run_command_slash", None)
            if run_command_slash is None:
                self._mount_system(
                    f"Command /{name} is not supported by this controller", error=True
                )
                return
            await run_command_slash(name, arg)
            if not self._controller.stream_alive:
                self._exit_code = 1
                self.exit(self._exit_code)
        finally:
            self._submit_in_flight = False

    def action_show_shortcuts(self) -> None:
        self.push_screen(ShortcutsScreen())

    def action_cycle_approval_mode(self) -> None:
        self.approval_mode = cycle_approval_mode(self.approval_mode)
        explanation = _APPROVAL_MODE_EXPLANATIONS.get(self.approval_mode)
        self._mount_system(explanation or "mode: normal — tool confirmations ask as usual")
        self._refresh_status()

    def action_toggle_hints(self) -> None:
        self.show_hints = not self.show_hints

    def action_toggle_usage(self) -> None:
        self._cmd_usage()

    def action_toggle_ptt(self) -> None:
        """Space toggles in-TUI PTT when composer is empty (realtime / SSH)."""
        with contextlib.suppress(NoMatches):
            composer = self.query_one("#prompt", Composer)
            if composer.text.strip() or getattr(self._controller, "turn_based", True):
                # Don't steal Space from normal typing / turn-based chat.
                composer.insert(" ")
                return
        self._toggle_tui_ptt()

    def action_esc_key(self) -> None:
        if len(self.screen_stack) > 1:
            self.pop_screen()
            return
        composer = self.query_one("#prompt", Composer)
        if composer.in_search:
            composer.action_cancel_search()
            return
        with contextlib.suppress(NoMatches):
            palette = self._palette()
            if palette.display:
                self._hide_slash_palette()
                return
        if self._hitl_active:
            self._finish_hitl_answer(HitlAnswer(cancelled=True))
            return
        if self._turn_active:
            self._controller.abort_turn()
            return
        now = time.monotonic()
        if self._last_esc is not None and now - self._last_esc <= _ESC_RECALL_WINDOW:
            self._last_esc = None
            composer.recall_last()
            return
        self._last_esc = now
        self._flash_status("Esc again to edit previous message")

    def action_ctrl_c(self) -> None:
        composer = self.query_one("#prompt", Composer)
        if composer.in_search:
            composer.action_cancel_search()
            return
        if self._hitl_active:
            self._finish_hitl_answer(HitlAnswer(cancelled=True))
            return
        if self._turn_active:
            self._controller.abort_turn()
            return
        if composer.text.strip():
            composer.clear()
            composer._sync_height()
            self._hide_slash_palette()
            return
        self._goodbye_and_exit()

    def _goodbye_and_exit(self) -> None:
        msg = "Goodbye — shutting down gateway…" if self.spawned_gateway else "Goodbye."
        self._mount_system(msg)
        if self._session_id:
            self._mount_system("To continue this conversation, run: monkeybot chat --continue")
        self._close_session_and_exit()

    @work(exclusive=True)
    async def _close_session_and_exit(self) -> None:
        # Must not be named `_shutdown` — that shadows Textual.App._shutdown.
        await self._controller.close()
        report_dir = getattr(self._controller, "transcript_dir", None)
        if isinstance(report_dir, str) and report_dir:
            self._mount_system(f"Transcript → {report_dir}")
            print(f"Transcript → {report_dir}", flush=True)
        self._exit_code = 1 if self._controller.stream_error else self._exit_code
        self.exit(self._exit_code)

    async def on_unmount(self) -> None:
        try:
            await self._controller.close()
        except Exception:
            logger.debug("controller close failed during unmount", exc_info=True)


_TUI_EVENT_HANDLERS = {
    "usage_updated": ChatApp._ev_usage_updated,
    "session_ready": ChatApp._ev_session_ready,
    "connection_state": ChatApp._ev_connection_state,
    "transcript_backfill": ChatApp._ev_transcript_backfill,
    "thinking": ChatApp._ev_thinking,
    "thinking_clear": ChatApp._ev_thinking_clear,
    "turn_started": ChatApp._ev_turn_started,
    "assistant_start": ChatApp._ev_assistant_start,
    "assistant_delta": ChatApp._ev_assistant_delta,
    "tool_started": ChatApp._ev_tool_started,
    "tool_finished": ChatApp._ev_tool_finished,
    "summarizing": ChatApp._ev_summarizing,
    "summarized": ChatApp._ev_summarized,
    "grounding": ChatApp._ev_grounding,
    "turn_error": ChatApp._ev_turn_error,
    "turn_complete": ChatApp._ev_turn_complete,
    "turn_aborted": ChatApp._ev_turn_aborted,
    "hitl_required": ChatApp._ev_hitl_required,
    "hitl_failed": ChatApp._ev_hitl_failed,
    "hitl_frontend_unsupported": ChatApp._ev_hitl_frontend_unsupported,
    "session_busy": ChatApp._ev_session_busy,
    "error": ChatApp._ev_error,
    "stream_failed": ChatApp._ev_stream_failed,
    "stream_ended": ChatApp._ev_stream_ended,
    "mode_changed": ChatApp._ev_mode_changed,
    "commands_updated": ChatApp._ev_commands_updated,
    "thinking_trace": ChatApp._ev_thinking_trace,
    "thinking_block_delta": ChatApp._ev_thinking_block_delta,
    "thinking_block_complete": ChatApp._ev_thinking_block_complete,
    "voice_state": ChatApp._ev_voice_state,
    "audio_chunk": ChatApp._ev_audio_chunk,
    "device_error": ChatApp._ev_device_error,
    "user_transcript": ChatApp._ev_user_transcript,
}


def run_chat_tui(
    *,
    base: str,
    agent_root: Path,
    provider: str,
    model: str,
    spawned_gateway: bool,
    model_provider: str | None = None,
    model_name: str | None = None,
    show_thinking: bool = False,
    verbose: bool = False,
    show_usage: bool = False,
    resume_session_id: str | None = None,
    animations_enabled: bool = True,
    theme_choice: str = "auto",
    controller: SessionController | None = None,
    config_path: Path | None = None,
) -> int:
    app = ChatApp(
        base=base,
        agent_root=agent_root,
        provider=provider,
        model=model,
        spawned_gateway=spawned_gateway,
        model_provider=model_provider,
        model_name=model_name,
        show_thinking=show_thinking,
        verbose=verbose,
        show_usage=show_usage,
        resume_session_id=resume_session_id,
        animations_enabled=animations_enabled,
        theme_choice=theme_choice,
        controller=controller,
        config_path=config_path,
    )
    result = app.run()
    return int(result) if isinstance(result, int) else 0

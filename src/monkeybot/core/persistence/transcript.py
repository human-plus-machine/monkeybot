from __future__ import annotations

import asyncio
import dataclasses
import difflib
import hashlib
import json
import logging
import time
from pathlib import Path
from typing import Any

from monkeybot.core.logging_utils import kv
from monkeybot.core.path_safety import (
    is_legacy_path_component_safe,
    path_contained_under,
    sanitize_path_component,
)
from monkeybot.core.prompts.headings import is_system_context_update
from monkeybot.core.runtime.events import (
    AgentEvent,
    AssistantTextEnded,
    SystemContextUpdated,
    ThinkingBlockComplete,
    ToolCallResult,
    ToolCallStarted,
    event_to_json,
    is_durable_event,
)

logger = logging.getLogger(__name__)

_TRANSCRIPT_REL_DIR = Path(".monkeybot") / "transcripts"
TRANSCRIPT_FILENAME = "transcript.ndjson"
SUBAGENTS_DIRNAME = "subagents"
_TRANSCRIPT_EXTRA_KINDS: frozenset[str] = frozenset(
    {"SystemPromptSnapshot", "ContextUsage", "HarnessIntervention"}
)
_HASH_TEXT_FIELDS: dict[str, str] = {
    "SystemPromptSnapshot": "text",
    "SystemContextUpdated": "text",
}
_MSG_STUB_MIN_CHARS = 200
_DIFF_MAX_RATIO = 0.5
_DIFF_CONTEXT_LINES = 1
_STUB_FORMAT: dict[str, str] = {
    "doc": "Repeated bytes are written once and referenced by seq. Look up the cited record.",
    "text_seq": "text is the `text` of that record",
    "context_tail_seq": (
        "context_tail is the `text` of that record, or its `context_tail` when "
        "that record is a ProviderRequest"
    ),
    "result_seq": "result is the `result` of that ToolCallResult",
    "schema_seq": "full tool schema is the `tools` of that ProviderRequest",
    "content_seq": (
        "content is messages[content_index].content of that record; that body may "
        "itself contain result_seq/text_seq (resolve those next — content_seq does not chain)"
    ),
    "base_seq": "apply this record's `diff` to that record's `text`; diffs never chain",
    "diff": "unified diff, no ---/+++ header, lines split on \\n (not splitlines)",
    "changed": "false: same as base_seq. true: see `diff`. absent with `text`: full body",
}
_MANIFEST_FINGERPRINT_KEYS: tuple[str, ...] = (
    "harness_version",
    "model",
    "provider",
    "workspace_root",
    "agent_md",
    "context_window_tokens",
    "memory_on",
    "memory_storage_uri",
    "sandbox_enabled",
    "computer_tools",
    "mcp_catalog",
)


def now_iso() -> str:
    return (
        time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())
        + f".{int(time.time() * 1000) % 1000:03d}Z"
    )


def _utc_compact_from_iso(started_at: str) -> str:
    bare = started_at.rstrip("Z")
    date_part, _, time_part = bare.partition("T")
    hhmmss = time_part.split(".", 1)[0] if time_part else "000000"
    return f"{date_part.replace('-', '')}T{hhmmss.replace(':', '')}Z"


def _find_existing_session_dir(transcripts_root: Path, session_id: str) -> Path | None:
    if not transcripts_root.is_dir():
        return None
    safe_id = sanitize_path_component(session_id)
    suffixes = [f"_{safe_id}"]
    if safe_id != session_id and is_legacy_path_component_safe(session_id):
        suffixes.append(f"_{session_id}")
    matches = sorted(
        (
            p
            for p in transcripts_root.iterdir()
            if p.is_dir() and any(p.name.endswith(sfx) for sfx in suffixes)
        ),
        key=lambda p: p.name,
        reverse=True,
    )
    root = transcripts_root.resolve()
    for match in matches:
        if path_contained_under(root, match) is not None:
            return match
    return None


def subagent_transcript_dir(parent_session_dir: Path, child_thread_id: str) -> Path:
    return parent_session_dir / SUBAGENTS_DIRNAME / sanitize_path_component(child_thread_id)


def child_transcript_dir(
    workspace_root: Path, parent_session_id: str, child_thread_id: str
) -> Path:
    parent = resolve_session_artifact_dir(workspace_root, parent_session_id)
    return subagent_transcript_dir(parent, child_thread_id)


def resolve_session_artifact_dir(
    workspace_root: Path,
    session_id: str,
    *,
    started_at: str | None = None,
) -> Path:
    safe_id = sanitize_path_component(session_id)
    transcripts_root = workspace_root.resolve() / _TRANSCRIPT_REL_DIR
    existing = _find_existing_session_dir(transcripts_root, session_id)
    if existing is not None:
        return existing
    folder = f"{_utc_compact_from_iso(started_at or now_iso())}_{safe_id}"
    return transcripts_root / folder


def _json_hash(value: Any) -> str:
    blob = json.dumps(value, sort_keys=True, ensure_ascii=False, default=str, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _json_chars(value: Any) -> int:
    try:
        return len(json.dumps(value, ensure_ascii=False, default=str))
    except (TypeError, ValueError):
        return len(str(value))


def _text_diff(base: str, text: str) -> list[str] | None:
    hunks = list(
        difflib.unified_diff(
            base.split("\n"),
            text.split("\n"),
            lineterm="",
            n=_DIFF_CONTEXT_LINES,
        )
    )
    body = hunks[2:]
    if not body:
        return None
    if sum(len(line) + 1 for line in body) >= len(text) * _DIFF_MAX_RATIO:
        return None
    return body


@dataclasses.dataclass
class _TextAnchor:
    hash: str
    text: str
    seq: int | None


def _manifest_fingerprint(fields: dict[str, Any]) -> str:
    sliced = {k: fields.get(k) for k in _MANIFEST_FINGERPRINT_KEYS}
    return _json_hash(sliced)


def runtime_manifest_fields(
    *,
    model: str,
    provider: str,
    workspace_root: str,
    agent_md: str,
    context_window_tokens: int | None = None,
    memory_on: bool | None = None,
    memory_storage_uri: str | None = None,
    mcp_catalog: list[str] | None = None,
) -> dict[str, Any]:
    from monkeybot import __version__ as monkeybot_version
    from monkeybot.computer import should_enable_computer_tools
    from monkeybot.core.config.snapshot import current_env
    from monkeybot.core.tools.sandbox_executor import SandboxConfig

    uri = memory_storage_uri
    if uri is None:
        uri = current_env("MEMORY_STORAGE_URI", "") or None
    on = memory_on
    if on is None:
        on = bool(uri)
    window = context_window_tokens
    if window is None:
        raw = current_env("MODEL_CONTEXT_WINDOW", "").strip()
        window = int(raw) if raw.isdigit() else None
    fields: dict[str, Any] = {
        "harness_version": monkeybot_version,
        "model": model,
        "provider": provider,
        "workspace_root": workspace_root,
        "agent_md": agent_md,
        "memory_on": on,
        "sandbox_enabled": SandboxConfig.from_env().enabled,
        "computer_tools": should_enable_computer_tools(),
    }
    if window is not None:
        fields["context_window_tokens"] = window
    if uri:
        fields["memory_storage_uri"] = uri
    if mcp_catalog is not None:
        fields["mcp_catalog"] = list(mcp_catalog)
    return fields


class _ScanState:
    def __init__(self) -> None:
        self.max_seq = 0
        self.last_manifest: dict[str, Any] | None = None
        self.last_schema_hash: str | None = None
        self.last_schema_seq: int | None = None
        self.result_seq_by_call_id: dict[str, int] = {}
        self.anchor_by_kind: dict[str, _TextAnchor] = {}
        self.msg_ref_by_hash: dict[str, tuple[int, int]] = {}


def _index_scanned_messages(state: _ScanState, messages: Any, seq: int) -> None:
    if not isinstance(messages, list):
        return
    for index, msg in enumerate(messages):
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if content is None:
            continue
        state.msg_ref_by_hash[_json_hash(content)] = (seq, index)


def _index_schema(state: _ScanState, tools: Any, seq: int | None) -> None:
    if isinstance(tools, list):
        state.last_schema_hash = _json_hash(tools)
        state.last_schema_seq = seq
        return
    if not isinstance(tools, dict):
        return
    h = tools.get("schema_hash")
    s = tools.get("schema_seq")
    if isinstance(h, str):
        state.last_schema_hash = h
    if isinstance(s, int):
        state.last_schema_seq = s


def _index_hashed_text(state: _ScanState, obj: dict[str, Any], seq: int | None) -> None:
    field = _HASH_TEXT_FIELDS.get(str(obj.get("type") or ""))
    if not field:
        return
    text = obj.get(field)
    if not isinstance(text, str) or not text:
        return
    digest = obj.get("hash")
    state.anchor_by_kind[str(obj.get("type"))] = _TextAnchor(
        hash=digest if isinstance(digest, str) and digest else _json_hash(text),
        text=text,
        seq=seq,
    )


def _index_record(state: _ScanState, obj: dict[str, Any]) -> None:
    seq = obj.get("seq")
    seq_n = seq if isinstance(seq, int) else None
    if seq_n is not None and seq_n > state.max_seq:
        state.max_seq = seq_n
    rtype = obj.get("type")
    if rtype == "SessionManifest":
        state.last_manifest = obj
        return
    if rtype == "ProviderRequest":
        _index_schema(state, obj.get("tools"), seq_n)
        if seq_n is not None:
            _index_scanned_messages(state, obj.get("messages"), seq_n)
    elif rtype == "ToolCallResult":
        cid = obj.get("call_id")
        if isinstance(cid, str) and cid and seq_n is not None:
            state.result_seq_by_call_id[cid] = seq_n
    _index_hashed_text(state, obj, seq_n)


def _scan_transcript(path: Path) -> _ScanState:
    state = _ScanState()
    if not path.is_file():
        return state
    try:
        with path.open("r", encoding="utf-8") as fh:
            for line_no, line in enumerate(fh, start=1):
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    logger.debug("skipping corrupt NDJSON line %s", kv(line=line_no, path=path))
                    continue
                if isinstance(obj, dict):
                    _index_record(state, obj)
    except OSError:
        logger.warning("transcript resume scan failed %s", kv(path=path), exc_info=True)
    return state


def _task_result_metadata(event: ToolCallResult) -> dict[str, Any]:
    if event.tool != "task":
        return {}
    raw = event.result or event.error
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        payload = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(payload, dict):
        return {}
    details = payload.get("details")
    if "child_thread_id" not in payload and isinstance(details, dict):
        payload = details
    child = payload.get("child_thread_id")
    if not isinstance(child, str) or not child:
        return {}
    meta: dict[str, Any] = {"child_thread_id": child}
    sub_type = payload.get("subagent_type")
    if isinstance(sub_type, str) and sub_type:
        meta["subagent_type"] = sub_type
    return meta


def _debug_fields(event: AgentEvent) -> dict[str, Any]:
    extra: dict[str, Any] = {}
    if isinstance(event, ToolCallStarted):
        if event.inspector_decision:
            extra["inspector_decision"] = event.inspector_decision
        if event.resource:
            extra["resource"] = event.resource
        if event.resolved_path:
            extra["resolved_path"] = event.resolved_path
    elif isinstance(event, ToolCallResult):
        if event.error_kind:
            extra["error_kind"] = event.error_kind
        if event.duration_ms is not None:
            extra["duration_ms"] = event.duration_ms
        extra.update(_task_result_metadata(event))
    elif isinstance(event, SystemContextUpdated) and event.text:
        extra["text"] = event.text
    return extra


def _lift_context_tail(messages: list[dict[str, object]]) -> tuple[list[dict[str, object]], str]:
    if not messages:
        return messages, ""
    last = messages[-1]
    content = last.get("content")
    if isinstance(content, str):
        if is_system_context_update(content):
            return messages[:-1], content
        return messages, ""
    if not isinstance(content, list):
        return messages, ""
    kept: list[object] = []
    tails: list[str] = []
    for block in content:
        text = block.get("text") if isinstance(block, dict) else None
        if isinstance(text, str) and is_system_context_update(text):
            tails.append(text)
            continue
        kept.append(block)
    if not tails:
        return messages, ""
    if not kept:
        return messages[:-1], "\n\n".join(tails)
    return [*messages[:-1], {**last, "content": kept}], "\n\n".join(tails)


class TranscriptWriter:
    def __init__(
        self,
        session_id: str,
        *,
        workspace_root: Path,
        provider_records: bool = True,
        session_dir: Path | None = None,
    ) -> None:
        self._session_id = session_id
        self._started_at = now_iso()
        if session_dir is not None:
            self._session_dir = session_dir
        else:
            self._session_dir = resolve_session_artifact_dir(
                workspace_root, session_id, started_at=self._started_at
            )
        self._path = self._session_dir / TRANSCRIPT_FILENAME
        self._lock = asyncio.Lock()
        self._provider_records = provider_records
        scanned = _scan_transcript(self._path) if self._path.is_file() else _ScanState()
        self._seq = scanned.max_seq
        self._last_manifest = scanned.last_manifest
        self._manifest_written = scanned.last_manifest is not None
        self._last_schema_hash = scanned.last_schema_hash
        self._last_schema_seq = scanned.last_schema_seq
        self._result_seq_by_call_id = dict(scanned.result_seq_by_call_id)
        self._anchor_by_kind = dict(scanned.anchor_by_kind)
        self._last_text_by_kind: dict[str, tuple[str, int]] = {
            kind: (anchor.text, anchor.seq)
            for kind, anchor in scanned.anchor_by_kind.items()
            if anchor.seq is not None
        }
        self._msg_ref_by_hash = dict(scanned.msg_ref_by_hash)

    @property
    def path(self) -> Path:
        return self._path

    @property
    def session_dir(self) -> Path:
        return self._session_dir

    async def ensure_manifest(self, **manifest_fields: Any) -> None:
        record = {
            "type": "SessionManifest",
            "session_id": self._session_id,
            "started_at": self._started_at,
            **manifest_fields,
            "format": _STUB_FORMAT,
        }
        new_fp = _manifest_fingerprint(record)
        async with self._lock:
            if (
                self._manifest_written
                and self._last_manifest is not None
                and _manifest_fingerprint(self._last_manifest) == new_fp
            ):
                return
            if self._manifest_written:
                record["resumed"] = True
            if await self._write_unlocked(record):
                self._manifest_written = True
                self._last_manifest = record

    async def drain(self) -> None:
        async with self._lock:
            return

    async def _write_unlocked(self, record: dict[str, Any]) -> bool:
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"

        def _write() -> None:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with self._path.open("a", encoding="utf-8") as fh:
                fh.write(line)

        try:
            await asyncio.to_thread(_write)
        except OSError:
            logger.warning(
                "transcript write failed %s",
                kv(session_id=self._session_id, path=self._path),
                exc_info=True,
            )
            return False
        return True

    def _stub_blocks(self, msg: dict[str, object], text_refs: dict[str, int]) -> dict[str, object]:
        content = msg.get("content")
        if not isinstance(content, list):
            return msg
        new_blocks: list[object] = []
        changed = False
        for block in content:
            if not isinstance(block, dict):
                new_blocks.append(block)
                continue
            kind = block.get("type")
            if kind == "toolResponse":
                call_id = block.get("id")
                seq = self._result_seq_by_call_id.get(str(call_id)) if call_id else None
                if seq is None:
                    new_blocks.append(block)
                    continue
                new_blocks.append(
                    {
                        "type": "toolResponse",
                        "id": call_id,
                        "toolName": block.get("toolName"),
                        "isError": block.get("isError"),
                        "result_seq": seq,
                        "result_chars": _json_chars(block.get("result")),
                    }
                )
                changed = True
                continue
            text = block.get("text") if kind == "text" else None
            seq = text_refs.get(text) if isinstance(text, str) else None
            if seq is None or not isinstance(text, str) or len(text) < _MSG_STUB_MIN_CHARS:
                new_blocks.append(block)
                continue
            new_blocks.append({"type": "text", "text_seq": seq, "chars": len(text)})
            changed = True
        return {**msg, "content": new_blocks} if changed else msg

    def _stub_messages(
        self, messages: list[dict[str, object]]
    ) -> tuple[list[dict[str, object]], dict[str, int]]:
        out: list[dict[str, object]] = []
        owned: dict[str, int] = {}
        text_refs = dict(self._last_text_by_kind.values())
        for index, msg in enumerate(messages):
            content = msg.get("content")
            role = msg.get("role")
            if isinstance(content, str) and content in text_refs:
                out.append({"role": role, "text_seq": text_refs[content], "chars": len(content)})
                continue
            chars = _json_chars(content)
            if content is not None and chars >= _MSG_STUB_MIN_CHARS:
                digest = _json_hash(content)
                ref = self._msg_ref_by_hash.get(digest)
                if ref is not None:
                    ref_seq, ref_index = ref
                    out.append(
                        {
                            "role": role,
                            "content_seq": ref_seq,
                            "content_index": ref_index,
                            "chars": chars,
                        }
                    )
                    continue
                owned[digest] = index
            out.append(self._stub_blocks(msg, text_refs))
        return out, owned

    def _tools_payload(
        self, tools: list[dict[str, object]], seq: int
    ) -> tuple[list[dict[str, object]] | dict[str, object], str, int]:
        digest = _json_hash(tools)
        names = [str(t.get("name") or "") for t in tools]
        if digest == self._last_schema_hash and self._last_schema_seq is not None:
            stub: dict[str, object] = {
                "schema_hash": digest,
                "schema_seq": self._last_schema_seq,
                "tool_count": len(tools),
                "names": names,
            }
            return stub, digest, self._last_schema_seq
        return tools, digest, seq

    def _enrich_hashed_text(self, payload: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        rtype = str(payload.get("type") or "")
        field = _HASH_TEXT_FIELDS.get(rtype)
        if not field:
            return payload, False
        text = payload.get(field)
        if not isinstance(text, str) or not text:
            return payload, False
        digest = _json_hash(text)
        payload["hash"] = digest
        payload["chars"] = len(text)
        anchor = self._anchor_by_kind.get(rtype)
        if anchor is None or anchor.seq is None:
            return payload, True
        if anchor.hash == digest:
            payload.pop(field, None)
            payload["changed"] = False
            payload["base_seq"] = anchor.seq
            return payload, False
        diff = _text_diff(anchor.text, text)
        if diff is None:
            return payload, True
        payload.pop(field, None)
        payload["changed"] = True
        payload["base_seq"] = anchor.seq
        payload["diff"] = diff
        return payload, False

    async def _append_line(self, record: dict[str, Any]) -> int | None:
        async with self._lock:
            seq = self._seq + 1
            if not await self._write_unlocked({"seq": seq, **record}):
                return None
            self._seq = seq
            return seq

    async def write_user_message(self, *, request_id: str, content: str) -> None:
        await self._append_line(
            {"ts": now_iso(), "type": "UserMessage", "request_id": request_id, "content": content}
        )

    def _skip_hollow(self, event: AgentEvent) -> bool:
        if not self._provider_records:
            return False
        if isinstance(event, AssistantTextEnded):
            return True
        return isinstance(event, ThinkingBlockComplete) and not event.signature

    async def write_event(self, event: AgentEvent) -> None:
        if self._skip_hollow(event):
            return
        extra = event.kind in _TRANSCRIPT_EXTRA_KINDS
        if not extra and not is_durable_event(event):
            return
        payload = json.loads(event_to_json(event))
        payload.update(_debug_fields(event))
        rtype = str(payload.get("type") or "")
        field = _HASH_TEXT_FIELDS.get(rtype)
        text = payload.get(field) if field else None
        payload, is_anchor = self._enrich_hashed_text(payload)
        seq = await self._append_line({"ts": now_iso(), **payload})
        if seq is None:
            return
        if is_anchor and isinstance(text, str) and text:
            self._last_text_by_kind[rtype] = (text, seq)
            self._anchor_by_kind[rtype] = _TextAnchor(hash=str(payload["hash"]), text=text, seq=seq)
        if rtype == "ToolCallResult":
            cid = payload.get("call_id")
            if isinstance(cid, str) and cid:
                self._result_seq_by_call_id[cid] = seq

    async def write_provider_request(
        self,
        *,
        request_id: str,
        inner_turn: int,
        model: str,
        messages: list[dict[str, object]],
        message_offset: int = 0,
        messages_reset: bool = False,
        context_tail: str = "",
        tools: list[dict[str, object]] | None = None,
        thinking_budget: int | None,
        tools_include_reason: str | None = None,
        tools_dirty_reason: str | None = None,
        exchange_id: str | None = None,
    ) -> None:
        messages, lifted = _lift_context_tail(messages)
        tail = context_tail.strip() or lifted
        stubbed, owned = self._stub_messages(messages)
        record: dict[str, Any] = {
            "ts": now_iso(),
            "type": "ProviderRequest",
            "request_id": request_id,
            "inner_turn": inner_turn,
            "model": model,
            "message_offset": message_offset,
            "messages": stubbed,
            "thinking_budget": thinking_budget,
        }
        tail_is_new = False
        if tail:
            known = self._known_text_seq(tail)
            if known is None:
                record["context_tail"] = tail
                tail_is_new = True
            else:
                record["context_tail_seq"] = known
                record["context_tail_chars"] = len(tail)
        if messages_reset:
            record["messages_reset"] = True
        if exchange_id:
            record["exchange_id"] = exchange_id
        payload: list[dict[str, object]] | dict[str, object] | None = None
        digest = ""
        schema_seq = 0
        if tools is not None:
            payload, digest, schema_seq = self._tools_payload(tools, self._seq + 1)
            record["tools"] = payload
            if tools_include_reason:
                record["tools_include_reason"] = tools_include_reason
            if tools_dirty_reason:
                record["tools_dirty_reason"] = tools_dirty_reason
        seq = await self._append_line(record)
        if seq is None:
            return
        for content_hash, index in owned.items():
            self._msg_ref_by_hash[content_hash] = (seq, index)
        if payload is not None:
            self._last_schema_hash = digest
            self._last_schema_seq = seq if isinstance(payload, list) else schema_seq
        if tail_is_new:
            self._last_text_by_kind["context_tail"] = (tail, seq)

    def _known_text_seq(self, text: str) -> int | None:
        for known, seq in self._last_text_by_kind.values():
            if known == text:
                return seq
        return None

    async def write_provider_response(
        self,
        *,
        request_id: str,
        inner_turn: int,
        model: str,
        text: str,
        thinking: str,
        tool_requests: list[dict[str, object]],
        usage: dict[str, object],
        exchange_id: str | None = None,
    ) -> None:
        record: dict[str, Any] = {
            "ts": now_iso(),
            "type": "ProviderResponse",
            "request_id": request_id,
            "inner_turn": inner_turn,
            "model": model,
            "text": text,
            "thinking": thinking,
            "tool_requests": tool_requests,
            "usage": usage,
        }
        if not (text or "").strip() and not tool_requests:
            record["assistant_text_empty"] = True
        if exchange_id:
            record["exchange_id"] = exchange_id
        await self._append_line(record)


async def start_child_transcript(
    *,
    workspace_root: Path,
    parent_session_id: str,
    child_thread_id: str,
    request_id: str,
    task: str,
    model: str,
    provider: str,
    agent_md: str,
    subagent_type: str | None,
    parent_run_id: str,
    memory_on: bool | None = None,
) -> TranscriptWriter:
    session_dir = child_transcript_dir(workspace_root, parent_session_id, child_thread_id)
    writer = TranscriptWriter(
        child_thread_id,
        workspace_root=workspace_root,
        session_dir=session_dir,
    )
    await writer.ensure_manifest(
        **runtime_manifest_fields(
            model=model,
            provider=provider,
            workspace_root=str(workspace_root),
            agent_md=agent_md,
            memory_on=memory_on,
        ),
        parent_session_id=parent_session_id,
        subagent_type=subagent_type,
        parent_run_id=parent_run_id,
    )
    await writer.write_user_message(request_id=request_id, content=task)
    return writer


__all__ = [
    "SUBAGENTS_DIRNAME",
    "TRANSCRIPT_FILENAME",
    "TranscriptWriter",
    "child_transcript_dir",
    "now_iso",
    "resolve_session_artifact_dir",
    "runtime_manifest_fields",
    "start_child_transcript",
    "subagent_transcript_dir",
]

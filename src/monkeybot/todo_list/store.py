from __future__ import annotations

import asyncio
import itertools
import json
import logging
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

from monkeybot.core.logging_utils import kv
from monkeybot.core.persistence.transcript import now_iso, resolve_session_artifact_dir

logger = logging.getLogger(__name__)

TodoStatus = Literal["pending", "in_progress", "done"]

_MAX_ITEMS = 50
_MAX_TEXT_CHARS = 500
_TODOS_FILENAME = "todos.json"
_ITEM_ID_RE = re.compile(r"^t(\d+)$")
_STORE_IDS = itertools.count(1)


def _single_in_progress(items: list[TodoItem]) -> list[TodoItem]:
    seen = False
    changed = False
    out: list[TodoItem] = []
    for item in items:
        if item.status != "in_progress":
            out.append(item)
            continue
        if not seen:
            seen = True
            out.append(item)
            continue
        changed = True
        out.append(TodoItem(id=item.id, text=item.text, status="pending"))
    return out if changed else items


def _next_n_from_disk(raw: dict[str, object], max_item_n: int) -> int:
    stored = raw.get("next_n")
    parsed = 0
    if isinstance(stored, int) and not isinstance(stored, bool) and stored >= 1:
        parsed = stored
    return max(parsed, max_item_n + 1)


@dataclass(frozen=True)
class TodoItem:
    id: str
    text: str
    status: TodoStatus


class TodoListStore:
    def __init__(
        self,
        session_id: str,
        *,
        workspace_root: Path,
        mirror_to_disk: bool | None = None,
    ) -> None:
        from monkeybot.todo_list import todo_list_mirror_to_disk_from_env

        self.session_id = session_id
        self.instance_id = next(_STORE_IDS)
        self._workspace_root = workspace_root.resolve()
        self._mirror_to_disk_enabled = (
            todo_list_mirror_to_disk_from_env() if mirror_to_disk is None else mirror_to_disk
        )
        self._items: list[TodoItem] = []
        self._next_n = 1
        self._session_dir: Path | None = None
        self._mirror_error: str | None = None

    async def hydrate_from_disk(self) -> None:
        if not self._mirror_to_disk_enabled:
            return
        await asyncio.to_thread(self._load_from_disk_sync)

    @property
    def items(self) -> tuple[TodoItem, ...]:
        return tuple(self._items)

    @property
    def mirror_error(self) -> str | None:
        return self._mirror_error

    def snapshot(self) -> list[dict[str, str]]:
        return [asdict(item) for item in self._items]

    def format_lines(self) -> str:
        if not self._items:
            return ""
        return "\n".join(f"- {item.id} [{item.status}] {item.text}" for item in self._items)

    async def add(self, text: str) -> TodoItem | str:
        result = await self.add_many([text])
        if isinstance(result, str):
            return result
        return result[0]

    async def add_many(self, texts: list[str]) -> list[TodoItem] | str:
        if not texts:
            return "todo_list add requires non-empty text (string or non-empty list)."
        cleaned_batch: list[str] = []
        for raw in texts:
            cleaned = str(raw).strip()
            if not cleaned:
                return "todo_list add requires non-empty text."
            if len(cleaned) > _MAX_TEXT_CHARS:
                return f"todo_list text exceeds {_MAX_TEXT_CHARS} characters."
            cleaned_batch.append(cleaned)
        if len(self._items) + len(cleaned_batch) > _MAX_ITEMS:
            return (
                f"todo_list would exceed max {_MAX_ITEMS} items "
                f"({len(self._items)} existing + {len(cleaned_batch)} new); "
                "complete or remove some first."
            )
        added: list[TodoItem] = []
        for cleaned in cleaned_batch:
            item = TodoItem(id=f"t{self._next_n}", text=cleaned, status="pending")
            self._next_n += 1
            self._items.append(item)
            added.append(item)
        ids = ",".join(item.id for item in added)
        self._log_mutate("add", ids)
        await self._mirror_to_disk()
        return added

    async def start(self, item_id: str) -> TodoItem | str:
        idx = self._index_of(item_id)
        if idx is None:
            return f"todo_list item id not found: {item_id!r}."
        changed = False
        for i, item in enumerate(self._items):
            if i != idx and item.status == "in_progress":
                self._items[i] = TodoItem(id=item.id, text=item.text, status="pending")
                changed = True
        current = self._items[idx]
        if current.status != "in_progress":
            self._items[idx] = TodoItem(id=current.id, text=current.text, status="in_progress")
            changed = True
        started = self._items[idx]
        if changed:
            self._log_mutate("start", started.id)
            await self._mirror_to_disk()
        return started

    async def clear(self) -> None:
        if not self._items:
            return
        self._items.clear()
        self._log_mutate("clear", "")
        await self._mirror_to_disk()

    async def complete(self, item_id: str) -> TodoItem | str:
        idx = self._index_of(item_id)
        if idx is None:
            return f"todo_list item id not found: {item_id!r}."
        current = self._items[idx]
        if current.status == "done":
            return current
        updated = TodoItem(id=current.id, text=current.text, status="done")
        self._items[idx] = updated
        self._log_mutate("complete", updated.id)
        await self._mirror_to_disk()
        return updated

    async def remove(self, item_id: str) -> TodoItem | str:
        idx = self._index_of(item_id)
        if idx is None:
            return f"todo_list item id not found: {item_id!r}."
        removed = self._items.pop(idx)
        self._log_mutate("remove", removed.id)
        await self._mirror_to_disk()
        return removed

    def _log_mutate(self, action: str, item_id: str) -> None:
        logger.debug(
            "todo_list mutated %s",
            kv(
                session_id=self.session_id,
                action=action,
                item_id=item_id,
                count=len(self._items),
            ),
        )

    def _index_of(self, item_id: str) -> int | None:
        key = item_id.strip()
        if not key:
            return None
        for i, item in enumerate(self._items):
            if item.id == key:
                return i
        return None

    def _load_from_disk_sync(self) -> None:
        try:
            session_dir = resolve_session_artifact_dir(self._workspace_root, self.session_id)
            path = session_dir / _TODOS_FILENAME
            if not path.is_file():
                return
            raw = json.loads(path.read_text(encoding="utf-8"))
            items_raw = raw.get("items") if isinstance(raw, dict) else None
            if not isinstance(items_raw, list):
                return
            restored: list[TodoItem] = []
            max_n = 0
            for entry in items_raw:
                if not isinstance(entry, dict):
                    continue
                item_id = str(entry.get("id") or "").strip()
                text = str(entry.get("text") or "")
                status = entry.get("status")
                if not item_id or status not in ("pending", "in_progress", "done"):
                    continue
                restored.append(TodoItem(id=item_id, text=text, status=status))
                match = _ITEM_ID_RE.match(item_id)
                if match:
                    max_n = max(max_n, int(match.group(1)))
            self._items = _single_in_progress(restored)
            self._next_n = _next_n_from_disk(raw, max_n)
            self._session_dir = session_dir
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            logger.warning(
                "todo_list disk restore failed %s",
                kv(session_id=self.session_id),
                exc_info=True,
            )

    def _mirror_payload(self) -> dict[str, object]:
        return {
            "session_id": self.session_id,
            "updated_at": now_iso(),
            "next_n": self._next_n,
            "items": self.snapshot(),
        }

    def _write_mirror_sync(self, payload: dict[str, object]) -> None:
        if self._session_dir is None:
            self._session_dir = resolve_session_artifact_dir(self._workspace_root, self.session_id)
        path = self._session_dir / _TODOS_FILENAME
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    async def _mirror_to_disk(self) -> None:
        if not self._mirror_to_disk_enabled:
            return
        payload = self._mirror_payload()
        try:
            await asyncio.to_thread(self._write_mirror_sync, payload)
            self._mirror_error = None
        except OSError as exc:
            self._mirror_error = str(exc)
            logger.warning(
                "todo_list disk mirror failed %s",
                kv(session_id=self.session_id),
                exc_info=True,
            )


__all__ = ["TodoItem", "TodoListStore", "TodoStatus"]

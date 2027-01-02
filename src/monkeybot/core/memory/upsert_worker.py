from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from monkeybot.core.memory.observability import Timer
from monkeybot.core.memory.palace import MemPalaceAdapter


def _respond(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> int:
    init_line = sys.stdin.readline()
    if not init_line:
        return 0
    config = json.loads(init_line)
    palace = MemPalaceAdapter(
        Path(str(config["palace_path"])),
        agent_name=str(config["agent_name"]),
        backend=str(config["backend"]),
        embedding_model=str(config["embedding_model"]),
    )
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            drawer_id = str(req["id"])
            content = str(req["content"])
            metadata = {str(k): str(v) for k, v in dict(req.get("metadata") or {}).items()}
            lock_timer = Timer()
            with palace.acquire_write_lock():
                wait_ms = lock_timer.ms()
                palace.upsert_drawer(drawer_id, content, metadata)
            _respond({"ok": True, "wait_ms": wait_ms})
        except Exception as exc:
            _respond(
                {
                    "ok": False,
                    "error_class": type(exc).__name__,
                    "error": str(exc),
                }
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

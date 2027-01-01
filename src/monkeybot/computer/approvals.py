from __future__ import annotations

import contextlib
import glob
import json
import os
import tempfile
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

Scope = Literal["resource", "tool"]

_LOCK_SUFFIX = ".lock"
_LOCK_STALE_S = 5.0
_LOCK_TIMEOUT_S = 5.0
_LOCK_POLL_S = 0.025


@dataclass(frozen=True)
class ApprovalRecord:
    tool: str
    resource: str
    scope: Scope
    created_at: str


def _lock_path(path: Path) -> Path:
    return path.with_suffix(path.suffix + _LOCK_SUFFIX)


@contextlib.contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    lock_path = _lock_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + _LOCK_TIMEOUT_S
    fd: int | None = None
    while fd is None:
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                age = time.time() - lock_path.stat().st_mtime
            except OSError:
                continue
            if age > _LOCK_STALE_S:
                with contextlib.suppress(OSError):
                    lock_path.unlink()
                continue
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Timed out waiting for the approvals lock: {lock_path}"
                ) from None
            time.sleep(_LOCK_POLL_S)
    try:
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        yield
    finally:
        with contextlib.suppress(OSError):
            lock_path.unlink()


def load_approvals(path: Path) -> list[ApprovalRecord]:
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(data, dict):
        return []
    raw_list = data.get("approvals")
    if not isinstance(raw_list, list):
        return []
    records: list[ApprovalRecord] = []
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        tool = item.get("tool")
        resource = item.get("resource")
        scope = item.get("scope", "resource")
        created_at = item.get("created_at", "")
        if not isinstance(tool, str) or not isinstance(resource, str):
            continue
        if scope not in ("resource", "tool"):
            scope = "resource"
        records.append(
            ApprovalRecord(tool=tool, resource=resource, scope=scope, created_at=str(created_at))
        )
    return records


def _write_atomic(path: Path, records: list[ApprovalRecord]) -> None:
    payload = {
        "version": 1,
        "approvals": [
            {"tool": r.tool, "resource": r.resource, "scope": r.scope, "created_at": r.created_at}
            for r in records
        ],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".approvals-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=False)
            fh.write("\n")
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def add_approval(path: Path, *, tool: str, resource: str, scope: Scope, created_at: str) -> None:
    with _file_lock(path):
        records = load_approvals(path)
        records = [r for r in records if not (r.tool == tool and r.resource == resource)]
        records.append(
            ApprovalRecord(tool=tool, resource=resource, scope=scope, created_at=created_at)
        )
        _write_atomic(path, records)


def remove_approval(path: Path, *, tool: str, resource: str) -> bool:
    with _file_lock(path):
        records = load_approvals(path)
        remaining = [r for r in records if not (r.tool == tool and r.resource == resource)]
        if len(remaining) == len(records):
            return False
        _write_atomic(path, remaining)
        return True


def to_permission_rules(records: list[ApprovalRecord]) -> list[tuple[str, str, str]]:
    triples: list[tuple[str, str, str]] = []
    for r in records:
        pattern = "*" if r.scope == "tool" else glob.escape(r.resource)
        triples.append((r.tool, pattern, "allow"))
    return triples

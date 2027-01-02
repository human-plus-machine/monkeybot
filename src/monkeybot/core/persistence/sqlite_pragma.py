from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Final

WAL_RETRY_DELAYS_MS: Final[tuple[int, ...]] = (0, 5, 10, 25, 50, 100)

_PATH_LOCKS_GUARD = threading.Lock()
_PATH_INIT_LOCKS: dict[Path, threading.Lock] = {}


def _path_lock(db_path: Path) -> threading.Lock:
    key = db_path.resolve()
    with _PATH_LOCKS_GUARD:
        lock = _PATH_INIT_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PATH_INIT_LOCKS[key] = lock
        return lock


def _ensure_wal_mode(conn: sqlite3.Connection) -> None:
    row = conn.execute("pragma journal_mode").fetchone()
    if row is not None and str(row[0]).lower() == "wal":
        return
    last_err: sqlite3.OperationalError | None = None
    for delay_ms in WAL_RETRY_DELAYS_MS:
        if delay_ms:
            time.sleep(delay_ms / 1000.0)
        try:
            row = conn.execute("pragma journal_mode = WAL").fetchone()
            if row is not None and str(row[0]).lower() == "wal":
                return
        except sqlite3.OperationalError as exc:
            last_err = exc
    if last_err is not None:
        raise last_err
    raise sqlite3.OperationalError("failed to set journal_mode=WAL")


def open_sync_sqlite(
    db_path: Path,
    *,
    timeout_sec: float = 5.0,
    busy_timeout_ms: int = 5000,
    synchronous: str = "NORMAL",
) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with _path_lock(db_path):
        conn = sqlite3.connect(
            db_path,
            check_same_thread=False,
            timeout=timeout_sec,
            isolation_level=None,
        )
        try:
            conn.row_factory = sqlite3.Row
            conn.execute(f"pragma busy_timeout = {int(busy_timeout_ms)}")
            _ensure_wal_mode(conn)
            conn.execute(f"pragma synchronous = {synchronous}")
        except Exception:
            conn.close()
            raise
        return conn

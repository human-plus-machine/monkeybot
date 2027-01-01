from __future__ import annotations

import argparse
import asyncio
import os
import sqlite3
import sys

from monkeybot.core.persistence.sqlite import apply_schema, open_connection, sqlite_path_from_db_url


def _url_for(path: str) -> str:
    if path == ":memory:":
        return "sqlite:///:memory:"
    return f"sqlite:///{path}"


async def _apply_async(url: str) -> None:
    conn = await open_connection(url)
    try:
        await apply_schema(conn)
    finally:
        await conn.close()


async def apply_schema_cli_async(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Create monkeybot SQLite schema.")
    parser.add_argument(
        "--db",
        default=None,
        help="Database file path (default: path resolved from DB_URL)",
    )
    ns = parser.parse_args(argv)
    try:
        if ns.db is not None:
            url = _url_for(ns.db)
        else:
            url = _url_for(sqlite_path_from_db_url(os.environ.get("DB_URL")))
        await _apply_async(url)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except sqlite3.Error as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(apply_schema_cli_async(argv))


if __name__ == "__main__":
    raise SystemExit(main())

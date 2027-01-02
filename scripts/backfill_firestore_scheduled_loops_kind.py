from __future__ import annotations

import argparse
import asyncio

from monkeybot.core.persistence.backends import FirestoreConfig
from monkeybot.core.persistence.firestore import FirestoreStorageBackend


async def _run(project: str, database: str, prefix: str) -> int:
    backend = FirestoreStorageBackend(
        FirestoreConfig(project=project, database=database, prefix=prefix)
    )
    await backend.open(run_schema=False)
    try:
        store = backend.scheduled_loops()
        return await store.backfill_missing_kind()
    finally:
        await backend.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--project", required=True)
    parser.add_argument("--database", default="(default)")
    parser.add_argument("--prefix", default="")
    args = parser.parse_args(argv)
    updated = asyncio.run(_run(args.project, args.database, args.prefix))
    print(f"updated={updated}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

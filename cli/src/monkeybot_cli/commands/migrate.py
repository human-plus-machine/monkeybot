from __future__ import annotations

import argparse
from pathlib import Path

from monkeybot.core.layout import resolve_agent_root
from monkeybot.core.memory.migrate_embedding import migrate_all_agent_embeddings
from monkeybot.core.memory.migrate_layout import migrate_all_local_agent_memory_layouts
from monkeybot.core.path_safety import migrate_legacy_session_dirs


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser(
        "migrate",
        help="Run explicit on-disk migrations for an agent root",
    )
    parser.add_argument("--agent-root", type=Path, default=None)
    parser.set_defaults(func=run)


def run(args: argparse.Namespace) -> int:
    root = (
        args.agent_root.expanduser().resolve()
        if args.agent_root is not None
        else resolve_agent_root()
    )
    layout_results = migrate_all_local_agent_memory_layouts(include=root)
    embedding_results = migrate_all_agent_embeddings(include=root)
    session_dirs = migrate_legacy_session_dirs(root)
    print(
        f"migrated layout={len(layout_results)} embedding={len(embedding_results)} "
        f"session_dirs={session_dirs}"
    )
    return 0

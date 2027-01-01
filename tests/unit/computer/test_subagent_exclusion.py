from __future__ import annotations

import ast
from pathlib import Path

import monkeybot.core.subagents.subagent_worker as subagent_worker


def test_subagent_worker_does_not_import_computer_package() -> None:
    source_path = Path(subagent_worker.__file__)
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    imported_modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported_modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_modules.add(node.module)
    computer_imports = {m for m in imported_modules if m.startswith("monkeybot.computer")}
    assert not computer_imports, (
        f"subagent_worker.py must not import computer package: {computer_imports}"
    )

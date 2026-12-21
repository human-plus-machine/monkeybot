"""monkeybot run must not import TUI/Textual modules at startup."""

from __future__ import annotations

import subprocess
import sys


def test_monkeybot_run_does_not_import_tui_modules() -> None:
    script = """
import sys
from monkeybot_cli.main import main

try:
    main(["run", "--help"])
except SystemExit as exc:
    assert exc.code in (0, None)
banned = [
    name
    for name in sys.modules
    if name == "textual"
    or name.startswith("textual.")
    or name.endswith("chat_tui")
    or name == "monkeybot_cli.commands.chat"
    or name == "monkeybot_cli.commands.talk"
]
assert not banned, banned
assert "monkeybot_cli.commands.run_cmd" in sys.modules
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr or result.stdout

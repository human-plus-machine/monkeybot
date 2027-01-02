from __future__ import annotations

import argparse
from pathlib import Path

from monkeybot_cli.commands import migrate


def test_migrate_command_runs_migrations(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    legacy = tmp_path / ".monkeybot" / "attachments" / "sess*1"
    legacy.mkdir(parents=True)
    rc = migrate.run(argparse.Namespace(agent_root=tmp_path))
    assert rc == 0
    assert not legacy.exists()
    assert (tmp_path / ".monkeybot" / "attachments" / "sess_1").is_dir()

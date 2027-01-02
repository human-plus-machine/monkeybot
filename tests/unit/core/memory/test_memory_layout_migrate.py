from __future__ import annotations

import logging
from pathlib import Path

import pytest

from monkeybot.core.memory.migrate_layout import (
    discover_local_agent_roots,
    migrate_agent_memory_layout,
    migrate_all_local_agent_memory_layouts,
)


def _write_agent(root: Path, *, uri: str = "local://./data/memory") -> None:
    cfg = root / "monkeybot_config"
    cfg.mkdir(parents=True)
    (cfg / "monkeybot.yaml").write_text(
        f"paths:\n  memory_storage_uri: {uri}\n  workspace_root: ./workspace\n",
        encoding="utf-8",
    )
    (cfg / "command_allowlist.yaml").write_text(
        "allowed_path_prefixes:\n  - ./data/memory/\n  - ./data/memory\n  - ./skills/\n",
        encoding="utf-8",
    )
    legacy = root / "data" / "memory"
    legacy.mkdir(parents=True)
    (legacy / "INDEX.md").write_text(
        "# idx\n- [[episodic/note.md]] | tags: | summary: hi\n", encoding="utf-8"
    )
    (legacy / "episodic").mkdir()
    (legacy / "episodic" / "note.md").write_text("hello\n", encoding="utf-8")


def test_migrate_agent_moves_dir_and_rewrites_config(tmp_path: Path) -> None:
    agent = tmp_path / "default"
    _write_agent(agent)

    result = migrate_agent_memory_layout(agent)

    assert result["moved"] is True
    assert result["yaml_updated"] is True
    assert result["allowlist_updated"] is True
    assert (agent / "memory" / "INDEX.md").is_file()
    assert (agent / "memory" / "episodic" / "note.md").read_text() == "hello\n"
    assert not (agent / "data" / "memory").exists()
    yaml_text = (agent / "monkeybot_config" / "monkeybot.yaml").read_text()
    assert "local://./memory" in yaml_text
    assert "data/memory" not in yaml_text
    allow = (agent / "monkeybot_config" / "command_allowlist.yaml").read_text()
    assert "../memory" in allow
    assert "./data/memory" not in allow


def test_migrate_is_idempotent(tmp_path: Path) -> None:
    agent = tmp_path / "default"
    _write_agent(agent)
    first = migrate_agent_memory_layout(agent)
    second = migrate_agent_memory_layout(agent)
    assert first["moved"] is True
    assert second["moved"] is False
    assert second["yaml_updated"] is False
    assert (agent / "memory" / "episodic" / "note.md").is_file()


def test_migrate_skips_when_both_dirs_exist_with_real_notes(tmp_path: Path) -> None:
    agent = tmp_path / "default"
    _write_agent(agent)
    (agent / "memory").mkdir()
    (agent / "memory" / "keep.md").write_text("new\n", encoding="utf-8")

    result = migrate_agent_memory_layout(agent)

    assert result["moved"] is False
    assert result["action"] == "skipped_both_exist"
    assert (agent / "memory" / "keep.md").read_text() == "new\n"
    assert (agent / "data" / "memory" / "INDEX.md").is_file()
    assert result["yaml_updated"] is True


def test_migrate_merges_when_dest_is_scaffold_only(tmp_path: Path) -> None:
    agent = tmp_path / "default"
    _write_agent(agent)
    mem = agent / "memory"
    for sub in ("episodic", "semantic", "procedural", "working", "raw"):
        d = mem / sub
        d.mkdir(parents=True)
        (d / ".gitkeep").touch()
    (mem / "INDEX.md").write_text("# Memory Index\n", encoding="utf-8")

    result = migrate_agent_memory_layout(agent)

    assert result["moved"] is True
    assert (agent / "memory" / "episodic" / "note.md").read_text() == "hello\n"
    assert "[[episodic/note.md]]" in (agent / "memory" / "INDEX.md").read_text()
    assert not (agent / "data" / "memory").exists()


def test_migrate_rewrites_absolute_docker_uri(tmp_path: Path) -> None:
    agent = tmp_path / "default"
    _write_agent(agent, uri="local:///tmp/monkeybot-data/memory")
    result = migrate_agent_memory_layout(agent)
    assert result["yaml_updated"] is True
    yaml_text = (agent / "monkeybot_config" / "monkeybot.yaml").read_text()
    assert "local:///tmp/monkeybot-memory" in yaml_text


def test_migrate_all_default_only_include(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    agents = home / "agents"
    a = agents / "alpha"
    b = agents / "beta"
    _write_agent(a)
    _write_agent(b)
    outside = tmp_path / "outside-agent"
    _write_agent(outside)

    monkeypatch.setenv("MONKEYBOT_HOME", str(home))
    monkeypatch.delenv("MONKEYBOT_MIGRATE_ALL_AGENTS", raising=False)

    found = discover_local_agent_roots()
    assert {p.name for p in found} == {"alpha", "beta"}

    results = migrate_all_local_agent_memory_layouts(include=outside)
    by_name = {Path(r["agent_root"]).name: r for r in results}
    assert set(by_name) == {"outside-agent"}
    assert by_name["outside-agent"]["moved"] is True
    assert not (a / "memory").exists()
    assert (outside / "memory" / "INDEX.md").is_file()


def test_migrate_all_agents_when_flag_set(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    agents = home / "agents"
    a = agents / "alpha"
    b = agents / "beta"
    _write_agent(a)
    _write_agent(b)
    outside = tmp_path / "outside-agent"
    _write_agent(outside)

    monkeypatch.setenv("MONKEYBOT_HOME", str(home))

    results = migrate_all_local_agent_memory_layouts(include=outside, migrate_all=True)
    by_name = {Path(r["agent_root"]).name: r for r in results}
    assert by_name["alpha"]["moved"] is True
    assert by_name["beta"]["moved"] is True
    assert by_name["outside-agent"]["moved"] is True
    assert (a / "memory" / "INDEX.md").is_file()
    assert (b / "memory" / "INDEX.md").is_file()
    assert (outside / "memory" / "INDEX.md").is_file()


def test_migrate_host_memory_volume_moves_when_dest_empty(tmp_path: Path) -> None:
    from monkeybot.core.memory.migrate_layout import migrate_host_memory_volume

    legacy = tmp_path / "monkeybot-data" / "memory"
    dest = tmp_path / "monkeybot-memory"
    legacy.mkdir(parents=True)
    (legacy / "INDEX.md").write_text("# idx\n", encoding="utf-8")
    (legacy / "episodic").mkdir()
    (legacy / "episodic" / "note.md").write_text("hello\n", encoding="utf-8")

    result = migrate_host_memory_volume(legacy, dest)

    assert result["action"] == "moved"
    assert (dest / "INDEX.md").read_text() == "# idx\n"
    assert (dest / "episodic" / "note.md").read_text() == "hello\n"
    assert not legacy.exists()


def test_migrate_host_memory_volume_skips_non_empty_dest(tmp_path: Path) -> None:
    from monkeybot.core.memory.migrate_layout import migrate_host_memory_volume

    legacy = tmp_path / "legacy"
    dest = tmp_path / "dest"
    legacy.mkdir()
    dest.mkdir()
    (legacy / "old.md").write_text("old\n", encoding="utf-8")
    (dest / "keep.md").write_text("keep\n", encoding="utf-8")

    result = migrate_host_memory_volume(legacy, dest)

    assert result["action"] == "skipped_dest_not_empty"
    assert (legacy / "old.md").is_file()
    assert (dest / "keep.md").read_text() == "keep\n"


def test_migrate_host_cli_exit_codes(tmp_path: Path) -> None:
    from monkeybot.core.memory.migrate_layout import main

    legacy = tmp_path / "legacy"
    dest = tmp_path / "dest"
    legacy.mkdir()
    (legacy / "a.md").write_text("x\n", encoding="utf-8")
    assert main(["--host-legacy", str(legacy), "--host-dest", str(dest)]) == 0
    assert (dest / "a.md").is_file()


def test_migrate_host_memory_volume_warns_when_rmdir_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from monkeybot.core.memory.migrate_layout import migrate_host_memory_volume

    legacy = tmp_path / "legacy"
    dest = tmp_path / "dest"
    legacy.mkdir()
    (legacy / "INDEX.md").write_text("# idx\n", encoding="utf-8")

    real_rmdir = Path.rmdir

    def failing_rmdir(self: Path) -> None:
        if self == legacy:
            (self / "stray.tmp").write_text("leftover\n", encoding="utf-8")
            raise OSError("Directory not empty")
        real_rmdir(self)

    monkeypatch.setattr(Path, "rmdir", failing_rmdir)

    with caplog.at_level(logging.WARNING, logger="monkeybot.core.memory.migrate_layout"):
        result = migrate_host_memory_volume(legacy, dest)

    assert result["action"] == "moved"
    assert (dest / "INDEX.md").read_text() == "# idx\n"
    assert any(
        record.levelno == logging.WARNING
        and str(legacy) in record.message
        and "stray.tmp" in record.message
        and "Directory not empty" in record.message
        for record in caplog.records
    )


def test_migrate_uses_advisory_flock_and_skips_when_held(tmp_path: Path) -> None:
    import fcntl

    agent = tmp_path / "locked"
    _write_agent(agent)
    lock_path = agent / ".memory-layout-migrate.lock"
    with lock_path.open("a+b") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            skipped = migrate_agent_memory_layout(agent)
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    assert skipped["moved"] is False
    assert skipped["action"] == "skipped_locked"

    migrated = migrate_agent_memory_layout(agent)
    assert migrated["moved"] is True
    assert (agent / "memory" / "INDEX.md").is_file()

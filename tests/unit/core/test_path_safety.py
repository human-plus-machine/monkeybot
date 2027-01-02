from __future__ import annotations

from pathlib import Path

from monkeybot.core.path_safety import (
    migrate_legacy_session_dirs,
    path_contained_under,
    resolve_sanitized_dir,
)


def test_path_contained_under_rejects_symlink_escape(tmp_path: Path) -> None:
    root = tmp_path / "attachments"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "legacy-id").symlink_to(outside)
    assert path_contained_under(root, root / "legacy-id") is None


def test_resolve_sanitized_dir_always_uses_sanitized_name(tmp_path: Path) -> None:
    parent = tmp_path / "attachments"
    parent.mkdir()
    legacy_name = "sess*1"
    legacy_dir = parent / legacy_name
    legacy_dir.mkdir()
    resolved = resolve_sanitized_dir(parent, legacy_name)
    assert resolved == parent / "sess_1"


def test_resolve_sanitized_dir_fallback_when_sanitized_is_symlink(
    tmp_path: Path,
) -> None:
    parent = tmp_path / "attachments"
    parent.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (parent / "safe").symlink_to(outside)
    resolved = resolve_sanitized_dir(parent, "safe")
    assert resolved == parent / "_"


def test_migrate_legacy_session_dirs_renames_glob_dirs(tmp_path: Path) -> None:
    attach = tmp_path / ".monkeybot" / "attachments"
    legacy = attach / "sess*1"
    legacy.mkdir(parents=True)
    (legacy / "file.bin").write_bytes(b"ok")
    assert migrate_legacy_session_dirs(tmp_path) == 1
    assert not legacy.exists()
    assert (attach / "sess_1" / "file.bin").read_bytes() == b"ok"

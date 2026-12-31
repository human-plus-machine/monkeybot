from __future__ import annotations

import argparse
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
RELEASE_PY = ROOT / "scripts" / "release.py"


def _load_release():
    spec = importlib.util.spec_from_file_location("monkeybot_release", RELEASE_PY)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def release():
    return _load_release()


def test_packages_order_core_and_browser_before_cli(release) -> None:
    assert list(release.PACKAGES) == ["core", "browser", "cli"]


def test_write_github_output_appends(
    release, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "github_output"
    out.write_text("prior=1\n", encoding="utf-8")
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    release.write_github_output("packages", "core,cli")
    assert out.read_text(encoding="utf-8") == "prior=1\npackages=core,cli\n"


def test_write_github_output_noop_without_env(release, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    release.write_github_output("packages", "core")


def test_cut_changelog_attributes_notes_to_each_package(
    release, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text(
        """# Changelog

## [Unreleased]

### Core

### Added

- Core release.

### Browser MCP

### Added

- Browser release.

### CLI

### Fixed

- CLI release.
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(release, "CHANGELOG", changelog)

    release.cut_changelog({"core": "2.2.0", "browser": "0.2.0", "cli": "0.3.0"})

    text = changelog.read_text(encoding="utf-8")
    assert "## [Unreleased]\n\n## [core v2.2.0]" in text
    assert "## [browser v0.2.0]" in text
    assert "## [cli v0.3.0]" in text
    assert text.count("- Core release.") == 1
    assert text.count("- Browser release.") == 1
    assert text.count("- CLI release.") == 1
    assert release.changelog_section("core", "2.2.0") is not None
    assert release.changelog_section("browser", "0.2.0") is not None
    assert release.changelog_section("cli", "0.3.0") is not None


def test_cut_changelog_leaves_other_package_notes_unreleased(
    release, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text(
        """# Changelog

## [Unreleased]

### Core

### Added

- Core release.

### CLI

### Fixed

- CLI release.
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(release, "CHANGELOG", changelog)

    release.cut_changelog({"core": "2.2.0"})

    text = changelog.read_text(encoding="utf-8")
    assert "## [core v2.2.0]" in text
    assert "- Core release." in release.changelog_section("core", "2.2.0")
    assert "### CLI" in text
    assert "- CLI release." in text


def test_changelog_sections_remain_distinct_for_matching_versions(
    release, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text(
        """# Changelog

## [Unreleased]

### Core

### Added

- Core release.

### Browser MCP

### Added

- Browser release.
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(release, "CHANGELOG", changelog)

    release.cut_changelog({"core": "0.3.0", "browser": "0.3.0"})

    assert "- Core release." in release.changelog_section("core", "0.3.0")
    assert "- Browser release." in release.changelog_section("browser", "0.3.0")


def test_parse_prepare_targets_legacy_and_multi_package(release) -> None:
    current = {"core": "3.21.1", "browser": "0.8.3", "cli": "0.16.2"}

    assert release.parse_prepare_targets(["core", "patch"], current) == {"core": "3.21.2"}
    assert release.parse_prepare_targets(["all", "minor"], current) == {
        "core": "3.22.0",
        "browser": "0.9.0",
        "cli": "0.17.0",
    }
    assert release.parse_prepare_targets(
        ["cli:patch", "core=3.22.0", "browser:minor"], current
    ) == {
        "core": "3.22.0",
        "browser": "0.9.0",
        "cli": "0.16.3",
    }
    assert release.parse_prepare_targets(["core=3.21.1"], current, allow_same_version=True) == {
        "core": "3.21.1"
    }

    with pytest.raises(SystemExit, match="must be greater"):
        release.parse_prepare_targets(["core=3.21.1"], current)

    with pytest.raises(SystemExit, match="duplicate target"):
        release.parse_prepare_targets(["core:patch", "core=3.22.0"], current)


def test_release_branch_name(release) -> None:
    assert release.release_branch_name({"core": "3.21.2"}) == "release/core-v3.21.2"
    assert (
        release.release_branch_name({"core": "3.22.0", "cli": "0.16.3"})
        == "release/core-v3.22.0-cli-v0.16.3"
    )
    assert (
        release.release_branch_name(
            {"core": "3.22.0", "browser": "0.9.0", "cli": "0.17.0"}, legacy_all=True
        )
        == "release/all-v3.22.0"
    )


def test_sync_lockfiles_updates_only_editable_entries(release, tmp_path: Path) -> None:
    root_lock = tmp_path / "uv.lock"
    root_lock.write_text(
        """[[package]]
name = "monkeybot"
version = "3.21.0"
source = { editable = "." }

[[package]]
name = "monkeybot-browser-mcp"
version = "0.8.2"
source = { editable = "integrations/browser-mcp" }

[[package]]
name = "monkeybot"
version = "3.0.0"
source = { registry = "https://pypi.org/simple" }
""",
        encoding="utf-8",
    )
    browser_lock = tmp_path / "browser.lock"
    browser_lock.write_text(
        """[[package]]
name = "monkeybot-browser-mcp"
version = "0.8.2"
source = { editable = "." }
""",
        encoding="utf-8",
    )

    changed = release.sync_lockfiles(
        {"core": "3.21.2", "browser": "0.8.3"},
        lockfiles=(root_lock, browser_lock),
    )

    assert changed == [root_lock, browser_lock]
    root_text = root_lock.read_text(encoding="utf-8")
    assert 'name = "monkeybot"\nversion = "3.21.2"\nsource = { editable = "." }' in root_text
    assert (
        'name = "monkeybot-browser-mcp"\nversion = "0.8.3"\nsource = { editable = "integrations/browser-mcp" }'
        in root_text
    )
    assert (
        'name = "monkeybot"\nversion = "3.0.0"\nsource = { registry = "https://pypi.org/simple" }'
        in root_text
    )
    assert 'version = "0.8.3"' in browser_lock.read_text(encoding="utf-8")


def test_detect_pin_conflicts(release) -> None:
    develop_deps = {
        "core": ["mcp>=2.4.0,<3", "pillow>=13.0.0"],
        "browser": ["mcp>=2.4.0,<3", "pillow>=13"],
        "cli": ["monkeybot[cli]>=3.10.0,<4", "monkeybot-browser-mcp>=0.5.0,<1"],
    }
    pypi_deps = {
        "core": ["mcp>=2.4.0,<3"],
        "browser": ["mcp>=1.30.0,<2"],
        "cli": ["monkeybot[cli]>=3.10.0,<4"],
    }
    pypi_versions = {"core": "3.21.1", "browser": "0.8.2", "cli": "0.16.2"}

    conflicts = release.detect_pin_conflicts(develop_deps, pypi_deps, pypi_versions)
    assert any(
        "core (origin/develop) and browser (live PyPI) conflict on mcp" in c for c in conflicts
    )

    clean_conflicts = release.detect_pin_conflicts(
        develop_deps,
        {**pypi_deps, "browser": ["mcp>=2.4.0,<3"]},
        pypi_versions,
    )
    assert clean_conflicts == []


def test_cmd_verify_polls_until_versions_match(
    release, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    responses = [
        {"monkeybot": "3.21.1", "monkeybot-cli": "0.16.2"},
        {"monkeybot": "3.21.2", "monkeybot-cli": "0.16.3"},
    ]
    calls = {"count": 0}

    def fake_fetch(pypi_name: str, timeout: float = 10.0) -> dict[str, object]:
        idx = min(calls["count"] // 2, len(responses) - 1)
        calls["count"] += 1
        return {"version": responses[idx][pypi_name], "requires_dist": []}

    monkeypatch.setattr(release, "fetch_pypi_info", fake_fetch)
    monkeypatch.setattr(release.time, "sleep", lambda _s: None)

    args = argparse.Namespace(targets=["core=3.21.2", "cli=0.16.3"], timeout=30.0, interval=0.01)
    release.cmd_verify(args)

    out = capsys.readouterr().out
    assert "OK core: 3.21.2" in out
    assert "OK cli: 0.16.3" in out


def test_publish_force_packages_rethrows_existing_tags(
    release, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text(
        "## [core v2.2.0] - 2026-07-13\n\n- Core notes.\n\n"
        "## [browser v0.2.0] - 2026-07-13\n\n- Browser notes.\n\n"
        "## [cli v0.3.0] - 2026-07-13\n\n- CLI notes.\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(release, "CHANGELOG", changelog)
    monkeypatch.setenv("FORCE_PACKAGES", "browser,cli")
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)

    versions = {"core": "2.2.0", "browser": "0.2.0", "cli": "0.3.0"}
    calls: list[tuple[str, ...]] = []

    def fake_run(*args: str, **_kw: object) -> str:
        calls.append(args)
        if args[:3] == ("git", "tag", "--list"):
            return "core-v2.2.0\nbrowser-v0.2.0\ncli-v0.3.0"
        raise AssertionError(f"unexpected run call: {args}")

    def read_version(path: Path) -> str:
        for name, pyproject in release.PACKAGES.items():
            if path == pyproject:
                return versions[name]
        raise AssertionError(path)

    monkeypatch.setattr(release, "run", fake_run)
    monkeypatch.setattr(release, "read_version", read_version)
    release.cmd_publish(None)  # type: ignore[arg-type]
    out = capsys.readouterr().out
    assert "Re-publishing browser-v0.2.0" in out
    assert "Re-publishing cli-v0.3.0" in out
    assert "released_packages=browser,cli" in out
    assert not any(c[:2] == ("git", "merge") for c in calls)

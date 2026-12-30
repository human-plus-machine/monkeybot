#!/usr/bin/env python3
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import subprocess
import time
import tomllib
import urllib.request
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
CHANGELOG = ROOT / "CHANGELOG.md"
PACKAGES: dict[str, Path] = {
    "core": ROOT / "pyproject.toml",
    "browser": ROOT / "integrations" / "browser-mcp" / "pyproject.toml",
    "cli": ROOT / "cli" / "pyproject.toml",
}
PACKAGE_PYPI_NAMES: dict[str, str] = {
    "core": "monkeybot",
    "browser": "monkeybot-browser-mcp",
    "cli": "monkeybot-cli",
}
PACKAGE_CHANGELOG_TITLES: dict[str, str] = {
    "core": "Core",
    "browser": "Browser MCP",
    "cli": "CLI",
}
PACKAGE_SHIPPED_PATHS: dict[str, tuple[str, ...]] = {
    "core": ("src/monkeybot", "pyproject.toml"),
    "browser": ("integrations/browser-mcp/src", "integrations/browser-mcp/pyproject.toml"),
    "cli": ("cli/src", "cli/pyproject.toml"),
}
LOCKFILES: tuple[Path, ...] = (
    ROOT / "uv.lock",
    ROOT / "cli" / "uv.lock",
    ROOT / "integrations" / "browser-mcp" / "uv.lock",
)
CI_IGNORED_EXACT = frozenset(
    {
        "AGENTS.md",
        "BACKLOG.md",
        "CHANGELOG.md",
        "CONTRIBUTING.md",
        "LICENSE",
        "README.md",
    }
)
CI_IGNORED_PREFIXES = ("docs/",)
BUMP_PARTS = frozenset({"major", "minor", "patch"})
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
REQ_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")
SPEC_BOUND_RE = re.compile(r"(==|>=|<=|>|<)\s*(\d+(?:\.\d+)*)")
OPTIONAL_SUBJECT_RE = re.compile(
    r"^[0-9a-f]+\s+(?:chore\(lock\)|style(?:\([^)]*\))?:|docs(?:\([^)]*\))?:|.*ruff\s+format)",
    re.I,
)


def run(*args: str, **kw: Any) -> str:
    completed = subprocess.run(args, cwd=ROOT, check=True, text=True, capture_output=True, **kw)
    return str(completed.stdout).strip()


def run_optional(*args: str) -> str | None:
    completed = subprocess.run(args, cwd=ROOT, check=False, text=True, capture_output=True)
    if completed.returncode != 0:
        return None
    return str(completed.stdout).strip()


def parse_version(version: str) -> tuple[int, int, int]:
    if not VERSION_RE.match(version):
        raise SystemExit(f"invalid version {version!r}; expected X.Y.Z integers")
    major, minor, patch = (int(part) for part in version.split("."))
    return major, minor, patch


def read_version(pyproject: Path) -> str:
    return read_version_text(pyproject.read_text(encoding="utf-8"), str(pyproject))


def read_version_text(text: str, label: str = "pyproject.toml") -> str:
    m = re.search(r'^version = "([^"]+)"', text, re.M)
    if not m:
        raise SystemExit(f"no version field in {label}")
    return m.group(1)


def bump(version: str, part: str) -> str:
    major, minor, patch = parse_version(version)
    if part == "major":
        return f"{major + 1}.0.0"
    if part == "minor":
        return f"{major}.{minor + 1}.0"
    if part == "patch":
        return f"{major}.{minor}.{patch + 1}"
    raise SystemExit(f"unknown bump part {part!r}; expected major, minor, or patch")


def write_version(pyproject: Path, new_version: str) -> None:
    text = pyproject.read_text(encoding="utf-8")
    text = re.sub(r'^version = "[^"]+"', f'version = "{new_version}"', text, count=1, flags=re.M)
    pyproject.write_text(text, encoding="utf-8")


def sync_lockfiles(
    versions: Mapping[str, str],
    lockfiles: Sequence[Path] = LOCKFILES,
) -> list[Path]:
    changed: list[Path] = []
    for lockfile in lockfiles:
        if not lockfile.exists():
            continue
        original = lockfile.read_text(encoding="utf-8")
        updated = original
        for package, version in versions.items():
            pypi_name = PACKAGE_PYPI_NAMES[package]
            pattern = re.compile(
                rf'(^\[\[package\]\]\nname = "{re.escape(pypi_name)}"\nversion = ")([^"]+)("\nsource = \{{ editable = )',
                re.M,
            )
            updated = pattern.sub(rf"\g<1>{version}\g<3>", updated)
        if updated != original:
            lockfile.write_text(updated, encoding="utf-8")
            changed.append(lockfile)
    return changed


def read_lockfile_versions(
    lockfiles: Sequence[Path] = LOCKFILES,
) -> dict[str, dict[str, str]]:
    result: dict[str, dict[str, str]] = {}
    reverse_names = {pypi: pkg for pkg, pypi in PACKAGE_PYPI_NAMES.items()}
    pattern = re.compile(
        r'^\[\[package\]\]\nname = "([^"]+)"\nversion = "([^"]+)"\nsource = \{ editable = ',
        re.M,
    )
    for lockfile in lockfiles:
        if not lockfile.exists():
            continue
        rel = str(lockfile.relative_to(ROOT)) if lockfile.is_relative_to(ROOT) else str(lockfile)
        found: dict[str, str] = {}
        for name, version in pattern.findall(lockfile.read_text(encoding="utf-8")):
            pkg = reverse_names.get(name)
            if pkg is not None:
                found[pkg] = version
        if found:
            result[rel] = found
    return result


def _split_package_notes(body: str) -> dict[str, str]:
    titles = "|".join(re.escape(title) for title in PACKAGE_CHANGELOG_TITLES.values())
    matches = list(
        re.finditer(rf"^### ({titles})\n(.*?)(?=^### (?:{titles})\n|\Z)", body, re.M | re.S)
    )
    if not matches:
        raise SystemExit(
            "Unreleased notes must be grouped under ### Core, ### Browser MCP, or ### CLI"
        )
    notes = {title: content.strip() for title, content in (m.groups() for m in matches)}
    if len(notes) != len(matches):
        raise SystemExit("Unreleased package headings must not be repeated")
    return {package: notes.get(title, "") for package, title in PACKAGE_CHANGELOG_TITLES.items()}


def _extract_unreleased_notes(changelog_text: str) -> dict[str, str]:
    m = re.search(r"## \[Unreleased\]\n(.*?)(?=\n## \[|\Z)", changelog_text, re.S)
    if not m:
        return dict.fromkeys(PACKAGES, "")
    body = m.group(1).strip("\n")
    if not body.strip():
        return dict.fromkeys(PACKAGES, "")
    titles = "|".join(re.escape(title) for title in PACKAGE_CHANGELOG_TITLES.values())
    matches = list(
        re.finditer(rf"^### ({titles})\n(.*?)(?=^### (?:{titles})\n|\Z)", body, re.M | re.S)
    )
    if not matches:
        return dict.fromkeys(PACKAGES, "")
    notes = {title: content.strip() for title, content in (match.groups() for match in matches)}
    return {package: notes.get(title, "") for package, title in PACKAGE_CHANGELOG_TITLES.items()}


def _format_unreleased(notes: Mapping[str, str]) -> str:
    blocks = [
        f"### {PACKAGE_CHANGELOG_TITLES[package]}\n\n{body}"
        for package, body in notes.items()
        if body
    ]
    return "## [Unreleased]" + ("\n\n" + "\n\n".join(blocks) if blocks else "")


def _changelog_heading(package: str, version: str) -> str:
    return f"{package} v{version}"


def _validate_unreleased_notes(versions: Mapping[str, str]) -> None:
    if not versions:
        raise SystemExit("no release versions supplied")
    unknown = set(versions) - set(PACKAGES)
    if unknown:
        raise SystemExit(f"unknown packages: {', '.join(sorted(unknown))}")
    text = CHANGELOG.read_text(encoding="utf-8")
    m = re.search(r"## \[Unreleased\]\n(.*?)(?=\n## \[|\Z)", text, re.S)
    if not m:
        raise SystemExit("CHANGELOG.md has no [Unreleased] section to cut")
    notes = _split_package_notes(m.group(1).strip("\n"))
    missing = [package for package in versions if not notes[package]]
    if missing:
        raise SystemExit(
            f"each released package needs notes in the Unreleased section (missing: {', '.join(missing)})"
        )


def cut_changelog(versions: Mapping[str, str]) -> None:
    _validate_unreleased_notes(versions)
    text = CHANGELOG.read_text(encoding="utf-8")
    today = datetime.date.today().isoformat()
    m = re.search(r"## \[Unreleased\]\n(.*?)(?=\n## \[|\Z)", text, re.S)
    assert m is not None
    notes = _split_package_notes(m.group(1).strip("\n"))
    selected = {package: notes[package] for package in versions}
    sections = "\n\n".join(
        f"## [{_changelog_heading(package, version)}] - {today}\n\n{selected[package]}"
        for package, version in versions.items()
    )
    remaining = {package: body for package, body in notes.items() if package not in versions}
    new_section = f"{_format_unreleased(remaining)}\n\n{sections}\n"
    text = text[: m.start()] + new_section + text[m.end() :]
    CHANGELOG.write_text(text, encoding="utf-8")


def changelog_section(package: str, version: str) -> str | None:
    text = CHANGELOG.read_text(encoding="utf-8")
    heading = re.escape(_changelog_heading(package, version))
    m = re.search(rf"## \[{heading}\].*?\n(.*?)(?=\n## \[|\Z)", text, re.S)
    return m.group(1).strip() if m else None


def write_github_output(key: str, value: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(f"{key}={value}\n")


def parse_prepare_targets(
    raw_specs: Sequence[str],
    current_versions: Mapping[str, str],
    *,
    allow_same_version: bool = False,
) -> dict[str, str]:
    tokens: list[str] = []
    for item in raw_specs:
        for part in re.split(r"[\s,]+", item.strip()):
            if part:
                tokens.append(part)
    if not tokens:
        raise SystemExit("expected <package> <bump> or package=X.Y.Z / package:bump targets")

    parsed: dict[str, str] = {}
    if len(tokens) == 2 and tokens[0] in (*PACKAGES, "all") and tokens[1] in BUMP_PARTS:
        names = list(PACKAGES) if tokens[0] == "all" else [tokens[0]]
        for name in names:
            parsed[name] = bump(current_versions[name], tokens[1])
    else:
        for token in tokens:
            if "=" in token:
                name, raw_value = token.split("=", 1)
                if name not in PACKAGES:
                    raise SystemExit(f"unknown package {name!r} in target {token!r}")
                if name in parsed:
                    raise SystemExit(f"duplicate target for package {name!r}")
                new_tuple = parse_version(raw_value)
                cur_tuple = parse_version(current_versions[name])
                if new_tuple < cur_tuple or (new_tuple == cur_tuple and not allow_same_version):
                    raise SystemExit(
                        f"{name} target {raw_value} must be greater than current {current_versions[name]}"
                    )
                parsed[name] = raw_value
            elif ":" in token:
                name, part = token.split(":", 1)
                if name not in PACKAGES:
                    raise SystemExit(f"unknown package {name!r} in target {token!r}")
                if part not in BUMP_PARTS:
                    raise SystemExit(f"invalid bump {part!r} in target {token!r}")
                if name in parsed:
                    raise SystemExit(f"duplicate target for package {name!r}")
                parsed[name] = bump(current_versions[name], part)
            else:
                raise SystemExit(
                    f"invalid target {token!r}; use <pkg>=<X.Y.Z>, <pkg>:<bump>, or <pkg> <bump>"
                )

    return {name: parsed[name] for name in PACKAGES if name in parsed}


def release_branch_name(versions: Mapping[str, str], *, legacy_all: bool = False) -> str:
    if legacy_all and set(versions) == set(PACKAGES):
        return f"release/all-v{versions['core']}"
    if len(versions) == 1:
        name, version = next(iter(versions.items()))
        return f"release/{name}-v{version}"
    joined = "-".join(f"{name}-v{version}" for name, version in versions.items())
    return f"release/{joined}"


def _ensure_prepare_worktree_clean() -> None:
    status = run("git", "status", "--porcelain", "--untracked-files=no")
    if not status:
        return
    dirty_paths = [line[3:].strip() for line in status.splitlines() if line.strip()]
    disallowed = [path for path in dirty_paths if path != "CHANGELOG.md"]
    if disallowed:
        raise SystemExit(
            f"working tree has uncommitted changes outside CHANGELOG.md: {', '.join(disallowed)}"
        )


def cmd_prepare(args: argparse.Namespace) -> None:
    raw_specs: list[str] = []
    if args.targets:
        raw_specs.append(args.targets)
    raw_specs.extend(args.spec)

    old_versions = {name: read_version(path) for name, path in PACKAGES.items()}
    legacy_all = (
        not args.targets
        and len(args.spec) == 2
        and args.spec[0] == "all"
        and args.spec[1] in BUMP_PARTS
    )
    new_versions = parse_prepare_targets(
        raw_specs,
        old_versions,
        allow_same_version=args.allow_same_version,
    )
    branch = release_branch_name(new_versions, legacy_all=legacy_all)
    release_labels = ", ".join(f"{name} v{version}" for name, version in new_versions.items())

    if args.dry_run:
        print(f"branch: {branch}")
        for name, version in new_versions.items():
            print(f"  {name}: {old_versions[name]} -> {version}")
        return

    _ensure_prepare_worktree_clean()
    _validate_unreleased_notes(new_versions)
    starting_branch = run_optional("git", "symbolic-ref", "--short", "HEAD")

    run("git", "checkout", "-b", branch)
    try:
        for name, version in new_versions.items():
            write_version(PACKAGES[name], version)
        changed_locks = sync_lockfiles(new_versions)
        cut_changelog(new_versions)
        staged = [*(str(PACKAGES[name]) for name in new_versions), str(CHANGELOG)]
        staged.extend(str(lock) for lock in changed_locks)
        run("git", "add", *staged)
        run("git", "commit", "-m", f"chore(release): {release_labels}")
        push_args = ["git", "push", "-u", "origin", branch]
        if args.no_verify:
            push_args.insert(2, "--no-verify")
        run(*push_args)
        pr_url = run(
            "gh",
            "pr",
            "create",
            "--base",
            "main",
            "--head",
            branch,
            "--title",
            f"Release {release_labels}",
            "--body",
            "\n\n".join(
                f"## {name} v{version}\n\n{changelog_section(name, version)}"
                for name, version in new_versions.items()
            ),
        )
    finally:
        if not os.environ.get("GITHUB_ACTIONS") and starting_branch and starting_branch != branch:
            run_optional("git", "checkout", starting_branch)

    print(
        "Opened release PR: "
        + ", ".join(f"{name} {old_versions[name]} -> {new_versions[name]}" for name in new_versions)
    )
    if pr_url:
        print(pr_url)


def cmd_publish(_: argparse.Namespace) -> None:
    force = {p.strip() for p in os.environ.get("FORCE_PACKAGES", "").split(",") if p.strip()}
    unknown_force = force - set(PACKAGES)
    if unknown_force:
        raise SystemExit(f"unknown FORCE_PACKAGES: {', '.join(sorted(unknown_force))}")

    existing_tags = set(run("git", "tag", "--list").splitlines())
    released: list[str] = []
    for name, pyproject in PACKAGES.items():
        version = read_version(pyproject)
        tag = f"{name}-v{version}"
        notes = changelog_section(name, version)
        if notes is None:
            print(f"Skipping {tag}: no changelog entry found (pre-existing version)")
            continue
        if tag in existing_tags:
            if name in force:
                print(f"Re-publishing {tag} (tag already exists; FORCE_PACKAGES)")
                released.append(name)
            continue
        run("git", "tag", tag)
        run("git", "push", "origin", tag)
        run("gh", "release", "create", tag, "--title", f"{name} v{version}", "--notes", notes)
        print(f"Published {tag}")
        released.append(name)

    packages_csv = ",".join(released)
    write_github_output("packages", packages_csv)
    print(f"released_packages={packages_csv or '(none)'}")

    if released and not force:
        run("git", "fetch", "origin", "develop")
        run("git", "checkout", "-B", "develop", "origin/develop")
        run("git", "merge", "--no-edit", "origin/main")
        run("git", "push", "origin", "develop")


def fetch_pypi_info(pypi_name: str, timeout: float = 10.0) -> dict[str, Any]:
    url = f"https://pypi.org/pypi/{pypi_name}/json"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    info = payload.get("info", {})
    return {
        "version": str(info.get("version", "")),
        "requires_dist": list(info.get("requires_dist") or []),
    }


def _normalize_dep_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _parse_version_tuple(raw: str) -> tuple[int, ...]:
    parts = [int(p) for p in raw.split(".")]
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def _extract_dep_bounds(
    requirements: Sequence[str],
) -> dict[str, list[tuple[str, tuple[int, ...]]]]:
    bounds: dict[str, list[tuple[str, tuple[int, ...]]]] = {}
    for req in requirements:
        head, _, marker = req.partition(";")
        if "extra ==" in marker:
            continue
        name_match = REQ_NAME_RE.match(head)
        if not name_match:
            continue
        dep = _normalize_dep_name(name_match.group(1))
        spec = head[name_match.end() :]
        if spec.startswith("["):
            close = spec.find("]")
            if close != -1:
                spec = spec[close + 1 :]
        parsed = [(op, _parse_version_tuple(ver)) for op, ver in SPEC_BOUND_RE.findall(spec)]
        if parsed:
            bounds.setdefault(dep, []).extend(parsed)
    return bounds


def _bounds_conflict(
    left: Sequence[tuple[str, tuple[int, ...]]],
    right: Sequence[tuple[str, tuple[int, ...]]],
) -> bool:
    combined = [*left, *right]
    low: tuple[tuple[int, ...], bool] | None = None
    high: tuple[tuple[int, ...], bool] | None = None
    for op, ver in combined:
        if op == "==":
            cand_low = (ver, True)
            cand_high = (ver, True)
        elif op == ">=":
            cand_low = (ver, True)
            cand_high = None
        elif op == ">":
            cand_low = (ver, False)
            cand_high = None
        elif op == "<=":
            cand_low = None
            cand_high = (ver, True)
        elif op == "<":
            cand_low = None
            cand_high = (ver, False)
        else:
            continue
        if cand_low is not None and (
            low is None or cand_low[0] > low[0] or (cand_low[0] == low[0] and not cand_low[1])
        ):
            low = cand_low
        if cand_high is not None and (
            high is None or cand_high[0] < high[0] or (cand_high[0] == high[0] and not cand_high[1])
        ):
            high = cand_high
    if low is None or high is None:
        return False
    if low[0] > high[0]:
        return True
    return low[0] == high[0] and not (low[1] and high[1])


def detect_pin_conflicts(
    develop_deps: Mapping[str, Sequence[str]],
    pypi_deps: Mapping[str, Sequence[str]],
    pypi_versions: Mapping[str, str],
) -> list[str]:
    conflicts: list[str] = []
    dev_bounds = {pkg: _extract_dep_bounds(reqs) for pkg, reqs in develop_deps.items()}
    live_bounds = {pkg: _extract_dep_bounds(reqs) for pkg, reqs in pypi_deps.items()}

    for pkg_a in PACKAGES:
        for pkg_b in PACKAGES:
            if pkg_a == pkg_b:
                continue
            shared = set(dev_bounds[pkg_a]) & set(live_bounds[pkg_b])
            for dep in sorted(shared):
                if _bounds_conflict(dev_bounds[pkg_a][dep], live_bounds[pkg_b][dep]):
                    conflicts.append(
                        f"{pkg_a} (origin/develop) and {pkg_b} (live PyPI) conflict on {dep}"
                    )

    cli_dev = dev_bounds["cli"]
    for dep_pkg in ("core", "browser"):
        dep_name = _normalize_dep_name(PACKAGE_PYPI_NAMES[dep_pkg])
        live_ver = pypi_versions.get(dep_pkg)
        if not live_ver or dep_name not in cli_dev:
            continue
        live_tuple = _parse_version_tuple(live_ver)
        if _bounds_conflict(cli_dev[dep_name], [("==", live_tuple)]):
            conflicts.append(
                f"cli (origin/develop) requires {dep_name} incompatible with live PyPI {live_ver}"
            )
    return conflicts


def _classify_package(commits: Sequence[str]) -> str:
    if not commits:
        return "no_release_needed"
    if all(OPTIONAL_SUBJECT_RE.match(line) for line in commits):
        return "optional"
    return "needs_release"


def _compute_code_tree_stamp(ref: str = "origin/develop") -> str | None:
    listing = run_optional("git", "ls-tree", "-r", ref)
    if listing is None:
        return None
    digest = hashlib.sha256()
    for line in listing.splitlines():
        meta, _, path = line.partition("\t")
        if not path or path in CI_IGNORED_EXACT or path.startswith(CI_IGNORED_PREFIXES):
            continue
        digest.update(f"{meta}\t{path}\n".encode())
    return digest.hexdigest()


def _resolve_package_tag(
    pkg: str, live_version: str, all_tags: set[str]
) -> tuple[str | None, bool]:
    exact = f"{pkg}-v{live_version}"
    if exact in all_tags:
        return exact, False
    candidates = [t for t in all_tags if t.startswith(f"{pkg}-v")]
    if not candidates:
        return None, True

    def _tag_key(tag: str) -> tuple[int, int, int]:
        raw = tag.removeprefix(f"{pkg}-v")
        return parse_version(raw) if VERSION_RE.match(raw) else (0, 0, 0)

    return max(candidates, key=_tag_key), True


def cmd_status(args: argparse.Namespace) -> None:
    if not args.no_fetch:
        run("git", "fetch", "origin", "develop", "main", "--tags")

    with ThreadPoolExecutor(max_workers=len(PACKAGES)) as pool:
        futures = {
            pkg: pool.submit(fetch_pypi_info, pypi) for pkg, pypi in PACKAGE_PYPI_NAMES.items()
        }
        pypi_info = {pkg: fut.result() for pkg, fut in futures.items()}

    all_tags = set(run("git", "tag", "--list").splitlines())
    dev_changelog_text = run_optional("git", "show", "origin/develop:CHANGELOG.md") or ""
    dev_unreleased = _extract_unreleased_notes(dev_changelog_text)
    local_unreleased = _extract_unreleased_notes(CHANGELOG.read_text(encoding="utf-8"))

    develop_deps: dict[str, list[str]] = {}
    packages_report: dict[str, dict[str, Any]] = {}
    resolved_tags: list[str] = []

    for pkg, pyproject in PACKAGES.items():
        rel = str(pyproject.relative_to(ROOT))
        dev_toml_text = run("git", "show", f"origin/develop:{rel}")
        dev_toml = tomllib.loads(dev_toml_text)
        dev_version = str(dev_toml["project"]["version"])
        working_version = read_version(pyproject)
        develop_deps[pkg] = list(dev_toml["project"].get("dependencies", []))
        live_version = pypi_info[pkg]["version"]
        tag, tag_missing = _resolve_package_tag(pkg, live_version, all_tags)
        if tag is not None:
            resolved_tags.append(tag)
            log_out = (
                run_optional(
                    "git",
                    "log",
                    "--oneline",
                    f"{tag}..origin/develop",
                    "--",
                    *PACKAGE_SHIPPED_PATHS[pkg],
                )
                or ""
            )
            stat_out = (
                run_optional(
                    "git",
                    "diff",
                    "--stat",
                    f"{tag}..origin/develop",
                    "--",
                    *PACKAGE_SHIPPED_PATHS[pkg],
                )
                or ""
            )
            main_out = (
                run_optional(
                    "git",
                    "log",
                    "--oneline",
                    f"{tag}..origin/main",
                    "--",
                    *PACKAGE_SHIPPED_PATHS[pkg],
                )
                or ""
            )
        else:
            log_out = ""
            stat_out = ""
            main_out = ""

        commits = [line for line in log_out.splitlines() if line.strip()]
        main_unpublished = [line for line in main_out.splitlines() if line.strip()]
        classification = _classify_package(commits)

        packages_report[pkg] = {
            "pypi_name": PACKAGE_PYPI_NAMES[pkg],
            "live_version": live_version,
            "develop_version": dev_version,
            "working_version": working_version,
            "tag": tag,
            "tag_missing": tag_missing,
            "classification": classification,
            "commits": commits,
            "diff_stat": stat_out,
            "main_unpublished": main_unpublished,
            "unreleased_develop": bool(dev_unreleased[pkg]),
            "unreleased_local": bool(local_unreleased[pkg]),
            "next_versions": {
                "minor": bump(live_version, "patch"),
                "medium": bump(live_version, "minor"),
                "major": bump(live_version, "major"),
            },
        }

    pin_conflicts = detect_pin_conflicts(
        develop_deps,
        {pkg: pypi_info[pkg]["requires_dist"] for pkg in PACKAGES},
        {pkg: pypi_info[pkg]["version"] for pkg in PACKAGES},
    )

    lock_versions = read_lockfile_versions()
    lock_drift: list[str] = []
    for lock_rel, entries in lock_versions.items():
        for pkg, lock_ver in entries.items():
            dev_ver = packages_report[pkg]["develop_version"]
            if lock_ver != dev_ver:
                lock_drift.append(f"{lock_rel}: {pkg} is {lock_ver} (origin/develop is {dev_ver})")

    oldest_tag: str | None = None
    if resolved_tags:
        dated: list[tuple[int, str]] = []
        for tag in resolved_tags:
            ts_str = run_optional("git", "log", "-1", "--format=%ct", tag)
            if ts_str and ts_str.isdigit():
                dated.append((int(ts_str), tag))
        if dated:
            oldest_tag = min(dated)[1]
    merged_prs: list[str] = []
    if oldest_tag:
        merges_out = (
            run_optional("git", "log", "--merges", "--oneline", f"{oldest_tag}..origin/develop")
            or ""
        )
        merged_prs = [line for line in merges_out.splitlines() if "Merge pull request #" in line]

    git_dir = Path(run("git", "rev-parse", "--git-dir"))
    if not git_dir.is_absolute():
        git_dir = ROOT / git_dir
    stamp_file = git_dir / "ci-stamp"
    expected_stamp = _compute_code_tree_stamp("origin/develop")
    recorded_stamp = stamp_file.read_text(encoding="utf-8").strip() if stamp_file.exists() else ""
    ci_stamp_matches = bool(expected_stamp and recorded_stamp == expected_stamp)

    payload = {
        "packages": packages_report,
        "pin_conflicts": pin_conflicts,
        "lock_drift": lock_drift,
        "merged_prs": merged_prs,
        "ci_stamp_matches_origin_develop": ci_stamp_matches,
        "unreleased_notes_local": local_unreleased,
    }

    if args.json:
        print(json.dumps(payload, indent=2))
        return

    print(
        "| Package | PyPI | origin/develop | Status | Next (minor / medium / major) | Unreleased |"
    )
    print("|---|---|---|---|---|---|")
    for pkg, info in packages_report.items():
        ver_note = info["develop_version"]
        if ver_note != info["live_version"]:
            ver_note += " (differs)"
        nxt = info["next_versions"]
        unrel = "yes" if info["unreleased_local"] else "missing"
        print(
            f"| `{pkg}` | `{info['live_version']}` | `{ver_note}` | "
            f"**{info['classification']}** ({len(info['commits'])} commits) | "
            f"`{nxt['minor']}` / `{nxt['medium']}` / `{nxt['major']}` | {unrel} |"
        )

    for pkg, info in packages_report.items():
        if info["commits"]:
            print(f"\n### {pkg} commits since {info['tag']}")
            for line in info["commits"]:
                print(f"- {line}")
        if info["main_unpublished"]:
            print(f"\n### {pkg} unpublished on origin/main")
            for line in info["main_unpublished"]:
                print(f"- {line}")

    if pin_conflicts:
        print("\n### Pin conflicts")
        for conflict in pin_conflicts:
            print(f"- {conflict}")

    if lock_drift:
        print("\n### Lockfile drift")
        for item in lock_drift:
            print(f"- {item}")

    if merged_prs:
        print(f"\n### Merged PRs since {oldest_tag}")
        for line in merged_prs:
            print(f"- {line}")

    print(f"\nLocal CI stamp matches origin/develop: {'yes' if ci_stamp_matches else 'no'}")


def cmd_verify(args: argparse.Namespace) -> None:
    expected: dict[str, str] = {}
    for item in args.targets:
        for token in re.split(r"[\s,]+", item.strip()):
            if not token:
                continue
            if "=" not in token:
                raise SystemExit(f"expected <package>=<X.Y.Z>, got {token!r}")
            pkg, ver = token.split("=", 1)
            if pkg not in PACKAGES:
                raise SystemExit(f"unknown package {pkg!r}")
            parse_version(ver)
            expected[pkg] = ver
    if not expected:
        raise SystemExit("supply at least one <package>=<X.Y.Z> target")

    deadline = time.monotonic() + args.timeout
    last_seen: dict[str, str] = {}
    while True:
        with ThreadPoolExecutor(max_workers=len(expected)) as pool:
            futures = {
                pkg: pool.submit(fetch_pypi_info, PACKAGE_PYPI_NAMES[pkg]) for pkg in expected
            }
            for pkg, fut in futures.items():
                try:
                    last_seen[pkg] = fut.result()["version"]
                except Exception as exc:
                    last_seen[pkg] = f"error: {exc}"
        if all(last_seen.get(pkg) == ver for pkg, ver in expected.items()):
            for pkg, ver in expected.items():
                pypi_name = PACKAGE_PYPI_NAMES[pkg]
                print(f"OK {pkg}: {ver} (https://pypi.org/project/{pypi_name}/{ver}/)")
            return
        if time.monotonic() >= deadline:
            summary = ", ".join(
                f"{pkg}: expected {ver}, got {last_seen.get(pkg)}" for pkg, ver in expected.items()
            )
            raise SystemExit(f"timed out waiting for PyPI: {summary}")
        time.sleep(args.interval)


def main() -> None:
    parser = argparse.ArgumentParser(prog="release.py")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_status = sub.add_parser("status")
    p_status.add_argument("--json", action="store_true")
    p_status.add_argument("--no-fetch", action="store_true")
    p_status.set_defaults(func=cmd_status)

    p_prepare = sub.add_parser("prepare")
    p_prepare.add_argument("spec", nargs="*")
    p_prepare.add_argument("--targets", default="")
    p_prepare.add_argument("--allow-same-version", action="store_true")
    p_prepare.add_argument("--no-verify", action="store_true")
    p_prepare.add_argument("--dry-run", action="store_true")
    p_prepare.set_defaults(func=cmd_prepare)

    p_publish = sub.add_parser("publish")
    p_publish.set_defaults(func=cmd_publish)

    p_verify = sub.add_parser("verify")
    p_verify.add_argument("targets", nargs="+")
    p_verify.add_argument("--timeout", type=float, default=180.0)
    p_verify.add_argument("--interval", type=float, default=5.0)
    p_verify.set_defaults(func=cmd_verify)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()

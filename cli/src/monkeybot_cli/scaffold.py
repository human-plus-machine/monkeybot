"""Workspace scaffolding from CLI-packaged ``scaffold_defaults``."""

from __future__ import annotations

import re
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import Any, Final

import yaml

from monkeybot_cli.compat import COMPATIBLE_CORE_RANGE
from monkeybot_cli.extras_catalog import normalize_extra_token, provider_extra_name

_DEFAULTS_PKG: Final = "monkeybot_cli.scaffold_defaults"
# Matches packaged monkeybot.example.yaml default when ``--provider`` is omitted.
_DEFAULT_PROVIDER: Final = "gemini"

TEMPLATES: Final[tuple[str, ...]] = ("default", "coding")
DEFAULT_TEMPLATE: Final = "default"
_TEMPLATES_DIR: Final = "templates"
_OVERRIDES_FILE: Final = "monkeybot.overrides.yaml"
# Files a template replaces in the base bundle (same output names).
_TEMPLATE_FILES: Final[tuple[str, ...]] = ("AGENT.md", "command_allowlist.yaml", "permissions.yaml")
# Extra packaged directories copied under monkeybot_config/ (coding personas and modes).
_TEMPLATE_CONFIG_DIRS: Final[dict[str, tuple[str, ...]]] = {
    "coding": ("modes", "agents"),
}

# (filename in packaged defaults, output name under <dest>/monkeybot_config/)
_CONFIG_BUNDLE: Final[tuple[tuple[str, str], ...]] = (
    ("monkeybot.example.yaml", "monkeybot.example.yaml"),
    ("mcp.json", "mcp.json"),
    ("command_allowlist.yaml", "command_allowlist.yaml"),
    ("permissions.yaml", "permissions.yaml"),
    ("AGENT.md", "AGENT.md"),
    ("otel-collector.example.yaml", "otel-collector.example.yaml"),
    ("opensandbox.docker.toml", "opensandbox.docker.toml"),
)

# Reference copies — safe to overwrite on refresh. Live security/persona files are not.
_REFRESH_OVERWRITE: Final[tuple[str, ...]] = (
    "monkeybot.example.yaml",
    "otel-collector.example.yaml",
)
_REFRESH_SKIP_MONKEYBOT_KEYS: Final[frozenset[str]] = frozenset({"model"})
_MISSING_YAML_BANNER: Final = (
    "\n# Added by `monkeybot refresh` from current CLI packaged defaults.\n"
)


def _validate_template(template: str) -> str:
    if template not in TEMPLATES:
        raise ValueError(f"unknown template {template!r}; choose from {', '.join(TEMPLATES)}")
    return template


def _template_resource(template: str, name: str) -> Traversable:
    return resources.files(_DEFAULTS_PKG) / _TEMPLATES_DIR / template / name


def _config_bundle(template: str = DEFAULT_TEMPLATE) -> tuple[tuple[Traversable, str], ...]:
    """``(source, output name)`` pairs for ``monkeybot_config/``, with template overlays applied."""
    _validate_template(template)
    out: list[tuple[Traversable, str]] = []
    for src_name, dest_name in _CONFIG_BUNDLE:
        if template != DEFAULT_TEMPLATE and dest_name in _TEMPLATE_FILES:
            out.append((_template_resource(template, dest_name), dest_name))
        else:
            out.append((resources.files(_DEFAULTS_PKG) / src_name, dest_name))
    return tuple(out)


def _deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in overlay.items():
        current = merged.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            merged[key] = _deep_merge(current, value)
        else:
            merged[key] = value
    return merged


def _template_overrides(template: str) -> dict[str, Any]:
    if template == DEFAULT_TEMPLATE:
        return {}
    resource = _template_resource(template, _OVERRIDES_FILE)
    if not resource.is_file():
        return {}
    loaded = yaml.safe_load(resource.read_text(encoding="utf-8"))
    return loaded if isinstance(loaded, dict) else {}


def _install_file(dest: Path, src: Traversable, *, force: bool) -> str:
    # ponytail: read_bytes() avoids resources.as_file() temp-file lifetime issue in zip distributions
    if dest.exists() and not force:
        return "skipped"
    existed = dest.exists()
    dest.write_bytes(src.read_bytes())
    return "overwritten" if existed else "created"


def _install_template_config_dirs(cfg_dir: Path, template: str, *, force: bool) -> list[str]:
    """Copy a template's extra config directories, skipping existing files unless ``force``."""
    lines: list[str] = []
    for dirname in _TEMPLATE_CONFIG_DIRS.get(template, ()):
        src = _template_resource(template, dirname)
        if not src.is_dir():
            continue
        dest_dir = cfg_dir / dirname
        dest_dir.mkdir(parents=True, exist_ok=True)
        children = sorted(
            (child for child in src.iterdir() if child.is_file()),
            key=lambda item: item.name,
        )
        for child in children:
            status = _install_file(dest_dir / child.name, child, force=force)
            lines.append(f"  monkeybot_config/{dirname}/{child.name}: {status}")
    return lines


def install_config_bundle(
    cfg_dir: Path, *, force: bool, template: str = DEFAULT_TEMPLATE
) -> list[str]:
    """Copy packaged defaults (with ``template`` overlays) into ``cfg_dir``; return report lines."""
    cfg_dir.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    for source, dest_name in _config_bundle(template):
        status = _install_file(cfg_dir / dest_name, source, force=force)
        lines.append(f"  monkeybot_config/{dest_name}: {status}")
    lines.extend(_install_template_config_dirs(cfg_dir, template, force=force))
    return lines


def write_active_config(
    cfg_dir: Path,
    *,
    provider: str | None = None,
    model: str | None = None,
    force: bool = False,
    template: str = DEFAULT_TEMPLATE,
) -> str:
    """Create or update ``monkeybot.yaml`` from the packaged example.

    A non-default ``template`` deep-merges its ``monkeybot.overrides.yaml`` over the example
    when the file is (re)created; an existing config is never re-templated.
    """
    _validate_template(template)
    active = cfg_dir / "monkeybot.yaml"
    if active.exists() and not force:
        if provider or model:
            doc = yaml.safe_load(active.read_text(encoding="utf-8")) or {}
            if not isinstance(doc, dict):
                doc = {}
            model_sec = doc.setdefault("model", {})
            if isinstance(model_sec, dict):
                if provider:
                    model_sec["provider"] = provider
                if model:
                    model_sec["name"] = model
            active.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
            return "updated (provider/model)"
        return "skipped"
    existed = active.exists()
    example_text = (resources.files(_DEFAULTS_PKG) / "monkeybot.example.yaml").read_text(
        encoding="utf-8"
    )
    active.write_text(example_text, encoding="utf-8")
    overrides = _template_overrides(template)
    if provider or model or overrides:
        doc = yaml.safe_load(active.read_text(encoding="utf-8")) or {}
        if isinstance(doc, dict):
            doc = _deep_merge(doc, overrides)
            model_sec = doc.setdefault("model", {})
            if isinstance(model_sec, dict):
                if provider:
                    model_sec["provider"] = provider
                if model:
                    model_sec["name"] = model
            active.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    if existed:
        return "overwritten"
    if provider or model or overrides:
        return "created"
    return "created (from monkeybot.example.yaml)"


def ensure_memory(dest: Path, *, force: bool) -> list[str]:
    palace = dest / "memory" / "mempalace"
    palace.mkdir(parents=True, exist_ok=True)
    identity = palace / "identity.txt"
    if not identity.exists() or force:
        identity.write_text(
            f"## L0 — IDENTITY\nI am {dest.name}, a MonkeyBot agent.\n",
            encoding="utf-8",
        )
        return [f"  memory/mempalace/: {'overwritten' if force else 'created'}"]
    return ["  memory/mempalace/: skipped"]


def ensure_workspace(dest: Path, *, force: bool) -> list[str]:
    """Create the writable workspace and a separate trusted skills root."""
    lines: list[str] = []
    workspace = dest / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    gitkeep = workspace / ".gitkeep"
    if not gitkeep.exists() or force:
        gitkeep.touch(exist_ok=True)
        lines.append(
            f"  workspace/.gitkeep: {'overwritten' if force and gitkeep.exists() else 'created'}"
        )
    else:
        lines.append("  workspace/.gitkeep: skipped")

    for rel in (
        "browser/playbooks",
        "browser/Screenshots",
        "generated-media/images",
        "generated-media/video",
    ):
        path = workspace / rel
        path.mkdir(parents=True, exist_ok=True)
        lines.append(f"  workspace/{rel}/: ensured")

    dest.joinpath("skills").mkdir(parents=True, exist_ok=True)
    return lines


def ensure_coding_plan_dir(dest: Path) -> list[str]:
    """Create the durable plan directory the coding template writes into."""
    plans = dest / "workspace" / ".monkeybot" / "plans"
    plans.mkdir(parents=True, exist_ok=True)
    gitkeep = plans / ".gitkeep"
    if gitkeep.exists():
        return ["  workspace/.monkeybot/plans/.gitkeep: skipped"]
    gitkeep.touch()
    return ["  workspace/.monkeybot/plans/.gitkeep: created"]


def install_browser_skill(dest: Path, *, force: bool) -> str:
    """Install the bundled, trusted browser procedure into ``skills/browser``."""
    target = dest / "skills" / "browser" / "SKILL.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    return _install_file(
        target, resources.files(_DEFAULTS_PKG) / "browser" / "SKILL.md", force=force
    )


def install_image_generator_skill(dest: Path, *, force: bool) -> list[str]:
    """Install the Vertex image-generator skill (SKILL.md + generate_image.py)."""
    skill_dir = dest / "skills" / "image-generator"
    skill_dir.mkdir(parents=True, exist_ok=True)
    src = resources.files(_DEFAULTS_PKG) / "image-generator"
    lines: list[str] = []
    for name in ("SKILL.md", "generate_image.py"):
        status = _install_file(skill_dir / name, src / name, force=force)
        lines.append(f"  skills/image-generator/{name}: {status}")
    return lines


def install_loop_skill(dest: Path, *, force: bool) -> str:
    """Install the bundled, trusted scheduled-loop procedure into ``skills/loop``."""
    target = dest / "skills" / "loop" / "SKILL.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    return _install_file(target, resources.files(_DEFAULTS_PKG) / "loop" / "SKILL.md", force=force)


def install_goal_skill(dest: Path, *, force: bool) -> str:
    """Install the bundled native-goal procedure into ``skills/goal``."""
    target = dest / "skills" / "goal" / "SKILL.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    return _install_file(target, resources.files(_DEFAULTS_PKG) / "goal" / "SKILL.md", force=force)


def install_reframe_skill(dest: Path, *, force: bool) -> str:
    target = dest / "skills" / "reframe" / "SKILL.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    return _install_file(
        target, resources.files(_DEFAULTS_PKG) / "reframe" / "SKILL.md", force=force
    )


def install_sharpen_skill(dest: Path, *, force: bool) -> str:
    target = dest / "skills" / "sharpen" / "SKILL.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    return _install_file(
        target, resources.files(_DEFAULTS_PKG) / "sharpen" / "SKILL.md", force=force
    )


def install_env_example(dest: Path, *, force: bool) -> str:
    env_example = dest / ".env.example"
    if env_example.exists() and not force:
        return "skipped"
    existed = env_example.exists()
    _install_file(env_example, resources.files(_DEFAULTS_PKG) / "env.example", force=True)
    return "overwritten" if existed else "created"


def install_container_files(dest: Path, *, force: bool) -> list[str]:
    """Install a deployable agent image definition, never the repo demo image."""
    files = (("Dockerfile", "Dockerfile"), ("dockerignore", ".dockerignore"))
    lines: list[str] = []
    for source, target_name in files:
        target = dest / target_name
        status = _install_file(target, resources.files(_DEFAULTS_PKG) / source, force=force)
        lines.append(f"  {target_name}: {status}")
    return lines


def _sanitize_project_name(raw: str) -> str:
    name = re.sub(r"[^a-z0-9._-]+", "-", raw.strip().lower()).strip("-._")
    return name or "agent"


def collect_extras(
    *,
    provider: str | None = None,
    extras: list[str] | None = None,
) -> list[str]:
    """Return unique package extras: primary provider first, then extras."""
    ordered: list[str] = []
    seen: set[str] = set()

    def _add(extra: str | None) -> None:
        if not extra or extra in seen:
            return
        seen.add(extra)
        ordered.append(extra)

    effective = provider if provider is not None else _DEFAULT_PROVIDER
    _add(provider_extra_name(effective))
    for raw in extras or ():
        token = normalize_extra_token(raw)
        if token is not None:
            _add(token)
    return ordered


def monkeybot_requirement(
    *,
    provider: str | None = None,
    extras: list[str] | None = None,
) -> str:
    """Return a PyPI ``monkeybot`` / ``monkeybot[a,b]`` requirement string."""
    ordered = collect_extras(provider=provider, extras=extras)
    if ordered:
        return f"monkeybot[{','.join(ordered)}]{COMPATIBLE_CORE_RANGE}"
    return f"monkeybot{COMPATIBLE_CORE_RANGE}"


def monkeybot_dep_for_provider(provider: str | None) -> str:
    """Backward-compatible wrapper: provider-only requirement."""
    return monkeybot_requirement(provider=provider)


def write_agent_pyproject(
    dest: Path,
    *,
    provider: str | None = None,
    extras: list[str] | None = None,
    force: bool = False,
) -> str:
    """Write agent-project ``pyproject.toml`` with a PyPI ``monkeybot[…]`` dep."""
    path = dest / "pyproject.toml"
    if path.exists() and not force:
        return "skipped"
    existed = path.exists()
    # Sandbox + web search ship enabled in every generated agent config.
    dep = monkeybot_requirement(
        provider=provider,
        extras=["sandbox", "web-search", "memory", *(extras or [])],
    )
    name = _sanitize_project_name(dest.name)
    path.write_text(
        (
            "[project]\n"
            f'name = "{name}"\n'
            'version = "0.1.0"\n'
            'requires-python = ">=3.11"\n'
            "dependencies = [\n"
            f'  "{dep}",\n'
            '  "monkeybot-browser-mcp>=0.2.0,<1",\n'
            "]\n"
            "\n[tool.uv]\n"
            "package = false\n"
            "# browser-harness pins Pillow 12.3.0; 13 is the patched release.\n"
            'override-dependencies = ["pillow>=13"]\n'
        ),
        encoding="utf-8",
    )
    return "overwritten" if existed else "created"


def _load_mapping(path: Path) -> dict[str, Any]:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    return raw if isinstance(raw, dict) else {}


def _as_str_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if isinstance(item, str)]


def _list_extras(existing: list[str], template: list[str]) -> list[str]:
    present = set(template)
    return [item for item in existing if item not in present]


# Convenience prefixes written on first scaffold only; refresh must not re-add them
# to a file whose operator removed them.
_CREATE_ONLY_PREFIXES = frozenset({"./tests/", "./src/"})


def refresh_command_allowlist(cfg_dir: Path) -> str:
    """Rewrite from the packaged template, then re-append agent-only extras.

    Refresh always rewrites this file. Comments in a customized live copy are
    not preserved; agent-only list entries are merged onto the current template.
    """
    dest = cfg_dir / "command_allowlist.yaml"
    template = (resources.files(_DEFAULTS_PKG) / "command_allowlist.yaml").read_text(
        encoding="utf-8"
    )
    label = "monkeybot_config/command_allowlist.yaml"
    if not dest.exists():
        dest.write_text(template, encoding="utf-8")
        return f"  {label}: created"

    existing = _load_mapping(dest)
    tmpl = yaml.safe_load(template)
    tmpl_map = tmpl if isinstance(tmpl, dict) else {}
    merged = dict(tmpl_map)
    for key in ("allowed_commands", "allowed_path_prefixes", "deny_patterns"):
        extras = _list_extras(
            _as_str_list(existing.get(key)),
            _as_str_list(tmpl_map.get(key)),
        )
        base = _as_str_list(tmpl_map.get(key))
        if key == "allowed_path_prefixes":
            have = set(_as_str_list(existing.get(key)))
            base = [item for item in base if item not in _CREATE_ONLY_PREFIXES or item in have]
        merged[key] = [*base, *extras]
    text = yaml.safe_dump(
        merged,
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
    )
    if dest.read_text(encoding="utf-8") == text:
        return f"  {label}: unchanged"
    dest.write_text(text, encoding="utf-8")
    return f"  {label}: updated"


def refresh_permissions_if_default(cfg_dir: Path) -> str:
    """Overwrite permissions.yaml only when it still has the empty default ruleset."""
    dest = cfg_dir / "permissions.yaml"
    label = "monkeybot_config/permissions.yaml"
    src = resources.files(_DEFAULTS_PKG) / "permissions.yaml"
    if not dest.exists():
        dest.write_bytes(src.read_bytes())
        return f"  {label}: created"
    data = _load_mapping(dest)
    rules = data.get("rules")
    default = data.get("default", "allow")
    if default != "allow" or (rules not in ([], None)):
        return f"  {label}: skipped (customized)"
    dest.write_bytes(src.read_bytes())
    return f"  {label}: updated"


def refresh_monkeybot_yaml(cfg_dir: Path) -> str:
    """Append top-level keys that exist in the example but are missing from the live file."""
    dest = cfg_dir / "monkeybot.yaml"
    label = "monkeybot_config/monkeybot.yaml"
    if not dest.exists():
        return f"  {label}: skipped"
    example_text = (resources.files(_DEFAULTS_PKG) / "monkeybot.example.yaml").read_text(
        encoding="utf-8"
    )
    example = yaml.safe_load(example_text)
    if not isinstance(example, dict):
        return f"  {label}: skipped"
    existing = _load_mapping(dest)
    missing = {
        key: value
        for key, value in example.items()
        if key not in existing and key not in _REFRESH_SKIP_MONKEYBOT_KEYS
    }
    if not missing:
        return f"  {label}: unchanged"
    dumped = yaml.safe_dump(missing, sort_keys=False, allow_unicode=True)
    with dest.open("a", encoding="utf-8") as handle:
        handle.write(_MISSING_YAML_BANNER)
        handle.write(dumped)
    return f"  {label}: updated"


def run_refresh(*, dest: Path) -> list[str]:
    """Bring an existing agent up to date with packaged CLI defaults.

    Additive for live YAML: never deletes user entries, never rewrites AGENT.md
    or mcp.json, never overwrites model settings. Reference example files are
    replaced with the current packaged copies.
    """
    cfg_dir = dest / "monkeybot_config"
    active = cfg_dir / "monkeybot.yaml"
    if not active.is_file():
        raise FileNotFoundError(f"not a scaffolded agent (missing {active})")

    report: list[str] = []
    for name in _REFRESH_OVERWRITE:
        status = _install_file(
            cfg_dir / name,
            resources.files(_DEFAULTS_PKG) / name,
            force=True,
        )
        report.append(f"  monkeybot_config/{name}: {status}")
    report.append(refresh_command_allowlist(cfg_dir))
    report.append(refresh_permissions_if_default(cfg_dir))
    report.append(refresh_monkeybot_yaml(cfg_dir))
    report.extend(ensure_memory(dest, force=False))
    report.append(f"  skills/goal/SKILL.md: {install_goal_skill(dest, force=False)}")
    report.append(f"  skills/reframe/SKILL.md: {install_reframe_skill(dest, force=False)}")
    report.append(f"  skills/sharpen/SKILL.md: {install_sharpen_skill(dest, force=False)}")
    return report


def run_new(
    *,
    dest: Path,
    force: bool,
    provider: str | None = None,
    model: str | None = None,
    extras: list[str] | None = None,
    template: str = DEFAULT_TEMPLATE,
) -> list[str]:
    """Full scaffold: config bundle, empty skills root, writable state, and image files.

    ``template`` selects the persona/policy overlay: ``default`` (general agent) or ``coding``
    (repo workflow: modes, personas, plans, slash commands, verification gate,
    toolchain allowlist, ask-before-push rules).

    Optional capability skills (``browser``, ``image-generator``, ``loop``) are packaged
    under ``scaffold_defaults`` but not installed into new agents for now —
    the Mac Main Agent loads them from ``~/.monkeybot/.internal/skills``
    instead. Re-enable via ``install_*_skill`` when custom agents should get
    them again. The ``goal`` skill is installed because native goal tools are
    intentionally exposed only for explicit ``/goal`` invocations.
    """
    _validate_template(template)
    cfg_dir = dest / "monkeybot_config"
    report = install_config_bundle(cfg_dir, force=force, template=template)
    active_status = write_active_config(
        cfg_dir, provider=provider, model=model, force=force, template=template
    )
    report.append(f"  monkeybot_config/monkeybot.yaml: {active_status}")
    report.extend(ensure_memory(dest, force=force))
    report.extend(ensure_workspace(dest, force=force))
    if template == "coding":
        report.extend(ensure_coding_plan_dir(dest))
    report.append(f"  skills/goal/SKILL.md: {install_goal_skill(dest, force=force)}")
    report.append(f"  skills/reframe/SKILL.md: {install_reframe_skill(dest, force=force)}")
    report.append(f"  skills/sharpen/SKILL.md: {install_sharpen_skill(dest, force=force)}")
    report.append(f"  .env.example: {install_env_example(dest, force=force)}")
    report.extend(install_container_files(dest, force=force))
    report.append(
        f"  pyproject.toml: "
        f"{write_agent_pyproject(dest, provider=provider, extras=extras, force=force)}"
    )
    return report

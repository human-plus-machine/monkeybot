---
name: delete-comment
description: Systematically audit, classify, and delete non-directive Python comments and non-runtime docstrings while preserving architectural rationale in ADRs, logging workarounds in docs/comment-excuses.md, and ratcheting .comment-ratchet.json strictly downward.
---

# Delete Code Comments

Use this workflow to remove explanatory `#` comments and non-runtime docstrings from Python source files in compliance with [AGENTS.md](../../../AGENTS.md) without losing durable architectural rationale, workaround tracking, or runtime contracts.

## 1. Inspect remaining comments and docstrings

View per-directory counts of remaining files, `#` comments, `#` full lines, non-runtime docstrings, docstring lines, and combined sheddable lines:

```bash
uv run --no-sync python scripts/check_comments.py --stats
uv run --no-sync python scripts/check_comments.py --stats src/monkeybot
uv run --no-sync python scripts/check_comments.py --stats tests/unit
```

Extract every non-directive `#` comment and non-runtime docstring in a target file or directory with surrounding code context:

```bash
uv run --no-sync python scripts/check_comments.py --dump <path-prefix>
```

Each JSON entry contains `{ file, kind, startLine, endLine, raw, contextBefore, contextAfter }` where `kind` is `"comment"` or `"docstring"`.

## 2. Classify every item before deleting

Read the surrounding implementation directly and place each comment or non-runtime docstring into one of four categories:

1. **Tautology** — Restates what the code, type annotations, or symbol names already express (section banners, obvious docstrings, step-by-step narration).
   - **Action:** Delete it. If the code is genuinely unclear without it, rename identifiers or simplify control flow instead.
2. **Stale** — Contradicts the current implementation, refers to deleted symbols/files, or carries obsolete TODO/FIXME notes.
   - **Action:** Verify against the actual code, then delete.
3. **Excuse** — Justifies a hack, workaround, fragile ordering requirement, or missing abstraction.
   - **Action:** Record the file/symbol, workaround description, and proposed fix in `docs/comment-excuses.md` under the owning subsystem, then delete it (or fix the underlying issue directly when small and in scope).
4. **Decision Record** — Captures durable architectural rationale, process/security/trust/sandbox boundaries, wire protocol or cross-repo compatibility contracts, or non-obvious tradeoffs future maintainers need.
   - **Action:** Consolidate related rationale into an Architecture Decision Record at `docs/architecture/decisions/NNNN-<slug>.md` (following `docs/architecture/decisions/template.md`) and register it in `docs/architecture/decisions/index.md`, then delete it.

## 3. Respect tooling directives and AST-exempted runtime docstrings

Leave machine-parsed tooling directives intact. `scripts/check_comments.py` allows ONLY:

- Line-1 shebang `#!`
- PEP 263 coding cookie on lines 1–2 (`# -*- coding: ... -*-` or `# coding[:=]`)
- `# type: ignore` (including `# type: ignore[...]`)
- `# noqa` (including `# noqa: ...`)
- `# pragma:`, `# ruff:`, `# mypy:`, `# pyright:`, `# fmt:`, `# isort:`, `# nosec`, `# bandit:`

There is NO inline bypass directive for `check_comments.py`.

Leave runtime-functional docstrings intact. `scripts/check_comments.py` automatically exempts:

- Docstrings on functions/methods decorated with `@*.tool`, `@*.resource`, `@*.prompt`, `@*.command`, or `@*.callback` (with or without call arguments) — used at runtime by FastMCP/MCPServer tool/resource/prompt schemas and Typer/Click CLI `--help`.
- Module docstrings in files that reference `__doc__` at runtime (for example `argparse.ArgumentParser(description=__doc__)`).

## 4. Safe Python deletion rules

- **Body-only docstrings:** When a class, function, or method body contains ONLY a docstring, replace the docstring with `...` (ellipsis) so the block remains valid Python syntax.
- **Inline trailing comments:** Remove the `# ...` comment and trailing whitespace on that line without altering code semantics.
- **Full-line comments and multi-line docstrings:** Delete the full lines cleanly and let `ruff format` normalize surrounding blank lines.
- **String literals:** Never alter `#` characters inside string literals, URLs, regex patterns, SQL/DDL strings, or prompt templates.
- **Fixtures:** Do not modify files under `regression/fixtures/workspaces/` (live eval fixture repos excluded from the ratchet).

## 5. Ratchet, format, and verify

After deleting comments and non-runtime docstrings in your slice:

1. Ratchet `.comment-ratchet.json` strictly downward:
   ```bash
   uv run --no-sync python scripts/check_comments.py --update
   ```
   This drops files that reached all-zeros, lowers decreased fields, prunes deleted files, and fails without overwriting if any file increased on any field.
2. Format modified Python files:
   ```bash
   uv run --no-sync ruff format .
   ```
3. Verify ratchet, types, and tests:
   ```bash
   uv run --no-sync python scripts/check_comments.py
   uv run --no-sync mypy src/monkeybot testkit
   uv run --no-sync pytest <relevant-test-targets> -q
   ```

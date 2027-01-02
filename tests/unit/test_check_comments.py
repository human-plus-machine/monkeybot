from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT_PATH = _REPO_ROOT / "scripts" / "check_comments.py"


def _load_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_comments", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


check_comments = _load_module()


def _init_git_repo(repo: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)


def _run_cli(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(_SCRIPT_PATH), "--root", str(repo), *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )


def test_allows_tooling_directives() -> None:
    source = "\n".join(
        [
            "#!/usr/bin/env python3",
            "# -*- coding: utf-8 -*-",
            "from os import path  # noqa: F401",
            "x: int = 'a'  # type: ignore[assignment]",
            "if False:  # pragma: no cover",
            "    y = 1",
            "# ruff: noqa: E402",
            "# mypy: ignore-errors",
            "# pyright: ignore",
            "# fmt: off",
            "z = 2",
            "# fmt: on",
            "# isort: skip_file",
            "a = 3  # nosec B101",
            "b = 4  # bandit: ignore",
        ]
    )
    result = check_comments.scan_source(source, "directives.py")
    assert result.is_clean()
    assert result.findings == ()


def test_coding_cookie_only_allowed_on_first_two_lines() -> None:
    source = "\n".join(
        [
            "x = 1",
            "y = 2",
            "# coding: utf-8",
        ]
    )
    result = check_comments.scan_source(source, "late_cookie.py")
    assert result.comments == 1
    assert result.comment_lines == 1


def test_hash_inside_string_literals_not_flagged() -> None:
    source = "\n".join(
        [
            'url = "https://example.com/#fragment"',
            "sql = '''SELECT * FROM t WHERE x = '#not-a-comment' '''",
            'fval = f"prefix # {1 + 2} # suffix"',
            'raw = r"# raw string"',
        ]
    )
    result = check_comments.scan_source(source, "strings.py")
    assert result.is_clean()


def test_exempts_runtime_functional_docstrings() -> None:
    source = "\n".join(
        [
            '"""CLI script usage description."""',
            "import argparse",
            "",
            "@mcp.tool()",
            "def search_web(q: str) -> str:",
            '    """Search the web for results."""',
            "    return q",
            "",
            '@mcp.resource("res://info")',
            "def info() -> str:",
            '    """Runtime resource description."""',
            '    return "ok"',
            "",
            "@mcp.prompt()",
            "def greet(name: str) -> str:",
            '    """Runtime prompt description."""',
            "    return name",
            "",
            '@app.command("run")',
            "def run_cmd() -> None:",
            '    """Run the command."""',
            "    return None",
            "",
            "@app.callback()",
            "def root_cb() -> None:",
            '    """Root callback help."""',
            "    return None",
            "",
            "def main() -> None:",
            "    argparse.ArgumentParser(description=__doc__)",
        ]
    )
    result = check_comments.scan_source(source, "runtime_docs.py")
    assert result.is_clean()


def test_flags_non_runtime_docstrings_and_attribute_doc_access() -> None:
    source = "\n".join(
        [
            '"""Regular module docstring."""',
            "",
            "class Helper:",
            '    """Regular class docstring."""',
            "",
            "    def wrap(self, fn):",
            '        """Regular method docstring."""',
            "        def inner():",
            "            return fn()",
            "        inner.__doc__ = fn.__doc__",
            "        return inner",
        ]
    )
    result = check_comments.scan_source(source, "non_runtime.py")
    assert result.docstrings == 3
    assert result.docstring_lines == 3
    assert result.comments == 0
    assert result.comment_lines == 0


def test_rejects_unlisted_file_with_comments_or_docstrings(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    (tmp_path / "clean.py").write_text("x = 1\n", encoding="utf-8")
    assert _run_cli(tmp_path, "--init").returncode == 0
    assert json.loads((tmp_path / ".comment-ratchet.json").read_text(encoding="utf-8")) == {}

    (tmp_path / "new_comment.py").write_text("x = 1  # nope\n", encoding="utf-8")
    proc = _run_cli(tmp_path)
    assert proc.returncode == 1
    assert "new_comment.py:1" in proc.stderr
    assert "AGENTS.md" in proc.stderr
    assert "docs/architecture/decisions/" in proc.stderr

    (tmp_path / "new_comment.py").unlink()
    (tmp_path / "new_doc.py").write_text(
        'def f() -> None:\n    """doc"""\n    return None\n', encoding="utf-8"
    )
    proc_doc = _run_cli(tmp_path)
    assert proc_doc.returncode == 1
    assert "new_doc.py:2" in proc_doc.stderr


@pytest.mark.parametrize(
    ("initial_source", "updated_source", "expected_field"),
    [
        (
            "x = 1  # one\n",
            "x = 1  # one\ny = 2  # two\n",
            "comments",
        ),
        (
            "x = 1  # inline\n",
            "# full line\nx = 1\n",
            "comment_lines",
        ),
        (
            'def a() -> None:\n    """one\n    two\n    """\n    return None\n',
            'def a() -> None:\n    """one"""\n    return None\n\ndef b() -> None:\n    """two"""\n    return None\n',
            "docstrings",
        ),
        (
            'def a() -> None:\n    """one"""\n    return None\n',
            'def a() -> None:\n    """one\n    two\n    """\n    return None\n',
            "docstring_lines",
        ),
    ],
)
def test_rejects_increase_on_each_ratchet_field(
    tmp_path: Path,
    initial_source: str,
    updated_source: str,
    expected_field: str,
) -> None:
    _init_git_repo(tmp_path)
    target = tmp_path / "mod.py"
    target.write_text(initial_source, encoding="utf-8")
    assert _run_cli(tmp_path, "--init").returncode == 0
    assert _run_cli(tmp_path).returncode == 0

    target.write_text(updated_source, encoding="utf-8")
    proc = _run_cli(tmp_path)
    assert proc.returncode == 1
    assert expected_field in proc.stderr


def test_update_ratchets_down_and_refuses_upward_drift(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    file_a = tmp_path / "a.py"
    file_b = tmp_path / "b.py"
    file_a.write_text("# c1\n# c2\nx = 1\n", encoding="utf-8")
    file_b.write_text('"""doc"""\ny = 2\n', encoding="utf-8")
    assert _run_cli(tmp_path, "--init").returncode == 0

    file_a.write_text("# c1\nx = 1\n", encoding="utf-8")
    file_b.write_text("y = 2\n", encoding="utf-8")
    proc_update = _run_cli(tmp_path, "--update")
    assert proc_update.returncode == 0

    baseline = json.loads((tmp_path / ".comment-ratchet.json").read_text(encoding="utf-8"))
    assert baseline == {
        "a.py": {
            "comments": 1,
            "comment_lines": 1,
            "docstrings": 0,
            "docstring_lines": 0,
        }
    }

    before_text = (tmp_path / ".comment-ratchet.json").read_text(encoding="utf-8")
    file_a.write_text("# c1\n# c2\nx = 1\n", encoding="utf-8")
    proc_fail = _run_cli(tmp_path, "--update")
    assert proc_fail.returncode == 1
    assert (tmp_path / ".comment-ratchet.json").read_text(encoding="utf-8") == before_text


def test_excludes_fixture_workspaces_and_supports_dump_and_stats(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    fixture_file = tmp_path / "regression" / "fixtures" / "workspaces" / "repo" / "sample.py"
    fixture_file.parent.mkdir(parents=True)
    fixture_file.write_text("# fixture comment\n", encoding="utf-8")

    app_file = tmp_path / "src" / "pkg" / "app.py"
    app_file.parent.mkdir(parents=True)
    app_file.write_text('"""mod doc"""\n# comment\nx = 1\n', encoding="utf-8")

    assert _run_cli(tmp_path, "--init").returncode == 0
    baseline = json.loads((tmp_path / ".comment-ratchet.json").read_text(encoding="utf-8"))
    assert list(baseline.keys()) == ["src/pkg/app.py"]

    proc_dump = _run_cli(tmp_path, "--dump", "src/pkg")
    assert proc_dump.returncode == 0
    dumped = json.loads(proc_dump.stdout)
    assert len(dumped) == 2
    assert dumped[0]["kind"] == "docstring"
    assert dumped[1]["kind"] == "comment"

    proc_stats = _run_cli(tmp_path, "--stats", "src")
    assert proc_stats.returncode == 0
    assert "src/pkg" in proc_stats.stdout
    assert "TOTAL" in proc_stats.stdout

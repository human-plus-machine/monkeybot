"""Unit tests for fast post-edit diagnostics (core/coding/diagnostics.py)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from monkeybot.core.coding.diagnostics import (
    Diagnostic,
    DiagnosticsService,
    check_builtin_syntax,
    parse_biome_json,
    parse_eslint_json,
    parse_generic_line,
    parse_go_vet,
    parse_ruff_json,
    parse_tsc,
)
from monkeybot.core.coding.verification_gate import VerificationGate
from monkeybot.core.config.settings import (
    DiagnosticsCheckerConfig,
    DiagnosticsConfig,
    VerificationGateConfig,
)
from monkeybot.core.context import TurnContext
from monkeybot.core.hooks import HookEvent, HookManager, HookPayload
from monkeybot.core.llm.provider import ToolCall
from monkeybot.core.tools.core_tool_executor import CoreToolExecutor
from monkeybot.core.tools.read_ledger import FileReadLedger
from monkeybot.core.tools.workspace_service import WorkspaceFileService
from testkit.mcp import NoMCP


def _make_ctx(workspace: Path, *, read_ledger: FileReadLedger | None = None) -> TurnContext:
    return TurnContext(
        thread_id="t-diag",
        request_id="req-diag",
        agent_md="",
        memory_index=[],
        skills=[],
        tools=[],
        user_id=None,
        parent_run_id=None,
        model="fake",
        workspace_root=workspace,
        read_ledger=read_ledger,
    )


class TestBuiltinSyntax:
    def test_python_valid_returns_empty(self) -> None:
        assert (
            check_builtin_syntax("app.py", "def add(a: int, b: int) -> int:\n    return a + b\n")
            == []
        )

    def test_python_syntax_error_reports_line_and_source(self) -> None:
        diags = check_builtin_syntax("src/app.py", "def broken(:\n    pass\n")
        assert len(diags) == 1
        d = diags[0]
        assert d.file == "src/app.py"
        assert d.line == 1
        assert d.severity == "error"
        assert d.code == "SyntaxError"
        assert d.source == "python-ast"

    def test_python_indentation_error(self) -> None:
        diags = check_builtin_syntax("mod.py", "def f():\nreturn 1\n")
        assert len(diags) == 1
        assert diags[0].code == "IndentationError"
        assert diags[0].line == 2

    def test_json_valid_and_invalid(self) -> None:
        assert check_builtin_syntax("cfg.json", '{"a": [1, 2]}\n') == []
        diags = check_builtin_syntax("cfg.json", '{\n  "a": 1,\n}\n')
        assert len(diags) == 1
        assert diags[0].source == "json"
        assert diags[0].code == "JSONDecodeError"
        assert diags[0].severity == "error"

    def test_yaml_valid_multidoc_and_invalid(self) -> None:
        assert check_builtin_syntax("doc.yaml", "---\na: 1\n---\nb: 2\n") == []
        diags = check_builtin_syntax("bad.yml", "a: [1, 2\n")
        assert len(diags) == 1
        assert diags[0].source == "yaml"
        assert diags[0].severity == "error"

    def test_unknown_extension_is_ignored(self) -> None:
        assert check_builtin_syntax("notes.txt", "not valid python {{{") == []


class TestCliParsers:
    def test_parse_ruff_json_maps_hard_errors_vs_warnings(self, tmp_path: Path) -> None:
        raw = json.dumps(
            [
                {
                    "code": "F821",
                    "message": "Undefined name `missing_var`",
                    "filename": str(tmp_path / "src/app.py"),
                    "location": {"row": 10, "column": 5},
                    "end_location": {"row": 10, "column": 16},
                },
                {
                    "code": "F401",
                    "message": "`os` imported but unused",
                    "filename": str(tmp_path / "src/app.py"),
                    "location": {"row": 1, "column": 8},
                    "end_location": {"row": 1, "column": 10},
                },
            ]
        )
        diags = parse_ruff_json(raw, rel_path="src/app.py", workspace_root=tmp_path)
        assert len(diags) == 2
        assert diags[0].severity == "error"
        assert diags[0].code == "F821"
        assert diags[0].file == "src/app.py"
        assert diags[0].line == 10
        assert diags[0].col == 5
        assert diags[1].severity == "warning"
        assert diags[1].code == "F401"

    def test_parse_eslint_json(self, tmp_path: Path) -> None:
        raw = json.dumps(
            [
                {
                    "filePath": str(tmp_path / "web/index.ts"),
                    "messages": [
                        {
                            "ruleId": "no-undef",
                            "severity": 2,
                            "message": "'foo' is not defined.",
                            "line": 7,
                            "column": 3,
                            "endLine": 7,
                        },
                        {
                            "ruleId": "no-console",
                            "severity": 1,
                            "message": "Unexpected console statement.",
                            "line": 9,
                            "column": 1,
                        },
                    ],
                }
            ]
        )
        diags = parse_eslint_json(raw, rel_path="web/index.ts", workspace_root=tmp_path)
        assert [(d.line, d.severity, d.code) for d in diags] == [
            (7, "error", "no-undef"),
            (9, "warning", "no-console"),
        ]

    def test_parse_biome_json(self, tmp_path: Path) -> None:
        source = "const a = 1;\nconst b = badVar;\n"
        offset = source.index("badVar")
        raw = json.dumps(
            {
                "diagnostics": [
                    {
                        "category": "lint/correctness/noUndeclaredVariables",
                        "severity": "error",
                        "description": "The variable badVar is undeclared.",
                        "location": {
                            "path": {"file": "src/index.ts"},
                            "span": [offset, offset + 6],
                            "sourceCode": source,
                        },
                    }
                ]
            }
        )
        diags = parse_biome_json(
            raw, rel_path="src/index.ts", workspace_root=tmp_path, source_text=source
        )
        assert len(diags) == 1
        assert diags[0].line == 2
        assert diags[0].col == 11
        assert diags[0].severity == "error"
        assert diags[0].code == "lint/correctness/noUndeclaredVariables"

    def test_parse_tsc_filters_to_target_file(self, tmp_path: Path) -> None:
        output = (
            "src/other.ts(3,1): error TS2304: Cannot find name 'x'.\n"
            "src/app.ts(12,5): error TS2322: Type 'string' is not assignable to type 'number'.\n"
            "src/app.ts:15:2 - warning TS6133: 'unused' is declared but its value is never read.\n"
        )
        diags = parse_tsc(output, rel_path="src/app.ts", workspace_root=tmp_path)
        assert len(diags) == 2
        assert diags[0].line == 12 and diags[0].code == "TS2322" and diags[0].severity == "error"
        assert diags[1].line == 15 and diags[1].code == "TS6133" and diags[1].severity == "warning"

    def test_parse_go_vet_filters_to_target_file(self, tmp_path: Path) -> None:
        output = (
            "# example.com/pkg\n"
            "pkg/other.go:5:2: unreachable code\n"
            "pkg/main.go:18:10: fmt.Printf format %d has arg s of wrong type string\n"
        )
        diags = parse_go_vet(output, rel_path="pkg/main.go", workspace_root=tmp_path)
        assert len(diags) == 1
        assert diags[0].file == "pkg/main.go"
        assert diags[0].line == 18
        assert diags[0].col == 10

    def test_parse_generic_line(self, tmp_path: Path) -> None:
        output = "src/app.py:4:9: warning: W123: suspicious value\n"
        diags = parse_generic_line(
            output, rel_path="src/app.py", workspace_root=tmp_path, source_name="mycheck"
        )
        assert len(diags) == 1
        assert diags[0].severity == "warning"
        assert diags[0].code == "W123"
        assert diags[0].message == "suspicious value"


class TestDiagnosticsService:
    @pytest.mark.asyncio
    async def test_dedupes_python_ast_and_ruff_syntax_errors(self, tmp_path: Path) -> None:
        ws = WorkspaceFileService(tmp_path)
        (tmp_path / "broken.py").write_text("def f(:\n    pass\n", encoding="utf-8")
        ruff_out = json.dumps(
            [
                {
                    "code": "invalid-syntax",
                    "message": "Expected an identifier",
                    "filename": str(tmp_path / "broken.py"),
                    "location": {"row": 1, "column": 7},
                }
            ]
        )
        svc = DiagnosticsService(
            DiagnosticsConfig(enabled=True, builtin_syntax=True, cli_checkers=True)
        )
        with (
            patch.object(svc, "_which", return_value="/usr/bin/ruff"),
            patch(
                "monkeybot.core.coding.diagnostics._run_checker_subprocess",
                return_value=(ruff_out, ""),
            ),
        ):
            report = await svc.check_files(["broken.py"], workspace=ws)
        assert len(report.items) == 1
        assert report.items[0].source == "python-ast"

    @pytest.mark.asyncio
    async def test_severity_filter_and_max_cap(self, tmp_path: Path) -> None:
        ws = WorkspaceFileService(tmp_path)
        (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
        ruff_out = json.dumps(
            [
                {
                    "code": "F821",
                    "message": f"Undefined name `u{i}`",
                    "filename": "a.py",
                    "location": {"row": i + 1, "column": 1},
                }
                for i in range(5)
            ]
            + [
                {
                    "code": "F401",
                    "message": "unused import",
                    "filename": "a.py",
                    "location": {"row": 1, "column": 1},
                }
            ]
        )
        svc = DiagnosticsService(
            DiagnosticsConfig(
                enabled=True,
                builtin_syntax=True,
                cli_checkers=True,
                severities=("error",),
                max_diagnostics=3,
            )
        )
        with (
            patch.object(svc, "_which", return_value="/usr/bin/ruff"),
            patch(
                "monkeybot.core.coding.diagnostics._run_checker_subprocess",
                return_value=(ruff_out, ""),
            ),
        ):
            report = await svc.check_files(["a.py"], workspace=ws)
        assert len(report.items) == 3
        assert report.truncated is True
        assert all(d.severity == "error" for d in report.items)
        assert "truncated" in report.summary()

    @pytest.mark.asyncio
    async def test_custom_checker_runs_and_fail_open_on_timeout(self, tmp_path: Path) -> None:
        ws = WorkspaceFileService(tmp_path)
        (tmp_path / "demo.txt").write_text("hello\n", encoding="utf-8")
        fast_checker = DiagnosticsCheckerConfig(
            name="echo-check",
            extensions=(".txt",),
            command=(
                sys.executable,
                "-c",
                "import sys; print(f'{sys.argv[1]}:1:1: error: E01: bad greeting')",
                "{file}",
            ),
            parser="generic_line",
            timeout_s=3.0,
        )
        slow_checker = DiagnosticsCheckerConfig(
            name="slow-check",
            extensions=(".txt",),
            command=(sys.executable, "-c", "import time; time.sleep(5)"),
            parser="generic_line",
            timeout_s=0.15,
        )
        svc = DiagnosticsService(
            DiagnosticsConfig(
                enabled=True,
                builtin_syntax=False,
                cli_checkers=False,
                custom_checkers=(fast_checker, slow_checker),
                timeout_s=3.0,
                total_timeout_s=5.0,
            )
        )
        report = await svc.check_files(["demo.txt"], workspace=ws)
        assert len(report.items) == 1
        assert report.items[0].source == "echo-check"
        assert report.items[0].code == "E01"

    @pytest.mark.asyncio
    async def test_sandbox_mode_skips_cli_but_keeps_builtin_syntax(self, tmp_path: Path) -> None:
        ws = WorkspaceFileService(tmp_path)
        (tmp_path / "bad.py").write_text("def nope(:\n    pass\n", encoding="utf-8")
        svc = DiagnosticsService(
            DiagnosticsConfig(enabled=True, builtin_syntax=True, cli_checkers=True),
            sandbox_enabled=True,
        )
        with patch("monkeybot.core.coding.diagnostics._run_checker_subprocess") as mock_sub:
            report = await svc.check_files(["bad.py"], workspace=ws)
        mock_sub.assert_not_called()
        assert len(report.items) == 1
        assert report.items[0].source == "python-ast"

    @pytest.mark.asyncio
    async def test_skips_internal_monkeybot_and_binary_files(self, tmp_path: Path) -> None:
        ws = WorkspaceFileService(tmp_path)
        internal = tmp_path / ".monkeybot" / "plans"
        internal.mkdir(parents=True)
        (internal / "bad.json").write_text("{bad json", encoding="utf-8")
        (tmp_path / "bin.json").write_bytes(b"\x00\x01\x02{bad")
        svc = DiagnosticsService(DiagnosticsConfig(enabled=True, cli_checkers=False))
        report = await svc.check_files([".monkeybot/plans/bad.json", "bin.json"], workspace=ws)
        assert report.items == ()


class TestExecutorAndGateIntegration:
    @pytest.mark.asyncio
    async def test_write_and_replace_attach_diagnostics_only_when_nonempty(
        self, tmp_path: Path
    ) -> None:
        skills = tmp_path / "skills"
        skills.mkdir()
        ledger = FileReadLedger()
        svc = DiagnosticsService(DiagnosticsConfig(enabled=True, cli_checkers=False))
        executor = CoreToolExecutor(
            workspace_root=tmp_path,
            memory=None,
            skills_path=skills,
            mcp=NoMCP(),
            read_ledger=ledger,
            diagnostics=svc,
        )
        ctx = _make_ctx(tmp_path, read_ledger=ledger)

        # Clean write: no diagnostics field attached.
        clean_res = await executor.execute(
            call=ToolCall(
                call_id="c1",
                name="write_file",
                args={"path": "app.py", "content": "def ok() -> int:\n    return 1\n"},
            ),
            ctx=ctx,
        )
        assert clean_res.error is None
        clean_payload = json.loads(clean_res.blocks[0].text)  # type: ignore[union-attr]
        assert clean_payload["ok"] is True
        assert "diagnostics" not in clean_payload

        # Broken replace_in_file: ok remains True, inline diagnostics attached.
        bad_res = await executor.execute(
            call=ToolCall(
                call_id="c2",
                name="replace_in_file",
                args={
                    "path": "app.py",
                    "old_string": "def ok() -> int:",
                    "new_string": "def ok( -> int:",
                },
            ),
            ctx=ctx,
        )
        assert bad_res.error is None
        bad_payload = json.loads(bad_res.blocks[0].text)  # type: ignore[union-attr]
        assert bad_payload["ok"] is True
        assert len(bad_payload["diagnostics"]) == 1
        assert bad_payload["diagnostics"][0]["source"] == "python-ast"
        assert bad_payload["diagnostics"][0]["line"] == 1
        assert "1 error" in bad_payload["diagnostics_summary"]

    @pytest.mark.asyncio
    async def test_apply_patch_checks_updated_and_skips_deleted(self, tmp_path: Path) -> None:
        skills = tmp_path / "skills"
        skills.mkdir()
        (tmp_path / "keep.py").write_text("x = 1\n", encoding="utf-8")
        (tmp_path / "drop.py").write_text("y = 2\n", encoding="utf-8")
        ledger = FileReadLedger()
        svc = DiagnosticsService(DiagnosticsConfig(enabled=True, cli_checkers=False))
        executor = CoreToolExecutor(
            workspace_root=tmp_path,
            memory=None,
            skills_path=skills,
            mcp=NoMCP(),
            read_ledger=ledger,
            diagnostics=svc,
        )
        ctx = _make_ctx(tmp_path, read_ledger=ledger)
        await executor.execute(
            call=ToolCall(call_id="r1", name="read_file", args={"path": "keep.py"}), ctx=ctx
        )
        await executor.execute(
            call=ToolCall(call_id="r2", name="read_file", args={"path": "drop.py"}), ctx=ctx
        )

        patch_text = (
            "*** Begin Patch\n"
            "*** Update File: keep.py\n"
            "@@\n"
            "-x = 1\n"
            "+x = (\n"
            "*** Delete File: drop.py\n"
            "*** End Patch\n"
        )
        res = await executor.execute(
            call=ToolCall(call_id="p1", name="apply_patch", args={"patch_text": patch_text}),
            ctx=ctx,
        )
        assert res.error is None
        payload = json.loads(res.blocks[0].text)  # type: ignore[union-attr]
        assert payload["ok"] is True
        assert len(payload["diagnostics"]) == 1
        assert payload["diagnostics"][0]["file"] == "keep.py"

    @pytest.mark.asyncio
    async def test_clean_diagnostics_do_not_clear_verification_gate(self, tmp_path: Path) -> None:
        gate = VerificationGate(VerificationGateConfig(enabled=True, max_rejections=1))
        mgr = HookManager()
        gate.register(mgr)
        ctx = _make_ctx(tmp_path)

        await mgr.fire(
            HookPayload(
                event=HookEvent.USER_MESSAGE,
                thread_id="t-diag",
                request_id="req-diag",
                ctx=ctx,
                user_message="fix app.py",
            )
        )
        await mgr.fire(
            HookPayload(
                event=HookEvent.POST_TOOL,
                thread_id="t-diag",
                request_id="req-diag",
                ctx=ctx,
                tool_name="write_file",
                tool_args={"path": "app.py", "content": "x = 1\n"},
                tool_result=json.dumps({"ok": True, "path": "app.py"}),
            )
        )
        pre_final = await mgr.fire(
            HookPayload(
                event=HookEvent.PRE_FINAL_ANSWER,
                thread_id="t-diag",
                request_id="req-diag",
                ctx=ctx,
                assistant_text="Done!",
            )
        )
        assert pre_final.reject_final_answer is not None
        assert "app.py" in pre_final.reject_final_answer


def test_harness_prompt_diagnostics_line_is_opt_in() -> None:
    from monkeybot.core.prompts.harness_prompt import harness_fixed_context

    off = harness_fixed_context(include_task_tool=False, post_edit_diagnostics=False)
    on = harness_fixed_context(include_task_tool=False, post_edit_diagnostics=True)
    assert "Post-edit diagnostics:" not in off
    assert "Post-edit diagnostics:" in on


def test_diagnostic_to_dict_truncates_long_message() -> None:
    d = Diagnostic(
        file="a.py",
        line=1,
        severity="error",
        source="ruff",
        message="x" * 600,
    )
    wire = d.to_dict()
    assert len(wire["message"]) <= 400
    assert "col" not in wire
    assert "code" not in wire

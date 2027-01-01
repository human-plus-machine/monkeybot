from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from monkeybot.core.config.settings import SubagentConfig
from monkeybot.core.runtime.events import (
    AssistantDelta,
    Error,
    SystemPromptSnapshot,
    Thinking,
    event_to_json,
)
from monkeybot.core.subagents.subagent_proto import (
    SUBAGENT_STDOUT_LINE_LIMIT,
    SubagentEnvelope,
    _default_subprocess_exec,
    default_subagent_script,
    normalize_sqlite_db_url,
    resolve_agent_project_root,
    resolve_default_agent_md_path,
    resolve_project_path,
    resolve_subagent_script,
    resolve_task_agent_md_path,
    spawn_subagent,
)
from monkeybot.core.tools.scope import ALL_TOOLS, READ_ONLY_TOOLS, ToolScope


class FakeStdin:
    def __init__(self) -> None:
        self.chunks: list[bytes] = []

    def write(self, data: bytes) -> None:
        self.chunks.append(data)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        return None


class FakeStdout:
    def __init__(self, lines: list[str]) -> None:
        self._lines = lines
        self._i = 0

    async def readline(self) -> bytes:
        if self._i >= len(self._lines):
            return b""
        raw = self._lines[self._i]
        self._i += 1
        return (raw + "\n").encode("utf-8")

    async def aclose(self) -> None:
        return None


class FakeProcess:
    def __init__(self, lines: list[str], exit_code: int = 0) -> None:
        self.stdin = FakeStdin()
        self.stdout = FakeStdout(lines)
        self._exit_code = exit_code

    async def wait(self) -> int:
        return self._exit_code


def test_default_subagent_script_exists() -> None:
    script = default_subagent_script()
    assert script.name == "subagent_worker.py"
    assert script.is_file()
    assert script.parent.name == "subagents"


def test_resolve_subagent_script_uses_bundled_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MONKEYBOT_SUBAGENT_SCRIPT", raising=False)
    assert resolve_subagent_script() == default_subagent_script().resolve()


def test_resolve_project_path_relative(tmp_path: Path) -> None:
    cfg = tmp_path / "monkeybot_config"
    cfg.mkdir()
    agent = cfg / "AGENT.md"
    agent.write_text("# bot\n", encoding="utf-8")
    got = resolve_project_path("./monkeybot_config/AGENT.md", tmp_path)
    assert got == agent.resolve()


def test_resolve_default_agent_md_path_uses_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "monkeybot_config"
    cfg.mkdir()
    parent = cfg / "AGENT.md"
    parent.write_text("# parent\n", encoding="utf-8")
    (cfg / "monkeybot.yaml").write_text("model:\n  provider: gemini\n", encoding="utf-8")
    monkeypatch.delenv("MONKEYBOT_AGENT_ROOT", raising=False)
    monkeypatch.delenv("MONKEYBOT_CONFIG", raising=False)
    monkeypatch.setenv("AGENT_MD", "./monkeybot_config/AGENT.md")
    elsewhere = tmp_path / "scratch"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    assert resolve_default_agent_md_path(tmp_path) == parent.resolve()


def test_normalize_sqlite_db_url_relative(tmp_path: Path) -> None:
    url = normalize_sqlite_db_url("sqlite:///data/monkeybot.db", tmp_path)
    assert url == f"sqlite:///{(tmp_path / 'data' / 'monkeybot.db').resolve()}"


def test_resolve_agent_project_root_from_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MONKEYBOT_AGENT_ROOT", str(tmp_path))
    assert resolve_agent_project_root() == tmp_path.resolve()


def test_subagent_envelope_roundtrip_with_persona_fields() -> None:
    env = SubagentEnvelope(
        task="do thing",
        context="ctx",
        memory_storage_uri="local:///tmp/m",
        parent_run_id="p1",
        agent_md="/tmp/agents/researcher.md",
        subagent_type="researcher",
    )
    restored = SubagentEnvelope.from_json(env.to_json())
    assert restored == env


def test_subagent_envelope_roundtrip_parent_grants() -> None:
    env = SubagentEnvelope(
        task="do thing",
        context="ctx",
        memory_storage_uri="local:///tmp/m",
        parent_run_id="p1",
        path_grants=("/Users/me/docs",),
        command_grants=("rg",),
    )
    restored = SubagentEnvelope.from_json(env.to_json())
    assert restored.path_grants == ("/Users/me/docs",)
    assert restored.command_grants == ("rg",)
    assert restored == env


def test_subagent_envelope_roundtrip_persona_skills() -> None:
    env = SubagentEnvelope(
        task="do thing",
        context="ctx",
        memory_storage_uri="local:///tmp/m",
        parent_run_id="p1",
        subagent_type="researcher",
        skills=("diagnostics",),
    )
    restored = SubagentEnvelope.from_json(env.to_json())
    assert restored.skills == ("diagnostics",)
    assert restored == env
    assert "diagnostics" in env.to_json()


def test_subagent_envelope_roundtrip_parent_session_id() -> None:
    env = SubagentEnvelope(
        task="t",
        context="c",
        memory_storage_uri="local://m",
        parent_run_id="p1",
        parent_session_id="session-abc",
    )
    restored = SubagentEnvelope.from_json(env.to_json())
    assert restored.parent_session_id == "session-abc"
    assert restored == env


def test_subagent_envelope_omits_null_parent_session_id() -> None:
    env = SubagentEnvelope(
        task="t",
        context="c",
        memory_storage_uri="local://m",
        parent_run_id="p1",
    )
    payload = json.loads(env.to_json())
    assert "parent_session_id" not in payload
    assert SubagentEnvelope.from_json(env.to_json()).parent_session_id is None


def test_proto_envelope_roundtrip_child_thread_id() -> None:
    env = SubagentEnvelope(
        task="t",
        context="c",
        memory_storage_uri="local://m",
        parent_run_id="p1",
        child_thread_id="subagent:sess:abc1234567",
    )
    payload = json.loads(env.to_json())
    assert payload["child_thread_id"] == "subagent:sess:abc1234567"
    restored = SubagentEnvelope.from_json(env.to_json())
    assert restored == env
    assert restored.child_thread_id == "subagent:sess:abc1234567"


def test_proto_envelope_omits_null_child_thread_id() -> None:
    env = SubagentEnvelope(
        task="t",
        context="c",
        memory_storage_uri="local://m",
        parent_run_id="p1",
    )
    payload = json.loads(env.to_json())
    assert "child_thread_id" not in payload
    assert SubagentEnvelope.from_json(env.to_json()).child_thread_id is None


def test_resolve_task_agent_md_path_uses_registry(tmp_path: Path) -> None:
    impl = tmp_path / "agents" / "researcher.md"
    impl.parent.mkdir(parents=True)
    impl.write_text("# researcher\n", encoding="utf-8")
    registry = {
        "researcher": SubagentConfig(
            name="researcher",
            description="research",
            skills=[],
            agent_md="./agents/researcher.md",
        )
    }
    got = resolve_task_agent_md_path(
        subagent_type="researcher",
        registry=registry,
        agent_root=tmp_path,
    )
    assert got == impl.resolve()


def test_resolve_task_agent_md_path_unknown_type(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Unknown subagent_type"):
        resolve_task_agent_md_path(
            subagent_type="missing",
            registry={},
            agent_root=tmp_path,
        )


def test_subagent_envelope_roundtrip() -> None:
    env = SubagentEnvelope(
        task="do thing",
        context="ctx",
        memory_storage_uri="local:///tmp/m",
        parent_run_id="p1",
        model="m1",
    )
    restored = SubagentEnvelope.from_json(env.to_json())
    assert restored == env


def test_subagent_envelope_roundtrip_with_traceparent() -> None:
    traceparent = "00-" + "a" * 32 + "-" + "b" * 16 + "-01"
    env = SubagentEnvelope(
        task="do thing",
        context="ctx",
        memory_storage_uri="local:///tmp/m",
        parent_run_id="p1",
        model="m1",
        traceparent=traceparent,
    )
    restored = SubagentEnvelope.from_json(env.to_json())
    assert restored == env
    assert restored.traceparent == traceparent


def test_subagent_envelope_roundtrip_without_traceparent() -> None:
    env = SubagentEnvelope(
        task="do thing",
        context="ctx",
        memory_storage_uri="local:///tmp/m",
        parent_run_id="p1",
    )
    payload = json.loads(env.to_json())
    assert "traceparent" not in payload
    restored = SubagentEnvelope.from_json(env.to_json())
    assert restored.traceparent is None


def test_subagent_envelope_empty_memory_uri_roundtrip() -> None:
    env = SubagentEnvelope(
        task="do thing",
        context="ctx",
        memory_storage_uri="",
        parent_run_id="p1",
    )
    restored = SubagentEnvelope.from_json(env.to_json())
    assert restored.memory_storage_uri == ""


def test_subagent_envelope_rejects_non_string_traceparent() -> None:
    raw = json.dumps(
        {
            "task": "t",
            "context": "",
            "memory_storage_uri": "local://m",
            "parent_run_id": "p",
            "traceparent": 1,
        }
    )
    with pytest.raises(ValueError, match="traceparent"):
        SubagentEnvelope.from_json(raw)


@pytest.fixture
def tmp_scratch(tmp_path: Path) -> Path:
    d = tmp_path / "scratch"
    d.mkdir()
    return d


@pytest.mark.asyncio
async def test_spawn_subagent_writes_progress_and_streams_events(tmp_scratch: Path) -> None:
    rid = "req-1"
    lines = [
        event_to_json(Thinking(request_id=rid)),
        event_to_json(AssistantDelta(request_id=rid, delta="hi")),
    ]
    env = SubagentEnvelope(
        task="t",
        context="c",
        memory_storage_uri="local://m",
        parent_run_id="p",
    )

    holder: dict[str, FakeProcess] = {}

    async def subprocess_exec(*_args: object, **_kw: object) -> FakeProcess:
        proc = FakeProcess(lines, exit_code=0)
        holder["p"] = proc
        return proc

    collected = []
    async for evt in spawn_subagent(
        "child.py",
        env,
        scratch_dir=tmp_scratch,
        subprocess_exec=subprocess_exec,
    ):
        collected.append(evt)

    assert len(collected) == 2
    assert isinstance(collected[0], Thinking)
    assert isinstance(collected[1], AssistantDelta)
    assert collected[1].delta == "hi"

    progress = (tmp_scratch / "progress.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(progress) >= 2

    stdin_bytes = b"".join(holder["p"].stdin.chunks)
    assert SubagentEnvelope.from_json(stdin_bytes.decode("utf-8")) == env

    out = (tmp_scratch / "output.json").read_text(encoding="utf-8")
    assert "AssistantDelta" in out


@pytest.mark.asyncio
async def test_spawn_subagent_on_event_called(tmp_scratch: Path) -> None:
    rid = "r"
    lines = [event_to_json(AssistantDelta(request_id=rid, delta="one"))]
    env = SubagentEnvelope(task="a", context="", memory_storage_uri="local://m", parent_run_id="p")

    async def subprocess_exec(*_a: object, **_k: object) -> FakeProcess:
        return FakeProcess(lines, exit_code=0)

    hook = AsyncMock()
    count = 0
    async for _ in spawn_subagent(
        "s.py",
        env,
        scratch_dir=tmp_scratch,
        on_event=hook,
        subprocess_exec=subprocess_exec,
    ):
        count += 1
    assert count == 1
    hook.assert_awaited_once()


@pytest.mark.asyncio
async def test_spawn_subagent_malformed_line_emits_error_continues(
    tmp_scratch: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    rid = "r"
    good = event_to_json(AssistantDelta(request_id=rid, delta="ok"))
    lines = ["not-json", good]
    env = SubagentEnvelope(task="a", context="", memory_storage_uri="local://m", parent_run_id="p")

    async def subprocess_exec(*_a: object, **_k: object) -> FakeProcess:
        return FakeProcess(lines, exit_code=0)

    collected = []
    with caplog.at_level("WARNING", logger="monkeybot.core.subagents.subagent_proto"):
        async for evt in spawn_subagent(
            "s.py",
            env,
            scratch_dir=tmp_scratch,
            subprocess_exec=subprocess_exec,
        ):
            collected.append(evt)
    assert any(isinstance(e, Error) for e in collected)
    assert isinstance(collected[-1], AssistantDelta)
    assert "subagent NDJSON parse error" in caplog.text
    assert "parent_run_id=p" in caplog.text


@pytest.mark.asyncio
async def test_spawn_subagent_nonzero_exit_logs_warning(
    tmp_scratch: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    env = SubagentEnvelope(task="a", context="", memory_storage_uri="local://m", parent_run_id="p")

    async def subprocess_exec(*_a: object, **_k: object) -> FakeProcess:
        return FakeProcess([], exit_code=7)

    with caplog.at_level("WARNING", logger="monkeybot.core.subagents.subagent_proto"):
        collected = [
            evt
            async for evt in spawn_subagent(
                "s.py",
                env,
                scratch_dir=tmp_scratch,
                subprocess_exec=subprocess_exec,
            )
        ]

    assert any(isinstance(e, Error) and "code 7" in e.error for e in collected)
    assert "subagent process exited nonzero" in caplog.text
    assert "exit_code=7" in caplog.text


@pytest.mark.asyncio
async def test_default_subprocess_exec_discards_stderr_to_avoid_deadlock(tmp_path: Path) -> None:
    script = tmp_path / "child.py"
    script.write_text(
        "import sys\nsys.stderr.write('x' * 200000)\nsys.stderr.flush()\nprint('ok', flush=True)\n",
        encoding="utf-8",
    )
    proc = await _default_subprocess_exec(sys.executable, "-u", str(script))
    assert proc.stdout is not None
    assert (await asyncio.wait_for(proc.stdout.readline(), timeout=2)).strip() == b"ok"
    assert await asyncio.wait_for(proc.wait(), timeout=2) == 0


@pytest.mark.asyncio
async def test_default_subprocess_exec_reads_ndjson_lines_over_64kib(
    tmp_path: Path,
) -> None:
    assert SUBAGENT_STDOUT_LINE_LIMIT > 65536
    big_text = "m" * (70 * 1024)
    line = event_to_json(SystemPromptSnapshot(request_id="r", inner_turn=1, text=big_text))
    assert len(line.encode("utf-8")) > 65536

    script = tmp_path / "child.py"
    script.write_text(
        f"import sys\nsys.stdout.write({line!r} + '\\n')\nsys.stdout.flush()\n",
        encoding="utf-8",
    )
    proc = await _default_subprocess_exec(sys.executable, "-u", str(script))
    assert proc.stdout is not None
    raw = await asyncio.wait_for(proc.stdout.readline(), timeout=5)
    assert len(raw) > 65536
    assert b'"type":"SystemPromptSnapshot"' in raw
    assert await asyncio.wait_for(proc.wait(), timeout=2) == 0


@pytest.mark.asyncio
async def test_spawn_subagent_streams_oversized_system_prompt_snapshot(
    tmp_scratch: Path,
) -> None:
    big_text = "n" * (70 * 1024)
    snap = SystemPromptSnapshot(request_id="r", inner_turn=0, text=big_text)
    lines = [
        event_to_json(Thinking(request_id="r")),
        event_to_json(snap),
        event_to_json(AssistantDelta(request_id="r", delta="done")),
    ]
    env = SubagentEnvelope(
        task="t",
        context="",
        memory_storage_uri="local://m",
        parent_run_id="p",
    )

    async def subprocess_exec(*_a: object, **_k: object) -> FakeProcess:
        return FakeProcess(lines, exit_code=0)

    collected = [
        evt
        async for evt in spawn_subagent(
            "s.py",
            env,
            scratch_dir=tmp_scratch,
            subprocess_exec=subprocess_exec,
        )
    ]
    assert isinstance(collected[0], Thinking)
    assert isinstance(collected[1], SystemPromptSnapshot)
    assert len(collected[1].text) == 70 * 1024
    assert isinstance(collected[2], AssistantDelta)


def test_subagent_envelope_tools_roundtrip_and_validation() -> None:
    unrestricted = SubagentEnvelope(
        task="t",
        context="",
        memory_storage_uri="local://m",
        parent_run_id="p1",
    )
    assert unrestricted.tools == ALL_TOOLS
    assert "tools" not in json.loads(unrestricted.to_json())
    assert SubagentEnvelope.from_json(unrestricted.to_json()) == unrestricted

    ro = SubagentEnvelope(
        task="t",
        context="",
        memory_storage_uri="local://m",
        parent_run_id="p1",
        tools=READ_ONLY_TOOLS,
    )
    assert json.loads(ro.to_json())["tools"] == "read_only"
    assert SubagentEnvelope.from_json(ro.to_json()) == ro

    allow = SubagentEnvelope(
        task="t",
        context="",
        memory_storage_uri="local://m",
        parent_run_id="p1",
        tools=ToolScope(mode="allowlist", allowlist=("read_file", "grep")),
    )
    assert json.loads(allow.to_json())["tools"] == ["read_file", "grep"]
    assert SubagentEnvelope.from_json(allow.to_json()) == allow

    bad_payload = json.dumps(
        {
            "task": "t",
            "context": "",
            "memory_storage_uri": "local://m",
            "parent_run_id": "p1",
            "tools": ["read_file", "task"],
        }
    )
    with pytest.raises(ValueError, match="forbidden tool 'task'"):
        SubagentEnvelope.from_json(bad_payload)


@pytest.mark.asyncio
async def test_spawn_subagent_stream_reader_limit_overrun_emits_error_and_kills(
    tmp_scratch: Path,
) -> None:
    reader = asyncio.StreamReader(limit=64)
    reader.feed_data(b"x" * 200 + b"\n")
    reader.feed_eof()

    class _OverflowProc:
        def __init__(self) -> None:
            self.stdin = FakeStdin()
            self.stdout = reader
            self.returncode: int | None = None
            self.killed = False

        def kill(self) -> None:
            self.killed = True
            self.returncode = -9

        async def wait(self) -> int:
            return self.returncode if self.returncode is not None else 0

    proc = _OverflowProc()
    env = SubagentEnvelope(task="t", context="", memory_storage_uri="local://m", parent_run_id="p")

    async def subprocess_exec(*_a: object, **_k: object) -> _OverflowProc:
        return proc

    collected = [
        evt
        async for evt in spawn_subagent(
            "s.py",
            env,
            scratch_dir=tmp_scratch,
            subprocess_exec=subprocess_exec,
        )
    ]
    assert proc.killed is True
    assert any(isinstance(e, Error) and "exceeded StreamReader limit" in e.error for e in collected)


@pytest.mark.asyncio
async def test_spawn_subagent_does_not_swallow_unrelated_value_error(
    tmp_scratch: Path,
) -> None:
    class _BrokenStdout:
        async def readline(self) -> bytes:
            raise ValueError("unexpected decoder bug")

    class _BrokenProc:
        def __init__(self) -> None:
            self.stdin = FakeStdin()
            self.stdout = _BrokenStdout()
            self.returncode: int | None = None

        async def wait(self) -> int:
            return 0

    env = SubagentEnvelope(task="t", context="", memory_storage_uri="local://m", parent_run_id="p")

    async def subprocess_exec(*_a: object, **_k: object) -> _BrokenProc:
        return _BrokenProc()

    with pytest.raises(ValueError, match="unexpected decoder bug"):
        async for _ in spawn_subagent(
            "s.py",
            env,
            scratch_dir=tmp_scratch,
            subprocess_exec=subprocess_exec,
        ):
            pass

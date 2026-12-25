"""Reproducible CPU & memory baseline benchmark for parallel monkeybot agents.

Zero network calls. Uses scripted providers, local SQLite, and local temp dirs.

Usage:
    .venv/bin/python scripts/perf_parallel_baseline.py --json /tmp/baseline.json
"""

from __future__ import annotations

# ruff: noqa: E402
import argparse
import asyncio
import gc
import hashlib
import inspect
import json
import os
import subprocess
import sys
import tempfile
import time
import tracemalloc
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from monkeybot.core.attachments.resolve import resolve_messages_for_provider
from monkeybot.core.attachments.store import FilesystemAttachmentStore
from monkeybot.core.context import TurnContext
from monkeybot.core.llm.provider import (
    Done,
    Message,
    ProviderEvent,
    TextDelta,
    ToolCall,
    UsageEvent,
)
from monkeybot.core.persistence.sqlite_backend import SQLiteStorageBackend
from monkeybot.core.runtime import preempt as preempt_mod
from monkeybot.core.runtime.loop import run as run_loop
from monkeybot.core.runtime.preempt import race_preempt
from monkeybot.core.runtime.prompt_ledger import PromptTokenLedger
from monkeybot.core.subagents.subagent_proto import SubagentEnvelope
from monkeybot.core.subagents.supervisor import SubagentSpawn, SubagentSupervisor
from monkeybot.core.tools import memory_guard
from monkeybot.core.tools.session_jobs import SessionJobs
from monkeybot.core.tools.terminal import TerminalExecutor
from monkeybot.core.tools.types import ToolExecutionResult
from monkeybot.core.tools.workspace_service import WorkspaceFileService
from monkeybot.core.types.content_blocks import Text, ToolRequest, ToolResponse
from monkeybot.core.types.types_tools import ToolDef
from monkeybot.core.verifier.classify import fail_open_classification
from monkeybot.core.verifier.ledger import GoalLedger
from monkeybot.providers.request_budget import request_bytes_sliced
from testkit.context import tool_ctx


def _make_history(n_rows: int, *, repeats: int = 80) -> list[Message]:
    msgs: list[Message] = []
    body = "def fn():\n    return 42\n" * repeats
    for i in range(n_rows // 2):
        msgs.append(
            Message(
                role="assistant",
                row_id=f"r{i * 2}",
                content=[
                    Text(text=f"Step {i}: inspecting module and planning edit."),
                    ToolRequest(
                        id=f"c{i}",
                        name="read_file",
                        args={"path": f"src/mod_{i}.py", "offset": 1, "limit": 200},
                    ),
                ],
            )
        )
        msgs.append(
            Message(
                role="user",
                row_id=f"r{i * 2 + 1}",
                content=[
                    ToolResponse(
                        id=f"c{i}",
                        tool_name="read_file",
                        result=[Text(text=body)],
                    )
                ],
            )
        )
    return msgs


def _make_tools(n: int = 21) -> list[ToolDef]:
    return [
        ToolDef(
            name=f"tool_{i}",
            description=f"Tool {i} description " + ("detail " * 25),
            input_schema={
                "type": "object",
                "properties": {
                    f"arg_{j}": {"type": "string", "description": "desc " * 10} for j in range(6)
                },
                "required": ["arg_0"],
            },
        )
        for i in range(n)
    ]


def _measure_import(label: str, code: str) -> dict[str, Any]:
    snippet = (
        "import json, resource, time\n"
        "t0 = time.perf_counter()\n"
        f"{code}\n"
        "dt = (time.perf_counter() - t0) * 1000.0\n"
        "rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024.0 * 1024.0)\n"
        "print(json.dumps({'wall_ms': round(dt, 1), 'max_rss_mib': round(rss, 2)}))\n"
    )
    raw = subprocess.check_output([sys.executable, "-c", snippet], text=True).strip()
    data: dict[str, Any] = json.loads(raw.splitlines()[-1])
    data["label"] = label
    return data


def bench_imports() -> dict[str, Any]:
    cases = [
        ("core_context", "import monkeybot.core.context"),
        ("subagent_worker", "import monkeybot.core.subagents.subagent_worker"),
        (
            "subagent_worker_anthropic",
            "import os\n"
            "os.environ.setdefault('ANTHROPIC_API_KEY', 'sk-ant-bench-dummy')\n"
            "import monkeybot.core.subagents.subagent_worker\n"
            "from monkeybot.core.config.settings import get_provider_config\n"
            "get_provider_config(provider='anthropic', model_name='claude-sonnet-4-5')",
        ),
        ("gateway_sse_app", "import monkeybot.gateway.sse.app"),
    ]
    return {name: _measure_import(name, code) for name, code in cases}


async def bench_hot_paths() -> dict[str, Any]:
    tools = _make_tools(21)
    out: dict[str, Any] = {}
    with tempfile.TemporaryDirectory() as tmp:
        store = FilesystemAttachmentStore(Path(tmp))
        for n_rows in (200, 800):
            hist = _make_history(n_rows)
            row_out: dict[str, Any] = {}

            gc.collect()
            tracemalloc.start()
            t0 = time.perf_counter()
            for _ in range(10):
                _ = resolve_messages_for_provider(hist, attachment_store=store, session_id="s1")
            dt = (time.perf_counter() - t0) / 10 * 1000.0
            _, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            row_out["resolve_messages"] = {
                "ms_per_call": round(dt, 2),
                "peak_mib": round(peak / (1024 * 1024), 3),
            }

            gc.collect()
            tracemalloc.start()
            t0 = time.perf_counter()
            req_bytes = 0
            for _ in range(10):
                req_bytes = await request_bytes_sliced(hist, tools)
            dt = (time.perf_counter() - t0) / 10 * 1000.0
            _, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            row_out["request_bytes_sliced"] = {
                "ms_per_call": round(dt, 2),
                "peak_mib": round(peak / (1024 * 1024), 3),
                "bytes": req_bytes,
            }

            ledger = PromptTokenLedger()
            ledger.note_real_count(100_000)
            ledger.observe(prompt_tokens=100_000, output_tokens=500, messages=hist, tools=tools)
            gc.collect()
            tracemalloc.start()
            t0 = time.perf_counter()
            for _ in range(10):
                ledger.drop_if_tools_changed(tools)
                _ = ledger.consider(hist, tools, window_tokens=1_000_000)
            dt = (time.perf_counter() - t0) / 10 * 1000.0
            _, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            row_out["prompt_token_ledger"] = {
                "ms_per_call": round(dt, 2),
                "peak_mib": round(peak / (1024 * 1024), 3),
            }

            out[f"rows_{n_rows}"] = row_out
    return out


class _LoopLagMonitor:
    def __init__(self, interval_s: float = 0.01) -> None:
        self._interval = interval_s
        self._stop = asyncio.Event()
        self.max_lag_ms = 0.0
        self._task: asyncio.Task[None] | None = None

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        while not self._stop.is_set():
            target = loop.time() + self._interval
            await asyncio.sleep(self._interval)
            lag_ms = max(0.0, (loop.time() - target) * 1000.0)
            if lag_ms > self.max_lag_ms:
                self.max_lag_ms = lag_ms

    def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> float:
        self._stop.set()
        if self._task is not None:
            await self._task
        return self.max_lag_ms


async def bench_preempt_streams() -> dict[str, Any]:
    async def fake_stream(n: int) -> AsyncIterator[str]:
        for i in range(n):
            await asyncio.sleep(0)
            yield f"tok{i}"

    preempt = asyncio.Event()
    cancel = asyncio.Event()

    guard_cls = getattr(preempt_mod, "StreamPreemptGuard", None)

    async def run_one() -> int:
        count = 0
        it = fake_stream(300).__aiter__()
        if guard_cls is not None:
            async with guard_cls(preempt, cancelled=cancel, idle_timeout_s=300.0) as guard:
                while True:
                    try:
                        await guard.next_event(it.__anext__())
                        count += 1
                    except StopAsyncIteration:
                        break
        else:
            while True:
                try:
                    await race_preempt(
                        it.__anext__(), preempt, cancelled=cancel, idle_timeout_s=300.0
                    )
                    count += 1
                except StopAsyncIteration:
                    break
        return count

    gc.collect()
    tracemalloc.start()
    lag = _LoopLagMonitor()
    lag.start()
    t0 = time.perf_counter()
    c0 = time.process_time()
    counts = await asyncio.gather(*(run_one() for _ in range(20)))
    wall_ms = (time.perf_counter() - t0) * 1000.0
    cpu_ms = (time.process_time() - c0) * 1000.0
    max_lag_ms = await lag.stop()
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    return {
        "chunks_total": sum(counts),
        "wall_ms": round(wall_ms, 1),
        "cpu_ms": round(cpu_ms, 1),
        "peak_mib": round(peak / (1024 * 1024), 3),
        "max_lag_ms": round(max_lag_ms, 2),
    }


class _BenchProvider:
    name = "bench"
    supports_streaming = True

    def __init__(self, inner_turns: int, deltas_per_turn: int) -> None:
        self._inner_turns = inner_turns
        self._deltas_per_turn = deltas_per_turn
        self._calls = 0

    async def count_input_tokens(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolDef],
        *,
        model: str,
        thinking_budget: int | None = None,
        vertex_google_search: bool = False,
        hints: Any = None,
    ) -> int:
        del messages, tools, model, thinking_budget, vertex_google_search, hints
        return 20_000

    async def stream(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolDef],
        *,
        model: str,
        thinking_budget: int | None = None,
        vertex_google_search: bool = False,
        hints: Any = None,
    ) -> AsyncIterator[ProviderEvent]:
        del messages, tools, model, thinking_budget, vertex_google_search, hints
        self._calls += 1
        step = self._calls
        for i in range(self._deltas_per_turn):
            await asyncio.sleep(0)
            yield TextDelta(text=f"s{step}.{i} ")
        if step < self._inner_turns:
            yield ToolCall(call_id=f"tc_{step}", name="noop", args={"step": step})
        yield UsageEvent(input_tokens=20_000 + step * 50, output_tokens=64, cached_tokens=0)
        yield Done()


class _BenchExecutor:
    async def execute(self, call: ToolCall, ctx: TurnContext) -> ToolExecutionResult:
        del ctx
        return ToolExecutionResult(
            blocks=[Text(text=f"ok:{call.name}:{call.args.get('step')}")],
            error=None,
        )

    def running_background_jobs(self) -> list[Any]:
        return []


async def bench_parallel_loops() -> dict[str, Any]:
    n_agents = 20
    inner_turns = 8
    deltas_per_turn = 30
    seed_rows = _make_history(120, repeats=15)
    tools = [
        ToolDef(
            name="noop",
            description="No-op benchmark tool.",
            input_schema={"type": "object", "properties": {"step": {"type": "integer"}}},
        )
    ]

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        store = FilesystemAttachmentStore(tmp_path)
        db_url = f"sqlite:///{tmp_path / 'bench.db'}"
        backend = SQLiteStorageBackend(db_url)
        await backend.open(run_schema=True)
        try:
            history = backend.history()
            for idx in range(n_agents):
                tid = f"agent-{idx:02d}"
                for msg in seed_rows:
                    await history.append(tid, msg)

            async def run_agent(idx: int) -> tuple[str, int]:
                tid = f"agent-{idx:02d}"
                ctx = TurnContext(
                    thread_id=tid,
                    request_id=f"req-{idx:02d}",
                    agent_md="# Bench Agent",
                    memory_index=[],
                    skills=[],
                    user_id=None,
                    parent_run_id=None,
                    model="bench-model",
                    tools=tools,
                    workspace_root=tmp_path,
                    context_window_tokens=1_000_000,
                )
                provider = _BenchProvider(inner_turns, deltas_per_turn)
                executor = _BenchExecutor()
                chunks: list[str] = []
                async for evt in run_loop(
                    f"Run benchmark for {tid}",
                    ctx,
                    provider=provider,
                    history=history,
                    inspectors=[],
                    tool_executor=executor,
                    attachment_store=store,
                    max_turns=inner_turns + 2,
                ):
                    text = getattr(evt, "text", None)
                    if type(evt).__name__ == "AssistantDelta" and isinstance(text, str):
                        chunks.append(text)
                    elif type(evt).__name__ == "ToolCallResult":
                        chunks.append(f"[R:{getattr(evt, 'result', '')}]")
                    elif type(evt).__name__ == "Error":
                        raise RuntimeError(f"bench loop error: {evt}")
                rows = await history.load(tid)
                digest = hashlib.sha256("".join(chunks).encode("utf-8")).hexdigest()[:16]
                return digest, len(rows)

            gc.collect()
            tracemalloc.start()
            base_cur, _ = tracemalloc.get_traced_memory()
            lag = _LoopLagMonitor()
            lag.start()
            t0 = time.perf_counter()
            c0 = time.process_time()
            results = await asyncio.gather(*(run_agent(i) for i in range(n_agents)))
            wall_ms = (time.perf_counter() - t0) * 1000.0
            cpu_ms = (time.process_time() - c0) * 1000.0
            max_lag_ms = await lag.stop()
            _, peak = tracemalloc.get_traced_memory()
            gc.collect()
            after_cur, _ = tracemalloc.get_traced_memory()
            tracemalloc.stop()

            combined_checksum = hashlib.sha256(
                json.dumps(results, separators=(",", ":")).encode("utf-8")
            ).hexdigest()[:16]
            return {
                "agents": n_agents,
                "wall_ms": round(wall_ms, 1),
                "cpu_ms": round(cpu_ms, 1),
                "peak_mib": round(peak / (1024 * 1024), 3),
                "retained_kib": round(max(0, after_cur - base_cur) / 1024.0, 1),
                "max_lag_ms": round(max_lag_ms, 2),
                "row_counts_sum": sum(r[1] for r in results),
                "checksum": combined_checksum,
            }
        finally:
            await backend.close()


async def bench_retention_and_buffers() -> dict[str, Any]:
    out: dict[str, Any] = {}

    # 1. SubagentSupervisor retention (60 runs: 40 awaited, 20 unawaited)
    async def _fake_inline(**kwargs: object) -> dict[str, Any]:
        return {
            "ok": True,
            "exit_reason": "completed",
            "final_message": "x" * 32_768,
            "run_id": str(kwargs["run_id"]),
            "child_thread_id": str(kwargs["child_thread_id"]),
            "subagent_type": None,
        }

    gc.collect()
    tracemalloc.start()
    base_cur, _ = tracemalloc.get_traced_memory()
    sup = SubagentSupervisor(
        session_id="sess", run_store=None, max_background=8, run_inline=_fake_inline
    )
    for i in range(60):
        rid = f"run-{i:02d}"
        env_copy = dict(os.environ)
        env_copy[f"EXTRA_{i}"] = "v" * 256
        spec = SubagentSpawn(
            script=Path("worker.py"),
            envelope=SubagentEnvelope(
                task="t",
                context="",
                memory_storage_uri="",
                parent_run_id="p",
                parent_session_id="sess",
            ),
            scratch=Path("/tmp"),
            child_env=env_copy,
            timeout=5,
            ctx=tool_ctx(),
            call=ToolCall(call_id=f"c{i}", name="task", args={}),
            run_id=rid,
            child_thread_id=f"subagent:sess:{rid}",
            subagent_type=None,
            task="t",
            session_id="sess",
            publisher=object(),
            artifact_check=lambda: (None, []),
        )
        await sup.spawn(spec)
        task = sup._runs[rid].task
        assert task is not None
        await task
        if i < 40:
            await sup.await_run(rid, session_id="sess", wait_seconds=1, turn_cancelled=None)
    gc.collect()
    after_cur, _ = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    await sup.aclose("done")
    out["subagent_supervisor"] = {
        "runs_retained": len(sup._runs),
        "retained_kib": round(max(0, after_cur - base_cur) / 1024.0, 1),
    }

    # 2. SessionJobs settled handles
    with tempfile.TemporaryDirectory() as tmp:
        gc.collect()
        tracemalloc.start()
        base_cur, _ = tracemalloc.get_traced_memory()
        jobs = SessionJobs(max_jobs=4)
        for _ in range(30):
            job = await jobs.spawn(
                "echo",
                ["hi"],
                effective=10,
                hit_ceiling=False,
                log_dir=Path(tmp),
                executable="/bin/echo",
                exec_args=["hi"],
                exec_cwd=tmp,
                env=None,
            )
            await jobs.wait_until_settled(job.job_id, timeout=5.0)
        gc.collect()
        after_cur, _ = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        out["session_jobs"] = {
            "procs_retained": len(jobs._procs),
            "retained_kib": round(max(0, after_cur - base_cur) / 1024.0, 1),
        }
        await jobs.aclose("done")

    # 3. GoalLedger idle workers (50 threads)
    class _FakeLedgerStore:
        async def list_entries(self, thread_id: str) -> list[Any]:
            del thread_id
            return []

        async def commit_classified(self, entry: Any, status_updates: Any = ()) -> Any:
            del status_updates
            return entry

        async def delete_entry(self, entry_id: str) -> None:
            del entry_id

    class _FakeClassifier:
        async def classify(self, verbatim: str, open_entries: Any, *, thread_id: str) -> Any:
            del verbatim, thread_id
            return fail_open_classification(open_entries)

    kwargs: dict[str, Any] = {}
    if "worker_idle_timeout_s" in inspect.signature(GoalLedger.__init__).parameters:
        kwargs["worker_idle_timeout_s"] = 0.05
    ledger = GoalLedger(_FakeLedgerStore(), _FakeClassifier(), **kwargs)  # type: ignore[arg-type]
    for i in range(50):
        ledger.admit(
            f"thread-{i:02d}",
            f"task {i}",
            provenance="human",  # type: ignore[arg-type]
            channel="message",  # type: ignore[arg-type]
        )
    await ledger.wait_all_idle()
    await asyncio.sleep(0.2)
    out["goal_ledger"] = {
        "live_workers_after_idle": len(ledger._workers),
        "live_queues_after_idle": len(ledger._queues),
    }
    ledger.close()

    # 4. TerminalExecutor 12 MiB stdout burst
    term = TerminalExecutor()
    gc.collect()
    tracemalloc.start()
    t0 = time.perf_counter()
    res = await term.execute(
        "python3",
        ["-c", "import sys; sys.stdout.buffer.write(b'A' * (12 * 1024 * 1024))"],
        timeout=30,
    )
    dt = (time.perf_counter() - t0) * 1000.0
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    out["terminal_12mib"] = {
        "wall_ms": round(dt, 1),
        "peak_mib": round(peak / (1024 * 1024), 3),
        "stdout_len": len(res.stdout),
        "truncated_marker": "[Output truncated at 1MB limit]" in res.stdout,
    }

    # 5. WorkspaceFileService.read_file on 12 MiB file
    with tempfile.TemporaryDirectory() as tmp:
        big = Path(tmp) / "big.txt"
        line = ("x" * 120) + "\n"
        big.write_text(line * 105_000, encoding="utf-8")
        svc = WorkspaceFileService(Path(tmp))
        gc.collect()
        tracemalloc.start()
        t0 = time.perf_counter()
        rf = svc.read_file("big.txt", offset=1, limit=100)
        dt = (time.perf_counter() - t0) * 1000.0
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        out["read_file_12mib"] = {
            "wall_ms": round(dt, 2),
            "peak_mib": round(peak / (1024 * 1024), 3),
            "total_lines": rf["total_lines"],
            "end_line": rf["end_line"],
            "next_offset": rf.get("next_offset"),
        }

    # 6. MemoryGuard 8 concurrent pollers calling default ps reader
    ps_calls = 0
    real_run = subprocess.run

    def _spy_run(*args: Any, **kwargs: Any) -> Any:
        nonlocal ps_calls
        ps_calls += 1

        class _FakeCompleted:
            stdout = "10 1 10 S 10240\n"

        return _FakeCompleted()

    memory_guard.subprocess.run = _spy_run  # type: ignore[assignment]
    try:
        stop_at = time.monotonic() + 0.6
        tasks = [
            asyncio.create_task(
                memory_guard.guard_process_tree(
                    10,
                    limit_bytes=1024 * 1024 * 1024,
                    poll_seconds=0.15,
                    on_kill=lambda _k: None,
                    alive=lambda: time.monotonic() < stop_at,
                )
            )
            for _ in range(8)
        ]
        await asyncio.gather(*tasks)
    finally:
        memory_guard.subprocess.run = real_run
    out["memory_guard_8x"] = {"ps_calls": ps_calls}

    return out


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", type=Path, default=None)
    args = parser.parse_args()

    report: dict[str, Any] = {
        "imports": bench_imports(),
        "hot_paths": await bench_hot_paths(),
        "preempt_streams": await bench_preempt_streams(),
        "parallel_loops": await bench_parallel_loops(),
        "retention_and_buffers": await bench_retention_and_buffers(),
    }

    print(json.dumps(report, indent=2))
    if args.json is not None:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    asyncio.run(main())

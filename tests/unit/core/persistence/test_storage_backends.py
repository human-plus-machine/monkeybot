from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
import pytest_asyncio

from monkeybot.core.llm.provider import Message
from monkeybot.core.llm.usage import Usage, UsageSummary
from monkeybot.core.persistence.backends import create_storage_backend
from monkeybot.core.persistence.durable_runs import SubagentEnvelope, SubagentRunRow
from monkeybot.core.persistence.sqlite_backend import SQLiteStorageBackend


@pytest_asyncio.fixture
async def sqlite_backend():
    backend = SQLiteStorageBackend("sqlite:///:memory:")
    await backend.open()
    yield backend
    await backend.close()


def _make_envelope(task: str = "do something", parent_run_id: str = "p1") -> SubagentEnvelope:
    return SubagentEnvelope(
        task=task,
        context="ctx",
        memory_storage_uri="local:///mem",
        parent_run_id=parent_run_id,
    )


@pytest.mark.asyncio
async def test_sqlite_open_run_schema_false_skips_apply_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[object] = []

    async def spy_apply(conn: object) -> None:
        calls.append(conn)

    monkeypatch.setattr(
        "monkeybot.core.persistence.sqlite_backend.apply_schema",
        spy_apply,
    )
    backend = SQLiteStorageBackend("sqlite:///:memory:")
    await backend.open(run_schema=False)
    assert calls == []
    await backend.close()


@pytest.mark.asyncio
async def test_sqlite_open_run_schema_false_reads_writes_after_manual_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from monkeybot.core.persistence.sqlite import apply_schema

    calls: list[object] = []

    async def spy_apply(conn: object) -> None:
        calls.append(conn)

    monkeypatch.setattr(
        "monkeybot.core.persistence.sqlite_backend.apply_schema",
        spy_apply,
    )
    backend = SQLiteStorageBackend("sqlite:///:memory:")
    await backend.open(run_schema=False)
    assert calls == []
    await apply_schema(backend._conn)  # type: ignore[arg-type]
    store = backend.history()
    msg = Message.text("user", "hello")
    await store.append("t-auto-schema", msg)
    assert await store.load("t-auto-schema") == [msg]
    await backend.close()


@pytest.mark.asyncio
async def test_postgres_open_run_schema_false_skips_apply_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    try:
        import asyncpg  # noqa: F401
    except ImportError:
        pytest.skip("asyncpg is not installed")

    from unittest.mock import AsyncMock, MagicMock

    from monkeybot.core.persistence.postgres import PostgresStorageBackend

    apply_calls: list[object] = []

    async def spy_apply(pool: object) -> None:
        apply_calls.append(pool)

    mock_pool = MagicMock()
    mock_pool.close = AsyncMock()
    monkeypatch.setattr(
        "monkeybot.core.persistence.postgres.asyncpg.create_pool",
        AsyncMock(return_value=mock_pool),
    )
    monkeypatch.setattr(
        "monkeybot.core.persistence.postgres._apply_schema",
        spy_apply,
    )

    backend = PostgresStorageBackend("postgresql://localhost/test")
    await backend.open(run_schema=False)
    assert apply_calls == []
    assert backend._pool is mock_pool
    loops = backend.scheduled_loops()
    assert loops is backend.scheduled_loops()
    await backend.close()


def _require_asyncpg() -> None:
    try:
        import asyncpg  # noqa: F401
    except ImportError:
        pytest.skip("asyncpg is not installed")


class _FakeAsyncpgConn:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[object, ...]]] = []

    def _check_arity(self, query: str, args: tuple[object, ...]) -> None:
        import re

        placeholders = {int(m) for m in re.findall(r"\$(\d+)", query)}
        expected = max(placeholders) if placeholders else 0
        assert len(args) == expected, (
            f"query expects {expected} args (placeholders {sorted(placeholders)}), "
            f"got {len(args)}: {query!r}"
        )

    async def fetch(self, query: str, *args: object) -> list[object]:
        self._check_arity(query, args)
        self.calls.append((query, args))
        return []

    async def fetchval(self, query: str, *args: object) -> object:
        self._check_arity(query, args)
        self.calls.append((query, args))
        return None

    async def execute(self, query: str, *args: object) -> str:
        self._check_arity(query, args)
        self.calls.append((query, args))
        return "OK"

    def transaction(self) -> _FakeAsyncpgTransaction:
        return _FakeAsyncpgTransaction()


class _FakeAsyncpgTransaction:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *exc: object) -> None:
        return None


class _FakeAsyncpgAcquire:
    def __init__(self, conn: _FakeAsyncpgConn) -> None:
        self._conn = conn

    async def __aenter__(self) -> _FakeAsyncpgConn:
        return self._conn

    async def __aexit__(self, *exc: object) -> None:
        return None


class _FakeAsyncpgPool:
    def __init__(self, conn: _FakeAsyncpgConn) -> None:
        self._conn = conn

    def acquire(self) -> _FakeAsyncpgAcquire:
        return _FakeAsyncpgAcquire(self._conn)


@pytest.mark.asyncio
async def test_postgres_list_threads_query_does_not_reference_ungrouped_column() -> None:
    _require_asyncpg()
    from monkeybot.core.persistence.postgres import PostgresHistoryStore

    fake_conn = _FakeAsyncpgConn()
    store = PostgresHistoryStore(_FakeAsyncpgPool(fake_conn), "agent-a")  # type: ignore[arg-type]
    await store.list_threads()

    assert len(fake_conn.calls) == 1
    query = fake_conn.calls[0][0]
    assert "h2.agent_scope = h.agent_scope" not in query


@pytest.mark.asyncio
async def test_postgres_load_reset_clear_use_correct_arity() -> None:
    _require_asyncpg()
    from monkeybot.core.persistence.postgres import PostgresHistoryStore

    fake_conn = _FakeAsyncpgConn()
    store = PostgresHistoryStore(_FakeAsyncpgPool(fake_conn), "agent-a")  # type: ignore[arg-type]

    await store.load("t1")
    await store.load("t1", limit=5)
    await store.clear("t1")
    await store.reset("t1", [])

    assert len(fake_conn.calls) == 4


def test_factory_returns_sqlite_backend_for_sqlite_url() -> None:
    backend = create_storage_backend("sqlite:///:memory:")
    assert isinstance(backend, SQLiteStorageBackend)


def test_factory_raises_value_error_for_unknown_scheme() -> None:
    with pytest.raises(ValueError, match="Unsupported DB URL scheme"):
        create_storage_backend("mysql://localhost/db")


def test_factory_raises_runtime_error_for_postgres_without_asyncpg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "monkeybot.core.persistence.postgres", None)

    with pytest.raises(RuntimeError, match="asyncpg is not installed"):
        create_storage_backend("postgresql://localhost/db")


def test_factory_postgres_scheme_alias_without_asyncpg(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "monkeybot.core.persistence.postgres", None)

    with pytest.raises(RuntimeError, match="asyncpg is not installed"):
        create_storage_backend("postgres://localhost/db")


def test_importing_backends_does_not_load_sqlite_impl() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, monkeybot.core.persistence.backends; "
                "forbidden = {"
                "'monkeybot.core.persistence.sqlite_backend', "
                "'monkeybot.core.persistence.postgres', "
                "'monkeybot.core.persistence.firestore', "
                "'aiosqlite', "
                "'asyncpg'"
                "}; "
                "bad = [k for k in sys.modules if k in forbidden or k == 'google.cloud' or k.startswith('google.cloud.')]; "
                "assert not bad, bad"
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


@pytest.mark.asyncio
async def test_sqlite_backend_raises_before_open() -> None:
    backend = SQLiteStorageBackend("sqlite:///:memory:")
    with pytest.raises(RuntimeError, match="open\\(\\) has not been called"):
        backend.history()
    with pytest.raises(RuntimeError, match="open\\(\\) has not been called"):
        backend.usage()
    with pytest.raises(RuntimeError, match="open\\(\\) has not been called"):
        backend.runs()
    with pytest.raises(RuntimeError, match="open\\(\\) has not been called"):
        backend.scheduled_loops()


@pytest.mark.asyncio
async def test_sqlite_backend_history_returns_same_instance(
    sqlite_backend: SQLiteStorageBackend,
) -> None:
    h1 = sqlite_backend.history()
    h2 = sqlite_backend.history()
    assert h1 is h2


@pytest.mark.asyncio
async def test_sqlite_backend_usage_returns_same_instance(
    sqlite_backend: SQLiteStorageBackend,
) -> None:
    u1 = sqlite_backend.usage()
    u2 = sqlite_backend.usage()
    assert u1 is u2


@pytest.mark.asyncio
async def test_sqlite_backend_runs_returns_same_instance(
    sqlite_backend: SQLiteStorageBackend,
) -> None:
    r1 = sqlite_backend.runs()
    r2 = sqlite_backend.runs()
    assert r1 is r2


@pytest.mark.asyncio
async def test_sqlite_backend_scheduled_loops_returns_same_instance(
    sqlite_backend: SQLiteStorageBackend,
) -> None:
    s1 = sqlite_backend.scheduled_loops()
    s2 = sqlite_backend.scheduled_loops()
    assert s1 is s2


@pytest.mark.asyncio
async def test_sqlite_backend_goal_ledger_returns_same_instance(
    sqlite_backend: SQLiteStorageBackend,
) -> None:
    g1 = sqlite_backend.goal_ledger()
    g2 = sqlite_backend.goal_ledger()
    assert g1 is g2


@pytest.mark.asyncio
async def test_history_append_and_load_roundtrip(sqlite_backend: SQLiteStorageBackend) -> None:
    store = sqlite_backend.history()
    msg = Message.text("user", "hello")
    await store.append("t1", msg)
    loaded = await store.load("t1")
    assert loaded == [msg]


@pytest.mark.asyncio
async def test_history_load_returns_oldest_first(sqlite_backend: SQLiteStorageBackend) -> None:
    store = sqlite_backend.history()
    msgs = [Message.text("user", f"m{i}") for i in range(3)]
    for m in msgs:
        await store.append("t2", m)
    loaded = await store.load("t2")
    assert loaded == msgs


@pytest.mark.asyncio
async def test_history_load_respects_limit(sqlite_backend: SQLiteStorageBackend) -> None:
    store = sqlite_backend.history()
    for i in range(10):
        await store.append("t3", Message.text("user", f"m{i}"))
    loaded = await store.load("t3", limit=5)
    assert len(loaded) == 5


@pytest.mark.asyncio
async def test_history_reset_replaces_transcript(sqlite_backend: SQLiteStorageBackend) -> None:
    store = sqlite_backend.history()
    for i in range(5):
        await store.append("t4", Message.text("user", f"old{i}"))
    new_msgs = [Message.text("user", "a"), Message.text("assistant", "b")]
    await store.reset("t4", new_msgs)
    loaded = await store.load("t4")
    assert loaded == new_msgs


@pytest.mark.asyncio
async def test_history_reset_to_empty(sqlite_backend: SQLiteStorageBackend) -> None:
    store = sqlite_backend.history()
    await store.append("t5", Message.text("user", "x"))
    await store.reset("t5", [])
    assert await store.load("t5") == []


@pytest.mark.asyncio
async def test_history_load_empty_thread_returns_empty(
    sqlite_backend: SQLiteStorageBackend,
) -> None:
    store = sqlite_backend.history()
    assert await store.load("nonexistent") == []


@pytest.mark.asyncio
async def test_history_list_threads_isolated_by_agent_scope() -> None:
    backend_a = SQLiteStorageBackend("sqlite:///:memory:", agent_scope="agent-a")
    await backend_a.open()
    try:
        conn = backend_a._conn
        assert conn is not None
        from monkeybot.core.persistence.history import SQLiteHistoryStore

        store_a = backend_a.history()
        store_b = SQLiteHistoryStore(conn, "agent-b")

        await store_a.append("t1", Message.text("user", "agent a's secret"))
        await store_b.append("t2", Message.text("user", "agent b's secret"))

        threads_a = await store_a.list_threads()
        threads_b = await store_b.list_threads()

        assert [t.thread_id for t in threads_a] == ["t1"]
        assert [t.thread_id for t in threads_b] == ["t2"]
        assert await store_a.load("t2") == []
        assert await store_b.load("t1") == []
    finally:
        await backend_a.close()


@pytest.mark.asyncio
async def test_history_list_threads_excludes_subagent_transcripts() -> None:
    from monkeybot.core.persistence.thread_summary import SUBAGENT_THREAD_ID_PREFIX

    backend = SQLiteStorageBackend("sqlite:///:memory:", agent_scope="agent-a")
    await backend.open()
    try:
        store = backend.history()
        await store.append("main-thread", Message.text("user", "hello"))
        await store.append(
            f"{SUBAGENT_THREAD_ID_PREFIX}main-thread:abc123",
            Message.text("user", "subagent internal chatter"),
        )

        threads = await store.list_threads()
        assert [t.thread_id for t in threads] == ["main-thread"]
        loaded = await store.load(f"{SUBAGENT_THREAD_ID_PREFIX}main-thread:abc123")
        assert len(loaded) == 1
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_history_list_threads_case_variant_prefix_not_excluded() -> None:
    backend = SQLiteStorageBackend("sqlite:///:memory:", agent_scope="agent-a")
    await backend.open()
    try:
        store = backend.history()
        await store.append("Subagent:foo", Message.text("user", "a real user session"))
        threads = await store.list_threads()
        assert [t.thread_id for t in threads] == ["Subagent:foo"]
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_history_reset_does_not_cross_scope(tmp_path: Path) -> None:
    from monkeybot.core.persistence.history import SQLiteHistoryStore

    db_path = tmp_path / "shared.db"
    backend_a = SQLiteStorageBackend(f"sqlite:///{db_path}", agent_scope="agent-a")
    await backend_a.open()
    try:
        conn = backend_a._conn
        assert conn is not None
        store_a = backend_a.history()
        store_b = SQLiteHistoryStore(conn, "agent-b")

        await store_a.append("same-id", Message.text("user", "a's message"))
        await store_b.append("same-id", Message.text("user", "b's message"))

        await store_a.reset("same-id", [])

        assert await store_a.load("same-id") == []
        assert await store_b.load("same-id") == [Message.text("user", "b's message")]
    finally:
        await backend_a.close()


@pytest.mark.asyncio
async def test_history_migration_does_not_auto_claim_legacy_rows_when_not_owned(
    tmp_path: Path,
) -> None:
    import time

    import aiosqlite

    db_path = tmp_path / "legacy.db"
    conn = await aiosqlite.connect(str(db_path))
    await conn.execute(
        """CREATE TABLE conversation_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        thread_id TEXT NOT NULL,
        role TEXT NOT NULL,
        content TEXT NOT NULL,
        created_at INTEGER NOT NULL
    )"""
    )
    await conn.execute(
        "INSERT INTO conversation_history(thread_id, role, content, created_at) VALUES (?,?,?,?)",
        (
            "agent-a-legacy-thread",
            "user",
            '[{"type":"text","text":"a\'s secret"}]',
            int(time.time() * 1000),
        ),
    )
    await conn.execute(
        "INSERT INTO conversation_history(thread_id, role, content, created_at) VALUES (?,?,?,?)",
        (
            "agent-b-legacy-thread",
            "user",
            '[{"type":"text","text":"b\'s secret"}]',
            int(time.time() * 1000),
        ),
    )
    await conn.commit()
    await conn.close()

    backend_a = SQLiteStorageBackend(f"sqlite:///{db_path}", agent_scope="agent-a")
    await backend_a.open(run_schema=True)
    try:
        assert await backend_a.history().list_threads() == []
        assert await backend_a.history().load("agent-a-legacy-thread") == []
        assert await backend_a.history().load("agent-b-legacy-thread") == []

        conn2 = backend_a._conn
        assert conn2 is not None
        await conn2.execute(
            "UPDATE conversation_history SET agent_scope = ? WHERE thread_id = ? AND agent_scope = ''",
            ("agent-a", "agent-a-legacy-thread"),
        )
        await conn2.commit()
        assert [t.thread_id for t in await backend_a.history().list_threads()] == [
            "agent-a-legacy-thread"
        ]
        assert await backend_a.history().load("agent-b-legacy-thread") == []
    finally:
        await backend_a.close()


@pytest.mark.asyncio
async def test_history_migration_auto_claims_legacy_rows_when_owned_by_agent_root(
    tmp_path: Path,
) -> None:
    import time

    import aiosqlite

    agent_root = tmp_path / "my-agent"
    data_dir = agent_root / "data"
    data_dir.mkdir(parents=True)
    db_path = data_dir / "monkeybot.db"

    conn = await aiosqlite.connect(str(db_path))
    await conn.execute(
        """CREATE TABLE conversation_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        thread_id TEXT NOT NULL,
        role TEXT NOT NULL,
        content TEXT NOT NULL,
        created_at INTEGER NOT NULL
    )"""
    )
    await conn.execute(
        "INSERT INTO conversation_history(thread_id, role, content, created_at) VALUES (?,?,?,?)",
        (
            "my-old-chat",
            "user",
            '[{"type":"text","text":"pre-upgrade message"}]',
            int(time.time() * 1000),
        ),
    )
    await conn.commit()
    await conn.close()

    backend = SQLiteStorageBackend(
        f"sqlite:///{db_path}", agent_scope="my-agent-id", agent_root=agent_root
    )
    await backend.open(run_schema=True)
    try:
        assert [t.thread_id for t in await backend.history().list_threads()] == ["my-old-chat"]
        assert len(await backend.history().load("my-old-chat")) == 1
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_history_migration_auto_claims_legacy_rows_when_unscoped_opener_ran_first(
    tmp_path: Path,
) -> None:
    import time

    import aiosqlite

    agent_root = tmp_path / "my-agent"
    data_dir = agent_root / "data"
    data_dir.mkdir(parents=True)
    db_path = data_dir / "monkeybot.db"

    conn = await aiosqlite.connect(str(db_path))
    await conn.execute(
        """CREATE TABLE conversation_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        thread_id TEXT NOT NULL,
        role TEXT NOT NULL,
        content TEXT NOT NULL,
        created_at INTEGER NOT NULL
    )"""
    )
    await conn.execute(
        "INSERT INTO conversation_history(thread_id, role, content, created_at) VALUES (?,?,?,?)",
        (
            "my-old-chat",
            "user",
            '[{"type":"text","text":"pre-upgrade message"}]',
            int(time.time() * 1000),
        ),
    )
    await conn.commit()
    await conn.close()

    unscoped = SQLiteStorageBackend(f"sqlite:///{db_path}")
    await unscoped.open(run_schema=True)
    await unscoped.close()

    backend = SQLiteStorageBackend(
        f"sqlite:///{db_path}", agent_scope="my-agent-id", agent_root=agent_root
    )
    await backend.open(run_schema=True)
    try:
        assert [t.thread_id for t in await backend.history().list_threads()] == ["my-old-chat"]
        assert len(await backend.history().load("my-old-chat")) == 1
    finally:
        await backend.close()


def test_db_owned_by_agent_root() -> None:
    from monkeybot.core.persistence.sqlite import db_owned_by_agent_root

    root = Path("/agents/my-agent").resolve()
    assert db_owned_by_agent_root(f"sqlite:///{root}/data/monkeybot.db", root) is True
    assert db_owned_by_agent_root("sqlite:///:memory:", root) is True
    assert db_owned_by_agent_root("sqlite:////shared/team.db", root) is False
    assert db_owned_by_agent_root(f"sqlite:///{root}/data/monkeybot.db", None) is False
    assert db_owned_by_agent_root("postgresql://localhost/db", root) is False


@pytest.mark.asyncio
async def test_history_warns_once_when_legacy_unscoped_rows_remain(tmp_path: Path) -> None:
    from unittest.mock import patch

    from monkeybot.core.persistence.sqlite import warn_if_legacy_unscoped_history

    db_path = tmp_path / "legacy2.db"
    backend = SQLiteStorageBackend(f"sqlite:///{db_path}", agent_scope="agent-a")
    await backend.open(run_schema=True)
    try:
        conn = backend._conn
        assert conn is not None
        await conn.execute(
            "INSERT INTO conversation_history(thread_id, role, content, created_at, agent_scope) "
            "VALUES (?,?,?,?,?)",
            ("stray-thread", "user", '[{"type":"text","text":"x"}]', 1, ""),
        )
        await conn.commit()
        with patch("monkeybot.core.persistence.sqlite.logger") as mock_logger:
            await warn_if_legacy_unscoped_history(conn)
            mock_logger.warning.assert_called_once()
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_concurrent_agent_scope_migration_does_not_crash(tmp_path: Path) -> None:
    import asyncio

    import aiosqlite

    from monkeybot.core.persistence.sqlite import (
        _ensure_conversation_history_agent_scope_column,
        apply_schema,
    )

    db_path = tmp_path / "concurrent.db"
    setup = await aiosqlite.connect(str(db_path))
    await apply_schema(setup)
    await setup.execute("DROP INDEX IF EXISTS idx_history_scope_thread")
    await setup.execute("ALTER TABLE conversation_history DROP COLUMN agent_scope")
    await setup.commit()
    await setup.close()

    conn1 = await aiosqlite.connect(str(db_path))
    conn2 = await aiosqlite.connect(str(db_path))
    try:
        await asyncio.gather(
            _ensure_conversation_history_agent_scope_column(conn1),
            _ensure_conversation_history_agent_scope_column(conn2),
        )
        cur = await conn1.execute("PRAGMA table_info(conversation_history)")
        names = {str(row[1]) for row in await cur.fetchall()}
        await cur.close()
        assert "agent_scope" in names
    finally:
        await conn1.close()
        await conn2.close()


@pytest.mark.asyncio
async def test_usage_record_and_summary_roundtrip(sqlite_backend: SQLiteStorageBackend) -> None:
    store = sqlite_backend.usage()
    u = Usage(input_tokens=10, output_tokens=5, cached_tokens=1, cost_usd=0.001, duration_ms=100)
    await store.record("sess1", "gemini-2.5-flash", u, run_id="run-1")
    summary = await store.summary(thread_id="sess1")
    assert isinstance(summary, UsageSummary)
    assert summary.turns == 1
    assert summary.input_tokens == 10
    assert summary.output_tokens == 5
    assert summary.cost_usd == pytest.approx(0.001)


@pytest.mark.asyncio
async def test_usage_summary_aggregates_multiple_turns(
    sqlite_backend: SQLiteStorageBackend,
) -> None:
    store = sqlite_backend.usage()
    for cost in [0.1, 0.2, 0.3]:
        u = Usage(input_tokens=1, output_tokens=1, cost_usd=cost, duration_ms=1)
        await store.record("sess2", "gemini", u)
    summary = await store.summary(thread_id="sess2")
    assert summary.turns == 3
    assert summary.cost_usd == pytest.approx(0.6)


@pytest.mark.asyncio
async def test_usage_summary_empty_returns_zeros(sqlite_backend: SQLiteStorageBackend) -> None:
    store = sqlite_backend.usage()
    summary = await store.summary(thread_id="no-such-thread")
    assert summary.turns == 0
    assert summary.cost_usd == 0.0


@pytest.mark.asyncio
async def test_usage_summary_since_ms_filters_old_rows(
    sqlite_backend: SQLiteStorageBackend,
) -> None:
    import aiosqlite

    conn: aiosqlite.Connection = sqlite_backend._conn  # type: ignore[assignment]
    for created_at, cost in [(500, 0.1), (1500, 0.2)]:
        await conn.execute(
            """
            INSERT INTO turn_usage(
                thread_id, run_id, model,
                input_tokens, output_tokens, cached_tokens,
                cost_usd, duration_ms, created_at, context_json,
                estimated_prompt_tokens
            )
            VALUES (?, NULL, 'gemini', 1, 1, 0, ?, 1, ?, NULL, 0)
            """,
            ("sess3", cost, created_at),
        )
    await conn.commit()

    store = sqlite_backend.usage()
    summary = await store.summary(thread_id="sess3", since_ms=1000)
    assert summary.turns == 1
    assert summary.cost_usd == pytest.approx(0.2)


@pytest.mark.asyncio
async def test_run_record_started_get_run_roundtrip(sqlite_backend: SQLiteStorageBackend) -> None:
    store = sqlite_backend.runs()
    env = _make_envelope(task="write tests", parent_run_id="parent-1")
    await store.record_started(
        run_id="run-001",
        parent_run_id="parent-1",
        script="subagents/writer.py",
        envelope=env,
        scratch_dir=Path("/tmp/run-001"),
    )
    row = await store.get_run("run-001")
    assert row is not None
    assert isinstance(row, SubagentRunRow)
    assert row.run_id == "run-001"
    assert row.status == "running"
    assert row.parent_run_id == "parent-1"
    assert row.script == "subagents/writer.py"
    assert row.scratch_dir == "/tmp/run-001"
    assert row.envelope_json == env.to_json()


@pytest.mark.asyncio
async def test_run_owner_lease_and_failed_payload(sqlite_backend: SQLiteStorageBackend) -> None:
    store = sqlite_backend.runs()
    env = _make_envelope(parent_run_id="p-lease")
    scratch = Path("/tmp/run-lease")
    await store.record_started(
        run_id="run-lease",
        parent_run_id="parent",
        script="worker.py",
        envelope=env,
        scratch_dir=scratch,
        owner_id="host:1:live",
    )
    row = await store.get_run("run-lease")
    assert row is not None
    assert row.status == "running"
    assert row.worker_id == "host:1:live"
    assert row.claimed_at is not None
    assert await store.renew_claim("run-lease", "host:1:live") is True
    assert await store.renew_claim("run-lease", "other") is False
    running = await store.list_running()
    assert [item.run_id for item in running] == ["run-lease"]
    payload = '{"ok": false, "exit_reason": "killed"}'
    assert await store.record_failed(
        "run-lease", "killed", worker_id="host:1:live", result_json=payload
    )
    done = await store.get_run("run-lease")
    assert done is not None
    assert done.status == "failed"
    assert done.result_json == payload
    assert await store.list_running() == []


def test_factory_raises_runtime_error_for_firestore_without_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "monkeybot.core.persistence.firestore", None)

    with pytest.raises(RuntimeError, match="google-cloud-firestore is not installed"):
        create_storage_backend("firestore://my-project/(default)")


def test_parse_firestore_config_from_url() -> None:
    from monkeybot.core.persistence.backends import _parse_firestore_config

    cfg = _parse_firestore_config("firestore://aurigaos/production?prefix=mb")
    assert cfg is not None
    assert cfg.project == "aurigaos"
    assert cfg.database == "production"
    assert cfg.prefix == "mb"

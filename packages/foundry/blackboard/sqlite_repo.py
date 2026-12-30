"""Embedded SQLite (WAL) BlackboardRepository for zero-Docker local Foundry mode (L1)."""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import aiosqlite
from ulid import ULID

from foundry.blackboard.models import (
    AgentRecord,
    BlackboardEvent,
    ContractChangeRequestRecord,
    ContractRecord,
    ContractSubscriptionRecord,
    ContractVersionRecord,
    DecisionRecord,
    EncryptedApiKeyRecord,
    FeatureRecord,
    LlmCallRecord,
    MessageRecord,
    NoteRecord,
    ReservationConflict,
    RunRecord,
    RunWorkspaceSnapshotRecord,
    TaskRecord,
    TaskStatus,
    UserSettingsRecord,
    WriteReservationRecord,
)
from foundry.blackboard.repository import NotFoundError, StaleWriteError
from foundry.security.workspace_guard import normalize_repo_path, paths_overlap

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    owner_user_id TEXT,
    phase TEXT NOT NULL DEFAULT 'planning',
    budget_usd REAL NOT NULL,
    spent_usd REAL NOT NULL DEFAULT 0.0,
    data_policy TEXT NOT NULL DEFAULT '{}',
    started_at TEXT NOT NULL,
    ended_at TEXT
);
CREATE INDEX IF NOT EXISTS runs_owner_user_idx ON runs(owner_user_id, started_at);

CREATE TABLE IF NOT EXISTS agents (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id),
    role TEXT NOT NULL,
    domain TEXT,
    parent_agent_id TEXT REFERENCES agents(id),
    model_profile TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'idle',
    graph_thread_id TEXT
);

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id),
    wave INTEGER NOT NULL,
    domain TEXT NOT NULL,
    feature TEXT,
    kind TEXT NOT NULL DEFAULT 'build',
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    acceptance TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'PENDING',
    owner_agent_id TEXT REFERENCES agents(id),
    parent_task_id TEXT REFERENCES tasks(id),
    attempt INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    contract_reopens INTEGER NOT NULL DEFAULT 0,
    base_sha TEXT,
    branch TEXT,
    worktree_path TEXT,
    graph_thread_id TEXT,
    pending_deps TEXT NOT NULL DEFAULT '[]',
    budget_implement_usd REAL NOT NULL,
    budget_review_usd REAL NOT NULL,
    spent_implement_usd REAL NOT NULL DEFAULT 0.0,
    spent_review_usd REAL NOT NULL DEFAULT 0.0,
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS tasks_run_status_idx ON tasks(run_id, status);

CREATE TABLE IF NOT EXISTS task_dependencies (
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    depends_on_task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    kind TEXT NOT NULL DEFAULT 'blocks',
    PRIMARY KEY (task_id, depends_on_task_id)
);

CREATE TABLE IF NOT EXISTS task_write_sets (
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    path TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'write',
    source TEXT NOT NULL DEFAULT 'planned',
    PRIMARY KEY (task_id, path, mode)
);

CREATE TABLE IF NOT EXISTS write_reservations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES runs(id),
    task_id TEXT NOT NULL REFERENCES tasks(id),
    path TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    heartbeat_at TEXT NOT NULL,
    released_at TEXT
);
CREATE INDEX IF NOT EXISTS write_res_run_idx ON write_reservations(run_id, released_at);

CREATE TABLE IF NOT EXISTS contracts (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id),
    name TEXT NOT NULL,
    domain TEXT NOT NULL,
    kind TEXT NOT NULL,
    owner_agent_id TEXT REFERENCES agents(id),
    current_version INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'draft',
    breaking_in_wave INTEGER NOT NULL DEFAULT 0,
    version INTEGER NOT NULL DEFAULT 1,
    UNIQUE(run_id, name)
);

CREATE TABLE IF NOT EXISTS contract_versions (
    contract_id TEXT NOT NULL REFERENCES contracts(id),
    version INTEGER NOT NULL,
    body TEXT NOT NULL,
    pinned_pointers TEXT NOT NULL DEFAULT '[]',
    change_kind TEXT NOT NULL,
    changed_elements TEXT NOT NULL DEFAULT '[]',
    change_summary TEXT,
    author_agent_id TEXT,
    approved_by TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (contract_id, version)
);

CREATE TABLE IF NOT EXISTS contract_subscriptions (
    contract_id TEXT NOT NULL REFERENCES contracts(id),
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    scope TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY (contract_id, task_id)
);

CREATE TABLE IF NOT EXISTS contract_change_requests (
    id TEXT PRIMARY KEY,
    contract_id TEXT NOT NULL REFERENCES contracts(id),
    requested_by TEXT NOT NULL REFERENCES tasks(id),
    proposed_body TEXT NOT NULL,
    reason TEXT NOT NULL,
    classified_as TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    batch_id TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS features (
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    budget_blackbox_tests_usd REAL NOT NULL DEFAULT 0.30,
    spent_blackbox_tests_usd REAL NOT NULL DEFAULT 0.0,
    dispute_rounds INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (run_id, name)
);

CREATE TABLE IF NOT EXISTS decisions (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id),
    idempotency_key TEXT NOT NULL UNIQUE,
    category TEXT NOT NULL,
    title TEXT NOT NULL,
    context TEXT NOT NULL,
    options TEXT NOT NULL,
    recommendation TEXT,
    confidence REAL,
    reversibility TEXT,
    impact TEXT NOT NULL DEFAULT '{}',
    mode TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    answer TEXT,
    decided_by TEXT,
    graph_thread_id TEXT,
    blocks_task_ids TEXT NOT NULL DEFAULT '[]',
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    decided_at TEXT
);

CREATE TABLE IF NOT EXISTS threads (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id),
    kind TEXT NOT NULL,
    subject_id TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL REFERENCES threads(id),
    from_id TEXT NOT NULL,
    to_id TEXT,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notes (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id),
    task_id TEXT REFERENCES tasks(id),
    feature TEXT,
    kind TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS releases (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id),
    env TEXT NOT NULL,
    target TEXT NOT NULL,
    git_sha TEXT NOT NULL,
    image_ref TEXT,
    migration_head TEXT,
    migration_kind TEXT,
    db_backup_ref TEXT,
    status TEXT NOT NULL,
    previous_release_id TEXT REFERENCES releases(id),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS incidents (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id),
    release_id TEXT REFERENCES releases(id),
    severity TEXT NOT NULL,
    source TEXT NOT NULL,
    summary TEXT NOT NULL,
    evidence TEXT NOT NULL DEFAULT '{}',
    owning_domain TEXT,
    fix_task_id TEXT REFERENCES tasks(id),
    status TEXT NOT NULL DEFAULT 'open',
    created_at TEXT NOT NULL,
    resolved_at TEXT
);

CREATE TABLE IF NOT EXISTS llm_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT,
    agent_id TEXT,
    task_id TEXT,
    graph_thread_id TEXT,
    node TEXT,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    profile TEXT NOT NULL,
    transport TEXT NOT NULL DEFAULT 'openai_compat',
    billing_mode TEXT NOT NULL DEFAULT 'paid_api',
    input_tokens INTEGER NOT NULL,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL,
    cost_usd REAL NOT NULL,
    est_value_usd REAL NOT NULL DEFAULT 0.0,
    latency_ms INTEGER,
    replayed INTEGER NOT NULL DEFAULT 0,
    prompt_hash TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS outbox_seq (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    last_seq INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO outbox_seq (id, last_seq) VALUES (1, 0);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    publish_seq INTEGER UNIQUE,
    run_id TEXT NOT NULL,
    type TEXT NOT NULL,
    subject_id TEXT,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL,
    published_at TEXT
);

CREATE TABLE IF NOT EXISTS processed_events (
    consumer_group TEXT NOT NULL,
    publish_seq INTEGER NOT NULL,
    PRIMARY KEY (consumer_group, publish_seq)
);

CREATE TABLE IF NOT EXISTS user_settings (
    user_id TEXT PRIMARY KEY,
    models_json TEXT NOT NULL DEFAULT '{}',
    agents_json TEXT NOT NULL DEFAULT '{}',
    project_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS user_api_keys (
    user_id TEXT NOT NULL,
    key_name TEXT NOT NULL,
    provider TEXT NOT NULL DEFAULT 'custom',
    key_ref TEXT NOT NULL,
    masked_preview TEXT NOT NULL,
    ciphertext TEXT NOT NULL,
    key_version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (user_id, key_name)
);

CREATE TABLE IF NOT EXISTS run_workspaces (
    run_id TEXT PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE,
    base_sha TEXT,
    head_sha TEXT,
    file_count INTEGER NOT NULL DEFAULT 0,
    archive_bytes INTEGER NOT NULL DEFAULT 0,
    archive_gzip BLOB NOT NULL,
    manifest_json TEXT NOT NULL DEFAULT '[]',
    diff_summary_json TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL
);
"""


def _new_id(prefix: str) -> str:
    return f"{prefix}_{str(ULID()).lower()}"


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _to_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC).isoformat()
    return dt.astimezone(UTC).isoformat()


def _parse_dt(raw: str) -> datetime:
    parsed = datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _parse_opt_dt(raw: str | None) -> datetime | None:
    return _parse_dt(raw) if raw is not None else None


def _dumps(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"))


def _loads_dict(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    loaded = json.loads(raw)
    return dict(loaded) if isinstance(loaded, dict) else {}


def _loads_list(raw: str | None) -> list[Any]:
    if not raw:
        return []
    loaded = json.loads(raw)
    return list(loaded) if isinstance(loaded, list) else []


def _loads_opt(raw: str | None) -> Any | None:
    if raw is None:
        return None
    return json.loads(raw)


def _row_to_run(row: aiosqlite.Row) -> RunRecord:
    return RunRecord(
        id=str(row["id"]),
        project_id=str(row["project_id"]),
        owner_user_id=row["owner_user_id"],
        phase=str(row["phase"]),
        budget_usd=float(row["budget_usd"]),
        spent_usd=float(row["spent_usd"]),
        data_policy=_loads_dict(row["data_policy"]),
        started_at=_parse_dt(str(row["started_at"])),
        ended_at=_parse_opt_dt(row["ended_at"]),
    )


def _row_to_agent(row: aiosqlite.Row) -> AgentRecord:
    return AgentRecord(
        id=str(row["id"]),
        run_id=str(row["run_id"]),
        role=str(row["role"]),
        domain=row["domain"],
        parent_agent_id=row["parent_agent_id"],
        model_profile=str(row["model_profile"]),
        status=str(row["status"]),
        graph_thread_id=row["graph_thread_id"],
    )


def _row_to_task(row: aiosqlite.Row) -> TaskRecord:
    return TaskRecord(
        id=str(row["id"]),
        run_id=str(row["run_id"]),
        wave=int(row["wave"]),
        domain=str(row["domain"]),
        feature=row["feature"],
        kind=str(row["kind"]),
        title=str(row["title"]),
        description=str(row["description"]),
        acceptance=_loads_list(row["acceptance"]),
        status=TaskStatus(str(row["status"])),
        owner_agent_id=row["owner_agent_id"],
        parent_task_id=row["parent_task_id"],
        attempt=int(row["attempt"]),
        max_attempts=int(row["max_attempts"]),
        contract_reopens=int(row["contract_reopens"]),
        base_sha=row["base_sha"],
        branch=row["branch"],
        worktree_path=row["worktree_path"],
        graph_thread_id=row["graph_thread_id"],
        pending_deps=_loads_list(row["pending_deps"]),
        budget_implement_usd=float(row["budget_implement_usd"]),
        budget_review_usd=float(row["budget_review_usd"]),
        spent_implement_usd=float(row["spent_implement_usd"]),
        spent_review_usd=float(row["spent_review_usd"]),
        version=int(row["version"]),
        created_at=_parse_dt(str(row["created_at"])),
        updated_at=_parse_dt(str(row["updated_at"])),
    )


def _row_to_reservation(row: aiosqlite.Row) -> WriteReservationRecord:
    return WriteReservationRecord(
        id=int(row["id"]),
        run_id=str(row["run_id"]),
        task_id=str(row["task_id"]),
        path=str(row["path"]),
        expires_at=_parse_dt(str(row["expires_at"])),
        heartbeat_at=_parse_dt(str(row["heartbeat_at"])),
        released_at=_parse_opt_dt(row["released_at"]),
    )


def _row_to_contract(row: aiosqlite.Row) -> ContractRecord:
    return ContractRecord(
        id=str(row["id"]),
        run_id=str(row["run_id"]),
        name=str(row["name"]),
        domain=str(row["domain"]),
        kind=str(row["kind"]),
        owner_agent_id=row["owner_agent_id"],
        current_version=int(row["current_version"]),
        status=str(row["status"]),
        breaking_in_wave=int(row["breaking_in_wave"]),
        version=int(row["version"]),
    )


def _row_to_cv(row: aiosqlite.Row) -> ContractVersionRecord:
    return ContractVersionRecord(
        contract_id=str(row["contract_id"]),
        version=int(row["version"]),
        body=_loads_dict(row["body"]),
        pinned_pointers=[str(x) for x in _loads_list(row["pinned_pointers"])],
        change_kind=str(row["change_kind"]),
        changed_elements=[str(x) for x in _loads_list(row["changed_elements"])],
        change_summary=row["change_summary"],
        author_agent_id=row["author_agent_id"],
        approved_by=row["approved_by"],
        created_at=_parse_dt(str(row["created_at"])),
    )


def _row_to_ccr(row: aiosqlite.Row) -> ContractChangeRequestRecord:
    return ContractChangeRequestRecord(
        id=str(row["id"]),
        contract_id=str(row["contract_id"]),
        requested_by=str(row["requested_by"]),
        proposed_body=_loads_dict(row["proposed_body"]),
        reason=str(row["reason"]),
        classified_as=row["classified_as"],
        status=str(row["status"]),
        batch_id=row["batch_id"],
        created_at=_parse_dt(str(row["created_at"])),
    )


def _row_to_feature(row: aiosqlite.Row) -> FeatureRecord:
    return FeatureRecord(
        run_id=str(row["run_id"]),
        name=str(row["name"]),
        status=str(row["status"]),
        budget_blackbox_tests_usd=float(row["budget_blackbox_tests_usd"]),
        spent_blackbox_tests_usd=float(row["spent_blackbox_tests_usd"]),
        dispute_rounds=int(row["dispute_rounds"]),
        updated_at=_parse_dt(str(row["updated_at"])),
    )


def _row_to_decision(row: aiosqlite.Row) -> DecisionRecord:
    return DecisionRecord(
        id=str(row["id"]),
        run_id=str(row["run_id"]),
        idempotency_key=str(row["idempotency_key"]),
        category=str(row["category"]),
        title=str(row["title"]),
        context=str(row["context"]),
        options=_loads_list(row["options"]),
        recommendation=_loads_opt(row["recommendation"]),
        confidence=float(row["confidence"]) if row["confidence"] is not None else None,
        reversibility=row["reversibility"],
        impact=_loads_dict(row["impact"]),
        mode=str(row["mode"]),
        status=str(row["status"]),
        answer=_loads_opt(row["answer"]),
        decided_by=row["decided_by"],
        graph_thread_id=row["graph_thread_id"],
        blocks_task_ids=[str(x) for x in _loads_list(row["blocks_task_ids"])],
        version=int(row["version"]),
        created_at=_parse_dt(str(row["created_at"])),
        decided_at=_parse_opt_dt(row["decided_at"]),
    )


def _row_to_message(row: aiosqlite.Row) -> MessageRecord:
    return MessageRecord(
        id=str(row["id"]),
        thread_id=str(row["thread_id"]),
        from_id=str(row["from_id"]),
        to_id=row["to_id"],
        body=str(row["body"]),
        created_at=_parse_dt(str(row["created_at"])),
    )


def _row_to_note(row: aiosqlite.Row) -> NoteRecord:
    return NoteRecord(
        id=str(row["id"]),
        run_id=str(row["run_id"]),
        task_id=row["task_id"],
        feature=row["feature"],
        kind=str(row["kind"]),
        body=str(row["body"]),
        created_at=_parse_dt(str(row["created_at"])),
    )


def _row_to_llm_call(row: aiosqlite.Row) -> LlmCallRecord:
    return LlmCallRecord(
        id=int(row["id"]),
        run_id=row["run_id"],
        agent_id=row["agent_id"],
        task_id=row["task_id"],
        graph_thread_id=row["graph_thread_id"],
        node=row["node"],
        provider=str(row["provider"]),
        model=str(row["model"]),
        profile=str(row["profile"]),
        transport=str(row["transport"]),
        billing_mode=str(row["billing_mode"]),
        input_tokens=int(row["input_tokens"]),
        cached_tokens=int(row["cached_tokens"]),
        output_tokens=int(row["output_tokens"]),
        cost_usd=float(row["cost_usd"]),
        est_value_usd=float(row["est_value_usd"]),
        latency_ms=int(row["latency_ms"]) if row["latency_ms"] is not None else None,
        replayed=bool(row["replayed"]),
        prompt_hash=row["prompt_hash"],
        created_at=_parse_dt(str(row["created_at"])),
    )


def _row_to_event(row: aiosqlite.Row) -> BlackboardEvent:
    return BlackboardEvent(
        id=int(row["id"]),
        publish_seq=int(row["publish_seq"]) if row["publish_seq"] is not None else None,
        run_id=str(row["run_id"]),
        type=str(row["type"]),
        subject_id=row["subject_id"],
        payload=_loads_dict(row["payload"]),
        created_at=_parse_dt(str(row["created_at"])),
        published_at=_parse_opt_dt(row["published_at"]),
    )


def _row_to_user_settings(row: aiosqlite.Row) -> UserSettingsRecord:
    return UserSettingsRecord(
        user_id=str(row["user_id"]),
        models_json=_loads_dict(row["models_json"]),
        agents_json=_loads_dict(row["agents_json"]),
        project_json=_loads_dict(row["project_json"]),
        updated_at=_parse_dt(str(row["updated_at"])),
    )


def _row_to_api_key(row: aiosqlite.Row) -> EncryptedApiKeyRecord:
    return EncryptedApiKeyRecord(
        user_id=str(row["user_id"]),
        key_name=str(row["key_name"]),
        provider=str(row["provider"]),
        key_ref=str(row["key_ref"]),
        masked_preview=str(row["masked_preview"]),
        ciphertext=str(row["ciphertext"]),
        key_version=int(row["key_version"]),
        created_at=_parse_dt(str(row["created_at"])),
        updated_at=_parse_dt(str(row["updated_at"])),
    )


def _row_to_snapshot(row: aiosqlite.Row) -> RunWorkspaceSnapshotRecord:
    raw_blob = bytes(row["archive_gzip"])
    return RunWorkspaceSnapshotRecord(
        run_id=str(row["run_id"]),
        base_sha=row["base_sha"],
        head_sha=row["head_sha"],
        file_count=int(row["file_count"]),
        archive_bytes=int(row["archive_bytes"]),
        archive_gzip_b64=base64.b64encode(raw_blob).decode("ascii"),
        manifest=_loads_list(row["manifest_json"]),
        diff_summary=_loads_list(row["diff_summary_json"]),
        updated_at=_parse_dt(str(row["updated_at"])),
    )


class SQLiteBlackboardRepository:
    """Async SQLite (WAL) implementation of `BlackboardRepository` for local mode."""

    def __init__(self, db_path: Path | str) -> None:
        self._raw_path = str(db_path)
        self._is_memory = self._raw_path == ":memory:"
        self.db_path = Path(db_path) if not self._is_memory else Path(":memory:")
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    async def initialize(self) -> None:
        """Open the SQLite database in WAL mode and create all Blackboard tables."""
        async with self._lock:
            await self._ensure_conn_unlocked()

    async def _ensure_conn_unlocked(self) -> aiosqlite.Connection:
        if self._conn is not None:
            return self._conn
        if not self._is_memory:
            await asyncio.to_thread(self.db_path.parent.mkdir, parents=True, exist_ok=True)
        conn = await aiosqlite.connect(self._raw_path, isolation_level=None)
        conn.row_factory = aiosqlite.Row
        if not self._is_memory:
            await conn.execute("PRAGMA journal_mode=WAL")
        await conn.execute("PRAGMA synchronous=NORMAL")
        await conn.execute("PRAGMA foreign_keys=ON")
        await conn.execute("PRAGMA busy_timeout=5000")
        await conn.executescript(_SCHEMA_SQL)
        self._conn = conn
        return conn

    async def aclose(self) -> None:
        """Close the persistent SQLite connection cleanly."""
        async with self._lock:
            if self._conn is not None:
                await self._conn.close()
                self._conn = None

    @asynccontextmanager
    async def _write_tx(self) -> AsyncIterator[aiosqlite.Connection]:
        async with self._lock:
            conn = await self._ensure_conn_unlocked()
            await conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                await conn.execute("COMMIT")
            except BaseException:
                await conn.execute("ROLLBACK")
                raise

    @asynccontextmanager
    async def _read_conn(self) -> AsyncIterator[aiosqlite.Connection]:
        async with self._lock:
            conn = await self._ensure_conn_unlocked()
            yield conn

    async def _insert_event(
        self,
        conn: aiosqlite.Connection,
        *,
        run_id: str,
        event_type: str,
        subject_id: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> int:
        cur = await conn.execute(
            """
            INSERT INTO events (run_id, type, subject_id, payload, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (run_id, event_type, subject_id, _dumps(dict(payload or {})), _now_iso()),
        )
        return int(cur.lastrowid or 0)

    async def create_run(
        self,
        *,
        project_id: str,
        budget_usd: float,
        data_policy: dict[str, Any] | None = None,
        run_id: str | None = None,
        phase: str = "planning",
        owner_user_id: str | None = None,
    ) -> RunRecord:
        rid = run_id or _new_id("run")
        policy = dict(data_policy or {"allow_free_tier": False, "allow_trace_export": False})
        now = _now_iso()
        async with self._write_tx() as conn:
            await conn.execute(
                """
                INSERT INTO runs (
                    id, project_id, owner_user_id, phase, budget_usd,
                    spent_usd, data_policy, started_at, ended_at
                )
                VALUES (?, ?, ?, ?, ?, 0.0, ?, ?, NULL)
                """,
                (rid, project_id, owner_user_id, phase, float(budget_usd), _dumps(policy), now),
            )
            await self._insert_event(
                conn,
                run_id=rid,
                event_type="run.created",
                subject_id=rid,
                payload={"run_id": rid, "project_id": project_id, "phase": phase},
            )
            cur = await conn.execute("SELECT * FROM runs WHERE id = ?", (rid,))
            row = await cur.fetchone()
            assert row is not None
            return _row_to_run(row)

    async def get_run(self, run_id: str) -> RunRecord:
        async with self._read_conn() as conn:
            cur = await conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,))
            row = await cur.fetchone()
            if row is None:
                raise NotFoundError(f"Run not found: {run_id}")
            return _row_to_run(row)

    async def list_runs(
        self,
        project_id: str | None = None,
        *,
        owner_user_id: str | None = None,
    ) -> list[RunRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if project_id is not None:
            clauses.append("project_id = ?")
            params.append(project_id)
        if owner_user_id is not None:
            clauses.append("owner_user_id = ?")
            params.append(owner_user_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM runs {where} ORDER BY started_at DESC, id DESC"  # noqa: S608
        async with self._read_conn() as conn:
            cur = await conn.execute(sql, tuple(params))
            rows = await cur.fetchall()
            return [_row_to_run(r) for r in rows]

    async def delete_run(self, run_id: str) -> None:
        async with self._write_tx() as conn:
            cur = await conn.execute("SELECT id FROM runs WHERE id = ?", (run_id,))
            if await cur.fetchone() is None:
                raise NotFoundError(f"Run not found: {run_id}")

            await conn.execute(
                "DELETE FROM messages WHERE thread_id IN (SELECT id FROM threads WHERE run_id = ?)",
                (run_id,),
            )
            await conn.execute("DELETE FROM threads WHERE run_id = ?", (run_id,))
            await conn.execute("DELETE FROM notes WHERE run_id = ?", (run_id,))
            await conn.execute("DELETE FROM incidents WHERE run_id = ?", (run_id,))
            await conn.execute(
                "UPDATE releases SET previous_release_id = NULL WHERE run_id = ?",
                (run_id,),
            )
            await conn.execute("DELETE FROM releases WHERE run_id = ?", (run_id,))
            await conn.execute("DELETE FROM decisions WHERE run_id = ?", (run_id,))
            await conn.execute(
                """
                DELETE FROM contract_change_requests
                WHERE contract_id IN (SELECT id FROM contracts WHERE run_id = ?)
                """,
                (run_id,),
            )
            await conn.execute(
                """
                DELETE FROM contract_subscriptions
                WHERE contract_id IN (SELECT id FROM contracts WHERE run_id = ?)
                """,
                (run_id,),
            )
            await conn.execute(
                """
                DELETE FROM contract_versions
                WHERE contract_id IN (SELECT id FROM contracts WHERE run_id = ?)
                """,
                (run_id,),
            )
            await conn.execute("DELETE FROM contracts WHERE run_id = ?", (run_id,))
            await conn.execute("DELETE FROM write_reservations WHERE run_id = ?", (run_id,))
            await conn.execute(
                """
                DELETE FROM task_write_sets
                WHERE task_id IN (SELECT id FROM tasks WHERE run_id = ?)
                """,
                (run_id,),
            )
            await conn.execute(
                """
                DELETE FROM task_dependencies
                WHERE task_id IN (SELECT id FROM tasks WHERE run_id = ?)
                   OR depends_on_task_id IN (SELECT id FROM tasks WHERE run_id = ?)
                """,
                (run_id, run_id),
            )
            await conn.execute(
                "UPDATE tasks SET parent_task_id = NULL, owner_agent_id = NULL WHERE run_id = ?",
                (run_id,),
            )
            await conn.execute("DELETE FROM tasks WHERE run_id = ?", (run_id,))
            await conn.execute(
                "UPDATE agents SET parent_agent_id = NULL WHERE run_id = ?",
                (run_id,),
            )
            await conn.execute("DELETE FROM agents WHERE run_id = ?", (run_id,))
            await conn.execute("DELETE FROM features WHERE run_id = ?", (run_id,))
            await conn.execute("DELETE FROM llm_calls WHERE run_id = ?", (run_id,))
            await conn.execute("DELETE FROM events WHERE run_id = ?", (run_id,))
            await conn.execute("DELETE FROM run_workspaces WHERE run_id = ?", (run_id,))
            await conn.execute("DELETE FROM runs WHERE id = ?", (run_id,))

    async def update_run_phase(
        self,
        run_id: str,
        phase: str,
        *,
        spent_usd: float | None = None,
        ended: bool = False,
    ) -> RunRecord:
        async with self._write_tx() as conn:
            sets = ["phase = ?"]
            params: list[Any] = [phase]
            if spent_usd is not None:
                sets.append("spent_usd = ?")
                params.append(float(spent_usd))
            if ended:
                sets.append("ended_at = ?")
                params.append(_now_iso())
            params.append(run_id)
            cur = await conn.execute(
                f"UPDATE runs SET {', '.join(sets)} WHERE id = ?",  # noqa: S608
                tuple(params),
            )
            if cur.rowcount == 0:
                raise NotFoundError(f"Run not found: {run_id}")
            await self._insert_event(
                conn,
                run_id=run_id,
                event_type="run.phase_changed",
                subject_id=run_id,
                payload={"run_id": run_id, "phase": phase},
            )
            row_cur = await conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,))
            row = await row_cur.fetchone()
            assert row is not None
            return _row_to_run(row)

    async def register_agent(
        self,
        *,
        run_id: str,
        role: str,
        model_profile: str,
        domain: str | None = None,
        parent_agent_id: str | None = None,
        graph_thread_id: str | None = None,
        agent_id: str | None = None,
    ) -> AgentRecord:
        aid = agent_id or _new_id("agt")
        async with self._write_tx() as conn:
            await conn.execute(
                """
                INSERT INTO agents (
                    id, run_id, role, domain, parent_agent_id,
                    model_profile, status, graph_thread_id
                )
                VALUES (?, ?, ?, ?, ?, ?, 'idle', ?)
                """,
                (aid, run_id, role, domain, parent_agent_id, model_profile, graph_thread_id),
            )
            cur = await conn.execute("SELECT * FROM agents WHERE id = ?", (aid,))
            row = await cur.fetchone()
            assert row is not None
            return _row_to_agent(row)

    async def update_agent_status(self, agent_id: str, status: str) -> AgentRecord:
        async with self._write_tx() as conn:
            cur = await conn.execute(
                "UPDATE agents SET status = ? WHERE id = ?",
                (status, agent_id),
            )
            if cur.rowcount == 0:
                raise NotFoundError(f"Agent not found: {agent_id}")
            row_cur = await conn.execute("SELECT * FROM agents WHERE id = ?", (agent_id,))
            row = await row_cur.fetchone()
            assert row is not None
            return _row_to_agent(row)

    async def list_agents(self, run_id: str) -> list[AgentRecord]:
        async with self._read_conn() as conn:
            cur = await conn.execute(
                "SELECT * FROM agents WHERE run_id = ? ORDER BY id",
                (run_id,),
            )
            return [_row_to_agent(r) for r in await cur.fetchall()]

    async def get_agent(self, agent_id: str) -> AgentRecord:
        async with self._read_conn() as conn:
            cur = await conn.execute("SELECT * FROM agents WHERE id = ?", (agent_id,))
            row = await cur.fetchone()
            if row is None:
                raise NotFoundError(f"Agent not found: {agent_id}")
            return _row_to_agent(row)

    async def create_task(
        self,
        *,
        run_id: str,
        wave: int,
        domain: str,
        title: str,
        description: str,
        budget_implement_usd: float,
        budget_review_usd: float,
        feature: str | None = None,
        kind: str = "build",
        status: TaskStatus = TaskStatus.PENDING,
        acceptance: Sequence[Any] = (),
        write_set: Sequence[str] = (),
        depends_on_task_ids: Sequence[str] = (),
        task_id: str | None = None,
        base_sha: str | None = None,
        graph_thread_id: str | None = None,
        parent_task_id: str | None = None,
    ) -> TaskRecord:
        tid = task_id or _new_id("t")
        now = _now_iso()
        async with self._write_tx() as conn:
            await conn.execute(
                """
                INSERT INTO tasks (
                    id, run_id, wave, domain, feature, kind, title, description,
                    acceptance, status, parent_task_id, base_sha, graph_thread_id,
                    budget_implement_usd, budget_review_usd, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tid,
                    run_id,
                    int(wave),
                    domain,
                    feature,
                    kind,
                    title,
                    description,
                    _dumps(list(acceptance)),
                    status.value,
                    parent_task_id,
                    base_sha,
                    graph_thread_id,
                    float(budget_implement_usd),
                    float(budget_review_usd),
                    now,
                    now,
                ),
            )
            for dep_id in depends_on_task_ids:
                await conn.execute(
                    """
                    INSERT INTO task_dependencies (task_id, depends_on_task_id, kind)
                    VALUES (?, ?, 'blocks')
                    """,
                    (tid, dep_id),
                )
            for path in write_set:
                await conn.execute(
                    """
                    INSERT INTO task_write_sets (task_id, path, mode, source)
                    VALUES (?, ?, 'write', 'planned')
                    """,
                    (tid, path),
                )
            await self._insert_event(
                conn,
                run_id=run_id,
                event_type=f"task.{status.value.lower()}",
                subject_id=tid,
                payload={"task_id": tid, "wave": int(wave), "domain": domain, "kind": kind},
            )
            cur = await conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,))
            row = await cur.fetchone()
            assert row is not None
            return _row_to_task(row)

    async def get_task(self, task_id: str) -> TaskRecord:
        async with self._read_conn() as conn:
            cur = await conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,))
            row = await cur.fetchone()
            if row is None:
                raise NotFoundError(f"Task not found: {task_id}")
            return _row_to_task(row)

    async def list_tasks(
        self,
        run_id: str,
        *,
        wave: int | None = None,
        status: TaskStatus | None = None,
    ) -> list[TaskRecord]:
        clauses = ["run_id = ?"]
        params: list[Any] = [run_id]
        if wave is not None:
            clauses.append("wave = ?")
            params.append(int(wave))
        if status is not None:
            clauses.append("status = ?")
            params.append(status.value)
        sql = (
            f"SELECT * FROM tasks WHERE {' AND '.join(clauses)} "  # noqa: S608
            "ORDER BY wave, created_at, id"
        )
        async with self._read_conn() as conn:
            cur = await conn.execute(sql, tuple(params))
            return [_row_to_task(r) for r in await cur.fetchall()]

    async def get_task_write_sets(self, task_id: str) -> list[str]:
        async with self._read_conn() as conn:
            cur = await conn.execute(
                "SELECT path FROM task_write_sets WHERE task_id = ? AND mode = 'write'",
                (task_id,),
            )
            return [str(r["path"]) for r in await cur.fetchall()]

    async def get_task_dependencies(self, task_id: str) -> list[str]:
        async with self._read_conn() as conn:
            cur = await conn.execute(
                "SELECT depends_on_task_id FROM task_dependencies WHERE task_id = ?",
                (task_id,),
            )
            return [str(r["depends_on_task_id"]) for r in await cur.fetchall()]

    async def set_task_status(
        self,
        task_id: str,
        new_status: TaskStatus,
        expected_version: int,
        *,
        attempt: int | None = None,
        branch: str | None = None,
        base_sha: str | None = None,
        owner_agent_id: str | None = None,
        graph_thread_id: str | None = None,
        event_payload: dict[str, Any] | None = None,
    ) -> TaskRecord:
        async with self._write_tx() as conn:
            ex_cur = await conn.execute("SELECT run_id FROM tasks WHERE id = ?", (task_id,))
            existing = await ex_cur.fetchone()
            if existing is None:
                raise NotFoundError(f"Task not found: {task_id}")
            sets = ["status = ?", "version = version + 1", "updated_at = ?"]
            params: list[Any] = [new_status.value, _now_iso()]
            if attempt is not None:
                sets.append("attempt = ?")
                params.append(int(attempt))
            if branch is not None:
                sets.append("branch = ?")
                params.append(branch)
            if base_sha is not None:
                sets.append("base_sha = ?")
                params.append(base_sha)
            if owner_agent_id is not None:
                sets.append("owner_agent_id = ?")
                params.append(owner_agent_id)
            if graph_thread_id is not None:
                sets.append("graph_thread_id = ?")
                params.append(graph_thread_id)
            params.extend([task_id, int(expected_version)])
            cur = await conn.execute(
                f"UPDATE tasks SET {', '.join(sets)} WHERE id = ? AND version = ?",  # noqa: S608
                tuple(params),
            )
            if cur.rowcount == 0:
                raise StaleWriteError(
                    f"Stale write on task {task_id} (expected_version={expected_version})"
                )
            payload = {"task_id": task_id, "status": new_status.value, **(event_payload or {})}
            await self._insert_event(
                conn,
                run_id=str(existing["run_id"]),
                event_type=f"task.{new_status.value.lower()}",
                subject_id=task_id,
                payload=payload,
            )
            row_cur = await conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,))
            row = await row_cur.fetchone()
            assert row is not None
            return _row_to_task(row)

    async def increment_task_contract_reopens(
        self, task_id: str, expected_version: int
    ) -> TaskRecord:
        async with self._write_tx() as conn:
            ex_cur = await conn.execute("SELECT id FROM tasks WHERE id = ?", (task_id,))
            if await ex_cur.fetchone() is None:
                raise NotFoundError(f"Task not found: {task_id}")
            cur = await conn.execute(
                """
                UPDATE tasks
                SET contract_reopens = contract_reopens + 1,
                    version = version + 1,
                    updated_at = ?
                WHERE id = ? AND version = ?
                """,
                (_now_iso(), task_id, int(expected_version)),
            )
            if cur.rowcount == 0:
                raise StaleWriteError(f"Stale write incrementing reopens on task {task_id}")
            row_cur = await conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,))
            row = await row_cur.fetchone()
            assert row is not None
            return _row_to_task(row)

    async def update_task_pending_deps(
        self,
        task_id: str,
        pending_deps: Sequence[dict[str, Any]],
        expected_version: int,
    ) -> TaskRecord:
        async with self._write_tx() as conn:
            ex_cur = await conn.execute("SELECT id FROM tasks WHERE id = ?", (task_id,))
            if await ex_cur.fetchone() is None:
                raise NotFoundError(f"Task not found: {task_id}")
            cur = await conn.execute(
                """
                UPDATE tasks
                SET pending_deps = ?, version = version + 1, updated_at = ?
                WHERE id = ? AND version = ?
                """,
                (
                    _dumps([dict(item) for item in pending_deps]),
                    _now_iso(),
                    task_id,
                    expected_version,
                ),
            )
            if cur.rowcount == 0:
                raise StaleWriteError(f"Stale write updating pending_deps on task {task_id}")
            row_cur = await conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,))
            row = await row_cur.fetchone()
            assert row is not None
            return _row_to_task(row)

    async def update_task_metadata(
        self,
        task_id: str,
        expected_version: int,
        *,
        base_sha: str | None = None,
        branch: str | None = None,
        worktree_path: str | None = None,
        attempt: int | None = None,
        graph_thread_id: str | None = None,
        parent_task_id: str | None = None,
    ) -> TaskRecord:
        async with self._write_tx() as conn:
            ex_cur = await conn.execute("SELECT id FROM tasks WHERE id = ?", (task_id,))
            if await ex_cur.fetchone() is None:
                raise NotFoundError(f"Task not found: {task_id}")
            sets = ["version = version + 1", "updated_at = ?"]
            params: list[Any] = [_now_iso()]
            if base_sha is not None:
                sets.append("base_sha = ?")
                params.append(base_sha)
            if branch is not None:
                sets.append("branch = ?")
                params.append(branch)
            if worktree_path is not None:
                sets.append("worktree_path = ?")
                params.append(worktree_path)
            if attempt is not None:
                sets.append("attempt = ?")
                params.append(int(attempt))
            if graph_thread_id is not None:
                sets.append("graph_thread_id = ?")
                params.append(graph_thread_id)
            if parent_task_id is not None:
                sets.append("parent_task_id = ?")
                params.append(parent_task_id)
            params.extend([task_id, int(expected_version)])
            cur = await conn.execute(
                f"UPDATE tasks SET {', '.join(sets)} WHERE id = ? AND version = ?",  # noqa: S608
                tuple(params),
            )
            if cur.rowcount == 0:
                raise StaleWriteError(f"Stale write updating metadata on task {task_id}")
            row_cur = await conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,))
            row = await row_cur.fetchone()
            assert row is not None
            return _row_to_task(row)

    async def increment_task_review_spend(self, task_id: str, delta_usd: float) -> TaskRecord:
        async with self._write_tx() as conn:
            ex_cur = await conn.execute("SELECT run_id FROM tasks WHERE id = ?", (task_id,))
            existing = await ex_cur.fetchone()
            if existing is None:
                raise NotFoundError(f"Task not found: {task_id}")
            now = _now_iso()
            await conn.execute(
                """
                UPDATE tasks
                SET spent_review_usd = spent_review_usd + ?, updated_at = ?
                WHERE id = ?
                """,
                (float(delta_usd), now, task_id),
            )
            await conn.execute(
                "UPDATE runs SET spent_usd = spent_usd + ? WHERE id = ?",
                (float(delta_usd), str(existing["run_id"])),
            )
            row_cur = await conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,))
            row = await row_cur.fetchone()
            assert row is not None
            return _row_to_task(row)

    async def acquire_write_reservations(
        self,
        run_id: str,
        task_id: str,
        paths: Sequence[str],
        *,
        ttl_seconds: int = 600,
    ) -> tuple[list[WriteReservationRecord], list[ReservationConflict]]:
        norm_paths = list(
            dict.fromkeys(normalize_repo_path(p, allow_directory_slash=True) for p in paths)
        )
        if not norm_paths:
            return [], []
        async with self._write_tx() as conn:
            now_dt = datetime.now(UTC)
            now_iso = _to_iso(now_dt)
            expires_iso = _to_iso(now_dt + timedelta(seconds=ttl_seconds))
            cur = await conn.execute(
                "SELECT * FROM write_reservations WHERE run_id = ? AND released_at IS NULL",
                (run_id,),
            )
            active_rows = [
                r for r in await cur.fetchall() if _parse_dt(str(r["expires_at"])) > now_dt
            ]
            conflicts: list[ReservationConflict] = []
            for holder in active_rows:
                holder_task = str(holder["task_id"])
                if holder_task == task_id:
                    continue
                holder_path = str(holder["path"])
                for req_path, matched_holder in paths_overlap(norm_paths, [holder_path]):
                    conflicts.append(
                        ReservationConflict(
                            requested_path=req_path,
                            holder_task_id=holder_task,
                            holder_path=matched_holder,
                        )
                    )
            if conflicts:
                await self._insert_event(
                    conn,
                    run_id=run_id,
                    event_type="reservation.denied",
                    subject_id=task_id,
                    payload={
                        "task_id": task_id,
                        "conflicts": [c.model_dump(mode="json") for c in conflicts],
                    },
                )
                return [], conflicts

            existing_by_path = {
                str(r["path"]): int(r["id"]) for r in active_rows if str(r["task_id"]) == task_id
            }
            created_ids: list[int] = []
            for path in norm_paths:
                existing_id = existing_by_path.get(path)
                if existing_id is not None:
                    await conn.execute(
                        """
                        UPDATE write_reservations
                        SET expires_at = ?, heartbeat_at = ?
                        WHERE id = ?
                        """,
                        (expires_iso, now_iso, existing_id),
                    )
                    created_ids.append(existing_id)
                else:
                    ins = await conn.execute(
                        """
                        INSERT INTO write_reservations (
                            run_id, task_id, path, expires_at, heartbeat_at, released_at
                        )
                        VALUES (?, ?, ?, ?, ?, NULL)
                        """,
                        (run_id, task_id, path, expires_iso, now_iso),
                    )
                    created_ids.append(int(ins.lastrowid or 0))
            await self._insert_event(
                conn,
                run_id=run_id,
                event_type="reservation.granted",
                subject_id=task_id,
                payload={"task_id": task_id, "paths": norm_paths},
            )
            placeholders = ",".join("?" for _ in created_ids)
            sel = await conn.execute(
                f"SELECT * FROM write_reservations WHERE id IN ({placeholders}) ORDER BY id",  # noqa: S608
                tuple(created_ids),
            )
            return [_row_to_reservation(r) for r in await sel.fetchall()], []

    async def renew_write_reservations(
        self,
        run_id: str,
        *,
        task_ids: Sequence[str] | None = None,
        ttl_seconds: int = 600,
    ) -> int:
        now_dt = datetime.now(UTC)
        now_iso = _to_iso(now_dt)
        expires_iso = _to_iso(now_dt + timedelta(seconds=ttl_seconds))
        id_filter = set(task_ids) if task_ids is not None else None
        if id_filter is not None and not id_filter:
            return 0
        async with self._write_tx() as conn:
            cur = await conn.execute(
                "SELECT id, task_id, expires_at FROM write_reservations "
                "WHERE run_id = ? AND released_at IS NULL",
                (run_id,),
            )
            to_update = [
                int(r["id"])
                for r in await cur.fetchall()
                if _parse_dt(str(r["expires_at"])) > now_dt
                and (id_filter is None or str(r["task_id"]) in id_filter)
            ]
            if not to_update:
                return 0
            placeholders = ",".join("?" for _ in to_update)
            upd = await conn.execute(
                f"UPDATE write_reservations SET expires_at = ?, heartbeat_at = ? "  # noqa: S608
                f"WHERE id IN ({placeholders})",
                (expires_iso, now_iso, *to_update),
            )
            return int(upd.rowcount)

    async def release_write_reservations(
        self,
        run_id: str,
        task_id: str,
        *,
        reason: str = "released",
    ) -> int:
        now_iso = _now_iso()
        async with self._write_tx() as conn:
            cur = await conn.execute(
                """
                UPDATE write_reservations
                SET released_at = ?
                WHERE run_id = ? AND task_id = ? AND released_at IS NULL
                """,
                (now_iso, run_id, task_id),
            )
            count = int(cur.rowcount)
            if count > 0:
                ev_type = "reservation.expired" if reason == "expired" else "reservation.released"
                await self._insert_event(
                    conn,
                    run_id=run_id,
                    event_type=ev_type,
                    subject_id=task_id,
                    payload={"task_id": task_id, "count": count, "reason": reason},
                )
            return count

    async def list_active_reservations(
        self,
        run_id: str,
        *,
        include_expired: bool = False,
    ) -> list[WriteReservationRecord]:
        now_dt = datetime.now(UTC)
        async with self._read_conn() as conn:
            cur = await conn.execute(
                """
                SELECT * FROM write_reservations
                WHERE run_id = ? AND released_at IS NULL
                ORDER BY id
                """,
                (run_id,),
            )
            rows = await cur.fetchall()
            out = [_row_to_reservation(r) for r in rows]
            if include_expired:
                return out
            return [r for r in out if r.expires_at > now_dt]

    async def save_contract_version(
        self,
        *,
        run_id: str,
        name: str,
        domain: str,
        kind: str,
        body: dict[str, Any],
        author_agent_id: str | None = None,
        pinned_pointers: Sequence[str] = (),
        change_kind: str = "initial",
        changed_elements: Sequence[str] = (),
        change_summary: str | None = None,
        approved_by: str | None = None,
    ) -> tuple[ContractRecord, ContractVersionRecord]:
        async with self._write_tx() as conn:
            cur = await conn.execute(
                "SELECT * FROM contracts WHERE run_id = ? AND name = ?",
                (run_id, name),
            )
            existing = await cur.fetchone()
            if existing is None:
                cid = _new_id("ctr")
                new_ver = 1
                await conn.execute(
                    """
                    INSERT INTO contracts (
                        id, run_id, name, domain, kind, owner_agent_id,
                        current_version, status, breaking_in_wave, version
                    )
                    VALUES (?, ?, ?, ?, ?, ?, 1, 'draft', 0, 1)
                    """,
                    (cid, run_id, name, domain, kind, author_agent_id),
                )
            else:
                cid = str(existing["id"])
                new_ver = int(existing["current_version"]) + 1
                breaking_inc = 1 if change_kind == "breaking" else 0
                await conn.execute(
                    """
                    UPDATE contracts
                    SET current_version = ?,
                        version = version + 1,
                        breaking_in_wave = breaking_in_wave + ?
                    WHERE id = ?
                    """,
                    (new_ver, breaking_inc, cid),
                )

            await conn.execute(
                """
                INSERT INTO contract_versions (
                    contract_id, version, body, pinned_pointers, change_kind,
                    changed_elements, change_summary, author_agent_id, approved_by, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cid,
                    new_ver,
                    _dumps(dict(body)),
                    _dumps([str(x) for x in pinned_pointers]),
                    change_kind,
                    _dumps([str(x) for x in changed_elements]),
                    change_summary,
                    author_agent_id,
                    approved_by,
                    _now_iso(),
                ),
            )
            await self._insert_event(
                conn,
                run_id=run_id,
                event_type="contract.versioned",
                subject_id=cid,
                payload={"contract_id": cid, "name": name, "version": new_ver},
            )
            c_cur = await conn.execute("SELECT * FROM contracts WHERE id = ?", (cid,))
            c_row = await c_cur.fetchone()
            v_cur = await conn.execute(
                "SELECT * FROM contract_versions WHERE contract_id = ? AND version = ?",
                (cid, new_ver),
            )
            v_row = await v_cur.fetchone()
            assert c_row is not None and v_row is not None
            return _row_to_contract(c_row), _row_to_cv(v_row)

    async def get_contract(self, run_id: str, name: str) -> ContractRecord:
        async with self._read_conn() as conn:
            cur = await conn.execute(
                "SELECT * FROM contracts WHERE run_id = ? AND name = ?",
                (run_id, name),
            )
            row = await cur.fetchone()
            if row is None:
                raise NotFoundError(f"Contract not found: {run_id}/{name}")
            return _row_to_contract(row)

    async def get_contract_by_id(self, contract_id: str) -> ContractRecord:
        async with self._read_conn() as conn:
            cur = await conn.execute("SELECT * FROM contracts WHERE id = ?", (contract_id,))
            row = await cur.fetchone()
            if row is None:
                raise NotFoundError(f"Contract not found: {contract_id}")
            return _row_to_contract(row)

    async def list_contracts(self, run_id: str) -> list[ContractRecord]:
        async with self._read_conn() as conn:
            cur = await conn.execute(
                "SELECT * FROM contracts WHERE run_id = ? ORDER BY name",
                (run_id,),
            )
            return [_row_to_contract(r) for r in await cur.fetchall()]

    async def get_latest_contract_version(self, contract_id: str) -> ContractVersionRecord:
        async with self._read_conn() as conn:
            c_cur = await conn.execute(
                "SELECT current_version FROM contracts WHERE id = ?",
                (contract_id,),
            )
            c_row = await c_cur.fetchone()
            if c_row is None:
                raise NotFoundError(f"Contract not found: {contract_id}")
            v_cur = await conn.execute(
                "SELECT * FROM contract_versions WHERE contract_id = ? AND version = ?",
                (contract_id, int(c_row["current_version"])),
            )
            v_row = await v_cur.fetchone()
            if v_row is None:
                raise NotFoundError(f"No versions for contract {contract_id}")
            return _row_to_cv(v_row)

    async def list_contract_versions(self, contract_id: str) -> list[ContractVersionRecord]:
        async with self._read_conn() as conn:
            c_cur = await conn.execute("SELECT id FROM contracts WHERE id = ?", (contract_id,))
            if await c_cur.fetchone() is None:
                raise NotFoundError(f"Contract not found: {contract_id}")
            v_cur = await conn.execute(
                "SELECT * FROM contract_versions WHERE contract_id = ? ORDER BY version",
                (contract_id,),
            )
            return [_row_to_cv(r) for r in await v_cur.fetchall()]

    async def lock_contract(
        self,
        contract_id: str,
        expected_version: int,
        *,
        status: str = "locked",
    ) -> ContractRecord:
        async with self._write_tx() as conn:
            ex_cur = await conn.execute(
                "SELECT run_id, name FROM contracts WHERE id = ?",
                (contract_id,),
            )
            existing = await ex_cur.fetchone()
            if existing is None:
                raise NotFoundError(f"Contract not found: {contract_id}")
            cur = await conn.execute(
                "UPDATE contracts SET status = ?, version = version + 1 "
                "WHERE id = ? AND version = ?",
                (status, contract_id, int(expected_version)),
            )
            if cur.rowcount == 0:
                raise StaleWriteError(f"Stale write on contract {contract_id}")
            await self._insert_event(
                conn,
                run_id=str(existing["run_id"]),
                event_type=f"contract.{status}",
                subject_id=contract_id,
                payload={
                    "contract_id": contract_id,
                    "name": str(existing["name"]),
                    "status": status,
                },
            )
            row_cur = await conn.execute("SELECT * FROM contracts WHERE id = ?", (contract_id,))
            row = await row_cur.fetchone()
            assert row is not None
            return _row_to_contract(row)

    async def create_contract_change_request(
        self,
        *,
        contract_id: str,
        requested_by: str,
        proposed_body: dict[str, Any],
        reason: str,
        classified_as: str,
        status: str = "pending",
    ) -> ContractChangeRequestRecord:
        ccr_id = _new_id("ccr")
        async with self._write_tx() as conn:
            c_cur = await conn.execute(
                "SELECT run_id FROM contracts WHERE id = ?",
                (contract_id,),
            )
            c_row = await c_cur.fetchone()
            if c_row is None:
                raise NotFoundError(f"Contract not found: {contract_id}")
            await conn.execute(
                """
                INSERT INTO contract_change_requests (
                    id, contract_id, requested_by, proposed_body, reason,
                    classified_as, status, batch_id, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?)
                """,
                (
                    ccr_id,
                    contract_id,
                    requested_by,
                    _dumps(dict(proposed_body)),
                    reason,
                    classified_as,
                    status,
                    _now_iso(),
                ),
            )
            await self._insert_event(
                conn,
                run_id=str(c_row["run_id"]),
                event_type="contract.change_requested",
                subject_id=ccr_id,
                payload={
                    "change_request_id": ccr_id,
                    "contract_id": contract_id,
                    "classified_as": classified_as,
                    "status": status,
                },
            )
            row_cur = await conn.execute(
                "SELECT * FROM contract_change_requests WHERE id = ?",
                (ccr_id,),
            )
            row = await row_cur.fetchone()
            assert row is not None
            return _row_to_ccr(row)

    async def list_contract_change_requests(
        self, contract_id: str
    ) -> list[ContractChangeRequestRecord]:
        async with self._read_conn() as conn:
            cur = await conn.execute(
                """
                SELECT * FROM contract_change_requests
                WHERE contract_id = ?
                ORDER BY created_at
                """,
                (contract_id,),
            )
            return [_row_to_ccr(r) for r in await cur.fetchall()]

    async def subscribe_task_to_contract(
        self,
        contract_id: str,
        task_id: str,
        scope: Sequence[str] = (),
    ) -> ContractSubscriptionRecord:
        scope_list = [str(x) for x in scope]
        async with self._write_tx() as conn:
            await conn.execute(
                """
                INSERT INTO contract_subscriptions (contract_id, task_id, scope)
                VALUES (?, ?, ?)
                ON CONFLICT(contract_id, task_id) DO UPDATE SET scope = excluded.scope
                """,
                (contract_id, task_id, _dumps(scope_list)),
            )
        return ContractSubscriptionRecord(
            contract_id=contract_id,
            task_id=task_id,
            scope=scope_list,
        )

    async def list_contract_subscriptions(
        self, contract_id: str
    ) -> list[ContractSubscriptionRecord]:
        async with self._read_conn() as conn:
            cur = await conn.execute(
                "SELECT * FROM contract_subscriptions WHERE contract_id = ?",
                (contract_id,),
            )
            return [
                ContractSubscriptionRecord(
                    contract_id=str(r["contract_id"]),
                    task_id=str(r["task_id"]),
                    scope=[str(x) for x in _loads_list(r["scope"])],
                )
                for r in await cur.fetchall()
            ]

    async def update_contract_change_request(
        self,
        request_id: str,
        *,
        status: str,
        batch_id: str | None = None,
        classified_as: str | None = None,
    ) -> ContractChangeRequestRecord:
        async with self._write_tx() as conn:
            sets = ["status = ?"]
            params: list[Any] = [status]
            if batch_id is not None:
                sets.append("batch_id = ?")
                params.append(batch_id)
            if classified_as is not None:
                sets.append("classified_as = ?")
                params.append(classified_as)
            params.append(request_id)
            cur = await conn.execute(
                f"UPDATE contract_change_requests SET {', '.join(sets)} WHERE id = ?",  # noqa: S608
                tuple(params),
            )
            if cur.rowcount == 0:
                raise NotFoundError(f"ContractChangeRequest not found: {request_id}")
            row_cur = await conn.execute(
                "SELECT * FROM contract_change_requests WHERE id = ?",
                (request_id,),
            )
            row = await row_cur.fetchone()
            assert row is not None
            return _row_to_ccr(row)

    async def increment_contract_breaking_in_wave(
        self, contract_id: str, expected_version: int
    ) -> ContractRecord:
        async with self._write_tx() as conn:
            ex_cur = await conn.execute("SELECT id FROM contracts WHERE id = ?", (contract_id,))
            if await ex_cur.fetchone() is None:
                raise NotFoundError(f"Contract not found: {contract_id}")
            cur = await conn.execute(
                """
                UPDATE contracts
                SET breaking_in_wave = breaking_in_wave + 1, version = version + 1
                WHERE id = ? AND version = ?
                """,
                (contract_id, int(expected_version)),
            )
            if cur.rowcount == 0:
                raise StaleWriteError(f"Stale write incrementing breaking_in_wave: {contract_id}")
            row_cur = await conn.execute("SELECT * FROM contracts WHERE id = ?", (contract_id,))
            row = await row_cur.fetchone()
            assert row is not None
            return _row_to_contract(row)

    async def upsert_feature(
        self,
        run_id: str,
        name: str,
        *,
        status: str = "pending",
        budget_blackbox_tests_usd: float = 0.30,
        spent_delta_usd: float = 0.0,
        dispute_rounds_delta: int = 0,
    ) -> FeatureRecord:
        now = _now_iso()
        async with self._write_tx() as conn:
            cur = await conn.execute(
                "SELECT * FROM features WHERE run_id = ? AND name = ?",
                (run_id, name),
            )
            existing = await cur.fetchone()
            if existing is None:
                await conn.execute(
                    """
                    INSERT INTO features (
                        run_id, name, status, budget_blackbox_tests_usd,
                        spent_blackbox_tests_usd, dispute_rounds, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        name,
                        status,
                        float(budget_blackbox_tests_usd),
                        float(spent_delta_usd),
                        int(dispute_rounds_delta),
                        now,
                    ),
                )
            else:
                await conn.execute(
                    """
                    UPDATE features
                    SET status = ?,
                        spent_blackbox_tests_usd = spent_blackbox_tests_usd + ?,
                        dispute_rounds = dispute_rounds + ?,
                        updated_at = ?
                    WHERE run_id = ? AND name = ?
                    """,
                    (
                        status,
                        float(spent_delta_usd),
                        int(dispute_rounds_delta),
                        now,
                        run_id,
                        name,
                    ),
                )
            row_cur = await conn.execute(
                "SELECT * FROM features WHERE run_id = ? AND name = ?",
                (run_id, name),
            )
            row = await row_cur.fetchone()
            assert row is not None
            return _row_to_feature(row)

    async def list_features(self, run_id: str) -> list[FeatureRecord]:
        async with self._read_conn() as conn:
            cur = await conn.execute(
                "SELECT * FROM features WHERE run_id = ? ORDER BY name",
                (run_id,),
            )
            return [_row_to_feature(r) for r in await cur.fetchall()]

    async def get_feature(self, run_id: str, name: str) -> FeatureRecord | None:
        async with self._read_conn() as conn:
            cur = await conn.execute(
                "SELECT * FROM features WHERE run_id = ? AND name = ?",
                (run_id, name),
            )
            row = await cur.fetchone()
            return _row_to_feature(row) if row is not None else None

    async def get_or_create_decision(
        self,
        *,
        run_id: str,
        idempotency_key: str,
        category: str,
        title: str,
        context: str,
        options: Sequence[Any],
        mode: str,
        status: str = "pending",
        recommendation: Any | None = None,
        confidence: float | None = None,
        reversibility: str | None = "reversible",
        impact: dict[str, Any] | None = None,
        answer: Any | None = None,
        decided_by: str | None = None,
        graph_thread_id: str | None = None,
        blocks_task_ids: Sequence[str] = (),
    ) -> tuple[DecisionRecord, bool]:
        did = _new_id("dec")
        now = _now_iso()
        decided_at = now if status == "auto_decided" else None
        async with self._write_tx() as conn:
            cur = await conn.execute(
                """
                INSERT OR IGNORE INTO decisions (
                    id, run_id, idempotency_key, category, title, context, options,
                    recommendation, confidence, reversibility, impact, mode, status,
                    answer, decided_by, graph_thread_id, blocks_task_ids,
                    version, created_at, decided_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    did,
                    run_id,
                    idempotency_key,
                    category,
                    title,
                    context,
                    _dumps(list(options)),
                    _dumps(recommendation) if recommendation is not None else None,
                    float(confidence) if confidence is not None else None,
                    reversibility,
                    _dumps(dict(impact or {})),
                    mode,
                    status,
                    _dumps(answer) if answer is not None else None,
                    decided_by,
                    graph_thread_id,
                    _dumps([str(x) for x in blocks_task_ids]),
                    now,
                    decided_at,
                ),
            )
            created = cur.rowcount > 0
            row_cur = await conn.execute(
                "SELECT * FROM decisions WHERE idempotency_key = ?",
                (idempotency_key,),
            )
            row = await row_cur.fetchone()
            assert row is not None
            if created:
                await self._insert_event(
                    conn,
                    run_id=run_id,
                    event_type="decision.created",
                    subject_id=str(row["id"]),
                    payload={
                        "decision_id": str(row["id"]),
                        "category": category,
                        "mode": mode,
                        "status": status,
                    },
                )
                if status == "auto_decided":
                    await self._insert_event(
                        conn,
                        run_id=run_id,
                        event_type="decision.resolved",
                        subject_id=str(row["id"]),
                        payload={
                            "decision_id": str(row["id"]),
                            "status": status,
                            "decided_by": decided_by,
                        },
                    )
            return _row_to_decision(row), created

    async def get_decision(self, decision_id: str) -> DecisionRecord:
        async with self._read_conn() as conn:
            cur = await conn.execute("SELECT * FROM decisions WHERE id = ?", (decision_id,))
            row = await cur.fetchone()
            if row is None:
                raise NotFoundError(f"Decision not found: {decision_id}")
            return _row_to_decision(row)

    async def list_decisions(
        self,
        *,
        run_id: str | None = None,
        status: str | None = None,
    ) -> list[DecisionRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if run_id is not None:
            clauses.append("run_id = ?")
            params.append(run_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM decisions {where} ORDER BY created_at, id"  # noqa: S608
        async with self._read_conn() as conn:
            cur = await conn.execute(sql, tuple(params))
            return [_row_to_decision(r) for r in await cur.fetchall()]

    async def resolve_decision(
        self,
        decision_id: str,
        expected_version: int,
        *,
        status: str,
        answer: Any,
        decided_by: str,
    ) -> DecisionRecord:
        async with self._write_tx() as conn:
            ex_cur = await conn.execute(
                "SELECT run_id, graph_thread_id FROM decisions WHERE id = ?",
                (decision_id,),
            )
            existing = await ex_cur.fetchone()
            if existing is None:
                raise NotFoundError(f"Decision not found: {decision_id}")
            cur = await conn.execute(
                """
                UPDATE decisions
                SET status = ?, answer = ?, decided_by = ?, decided_at = ?, version = version + 1
                WHERE id = ? AND version = ?
                """,
                (
                    status,
                    _dumps(answer) if answer is not None else None,
                    decided_by,
                    _now_iso(),
                    decision_id,
                    int(expected_version),
                ),
            )
            if cur.rowcount == 0:
                raise StaleWriteError(f"Stale write on decision {decision_id}")
            await self._insert_event(
                conn,
                run_id=str(existing["run_id"]),
                event_type="decision.resolved",
                subject_id=decision_id,
                payload={
                    "decision_id": decision_id,
                    "status": status,
                    "answer": answer,
                    "decided_by": decided_by,
                    "graph_thread_id": existing["graph_thread_id"],
                },
            )
            row_cur = await conn.execute("SELECT * FROM decisions WHERE id = ?", (decision_id,))
            row = await row_cur.fetchone()
            assert row is not None
            return _row_to_decision(row)

    async def post_note(
        self,
        *,
        run_id: str,
        kind: str,
        body: str,
        task_id: str | None = None,
        feature: str | None = None,
    ) -> NoteRecord:
        nid = _new_id("note")
        async with self._write_tx() as conn:
            await conn.execute(
                """
                INSERT INTO notes (id, run_id, task_id, feature, kind, body, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (nid, run_id, task_id, feature, kind, body, _now_iso()),
            )
            cur = await conn.execute("SELECT * FROM notes WHERE id = ?", (nid,))
            row = await cur.fetchone()
            assert row is not None
            return _row_to_note(row)

    async def list_notes(self, run_id: str, *, feature: str | None = None) -> list[NoteRecord]:
        clauses = ["run_id = ?"]
        params: list[Any] = [run_id]
        if feature is not None:
            clauses.append("feature = ?")
            params.append(feature)
        sql = f"SELECT * FROM notes WHERE {' AND '.join(clauses)} ORDER BY created_at, id"  # noqa: S608
        async with self._read_conn() as conn:
            cur = await conn.execute(sql, tuple(params))
            return [_row_to_note(r) for r in await cur.fetchall()]

    async def ensure_thread(
        self,
        *,
        run_id: str,
        kind: str,
        subject_id: str | None = None,
        thread_id: str | None = None,
    ) -> str:
        tid = thread_id or _new_id("thr")
        async with self._write_tx() as conn:
            await conn.execute(
                """
                INSERT OR IGNORE INTO threads (id, run_id, kind, subject_id, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (tid, run_id, kind, subject_id, _now_iso()),
            )
        return tid

    async def get_thread(self, thread_id: str) -> dict[str, Any] | None:
        async with self._read_conn() as conn:
            cur = await conn.execute("SELECT * FROM threads WHERE id = ?", (thread_id,))
            row = await cur.fetchone()
            if row is None:
                return None
            return {
                "id": str(row["id"]),
                "run_id": str(row["run_id"]),
                "kind": str(row["kind"]),
                "subject_id": row["subject_id"],
                "created_at": _parse_dt(str(row["created_at"])),
            }

    async def post_message(
        self,
        *,
        thread_id: str,
        from_id: str,
        body: str,
        to_id: str | None = None,
    ) -> MessageRecord:
        mid = _new_id("msg")
        async with self._write_tx() as conn:
            await conn.execute(
                """
                INSERT INTO messages (id, thread_id, from_id, to_id, body, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (mid, thread_id, from_id, to_id, body, _now_iso()),
            )
            cur = await conn.execute("SELECT * FROM messages WHERE id = ?", (mid,))
            row = await cur.fetchone()
            assert row is not None
            return _row_to_message(row)

    async def list_messages(self, thread_id: str) -> list[MessageRecord]:
        async with self._read_conn() as conn:
            cur = await conn.execute(
                "SELECT * FROM messages WHERE thread_id = ? ORDER BY created_at, id",
                (thread_id,),
            )
            return [_row_to_message(r) for r in await cur.fetchall()]

    async def record_llm_call(
        self,
        *,
        run_id: str | None,
        provider: str,
        model: str,
        profile: str,
        transport: str,
        billing_mode: str,
        input_tokens: int,
        cached_tokens: int,
        output_tokens: int,
        cost_usd: float,
        est_value_usd: float,
        agent_id: str | None = None,
        task_id: str | None = None,
        graph_thread_id: str | None = None,
        node: str | None = None,
        latency_ms: int | None = None,
        replayed: bool = False,
        prompt_hash: str | None = None,
    ) -> LlmCallRecord:
        async with self._write_tx() as conn:
            cur = await conn.execute(
                """
                INSERT INTO llm_calls (
                    run_id, agent_id, task_id, graph_thread_id, node, provider, model,
                    profile, transport, billing_mode, input_tokens, cached_tokens,
                    output_tokens, cost_usd, est_value_usd, latency_ms, replayed,
                    prompt_hash, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    agent_id,
                    task_id,
                    graph_thread_id,
                    node,
                    provider,
                    model,
                    profile,
                    transport,
                    billing_mode,
                    int(input_tokens),
                    int(cached_tokens),
                    int(output_tokens),
                    float(cost_usd),
                    float(est_value_usd),
                    int(latency_ms) if latency_ms is not None else None,
                    1 if replayed else 0,
                    prompt_hash,
                    _now_iso(),
                ),
            )
            row_id = int(cur.lastrowid or 0)
            row_cur = await conn.execute("SELECT * FROM llm_calls WHERE id = ?", (row_id,))
            row = await row_cur.fetchone()
            assert row is not None
            return _row_to_llm_call(row)

    async def list_llm_calls(self, run_id: str) -> list[LlmCallRecord]:
        async with self._read_conn() as conn:
            cur = await conn.execute(
                "SELECT * FROM llm_calls WHERE run_id = ? ORDER BY id",
                (run_id,),
            )
            return [_row_to_llm_call(r) for r in await cur.fetchall()]

    async def emit_event(
        self,
        *,
        run_id: str,
        event_type: str,
        subject_id: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> BlackboardEvent:
        async with self._write_tx() as conn:
            eid = await self._insert_event(
                conn,
                run_id=run_id,
                event_type=event_type,
                subject_id=subject_id,
                payload=payload,
            )
            cur = await conn.execute("SELECT * FROM events WHERE id = ?", (eid,))
            row = await cur.fetchone()
            assert row is not None
            return _row_to_event(row)

    async def publish_pending_events(self, limit: int = 500) -> list[BlackboardEvent]:
        async with self._write_tx() as conn:
            cur = await conn.execute(
                "SELECT id FROM events WHERE publish_seq IS NULL ORDER BY id LIMIT ?",
                (int(limit),),
            )
            pending_ids = [int(r["id"]) for r in await cur.fetchall()]
            if not pending_ids:
                return []
            seq_cur = await conn.execute("SELECT last_seq FROM outbox_seq WHERE id = 1")
            seq_row = await seq_cur.fetchone()
            seq = int(seq_row["last_seq"]) if seq_row is not None else 0
            now_iso = _now_iso()
            for eid in pending_ids:
                seq += 1
                await conn.execute(
                    "UPDATE events SET publish_seq = ?, published_at = ? WHERE id = ?",
                    (seq, now_iso, eid),
                )
            await conn.execute("UPDATE outbox_seq SET last_seq = ? WHERE id = 1", (seq,))
            placeholders = ",".join("?" for _ in pending_ids)
            sel = await conn.execute(
                f"SELECT * FROM events WHERE id IN ({placeholders}) ORDER BY publish_seq",  # noqa: S608
                tuple(pending_ids),
            )
            return [_row_to_event(r) for r in await sel.fetchall()]

    async def mark_event_processed(self, consumer_group: str, publish_seq: int) -> bool:
        async with self._write_tx() as conn:
            cur = await conn.execute(
                """
                INSERT OR IGNORE INTO processed_events (consumer_group, publish_seq)
                VALUES (?, ?)
                """,
                (consumer_group, int(publish_seq)),
            )
            return int(cur.rowcount) > 0

    async def last_processed_seq(self, consumer_group: str) -> int:
        async with self._read_conn() as conn:
            cur = await conn.execute(
                "SELECT COALESCE(MAX(publish_seq), 0) AS max_seq "
                "FROM processed_events WHERE consumer_group = ?",
                (consumer_group,),
            )
            row = await cur.fetchone()
            return int(row["max_seq"]) if row is not None else 0

    async def list_events_after(
        self,
        after_seq: int = 0,
        *,
        run_id: str | None = None,
    ) -> list[BlackboardEvent]:
        clauses = ["publish_seq IS NOT NULL", "publish_seq > ?"]
        params: list[Any] = [int(after_seq)]
        if run_id is not None:
            clauses.append("run_id = ?")
            params.append(run_id)
        sql = (
            f"SELECT * FROM events WHERE {' AND '.join(clauses)} "  # noqa: S608
            "ORDER BY publish_seq"
        )
        async with self._read_conn() as conn:
            cur = await conn.execute(sql, tuple(params))
            return [_row_to_event(r) for r in await cur.fetchall()]

    async def get_user_settings(self, user_id: str) -> UserSettingsRecord | None:
        async with self._read_conn() as conn:
            cur = await conn.execute(
                "SELECT * FROM user_settings WHERE user_id = ?",
                (user_id,),
            )
            row = await cur.fetchone()
            return _row_to_user_settings(row) if row is not None else None

    async def upsert_user_settings(
        self,
        user_id: str,
        *,
        models_json: dict[str, Any] | None = None,
        agents_json: dict[str, Any] | None = None,
        project_json: dict[str, Any] | None = None,
    ) -> UserSettingsRecord:
        async with self._write_tx() as conn:
            cur = await conn.execute(
                "SELECT * FROM user_settings WHERE user_id = ?",
                (user_id,),
            )
            existing = await cur.fetchone()
            merged_models = (
                dict(models_json)
                if models_json is not None
                else (_loads_dict(existing["models_json"]) if existing is not None else {})
            )
            merged_agents = (
                dict(agents_json)
                if agents_json is not None
                else (_loads_dict(existing["agents_json"]) if existing is not None else {})
            )
            merged_project = (
                dict(project_json)
                if project_json is not None
                else (_loads_dict(existing["project_json"]) if existing is not None else {})
            )
            now = _now_iso()
            await conn.execute(
                """
                INSERT INTO user_settings (
                    user_id, models_json, agents_json, project_json, updated_at
                )
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    models_json = excluded.models_json,
                    agents_json = excluded.agents_json,
                    project_json = excluded.project_json,
                    updated_at = excluded.updated_at
                """,
                (
                    user_id,
                    _dumps(merged_models),
                    _dumps(merged_agents),
                    _dumps(merged_project),
                    now,
                ),
            )
            row_cur = await conn.execute(
                "SELECT * FROM user_settings WHERE user_id = ?",
                (user_id,),
            )
            row = await row_cur.fetchone()
            assert row is not None
            return _row_to_user_settings(row)

    async def list_user_api_keys(self, user_id: str) -> list[EncryptedApiKeyRecord]:
        async with self._read_conn() as conn:
            cur = await conn.execute(
                "SELECT * FROM user_api_keys WHERE user_id = ? ORDER BY key_name",
                (user_id,),
            )
            return [_row_to_api_key(r) for r in await cur.fetchall()]

    async def get_user_api_key(
        self,
        user_id: str,
        key_name: str,
    ) -> EncryptedApiKeyRecord | None:
        async with self._read_conn() as conn:
            cur = await conn.execute(
                "SELECT * FROM user_api_keys WHERE user_id = ? AND key_name = ?",
                (user_id, key_name),
            )
            row = await cur.fetchone()
            return _row_to_api_key(row) if row is not None else None

    async def upsert_user_api_key(
        self,
        *,
        user_id: str,
        key_name: str,
        provider: str,
        key_ref: str,
        masked_preview: str,
        ciphertext: str,
        key_version: int = 1,
    ) -> EncryptedApiKeyRecord:
        now = _now_iso()
        async with self._write_tx() as conn:
            await conn.execute(
                """
                INSERT INTO user_api_keys (
                    user_id, key_name, provider, key_ref, masked_preview,
                    ciphertext, key_version, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, key_name) DO UPDATE SET
                    provider = excluded.provider,
                    key_ref = excluded.key_ref,
                    masked_preview = excluded.masked_preview,
                    ciphertext = excluded.ciphertext,
                    key_version = excluded.key_version,
                    updated_at = excluded.updated_at
                """,
                (
                    user_id,
                    key_name,
                    provider,
                    key_ref,
                    masked_preview,
                    ciphertext,
                    int(key_version),
                    now,
                    now,
                ),
            )
            row_cur = await conn.execute(
                "SELECT * FROM user_api_keys WHERE user_id = ? AND key_name = ?",
                (user_id, key_name),
            )
            row = await row_cur.fetchone()
            assert row is not None
            return _row_to_api_key(row)

    async def delete_user_api_key(self, user_id: str, key_name: str) -> bool:
        async with self._write_tx() as conn:
            cur = await conn.execute(
                "DELETE FROM user_api_keys WHERE user_id = ? AND key_name = ?",
                (user_id, key_name),
            )
            return int(cur.rowcount) > 0

    async def save_workspace_snapshot(
        self,
        *,
        run_id: str,
        archive_gzip: bytes,
        manifest: Sequence[dict[str, Any]],
        diff_summary: Sequence[dict[str, Any]] = (),
        base_sha: str | None = None,
        head_sha: str | None = None,
    ) -> RunWorkspaceSnapshotRecord:
        manifest_list = [dict(item) for item in manifest]
        diff_list = [dict(item) for item in diff_summary]
        now = _now_iso()
        async with self._write_tx() as conn:
            await conn.execute(
                """
                INSERT INTO run_workspaces (
                    run_id, base_sha, head_sha, file_count, archive_bytes,
                    archive_gzip, manifest_json, diff_summary_json, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    base_sha = excluded.base_sha,
                    head_sha = excluded.head_sha,
                    file_count = excluded.file_count,
                    archive_bytes = excluded.archive_bytes,
                    archive_gzip = excluded.archive_gzip,
                    manifest_json = excluded.manifest_json,
                    diff_summary_json = excluded.diff_summary_json,
                    updated_at = excluded.updated_at
                """,
                (
                    run_id,
                    base_sha,
                    head_sha,
                    len(manifest_list),
                    len(archive_gzip),
                    archive_gzip,
                    _dumps(manifest_list),
                    _dumps(diff_list),
                    now,
                ),
            )
            row_cur = await conn.execute(
                "SELECT * FROM run_workspaces WHERE run_id = ?",
                (run_id,),
            )
            row = await row_cur.fetchone()
            assert row is not None
            return _row_to_snapshot(row)

    async def get_workspace_snapshot(self, run_id: str) -> RunWorkspaceSnapshotRecord | None:
        async with self._read_conn() as conn:
            cur = await conn.execute(
                "SELECT * FROM run_workspaces WHERE run_id = ?",
                (run_id,),
            )
            row = await cur.fetchone()
            return _row_to_snapshot(row) if row is not None else None

"""
Persistent PostgreSQL LangGraph Checkpointer for FixDesk
--------------------------------------------------------
Replaces ephemeral in-memory `MemorySaver` checkpoints across:
- Chat assistant (`backend/agent/graph.py`)
- Support Desk HITL workflow (`backend/agent/support_graph.py`)
- Phase 3 Coding Agent (`backend/coding_agent/graph.py`)

Uses FixDesk's existing `psycopg2` connection helpers (`get_db_connection`) so checkpoints
survive server/container restarts, while optionally falling back to `MemorySaver` if Postgres
is unavailable in isolated unit environments or when `FIXDESK_CHECKPOINTER=memory`.
"""

import asyncio
import logging
import os
import random
import threading
from typing import Any, AsyncIterator, Callable, Dict, Iterator, Optional, Sequence

import psycopg2
from psycopg2.extras import RealDictCursor

from langgraph.checkpoint.base import (
    BaseCheckpointSaver,
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
    WRITES_IDX_MAP,
    get_checkpoint_id,
    get_checkpoint_metadata,
)
from langgraph.checkpoint.memory import MemorySaver, writes_sort_key

from backend.rag.retrieval import get_db_connection

logger = logging.getLogger("FixdeskCheckpointer")

_SCHEMA_LOCK = threading.Lock()
_INITIALIZED_DSNS: set[str] = set()

_CHECKPOINT_DDL = """
CREATE TABLE IF NOT EXISTS lg_checkpoints (
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL DEFAULT '',
    checkpoint_id TEXT NOT NULL,
    parent_checkpoint_id TEXT,
    checkpoint_type TEXT NOT NULL,
    checkpoint_blob BYTEA NOT NULL,
    metadata_type TEXT NOT NULL,
    metadata_blob BYTEA NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
);

CREATE TABLE IF NOT EXISTS lg_checkpoint_blobs (
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL DEFAULT '',
    channel TEXT NOT NULL,
    version TEXT NOT NULL,
    value_type TEXT NOT NULL,
    value_blob BYTEA NOT NULL,
    PRIMARY KEY (thread_id, checkpoint_ns, channel, version)
);

CREATE TABLE IF NOT EXISTS lg_checkpoint_writes (
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL DEFAULT '',
    checkpoint_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    idx INTEGER NOT NULL,
    channel TEXT NOT NULL,
    value_type TEXT NOT NULL,
    value_blob BYTEA NOT NULL,
    task_path TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
);

CREATE INDEX IF NOT EXISTS idx_lg_checkpoints_thread_ns_id
    ON lg_checkpoints (thread_id, checkpoint_ns, checkpoint_id DESC);
"""


def _as_bytes(raw: Any) -> bytes:
    if raw is None:
        return b""
    if isinstance(raw, memoryview):
        return raw.tobytes()
    return bytes(raw)


class PostgresCheckpointSaver(BaseCheckpointSaver[str]):
    """Synchronous + async-wrapped PostgreSQL checkpointer implementing LangGraph's contract."""

    def __init__(
        self,
        *,
        serde: Any = None,
        conn_factory: Optional[Callable[[], Any]] = None,
    ) -> None:
        super().__init__(serde=serde)
        self._conn_factory = conn_factory or (lambda: get_db_connection(readonly=False))

    def _open_conn(self) -> Any:
        conn = self._conn_factory()
        dsn_key = getattr(getattr(conn, "info", None), "dsn", "") or id(self._conn_factory)
        dsn_str = str(dsn_key)
        if dsn_str not in _INITIALIZED_DSNS:
            with _SCHEMA_LOCK:
                if dsn_str not in _INITIALIZED_DSNS:
                    prev_autocommit = getattr(conn, "autocommit", False)
                    try:
                        conn.autocommit = True
                        cur = conn.cursor()
                        cur.execute(_CHECKPOINT_DDL)
                        cur.close()
                        _INITIALIZED_DSNS.add(dsn_str)
                    finally:
                        try:
                            conn.autocommit = prev_autocommit
                        except Exception:
                            pass
        return conn

    def _load_blobs(
        self,
        cur: Any,
        thread_id: str,
        checkpoint_ns: str,
        versions: ChannelVersions,
    ) -> Dict[str, Any]:
        if not versions:
            return {}
        pairs = [(str(ch), str(ver)) for ch, ver in versions.items()]
        cur.execute(
            """
            SELECT channel, version, value_type, value_blob
            FROM lg_checkpoint_blobs
            WHERE thread_id = %s
              AND checkpoint_ns = %s
              AND channel = ANY(%s)
            """,
            (thread_id, checkpoint_ns, [ch for ch, _ in pairs]),
        )
        version_map = dict(pairs)
        result: Dict[str, Any] = {}
        for row in cur.fetchall():
            ch = row["channel"]
            if str(row["version"]) != version_map.get(ch):
                continue
            vtype = row["value_type"]
            if vtype == "empty":
                continue
            result[ch] = self.serde.loads_typed((vtype, _as_bytes(row["value_blob"])))
        return result

    def _load_writes(
        self,
        cur: Any,
        thread_id: str,
        checkpoint_ns: str,
        checkpoint_id: str,
    ) -> list[tuple[str, str, Any]]:
        cur.execute(
            """
            SELECT task_id, idx, channel, value_type, value_blob, task_path
            FROM lg_checkpoint_writes
            WHERE thread_id = %s AND checkpoint_ns = %s AND checkpoint_id = %s
            """,
            (thread_id, checkpoint_ns, checkpoint_id),
        )
        rows = cur.fetchall()
        ordered = sorted(
            rows,
            key=lambda r: writes_sort_key(r["task_path"] or "", r["task_id"], int(r["idx"])),
        )
        return [
            (
                r["task_id"],
                r["channel"],
                self.serde.loads_typed((r["value_type"], _as_bytes(r["value_blob"]))),
            )
            for r in ordered
        ]

    def _row_to_tuple(self, cur: Any, row: Dict[str, Any]) -> CheckpointTuple:
        thread_id = row["thread_id"]
        checkpoint_ns = row["checkpoint_ns"]
        checkpoint_id = row["checkpoint_id"]
        parent_checkpoint_id = row.get("parent_checkpoint_id")

        checkpoint_obj: Checkpoint = self.serde.loads_typed(
            (row["checkpoint_type"], _as_bytes(row["checkpoint_blob"]))
        )
        metadata_obj: CheckpointMetadata = self.serde.loads_typed(
            (row["metadata_type"], _as_bytes(row["metadata_blob"]))
        )
        channel_values = self._load_blobs(
            cur,
            thread_id,
            checkpoint_ns,
            checkpoint_obj.get("channel_versions", {}),
        )
        pending_writes = self._load_writes(cur, thread_id, checkpoint_ns, checkpoint_id)
        return CheckpointTuple(
            config={
                "configurable": {
                    "thread_id": thread_id,
                    "checkpoint_ns": checkpoint_ns,
                    "checkpoint_id": checkpoint_id,
                }
            },
            checkpoint={
                **checkpoint_obj,
                "channel_values": channel_values,
            },
            metadata=metadata_obj,
            parent_config=(
                {
                    "configurable": {
                        "thread_id": thread_id,
                        "checkpoint_ns": checkpoint_ns,
                        "checkpoint_id": parent_checkpoint_id,
                    }
                }
                if parent_checkpoint_id
                else None
            ),
            pending_writes=pending_writes,
        )

    def get_tuple(self, config: Dict[str, Any]) -> Optional[CheckpointTuple]:
        cfg = config.get("configurable", {})
        thread_id = str(cfg["thread_id"])
        checkpoint_ns = str(cfg.get("checkpoint_ns", ""))
        checkpoint_id = get_checkpoint_id(config)

        conn = self._open_conn()
        try:
            cur = conn.cursor(cursor_factory=RealDictCursor)
            if checkpoint_id:
                cur.execute(
                    """
                    SELECT thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id,
                           checkpoint_type, checkpoint_blob, metadata_type, metadata_blob
                    FROM lg_checkpoints
                    WHERE thread_id = %s AND checkpoint_ns = %s AND checkpoint_id = %s
                    """,
                    (thread_id, checkpoint_ns, str(checkpoint_id)),
                )
            else:
                cur.execute(
                    """
                    SELECT thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id,
                           checkpoint_type, checkpoint_blob, metadata_type, metadata_blob
                    FROM lg_checkpoints
                    WHERE thread_id = %s AND checkpoint_ns = %s
                    ORDER BY checkpoint_id DESC
                    LIMIT 1
                    """,
                    (thread_id, checkpoint_ns),
                )
            row = cur.fetchone()
            if not row:
                cur.close()
                return None
            tup = self._row_to_tuple(cur, row)
            cur.close()
            return tup
        finally:
            conn.close()

    def list(
        self,
        config: Optional[Dict[str, Any]],
        *,
        filter: Optional[Dict[str, Any]] = None,
        before: Optional[Dict[str, Any]] = None,
        limit: Optional[int] = None,
    ) -> Iterator[CheckpointTuple]:
        where_clauses = []
        params: list[Any] = []

        if config:
            cfg = config.get("configurable", {})
            if "thread_id" in cfg and cfg["thread_id"] is not None:
                where_clauses.append("thread_id = %s")
                params.append(str(cfg["thread_id"]))
            if "checkpoint_ns" in cfg and cfg["checkpoint_ns"] is not None:
                where_clauses.append("checkpoint_ns = %s")
                params.append(str(cfg["checkpoint_ns"]))
            cfg_cp_id = get_checkpoint_id(config)
            if cfg_cp_id:
                where_clauses.append("checkpoint_id = %s")
                params.append(str(cfg_cp_id))

        if before and (before_id := get_checkpoint_id(before)):
            where_clauses.append("checkpoint_id < %s")
            params.append(str(before_id))

        where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
        sql = (
            "SELECT thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, "
            "checkpoint_type, checkpoint_blob, metadata_type, metadata_blob "
            f"FROM lg_checkpoints {where_sql} ORDER BY checkpoint_id DESC"
        )

        conn = self._open_conn()
        try:
            cur = conn.cursor(cursor_factory=RealDictCursor)
            cur.execute(sql, tuple(params))
            rows = cur.fetchall()
            emitted = 0
            for row in rows:
                if limit is not None and emitted >= limit:
                    break
                if filter:
                    meta = self.serde.loads_typed(
                        (row["metadata_type"], _as_bytes(row["metadata_blob"]))
                    )
                    if not all(val == meta.get(k) for k, val in filter.items()):
                        continue
                emitted += 1
                yield self._row_to_tuple(cur, row)
            cur.close()
        finally:
            conn.close()

    def put(
        self,
        config: Dict[str, Any],
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> Dict[str, Any]:
        cp = checkpoint.copy()
        cfg = config.get("configurable", {})
        thread_id = str(cfg["thread_id"])
        checkpoint_ns = str(cfg.get("checkpoint_ns", ""))
        parent_checkpoint_id = cfg.get("checkpoint_id")
        values: Dict[str, Any] = cp.pop("channel_values", {})  # type: ignore[misc]

        cp_type, cp_blob = self.serde.dumps_typed(cp)
        meta_type, meta_blob = self.serde.dumps_typed(get_checkpoint_metadata(config, metadata))

        conn = self._open_conn()
        try:
            cur = conn.cursor()
            for ch, ver in new_versions.items():
                if ch in values:
                    val_type, val_blob = self.serde.dumps_typed(values[ch])
                else:
                    val_type, val_blob = "empty", b""
                cur.execute(
                    """
                    INSERT INTO lg_checkpoint_blobs (thread_id, checkpoint_ns, channel, version, value_type, value_blob)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (thread_id, checkpoint_ns, channel, version) DO UPDATE SET
                        value_type = EXCLUDED.value_type,
                        value_blob = EXCLUDED.value_blob
                    """,
                    (
                        thread_id,
                        checkpoint_ns,
                        str(ch),
                        str(ver),
                        val_type,
                        psycopg2.Binary(val_blob),
                    ),
                )

            cur.execute(
                """
                INSERT INTO lg_checkpoints (
                    thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id,
                    checkpoint_type, checkpoint_blob, metadata_type, metadata_blob
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (thread_id, checkpoint_ns, checkpoint_id) DO UPDATE SET
                    parent_checkpoint_id = EXCLUDED.parent_checkpoint_id,
                    checkpoint_type = EXCLUDED.checkpoint_type,
                    checkpoint_blob = EXCLUDED.checkpoint_blob,
                    metadata_type = EXCLUDED.metadata_type,
                    metadata_blob = EXCLUDED.metadata_blob
                """,
                (
                    thread_id,
                    checkpoint_ns,
                    str(checkpoint["id"]),
                    str(parent_checkpoint_id) if parent_checkpoint_id else None,
                    cp_type,
                    psycopg2.Binary(cp_blob),
                    meta_type,
                    psycopg2.Binary(meta_blob),
                ),
            )
            conn.commit()
            cur.close()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

        return {
            "configurable": {
                "thread_id": thread_id,
                "checkpoint_ns": checkpoint_ns,
                "checkpoint_id": checkpoint["id"],
            }
        }

    def put_writes(
        self,
        config: Dict[str, Any],
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        cfg = config.get("configurable", {})
        thread_id = str(cfg["thread_id"])
        checkpoint_ns = str(cfg.get("checkpoint_ns", ""))
        checkpoint_id = str(cfg["checkpoint_id"])

        conn = self._open_conn()
        try:
            cur = conn.cursor()
            for idx, (channel, val) in enumerate(writes):
                mapped_idx = int(WRITES_IDX_MAP.get(channel, idx))
                val_type, val_blob = self.serde.dumps_typed(val)
                if mapped_idx >= 0:
                    cur.execute(
                        """
                        INSERT INTO lg_checkpoint_writes (
                            thread_id, checkpoint_ns, checkpoint_id, task_id, idx,
                            channel, value_type, value_blob, task_path
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (thread_id, checkpoint_ns, checkpoint_id, task_id, idx) DO NOTHING
                        """,
                        (
                            thread_id,
                            checkpoint_ns,
                            checkpoint_id,
                            str(task_id),
                            mapped_idx,
                            str(channel),
                            val_type,
                            psycopg2.Binary(val_blob),
                            str(task_path or ""),
                        ),
                    )
                else:
                    cur.execute(
                        """
                        INSERT INTO lg_checkpoint_writes (
                            thread_id, checkpoint_ns, checkpoint_id, task_id, idx,
                            channel, value_type, value_blob, task_path
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (thread_id, checkpoint_ns, checkpoint_id, task_id, idx) DO UPDATE SET
                            channel = EXCLUDED.channel,
                            value_type = EXCLUDED.value_type,
                            value_blob = EXCLUDED.value_blob,
                            task_path = EXCLUDED.task_path
                        """,
                        (
                            thread_id,
                            checkpoint_ns,
                            checkpoint_id,
                            str(task_id),
                            mapped_idx,
                            str(channel),
                            val_type,
                            psycopg2.Binary(val_blob),
                            str(task_path or ""),
                        ),
                    )
            conn.commit()
            cur.close()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def delete_thread(self, thread_id: str) -> None:
        clean_tid = str(thread_id)
        conn = self._open_conn()
        try:
            cur = conn.cursor()
            cur.execute("DELETE FROM lg_checkpoint_writes WHERE thread_id = %s;", (clean_tid,))
            cur.execute("DELETE FROM lg_checkpoint_blobs WHERE thread_id = %s;", (clean_tid,))
            cur.execute("DELETE FROM lg_checkpoints WHERE thread_id = %s;", (clean_tid,))
            conn.commit()
            cur.close()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def get_next_version(self, current: Optional[str], channel: None) -> str:
        if current is None:
            current_v = 0
        elif isinstance(current, int):
            current_v = current
        else:
            current_v = int(str(current).split(".")[0])
        next_v = current_v + 1
        next_h = random.random()
        return f"{next_v:032}.{next_h:016}"

    async def aget_tuple(self, config: Dict[str, Any]) -> Optional[CheckpointTuple]:
        return await asyncio.to_thread(self.get_tuple, config)

    async def alist(
        self,
        config: Optional[Dict[str, Any]],
        *,
        filter: Optional[Dict[str, Any]] = None,
        before: Optional[Dict[str, Any]] = None,
        limit: Optional[int] = None,
    ) -> AsyncIterator[CheckpointTuple]:
        items = await asyncio.to_thread(
            lambda: list(self.list(config, filter=filter, before=before, limit=limit))
        )
        for item in items:
            yield item

    async def aput(
        self,
        config: Dict[str, Any],
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> Dict[str, Any]:
        return await asyncio.to_thread(self.put, config, checkpoint, metadata, new_versions)

    async def aput_writes(
        self,
        config: Dict[str, Any],
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        await asyncio.to_thread(self.put_writes, config, writes, task_id, task_path)

    async def adelete_thread(self, thread_id: str) -> None:
        await asyncio.to_thread(self.delete_thread, thread_id)


class ResilientPostgresCheckpointSaver(BaseCheckpointSaver[str]):
    """
    Routes LangGraph checkpoints to PostgreSQL by default, with automatic MemorySaver
    fallback when `FIXDESK_CHECKPOINTER=memory` or Postgres is unreachable.
    """

    def __init__(
        self,
        *,
        postgres_saver: Optional[PostgresCheckpointSaver] = None,
        memory_saver: Optional[MemorySaver] = None,
        fallback_to_memory: bool = True,
    ) -> None:
        pg = postgres_saver or PostgresCheckpointSaver()
        super().__init__(serde=pg.serde)
        self._pg = pg
        self._mem = memory_saver or MemorySaver(serde=pg.serde)
        self._fallback_to_memory = fallback_to_memory
        self._warned_fallback = False

    def _use_memory_only(self) -> bool:
        mode = (os.environ.get("FIXDESK_CHECKPOINTER") or "postgres").strip().lower()
        return mode == "memory"

    def _call_with_fallback(self, op_name: str, pg_fn: Callable[[], Any], mem_fn: Callable[[], Any]) -> Any:
        if self._use_memory_only():
            return mem_fn()
        try:
            return pg_fn()
        except psycopg2.Error as exc:
            if not self._fallback_to_memory:
                raise
            if not self._warned_fallback:
                self._warned_fallback = True
                logger.warning(
                    "Postgres checkpointer unavailable during %s (%s); falling back to MemorySaver.",
                    op_name,
                    exc,
                )
            return mem_fn()

    def get_tuple(self, config: Dict[str, Any]) -> Optional[CheckpointTuple]:
        return self._call_with_fallback(
            "get_tuple",
            lambda: self._pg.get_tuple(config),
            lambda: self._mem.get_tuple(config),
        )

    def list(
        self,
        config: Optional[Dict[str, Any]],
        *,
        filter: Optional[Dict[str, Any]] = None,
        before: Optional[Dict[str, Any]] = None,
        limit: Optional[int] = None,
    ) -> Iterator[CheckpointTuple]:
        items = self._call_with_fallback(
            "list",
            lambda: list(self._pg.list(config, filter=filter, before=before, limit=limit)),
            lambda: list(self._mem.list(config, filter=filter, before=before, limit=limit)),
        )
        yield from items

    def put(
        self,
        config: Dict[str, Any],
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> Dict[str, Any]:
        return self._call_with_fallback(
            "put",
            lambda: self._pg.put(config, checkpoint, metadata, new_versions),
            lambda: self._mem.put(config, checkpoint, metadata, new_versions),
        )

    def put_writes(
        self,
        config: Dict[str, Any],
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        self._call_with_fallback(
            "put_writes",
            lambda: self._pg.put_writes(config, writes, task_id, task_path),
            lambda: self._mem.put_writes(config, writes, task_id, task_path),
        )

    def delete_thread(self, thread_id: str) -> None:
        self._call_with_fallback(
            "delete_thread",
            lambda: self._pg.delete_thread(thread_id),
            lambda: self._mem.delete_thread(thread_id),
        )

    def get_next_version(self, current: Optional[str], channel: None) -> str:
        return self._pg.get_next_version(current, channel)

    async def aget_tuple(self, config: Dict[str, Any]) -> Optional[CheckpointTuple]:
        return await asyncio.to_thread(self.get_tuple, config)

    async def alist(
        self,
        config: Optional[Dict[str, Any]],
        *,
        filter: Optional[Dict[str, Any]] = None,
        before: Optional[Dict[str, Any]] = None,
        limit: Optional[int] = None,
    ) -> AsyncIterator[CheckpointTuple]:
        items = await asyncio.to_thread(
            lambda: list(self.list(config, filter=filter, before=before, limit=limit))
        )
        for item in items:
            yield item

    async def aput(
        self,
        config: Dict[str, Any],
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> Dict[str, Any]:
        return await asyncio.to_thread(self.put, config, checkpoint, metadata, new_versions)

    async def aput_writes(
        self,
        config: Dict[str, Any],
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        await asyncio.to_thread(self.put_writes, config, writes, task_id, task_path)

    async def adelete_thread(self, thread_id: str) -> None:
        await asyncio.to_thread(self.delete_thread, thread_id)


def get_checkpointer(*, fallback_to_memory: bool = True) -> BaseCheckpointSaver[str]:
    """Return FixDesk's Postgres-backed LangGraph checkpointer (with optional MemorySaver fallback)."""
    mode = (os.environ.get("FIXDESK_CHECKPOINTER") or "postgres").strip().lower()
    if mode == "memory":
        return MemorySaver()
    return ResilientPostgresCheckpointSaver(fallback_to_memory=fallback_to_memory)


def reset_checkpointer_schema_cache() -> None:
    """Clear cached schema-initialized DSNs (intended for isolated test setups)."""
    with _SCHEMA_LOCK:
        _INITIALIZED_DSNS.clear()

from __future__ import annotations

import json
import os
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path


def configured_event_state(path: Path):
    url = os.environ.get("CUSTOMER360_WORKER_DATABASE_URL", "").strip()
    if not url:
        raise RuntimeError("CUSTOMER360_WORKER_DATABASE_URL is required; migrate worker state before startup")
    from .mysql_state import MysqlEventState
    scope = os.environ.get("CUSTOMER360_WORKER_STATE_SCOPE", "")
    return MysqlEventState(path, url, scope)


@dataclass(frozen=True)
class CodexSession:
    conversation_id: str
    thread_id: str
    last_activity: int
    tool_contract_hash: str | None = None
    instructions_hash: str | None = None
    guidance_manifest: str | None = None


class EventState:
    """Persistent event deduplication; the database belongs in a runtime volume."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS events (
                    event_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS codex_sessions (
                    conversation_id TEXT PRIMARY KEY,
                    thread_id TEXT NOT NULL,
                    last_activity INTEGER NOT NULL
                )
                """
            )
            columns = {row[1] for row in connection.execute("PRAGMA table_info(codex_sessions)")}
            if "tool_contract_hash" not in columns:
                connection.execute("ALTER TABLE codex_sessions ADD COLUMN tool_contract_hash TEXT")
            if "instructions_hash" not in columns:
                connection.execute("ALTER TABLE codex_sessions ADD COLUMN instructions_hash TEXT")
            if "guidance_manifest" not in columns:
                connection.execute("ALTER TABLE codex_sessions ADD COLUMN guidance_manifest TEXT")
            connection.execute("""CREATE TABLE IF NOT EXISTS file_deliveries (
                delivery_key TEXT PRIMARY KEY, status TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
            # The former customer-ID cache predated native Codex thread memory.
            connection.execute("DROP TABLE IF EXISTS customer_contexts")

    def claim_file_delivery(self, key: str) -> tuple[bool, str]:
        with self._connect() as connection:
            cursor = connection.execute(
                "INSERT OR IGNORE INTO file_deliveries(delivery_key,status) VALUES (?, 'sending')", (key,))
            status = connection.execute(
                "SELECT status FROM file_deliveries WHERE delivery_key=?", (key,)).fetchone()[0]
            return cursor.rowcount == 1, status

    def release_file_delivery(self, key: str) -> None:
        with self._connect() as connection:
            connection.execute("DELETE FROM file_deliveries WHERE delivery_key=? AND status='sending'", (key,))

    def accept_file_delivery(self, key: str) -> None:
        with self._connect() as connection:
            connection.execute(
                "UPDATE file_deliveries SET status='accepted',updated_at=CURRENT_TIMESTAMP WHERE delivery_key=?", (key,))

    def claim(self, event_id: str) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO events(event_id,status) VALUES (?, 'processing')
                ON CONFLICT(event_id) DO NOTHING
                """,
                (event_id,),
            )
            return cursor.rowcount == 1

    def complete(self, event_id: str) -> None:
        self._set_status(event_id, "completed")

    def fail(self, event_id: str) -> None:
        self._set_status(event_id, "failed")

    def conversation_for_thread(self, thread_id: str) -> str | None:
        with self._connect() as connection:
            row = connection.execute("SELECT conversation_id FROM codex_sessions WHERE thread_id=?",
                                     (thread_id,)).fetchone()
        return row[0] if row else None

    def active_codex_session(
        self,
        *,
        conversation_id: str,
        ttl_seconds: int,
        now: int | None = None,
    ) -> CodexSession | None:
        timestamp = int(time.time()) if now is None else now
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT thread_id, last_activity, tool_contract_hash, instructions_hash, guidance_manifest
                FROM codex_sessions
                WHERE conversation_id=?
                """,
                (conversation_id,),
            ).fetchone()
            if row is None:
                return None
            if ttl_seconds > 0 and int(row[1]) < timestamp - ttl_seconds:
                connection.execute(
                    "DELETE FROM codex_sessions WHERE conversation_id=?",
                    (conversation_id,),
                )
                return None
        return CodexSession(conversation_id, str(row[0]), int(row[1]), row[2], row[3], row[4])

    def save_codex_session(
        self,
        *,
        conversation_id: str,
        thread_id: str,
        tool_contract_hash: str | None = None,
        instructions_hash: str | None = None,
        now: int | None = None,
    ) -> CodexSession:
        timestamp = int(time.time()) if now is None else now
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO codex_sessions(conversation_id, thread_id, last_activity, tool_contract_hash, instructions_hash)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(conversation_id) DO UPDATE SET
                    thread_id=excluded.thread_id,
                    last_activity=excluded.last_activity,
                    tool_contract_hash=excluded.tool_contract_hash,
                    instructions_hash=excluded.instructions_hash,
                    guidance_manifest=NULL
                """,
                (conversation_id, thread_id, timestamp, tool_contract_hash, instructions_hash),
            )
        return CodexSession(conversation_id, thread_id, timestamp, tool_contract_hash, instructions_hash)

    def acknowledge_guidance(self, *, conversation_id: str, thread_id: str,
                             instructions_hash: str, manifest: dict) -> None:
        with self._connect() as connection:
            connection.execute(
                "UPDATE codex_sessions SET instructions_hash=?,guidance_manifest=? "
                "WHERE conversation_id=? AND thread_id=?",
                (instructions_hash, json.dumps(manifest, sort_keys=True), conversation_id, thread_id),
            )

    def touch_codex_session(
        self, *, conversation_id: str, now: int | None = None
    ) -> None:
        timestamp = int(time.time()) if now is None else now
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE codex_sessions SET last_activity=? WHERE conversation_id=?
                """,
                (timestamp, conversation_id),
            )

    def reset_codex_session(self, *, conversation_id: str) -> None:
        with self._connect() as connection:
            connection.execute(
                "DELETE FROM codex_sessions WHERE conversation_id=?",
                (conversation_id,),
            )

    def _set_status(self, event_id: str, status: str) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE events
                SET status=?, updated_at=CURRENT_TIMESTAMP
                WHERE event_id=?
                """,
                (status, event_id),
            )

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path)

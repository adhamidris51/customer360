"""Worker session/delivery state on MySQL, isolated by configured worker scope."""
from __future__ import annotations

import json
import time

from customer360.ledger.mysql import connection
from .state import CodexSession


class MysqlEventState:
    def __init__(self, path, database_url: str, scope: str):
        if not scope or len(scope) > 128:
            raise ValueError("Worker state scope must contain 1–128 characters")
        self.path, self.database_url, self.scope = path, database_url, scope

    def initialize(self):
        with connection(self.database_url) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS worker_events (
                scope VARCHAR(128) NOT NULL, event_id VARCHAR(512) NOT NULL,
                status VARCHAR(32) NOT NULL, attempts BIGINT NOT NULL DEFAULT 1,
                updated_at VARCHAR(64) NOT NULL,
                PRIMARY KEY(scope,event_id)) COLLATE=utf8mb4_0900_bin""")
            db.execute("""CREATE TABLE IF NOT EXISTS worker_sessions (
                scope VARCHAR(128) NOT NULL, conversation_id VARCHAR(512) NOT NULL,
                thread_id LONGTEXT NOT NULL, last_activity BIGINT NOT NULL,
                tool_contract_hash LONGTEXT, instructions_hash LONGTEXT, guidance_manifest LONGTEXT,
                PRIMARY KEY(scope,conversation_id)) COLLATE=utf8mb4_0900_bin""")
            db.execute("""CREATE TABLE IF NOT EXISTS worker_file_deliveries (
                scope VARCHAR(128) NOT NULL, delivery_key VARCHAR(512) NOT NULL,
                status VARCHAR(32) NOT NULL, updated_at VARCHAR(64) NOT NULL,
                PRIMARY KEY(scope,delivery_key)) COLLATE=utf8mb4_0900_bin""")

    def claim(self, event_id):
        with connection(self.database_url) as db:
            cursor = db.execute("INSERT INTO worker_events VALUES (?,?,'processing',1,UTC_TIMESTAMP()) "
                                "ON DUPLICATE KEY UPDATE event_id=worker_events.event_id", (self.scope,event_id))
            return cursor.rowcount == 1

    def _set_status(self, event_id, status):
        with connection(self.database_url) as db:
            db.execute("UPDATE worker_events SET status=?,updated_at=UTC_TIMESTAMP() WHERE scope=? AND event_id=?",
                       (status,self.scope,event_id))

    def complete(self, event_id):
        self._set_status(event_id, "completed")

    def fail(self, event_id):
        self._set_status(event_id, "failed")

    def conversation_for_thread(self, thread_id):
        with connection(self.database_url) as db:
            row = db.execute("SELECT conversation_id FROM worker_sessions WHERE scope=? AND thread_id=?",
                             (self.scope, thread_id)).fetchone()
        return row[0] if row else None

    def _file_scope(self, key):
        return "report-review" if key.startswith("report-review:") else self.scope

    def claim_file_delivery(self, key):
        with connection(self.database_url) as db:
            result = db.execute("INSERT INTO worker_file_deliveries VALUES (?,?,'sending',UTC_TIMESTAMP()) "
                                "ON DUPLICATE KEY UPDATE delivery_key=worker_file_deliveries.delivery_key",
                                (self._file_scope(key),key))
            status = db.execute("SELECT status FROM worker_file_deliveries WHERE scope=? AND delivery_key=?",
                                (self._file_scope(key),key)).fetchone()[0]
            return result.rowcount == 1, status

    def release_file_delivery(self, key):
        with connection(self.database_url) as db:
            db.execute("DELETE FROM worker_file_deliveries WHERE scope=? AND delivery_key=? AND status='sending'",
                       (self._file_scope(key),key))

    def accept_file_delivery(self, key):
        with connection(self.database_url) as db:
            db.execute("UPDATE worker_file_deliveries SET status='accepted',updated_at=UTC_TIMESTAMP() "
                       "WHERE scope=? AND delivery_key=?", (self._file_scope(key),key))

    def active_codex_session(self, *, conversation_id, ttl_seconds, now=None):
        timestamp = int(time.time()) if now is None else now
        with connection(self.database_url) as db:
            row = db.execute("SELECT thread_id,last_activity,tool_contract_hash,instructions_hash,guidance_manifest "
                             "FROM worker_sessions WHERE scope=? AND conversation_id=?",
                             (self.scope,conversation_id)).fetchone()
            if row is None:
                return None
            if ttl_seconds > 0 and row[1] < timestamp - ttl_seconds:
                db.execute("DELETE FROM worker_sessions WHERE scope=? AND conversation_id=? AND last_activity=?",
                           (self.scope,conversation_id,row[1]))
                return None
            return CodexSession(conversation_id,*row)

    def save_codex_session(self, *, conversation_id, thread_id, tool_contract_hash=None,
                          instructions_hash=None, now=None):
        timestamp = int(time.time()) if now is None else now
        with connection(self.database_url) as db:
            db.execute("INSERT INTO worker_sessions VALUES (?,?,?,?,?,?,NULL) ON DUPLICATE KEY UPDATE "
                       "thread_id=VALUES(thread_id),last_activity=VALUES(last_activity),"
                       "tool_contract_hash=VALUES(tool_contract_hash),instructions_hash=VALUES(instructions_hash),"
                       "guidance_manifest=NULL",
                       (self.scope,conversation_id,thread_id,timestamp,tool_contract_hash,instructions_hash))
        return CodexSession(conversation_id,thread_id,timestamp,tool_contract_hash,instructions_hash)

    def acknowledge_guidance(self, *, conversation_id, thread_id, instructions_hash, manifest):
        with connection(self.database_url) as db:
            db.execute("UPDATE worker_sessions SET instructions_hash=?,guidance_manifest=? "
                       "WHERE scope=? AND conversation_id=? AND thread_id=?",
                       (instructions_hash,json.dumps(manifest,sort_keys=True),self.scope,conversation_id,thread_id))

    def touch_codex_session(self, *, conversation_id, now=None):
        with connection(self.database_url) as db:
            db.execute("UPDATE worker_sessions SET last_activity=? WHERE scope=? AND conversation_id=?",
                       (int(time.time()) if now is None else now,self.scope,conversation_id))

    def reset_codex_session(self, *, conversation_id):
        with connection(self.database_url) as db:
            db.execute("DELETE FROM worker_sessions WHERE scope=? AND conversation_id=?",(self.scope,conversation_id))

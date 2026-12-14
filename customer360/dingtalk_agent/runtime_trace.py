"""Observable runtime telemetry; persisted outside the model's scratchpad."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

LOGGER = logging.getLogger(__name__)
_SECRET_KEYS = {"authorization", "accesstoken", "refreshtoken", "idtoken",
                "apikey", "password", "clientsecret", "servicetoken",
                "downloadcode", "picturedownloadcode", "downloadurl"}


def sanitize(value: object, secrets: tuple[str, ...] = ()) -> object:
    """Do not persist credentials or raw reasoning blocks in admin telemetry."""
    if isinstance(value, dict):
        if value.get("type") == "reasoning":
            return {"type": "reasoning", "id": value.get("id"), "omitted": True}
        return {
            key: "[REDACTED]" if re.sub(r"[^a-z]", "", key.lower()) in _SECRET_KEYS
            else sanitize(item, secrets)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [sanitize(item, secrets) for item in value]
    if isinstance(value, str):
        if value.startswith("data:image/"):
            return "[IMAGE DATA OMITTED]"
        for secret in secrets:
            if secret:
                value = value.replace(secret, "[REDACTED]")
        return re.sub(r"(?i)Bearer\s+[A-Za-z0-9._~+/=-]+", "Bearer [REDACTED]", value)
    return value


class RuntimeTrace:
    """One local outbox, idempotent single-event API upload, no output clipping.

    Capture is synchronous so completion cannot race ahead of queued events.
    Only upload runs in a thread; SQLite is owned by the event loop.
    """

    def __init__(self, path: Path, client: object) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.spool = None
        if os.environ.get("CUSTOMER360_WORKER_DATABASE_URL"):
            from .trace_spool import TraceSpool
            self.spool = TraceSpool(path.with_suffix(".spool"))
            if path.exists() and not (self.spool.root / "sqlite-import-complete").exists():
                raise RuntimeError("Migrate the pending SQLite trace spool offline before starting this worker")
            self.connection = None
        else:
            self.connection = sqlite3.connect(path)
            os.chmod(path, 0o600)
            self.connection.execute("PRAGMA journal_mode=WAL")
            self.connection.execute("""CREATE TABLE IF NOT EXISTS trace_outbox (
            sequence_no INTEGER PRIMARY KEY AUTOINCREMENT,
            audit_turn_id TEXT NOT NULL, event TEXT NOT NULL)""")
            self.connection.commit()
        self.client = client
        self.task: asyncio.Task | None = None
        self.secrets = tuple(v for k, v in os.environ.items()
                             if len(v) >= 8 and any(s in k.upper() for s in
                                                    ("TOKEN", "SECRET", "PASSWORD", "API_KEY")))

    def start(self) -> None:
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._upload_loop())

    def record(self, audit_turn_id: str, kind: str, payload: dict) -> None:
        event = {"event_id": uuid.uuid4().hex, "kind": kind,
                 "occurred_at": datetime.now(timezone.utc).isoformat(),
                 "payload": sanitize(payload, self.secrets)}
        try:
            if self.spool is not None:
                self.spool.append(audit_turn_id, json.dumps(event, ensure_ascii=False))
                return
            self.connection.execute("INSERT INTO trace_outbox(audit_turn_id,event) VALUES (?,?)",
                                    (audit_turn_id, json.dumps(event, ensure_ascii=False)))
            self.connection.commit()
        except (sqlite3.Error, OSError, TypeError, ValueError):
            LOGGER.exception("Runtime trace capture failed; this trace may be incomplete")

    async def upload_once(self) -> bool:
        rows = self.spool.rows(limit=1) if self.spool is not None else self.connection.execute(
            "SELECT sequence_no,audit_turn_id,event FROM trace_outbox ORDER BY sequence_no LIMIT 1"
        ).fetchall()
        if not rows:
            return False
        audit_id = rows[0][1]
        batch, ids, size = [], [], 0
        for sequence, row_audit, serialized in rows:
            # A single large event is never clipped. Batching is transport only.
            if row_audit != audit_id or (batch and size + len(serialized) > 1_000_000):
                break
            event = json.loads(serialized)
            event["sequence_no"] = sequence
            batch.append(event)
            ids.append((sequence,))
            size += len(serialized)
        await asyncio.to_thread(self.client.append_runtime_events, audit_id, {"events": batch})
        if self.spool is not None:
            self.spool.acknowledge([item[0] for item in ids])
        else:
            self.connection.executemany("DELETE FROM trace_outbox WHERE sequence_no=?", ids)
            self.connection.commit()
        return True

    async def _upload_loop(self) -> None:
        delay = 1
        while True:
            try:
                uploaded = await self.upload_once()
                delay = 1
                if not uploaded:
                    await asyncio.sleep(0.5)
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.warning("Runtime trace upload pending; retained in local outbox")
                await asyncio.sleep(delay)
                delay = min(delay * 2, 15)

    async def close(self) -> None:
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        # Unacknowledged events remain on the persistent state volume for restart.
        if self.connection is not None:
            self.connection.close()

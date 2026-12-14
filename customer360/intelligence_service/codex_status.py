"""Latest bounded runtime telemetry; never store credentials or raw RPC errors."""
from datetime import datetime, timezone
import json
from typing import Literal

from fastapi import Depends
from pydantic import BaseModel, Field


class LimitWindow(BaseModel):
    used_percent: float = Field(ge=0, allow_inf_nan=False)
    duration_minutes: int | None = Field(default=None, gt=0)
    resets_at: int | None = Field(default=None, ge=0)


class LimitBucket(BaseModel):
    name: str = Field(max_length=128)
    primary: LimitWindow | None = None
    secondary: LimitWindow | None = None


class CodexStatus(BaseModel):
    connection: Literal['connected', 'unavailable']
    authentication: Literal['signed_in', 'signed_out', 'unknown']
    limits_status: Literal['available', 'unavailable']
    model: str | None = Field(default=None, max_length=128)
    plan: str | None = Field(default=None, max_length=64)
    active_turns: int = Field(default=0, ge=0)
    limits: list[LimitBucket] = Field(default_factory=list, max_length=32)


def read_status(store):
    with store.connection() as c:
        rows = c.execute('SELECT worker_id,updated_at,payload FROM codex_runtime_status ORDER BY worker_id').fetchall()
    now = datetime.now(timezone.utc)
    workers = []
    for row in rows:
        updated_at = row['updated_at'].replace(tzinfo=timezone.utc)
        payload = row['payload']
        if isinstance(payload, str):
            payload = json.loads(payload)
        workers.append({
            'worker_id': row['worker_id'],
            'updated_at': updated_at,
            'stale': (now - updated_at).total_seconds() > 90,
            **CodexStatus.model_validate(payload).model_dump(),
        })
    return {'workers': workers}


def register_worker(app, store, authenticate):
    @app.put('/internal/v1/codex-status/{worker_id}', dependencies=[Depends(authenticate)])
    def report(worker_id: str, value: CodexStatus):
        from fastapi import HTTPException
        if worker_id != 'bot':
            raise HTTPException(400, 'Unknown runtime.')
        with store.connection() as c:
            c.execute('INSERT INTO codex_runtime_status (worker_id,payload) VALUES (%s,%s) '
                      'ON DUPLICATE KEY UPDATE updated_at=now(6),payload=VALUES(payload)',
                      (worker_id, value.model_dump_json()))
        return {'status': 'ok'}

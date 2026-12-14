from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
from uuid import uuid4

from pydantic import AwareDatetime, Field, model_validator

from .models import StrictModel
from .transcripts import transcript_text


class Subject(StrictModel):
    record_id: str = Field(pattern=r"^[0-9]{5,20}$")
    display_name: str | None = None
    primary_owner: str | None = None
    primary_owner_team: str | None = None
    secondary_owner: str | None = None
    secondary_owner_team: str | None = None
    data_payload: dict = Field(default_factory=dict)


class Call(StrictModel):
    record_id: str = Field(pattern=r"^[0-9]{5,20}$")
    call_id: str = Field(min_length=1, max_length=255)
    occurred_at: AwareDatetime
    duration_seconds: int = Field(ge=0)
    team_name: str | None = None
    agent_name: str | None = None
    transcript: dict | None = None
    text: str | None = None


class Event(StrictModel):
    record_id: str = Field(pattern=r"^[0-9]{5,20}$")
    event_id: str = Field(min_length=1, max_length=255)
    event_type: str = Field(min_length=1, max_length=100)
    occurred_at: AwareDatetime
    payload: dict = Field(default_factory=dict)


class Publication(StrictModel):
    records: list[Subject] = Field(default_factory=list)
    calls: list[Call] = Field(default_factory=list)
    events: list[Event] = Field(default_factory=list)
    metadata: dict = Field(default_factory=dict)

    @model_validator(mode="after")
    def identities(self):
        if not (self.records or self.calls or self.events):
            raise ValueError("Empty publication")
        for rows,key in ((self.records,"record_id"),(self.calls,"call_id"),(self.events,"event_id")):
            if len({getattr(row,key) for row in rows}) != len(rows):
                raise ValueError("Repeated "+key)
        return self


def dumps(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",",":"))


def utc(value):
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def publish(store, path:Path):
    incoming = Publication.model_validate_json(path.read_bytes())
    fingerprint = sha256(dumps(incoming.model_dump(mode="json")).encode()).hexdigest()
    batch=uuid4().hex
    counts = {"customers":len(incoming.records),"calls":len(incoming.calls),"events":len(incoming.events)}
    with store.connection() as db:
        existing = db.execute("SELECT ingestion_id FROM ingestion_runs WHERE source_kind='customer360_workspace' AND source_hash=%s AND status='succeeded' FOR UPDATE",(fingerprint,)).fetchone()
        if existing:
            return existing["ingestion_id"]
        db.execute("INSERT INTO ingestion_runs (ingestion_id,source_kind,source_identity,source_hash,status) VALUES (%s,'customer360_workspace',%s,%s,'running')",(batch,batch,fingerprint))
        for row in incoming.records:
            payload=dumps({"attributes":row.data_payload,"publication":incoming.metadata})
            db.execute("""INSERT INTO customers (record_id,display_name,primary_owner,primary_owner_team,secondary_owner,secondary_owner_team,data_payload)
                VALUES (%s,%s,%s,%s,%s,%s,%s) AS incoming ON DUPLICATE KEY UPDATE
                display_name=incoming.display_name,primary_owner=incoming.primary_owner,primary_owner_team=incoming.primary_owner_team,
                secondary_owner=incoming.secondary_owner,secondary_owner_team=incoming.secondary_owner_team,
                data_payload=incoming.data_payload,updated_at=UTC_TIMESTAMP(6)""",
                (row.record_id,row.display_name,row.primary_owner,row.primary_owner_team,row.secondary_owner,row.secondary_owner_team,payload))
        modified_at=datetime.now(timezone.utc)
        changed=False
        for row in incoming.calls:
            current=db.execute("SELECT record_id,transcript_version_id FROM calls WHERE call_id=%s FOR UPDATE",(row.call_id,)).fetchone()
            if current and current["record_id"]!=row.record_id:
                raise ValueError("Call owner mismatch")
            db.execute("""INSERT INTO calls (call_id,record_id,occurred_at,duration_seconds,team_name,agent_name)
                VALUES (%s,%s,%s,%s,%s,%s) AS incoming ON DUPLICATE KEY UPDATE
                occurred_at=incoming.occurred_at,duration_seconds=incoming.duration_seconds,team_name=incoming.team_name,
                agent_name=incoming.agent_name,updated_at=UTC_TIMESTAMP(6)""",
                (row.call_id,row.record_id,utc(row.occurred_at),row.duration_seconds,row.team_name,row.agent_name))
            if row.transcript is not None or row.text is not None:
                text=row.text or transcript_text(row.transcript or {})
                version=sha256(dumps([text,row.transcript]).encode()).hexdigest()
                db.execute("""INSERT INTO call_transcripts (call_id,transcript_version_id,transcript_text,transcript_payload)
                    VALUES (%s,%s,%s,%s) ON DUPLICATE KEY UPDATE updated_at=updated_at""",(row.call_id,version,text,dumps(row.transcript or {})))
                db.execute("UPDATE calls SET transcript_version_id=%s WHERE call_id=%s",(version,row.call_id))
                if not current or current['transcript_version_id'] != version:
                    db.execute("UPDATE calls SET transcript_updated_at=%s WHERE call_id=%s",(utc(modified_at),row.call_id))
                    changed=True
        for row in incoming.events:
            prior=db.execute("SELECT record_id FROM customer_events WHERE event_id=%s FOR UPDATE",(row.event_id,)).fetchone()
            if prior and prior["record_id"]!=row.record_id:
                raise ValueError("Event owner mismatch")
            db.execute("""INSERT INTO customer_events (record_id,event_id,event_type,occurred_at,occurred_sort_at,occurred_value,occurred_precision,payload)
                VALUES (%s,%s,%s,%s,%s,%s,'timestamp',%s) AS incoming ON DUPLICATE KEY UPDATE
                occurred_at=incoming.occurred_at,occurred_sort_at=incoming.occurred_sort_at,occurred_value=incoming.occurred_value,
                event_type=incoming.event_type,payload=incoming.payload,updated_at=UTC_TIMESTAMP(6)""",
                (row.record_id,row.event_id,row.event_type,utc(row.occurred_at),utc(row.occurred_at),row.occurred_at.isoformat(),dumps(row.payload)))
        if changed:
            counts['data_changes']={'call_transcripts': modified_at.isoformat()}
        else:
            last=db.execute("SELECT MAX(transcript_updated_at) latest FROM calls").fetchone()["latest"]
            if last:
                counts['data_changes']={'call_transcripts':last.replace(tzinfo=timezone.utc).isoformat()}
        db.execute("UPDATE ingestion_runs SET status='succeeded',completed_at=UTC_TIMESTAMP(6),counters=%s WHERE ingestion_id=%s",(dumps(counts),batch))
    return batch

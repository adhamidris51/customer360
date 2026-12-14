"""Durable, recipient-scoped progress cards independent of analysis execution."""

from .automation_reporting import task_record
import json
import secrets
from dataclasses import replace

from pydantic import Field

from .automation_activity import AutomationActivity
from .models import StrictModel
from .automation_overview import run_overview


class ProgressReceipt(StrictModel):
    claim_token: str = Field(min_length=1, max_length=64)
    delivered: bool
    updated: bool
    state: str | None = Field(default=None, max_length=80)
    error: str | None = Field(default=None, max_length=2000)
    unchanged: bool = False
    content_hash: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class AutomationProgress:
    def __init__(self, service):
        self.service = service
        self.db = service.db

    def claim(self):
        with self.db.connection() as c:
            row = c.execute(
                """SELECT p.*,CONCAT(r.status,':',r.paused,':',a.revision) current_state
                FROM automation_progress p JOIN automation_runs r ON r.run_id=p.run_id
                JOIN automations a ON a.automation_id=r.automation_id
                LEFT JOIN bot_usage_turns origin ON origin.audit_turn_id=
                    JSON_UNQUOTE(JSON_EXTRACT(r.definition,'$.origin.audit_turn_id'))
                WHERE p.status<>'uncertain'
                AND (JSON_EXTRACT(r.definition,'$.selection') IS NULL
                     OR CAST(JSON_TYPE(JSON_EXTRACT(r.definition,'$.selection')) AS BINARY)='NULL')
                AND (p.status<>'pending' OR origin.audit_turn_id IS NULL
                     OR origin.status NOT IN ('accepted','running')) AND (p.lease_until IS NULL OR p.lease_until<=now())
                AND (p.last_checked IS NULL OR p.last_state<>CONCAT(r.status,':',r.paused,':',a.revision)
                  OR (r.status IN ('pending','running') AND p.last_checked<=now()-INTERVAL 60 SECOND))
                ORDER BY COALESCE(p.last_update,'1970-01-01'),r.created_at LIMIT 1 FOR UPDATE SKIP LOCKED""",
            ).fetchone()
            if not row:
                return None
            token = secrets.token_hex(24)
            c.execute(
                """UPDATE automation_progress SET claim_token=%s,lease_until=now()+INTERVAL 60 SECOND,
                status=CASE WHEN status='pending' THEN 'uncertain' ELSE status END WHERE run_id=%s AND out_track_id=%s""",
                (token, row["run_id"], row["out_track_id"]),
            )
        try:
            run = AutomationActivity(self.service).run(row["run_id"])
            access = self.service.execution_access(run["owner_id"], run["definition"], run["corp_id"])
            origin = run["definition"].get("origin") or {"kind": "employee", "id": run["owner_id"]}
            target = json.loads(row["destination"]) if row.get("destination") else origin
            destination = self.service.destination(run["corp_id"], target)
            access = replace(access, restrictions=(*access.restrictions, self.service.grant(destination["principal_id"])))
            overview = run_overview(self.service, run, access)
            # The tracker is private to the run owner. Population is a measured
            # task count, never inferred from findings or parsed from commentary.
            with self.db.connection() as c:
                task = task_record(c, run["run_id"])
            overview["population"] = ((task or {}).get("result") or {}).get("population")
            # Agent-authored run-wide counters are private to the owner; they
            # cannot be filtered to another recipient's customer scope.
            if target == {"kind": "employee", "id": run["owner_id"]}:
                overview["progress_counters"] = ((task or {}).get("result") or {}).get("progress_counters")
            return {
                **row, **overview, "claim_token": token,
                "create": row["status"] == "pending", "paused": bool(run["paused"]),
                "conversation_type": "2" if target["kind"] == "group" else "1",
                "conversation_id": destination.get("conversation_id", ""),
                "sender_staff_id": destination.get("staff_id", ""),
            }
        except (PermissionError, KeyError):
            # Revocation blocks notifications as well as data retrieval.
            self.finish(row["run_id"], ProgressReceipt(
                claim_token=token, delivered=row["status"] == "ready", updated=False,
                error="Progress destination or run access is no longer available.",
            ))
            return None

    def finish(self, run_id, value):
        with self.db.connection() as c:
            row = c.execute("SELECT out_track_id FROM automation_progress WHERE run_id=%s AND claim_token=%s FOR UPDATE", (run_id, value.claim_token)).fetchone()
            if not row:
                raise PermissionError("Progress claim changed.")
            c.execute(
                """UPDATE automation_progress p
                SET p.status=%s,p.last_update=CASE WHEN %s THEN now() ELSE p.last_update END,
                p.last_checked=CASE WHEN %s THEN now() ELSE p.last_checked END,
                p.last_state=CASE WHEN %s THEN %s ELSE p.last_state END,
                p.content_hash=CASE WHEN %s THEN %s ELSE p.content_hash END,
                p.error=%s,p.claim_token=NULL,p.lease_until=CASE WHEN %s THEN NULL ELSE now()+INTERVAL 60 SECOND END
                WHERE p.run_id=%s AND p.out_track_id=%s""",
                ("ready" if value.delivered else "uncertain", value.updated, value.updated or value.unchanged,
                 value.updated or value.unchanged, value.state, value.updated, value.content_hash,
                 value.error, value.updated or value.unchanged, run_id, row["out_track_id"]),
            )

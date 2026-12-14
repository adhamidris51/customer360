"""Authorized, paged queue inspection; no customer results are loaded for polling."""

from dataclasses import replace
import json
import hashlib
from datetime import datetime, timezone

from .query import _customer_scope


def evidence_snapshot(c, record_id):
    customer = c.execute("SELECT updated_at FROM customers WHERE record_id=%s", (record_id,)).fetchone()
    calls = c.execute(
        "SELECT call_id,transcript_version_id,analysis_version_id,updated_at FROM calls WHERE record_id=%s ORDER BY call_id",
        (record_id,),
    ).fetchall()
    events = c.execute(
        "SELECT COUNT(*) count,MAX(updated_at) updated_at FROM customer_events WHERE record_id=%s", (record_id,),
    ).fetchone()
    snapshot = json.loads(json.dumps({"customer": customer, "calls": calls, "events": events}, default=str))
    snapshot["fingerprint"] = hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
    snapshot["captured_at"] = datetime.now(timezone.utc).isoformat()
    return snapshot


class AutomationActivity:
    def __init__(self, service):
        self.service = service
        self.db = service.db

    def run(self, run_id):
        with self.db.connection() as c:
            run = c.execute(
                """SELECT r.*,a.owner_id,a.corp_id,a.name FROM automation_runs r
                JOIN automations a ON a.automation_id=r.automation_id WHERE r.run_id=%s""",
                (run_id,),
            ).fetchone()
        if not run:
            raise KeyError("Run not found.")
        return run

    def scope(self, actor, run):
        self.service.get(actor, run["automation_id"])
        grant = replace(
            self.service.grant(actor),
            restrictions=(self.service.execution_access(run["owner_id"], run["definition"], run["corp_id"]),),
        )
        return _customer_scope(grant, alias="c")

    def overview(self, actor, run_id):
        from .automation_overview import run_overview
        run = self.run(run_id)
        self.service.get(actor, run["automation_id"])
        access = replace(self.service.grant(actor), restrictions=(
            self.service.execution_access(run["owner_id"], run["definition"], run["corp_id"]),
        ))
        return run_overview(self.service, run, access)

    def queue(self, actor, run_id, after="", phase="", status=""):
        run = self.run(run_id)
        scope, values = self.scope(actor, run)
        clause = f"j.run_id=%s AND (j.record_id IS NULL OR ({scope}))"
        params = [run_id, *values]
        for field, value in [("phase", phase), ("status", status)]:
            if value:
                clause += f" AND j.{field}=%s"
                params.append(value)
        with self.db.connection() as c:
            counts = c.execute(
                f"""SELECT j.phase,j.status,COUNT(*) count FROM automation_jobs j
                LEFT JOIN customers c ON c.record_id=j.record_id WHERE {clause}
                GROUP BY j.phase,j.status""", tuple(params),
            ).fetchall()
            rows = c.execute(
                f"""SELECT j.job_id,j.phase,j.status,j.record_id,j.item_key,j.attempt,
                j.worker_id,j.started_at,j.completed_at,j.heartbeat_at,j.error,
                (SELECT COUNT(*) FROM automation_jobs prior WHERE prior.record_id=j.record_id
                 AND prior.phase='analyze' AND prior.status='completed' AND prior.job_id<>j.job_id) available_prior_count,
                JSON_EXTRACT(j.payload,'$.available_prior_ids') available_at_start,
                JSON_EXTRACT(j.result,'$.reuse_provenance.used_prior_ids') used_prior_ids
                FROM automation_jobs j LEFT JOIN customers c ON c.record_id=j.record_id
                WHERE {clause} AND j.job_id>%s ORDER BY j.job_id LIMIT 101""",
                (*params, after),
            ).fetchall(json_columns=("available_at_start", "used_prior_ids"))
            progress = c.execute(
                "SELECT status,error,last_update FROM automation_progress WHERE run_id=%s AND destination IS NULL", (run_id,),
            ).fetchone()
            progress_cards = c.execute(
                "SELECT status,error,last_update,destination FROM automation_progress WHERE run_id=%s ORDER BY out_track_id",
                (run_id,),
            ).fetchall(json_columns=("destination",))
            selection = c.execute("SELECT payload FROM automation_jobs WHERE run_id=%s AND phase IN ('select','preview') LIMIT 1",
                                  (run_id,)).fetchone()
        return {
            "run_id": run_id, "automation_id": run["automation_id"], "name": run["name"],
            "status": run["status"], "paused": bool(run["paused"]),
            "timezone": run["definition"]["timezone"],
            "as_of": run["through_at"], "counts": counts, "jobs": rows[:100],
            "next_cursor": rows[99]["job_id"] if len(rows) > 100 else None,
            "progress_card": progress,
            "progress_cards": progress_cards,
            "selection_window": selection["payload"].get("selection_window") if selection else None,
            "lookup_complete": bool(selection and selection["payload"].get("lookup_complete")),
        }

    def result(self, actor, run_id, job_id):
        run = self.run(run_id)
        scope, values = self.scope(actor, run)
        with self.db.connection() as c:
            row = c.execute(
                f"""SELECT j.result,j.record_id,j.payload FROM automation_jobs j
                JOIN customers c ON c.record_id=j.record_id
                WHERE j.run_id=%s AND j.job_id=%s AND j.phase='analyze'
                AND j.status='completed' AND {scope}""", (run_id, job_id, *values),
            ).fetchone()
        if not row:
            raise KeyError("Completed case not available in your current access.")
        return row

    def case_details(self, actor, run_id, job_id, after=""):
        run = self.run(run_id)
        scope, values = self.scope(actor, run)
        with self.db.connection() as c:
            row = c.execute(
                f"""SELECT j.job_id,j.record_id,j.phase,j.status,j.payload,
                JSON_EXTRACT(j.result,'$.analysis.analysis_context') analysis_context,
                JSON_EXTRACT(j.result,'$.reuse_provenance') reuse_provenance
                FROM automation_jobs j JOIN customers c ON c.record_id=j.record_id
                WHERE j.run_id=%s AND j.job_id=%s AND j.phase IN ('analyze','cohort') AND {scope}""",
                (run_id, job_id, *values),
            ).fetchone()
            if not row:
                raise KeyError("Case not available in your current access.")
            for field in ("analysis_context", "reuse_provenance"):
                if isinstance(row[field], str):
                    row[field] = json.loads(row[field])
            current = evidence_snapshot(c, row["record_id"])
            previous = c.execute(
                """SELECT j.job_id,j.run_id,j.completed_at,a.name,
                JSON_EXTRACT(r.definition,'$.instructions') instructions,
                JSON_EXTRACT(r.definition,'$.revision') revision,
                JSON_EXTRACT(j.payload,'$.evidence_snapshot.fingerprint') source_fingerprint,
                JSON_EXTRACT(j.result,'$.analysis.analysis_context') analysis_context
                FROM automation_jobs j JOIN automation_runs r ON r.run_id=j.run_id
                JOIN automations a ON a.automation_id=r.automation_id
                WHERE j.record_id=%s AND j.phase='analyze' AND j.status='completed'
                AND j.job_id<>%s AND j.job_id>%s ORDER BY j.job_id LIMIT 101""",
                (row["record_id"], job_id, after),
            ).fetchall(json_columns=("instructions", "revision", "source_fingerprint", "analysis_context"))
            for item in previous:
                fingerprint = item.pop("source_fingerprint")
                item["source_comparison"] = (
                    "unknown" if not fingerprint else "unchanged" if fingerprint == current["fingerprint"] else "changed"
                )
        return {
            **row, "current_call_count": len(current["calls"]), "previous": previous[:100],
            "next_cursor": previous[99]["job_id"] if len(previous) > 100 else None,
        }

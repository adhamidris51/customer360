"""Chat distribution of saved task findings through the existing delivery queue."""
from .automation_reporting import task_record
import hashlib
import json

from .automation_reporting import destination_key, saved_packages, queue_delivery, scoped_recipient

from .database import _audit
from .automation_store import report_revision
from .query import _customer_scope


def distribute(service, actor, run_id, destinations, *, send=False, expected_revision=None):
    if len({(d.kind, d.id) for d in destinations}) != len(destinations):
        raise ValueError("Duplicate report destination.")
    with service.db.connection() as c:
        # Serialize against report edits/approval and concurrent distribution requests.
        c.execute("SELECT run_id FROM automation_runs WHERE run_id=%s FOR UPDATE", (run_id,))
        run = service._task_run_for_review(c, run_id)
        service._require_task_result_access(c, run, actor)
        task = task_record(c, run_id)
        record = ((task or {}).get("result") or {}).get("run_state") or {}
        if run["status"] not in {"report_ready", "completed"} or not record.get("outputs_saved"):
            raise ValueError("Only a completed, accepted report can be distributed; do not restart analysis.")
        revision = report_revision(record)
        if send and revision != expected_revision:
            raise ValueError("Inspect the current distribution preview and use its report_revision before sending.")
        owner = service.execution_access(run["owner_id"], run["definition"], run["corp_id"])
        recipients = []
        # Resolve and validate every recipient before queuing any delivery.
        for destination in destinations:
            dest = destination.model_dump()
            target = service.destination(run["corp_id"], dest)
            access = service.grant(target["principal_id"])
            clause, params = _customer_scope(owner, alias="c")
            counts = c.execute(
                "SELECT COUNT(*) findings,COUNT(DISTINCT f.record_id) customers "
                "FROM automation_findings f JOIN customers c ON c.record_id=f.record_id "
                f"WHERE f.run_id=%s AND {clause}", (run_id, *params),
            ).fetchone()
            recipients.append({"destination": dest, "display_name": target["display_name"],
                               "role": access.role, "scope": {
                                   "all_customers": access.all_access,
                                   "agents": list(access.agent_names), "teams": list(access.team_names)},
                               **counts})
        missing = []
        packages = saved_packages(c, run_id)
        for recipient in recipients:
            dest = recipient["destination"]
            key = "task:" + destination_key(dest)
            job = c.execute("SELECT job_id,status,error FROM automation_jobs WHERE run_id=%s "
                            "AND phase='deliver' AND item_key=%s", (run_id, key)).fetchone()
            recipient["delivery"] = dict(job) if job else {"status": "not_queued"}
            package = packages.get(destination_key(dest))
            if not job and package and package.get("skip_reason"):
                recipient["delivery"] = {"status": "skipped", "reason": package["skip_reason"]}
                continue
            if not job and (
                not package or package["findings_revision"] != scoped_recipient(service, c, run, dest)["findings_revision"]
            ):
                missing.append(dest)
        consolidation = None
        if send:
            if missing:
                # One leased follow-up resumes the original run session for the whole batch.
                # No delivery job may invoke a model, and no analysis is restarted.
                requested = sorted([r["destination"] for r in recipients if r["delivery"]["status"] == "not_queued"], key=destination_key)
                key = "consolidate:" + hashlib.sha256(json.dumps(requested, sort_keys=True).encode()).hexdigest()
                service._job(c, run_id, "consolidate", key,
                             {"destinations": requested, "approved_by": actor, "source_report_revision": revision})
                consolidation = dict(c.execute("SELECT job_id,status,error FROM automation_jobs WHERE run_id=%s AND phase='consolidate' AND item_key=%s",
                                               (run_id, key)).fetchone())
                for recipient in recipients:
                    if recipient["delivery"]["status"] == "not_queued":
                        recipient["delivery"] = {"status": "preparing_reports", "consolidation": consolidation}
            else:
                for recipient in recipients:
                    if recipient["delivery"]["status"] == "skipped":
                        continue
                    queue_delivery(service, c, run, recipient["destination"])
                    recipient["delivery"] = dict(c.execute("SELECT job_id,status,error FROM automation_jobs WHERE run_id=%s AND phase='deliver' AND item_key=%s",
                        (run_id, "task:" + destination_key(recipient["destination"]))).fetchone())
            if run["status"] == "completed" and (consolidation or any(r["delivery"]["status"] == "pending" for r in recipients)):
                c.execute("UPDATE automation_runs SET status='report_ready' WHERE run_id=%s", (run_id,))
        if send:
            _audit(c, actor_principal_id=actor, target_principal_id=run["owner_id"],
                   event_type="automation_report_distributed",
                   details={"run_id": run_id, "report_revision": revision,
                            "destinations": [r["destination"] for r in recipients]})
        return {"run_id": run_id, "report_revision": revision, "paused": bool(run["paused"]),
                "recipients": recipients, "send_requested": send, "consolidation": consolidation,
                "detail": "Existing packages are sent with their saved receipts. Missing recipient packages are prepared together "
                          "in one follow-up to the original run session, reusing saved analysis. "
                          "Counts are findings/customers, not call counts. No schedule, analysis or window changes. "
                          "Preparing or pending is not delivered; paused runs wait until resumed."}

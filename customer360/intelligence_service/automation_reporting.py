"""Recipient packages authored during consolidation in the original run session."""
import hashlib
import json
import os
from pathlib import Path
from customer360.dingtalk_agent.runtime_workspace import resolve_run_directory

from .query import _customer_scope


def destination_key(destination):
    return destination["kind"] + ":" + destination["id"]


def mention_targets(service, job, mentions):
    if not mentions or not (mentions.get("all") or mentions.get("employee_ids")):
        return {}
    service.grant(job["owner_id"]).require("automations.schedule")
    if mentions.get("all"):
        return {"@ALL": "@ALL"}
    targets = {}
    with service.db.connection() as c:
        for principal in mentions["employee_ids"]:
            target = c.execute("SELECT staff_id,display_name FROM dingtalk_identities "
                               "WHERE corp_id=%s AND principal_id=%s", (job["corp_id"], principal)).fetchone()
            if not target or not target["staff_id"] or target["staff_id"] == "@ALL":
                raise ValueError("Mention requires a verified employee identity in this organization.")
            targets[target["staff_id"]] = target["display_name"] or target["staff_id"]
    return targets


def task_record(c, run_id, *, lock=False):
    # Sort only the identity: accumulated report JSON can exceed MySQL's sort buffer.
    identity = c.execute("SELECT job_id FROM automation_jobs WHERE run_id=%s AND phase='task' "
                         "ORDER BY created_at DESC LIMIT 1" + (" FOR UPDATE" if lock else ""),
                         (run_id,)).fetchone()
    if identity is None:
        return None
    return c.execute("SELECT job_id,result,error FROM automation_jobs WHERE job_id=%s"
                     + (" FOR UPDATE" if lock else ""), (identity["job_id"],)).fetchone()


def saved_packages(c, run_id):
    task = task_record(c, run_id)
    return (((task or {}).get("result") or {}).get("run_state") or {}).get("recipient_reports", {})


def scoped_recipient(service, c, job, destination, *, record_ids=None):
    target = service.destination(job["corp_id"], destination)
    owner = service.execution_access(job["owner_id"], job["definition"], job["corp_id"])
    access = service.grant(target["principal_id"])
    # The agent selects report contents for approved recipients; retrieval stays
    # owner-scoped, independently of the recipient's current allocation.
    clause, params = _customer_scope(owner, alias="c")
    rows = c.execute("SELECT f.finding_id,f.record_id FROM automation_findings f "
                     "JOIN customers c ON c.record_id=f.record_id WHERE f.run_id=%s AND "
                     + clause + " ORDER BY f.finding_id", (job["run_id"], *params)).fetchall()
    if record_ids is not None:
        selected = set(record_ids)
        if not selected.issubset({r["record_id"] for r in rows}):
            raise ValueError("Select only authorized customer IDs with current saved findings for this run.")
        rows = [r for r in rows if r["record_id"] in selected]
    if record_ids is not None:
        from .routing import require_delivery_responsibility
        require_delivery_responsibility(c, job["automation_id"], record_ids)
    return {"destination": destination, "target": target,
            "scope": {"all_customers": access.all_access, "agents": list(access.agent_names),
                      "teams": list(access.team_names)},
            "record_ids": sorted({r["record_id"] for r in rows}), "findings_count": len(rows),
            "findings_revision": hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()}


def requested_destinations(job):
    if job["phase"] == "consolidate":
        return job["payload"]["destinations"]
    return job["definition"]["destinations"]


def report_file_errors(job, package):
    """Check registered bytes, never adopt a changed file on the agent's behalf."""
    from .automation_routes import read_workspace_file_checked
    root = resolve_run_directory(Path(os.environ.get("CUSTOMER360_AUTOMATION_FILES_ROOT",
                               "/var/lib/customer360-agent/runtime/automations")), job["run_id"])
    errors = []
    for file in package["files"]:
        try:
            read_workspace_file_checked(root, file)
        except (ValueError, OSError) as error:
            errors.append(f"{file['path']}: {error}")
    return errors


def report_recipients(service, c, job):
    packages = saved_packages(c, job["run_id"])
    recipients = []
    for destination in requested_destinations(job):
        scope = scoped_recipient(service, c, job, destination)
        package = packages.get(destination_key(destination))
        scope["saved_report"] = package
        errors = report_file_errors(job, package) if package else []
        scope_error = None
        current = False
        if package:
            try:
                selected = scoped_recipient(service, c, job, destination,
                                            record_ids=package["record_ids"])
                current = package["findings_revision"] == selected["findings_revision"]
            except ValueError as error:
                scope_error = str(error)
        early = ready_deliveries(c, job["run_id"], destination)
        if package and not package["files"] and set(package["record_ids"]) & ready_members(early):
            current = False
            scope_error = "Final card repeats an earlier card batch; save only remaining card content."
        scope["report_file_errors"] = errors
        scope["report_scope_error"] = scope_error
        scope["report_current"] = bool(current and not errors)
        scope["ready_deliveries"] = early
        recipients.append(scope)
    return {"recipients": recipients, "workspace_id": job["run_id"]}


def save_recipient_report(service, c, job, package):
    from .detail_packages import require_enabled
    require_enabled(service, package.detail_panels)
    mentions = package.mentions.model_dump() if package.mentions else None
    mention_targets(service, job, mentions)
    destination = package.destination.model_dump()
    if destination not in requested_destinations(job):
        raise PermissionError("This recipient is not part of the approved reporting request.")
    scope = scoped_recipient(service, c, job, destination, record_ids=package.record_ids)
    early = ready_deliveries(c, job["run_id"], destination)
    if not package.skip_reason and not package.markdown.strip() and not package.files and not package.personal_bank:
        if package.record_ids or not early:
            raise ValueError("An empty final package requires an earlier card batch and no customer IDs.")
    if not package.files and set(package.record_ids) & ready_members(early):
        raise ValueError("These customers already have queued or sent cards. Send only remaining IDs; consolidated files may include all IDs.")
    from .automation_routes import read_workspace_file_checked
    from ..dingtalk_agent.dingtalk_files import validate_upload
    root = resolve_run_directory(Path(os.environ.get("CUSTOMER360_AUTOMATION_FILES_ROOT",
                               "/var/lib/customer360-agent/runtime/automations")), job["run_id"])
    report = {"markdown": package.markdown, "files": [f.model_dump() for f in package.files],
              "workspace_id": job["run_id"], "record_ids": scope["record_ids"],
              "findings_revision": scope["findings_revision"]}
    if package.personal_bank:
        from .card_bank_packages import require_bank_authoring
        require_bank_authoring(service, job['owner_id'], package.personal_bank, destination)
        report['personal_bank'] = package.personal_bank.model_dump(mode='json')
    if package.team_bank:
        from .card_bank_packages import require_bank_authoring
        require_bank_authoring(service, job['owner_id'], package.team_bank, destination)
        report['team_bank'] = package.team_bank.model_dump(mode='json')
    if package.detail_panels:
        report['detail_panels'] = [p.model_dump(mode='json') for p in package.detail_panels]
    if package.skip_reason:
        report["skip_reason"] = package.skip_reason
    if mentions and (mentions["all"] or mentions["employee_ids"]):
        report["mentions"] = mentions
    for file in report["files"]:
        name, content = read_workspace_file_checked(root, file)
        validate_upload(name.name, content)
    task = task_record(c, job["run_id"], lock=True)
    result = dict(task["result"] or {})
    record = dict(result.get("run_state") or {})
    packages = dict(record.get("recipient_reports") or {})
    key = destination_key(destination)
    if packages.get(key) == report:
        return {"report": report, "saved": True}
    if c.execute("SELECT 1 FROM automation_jobs WHERE run_id=%s AND phase='deliver' AND item_key=%s",
                 (job["run_id"], "task:" + key)).fetchone():
        raise ValueError("Delivery is already queued; its frozen package cannot be replaced.")
    packages[key] = report
    record["recipient_reports"] = packages
    result["run_state"] = record
    c.execute("UPDATE automation_jobs SET result=%s WHERE job_id=%s", (result, task["job_id"]))
    if task["job_id"] == job["job_id"]:
        job["result"] = result
    return {"report": report, "saved": True}


def ready_deliveries(c, run_id, destination):
    rows = c.execute("SELECT job_id,status,error,payload FROM automation_jobs WHERE run_id=%s "
                     "AND phase='deliver' AND item_key LIKE 'ready:%%' "
                     "AND CAST(JSON_UNQUOTE(JSON_EXTRACT(payload,'$.destination.kind')) AS BINARY)=CAST(%s AS BINARY) "
                     "AND CAST(JSON_UNQUOTE(JSON_EXTRACT(payload,'$.destination.id')) AS BINARY)=CAST(%s AS BINARY) ORDER BY created_at,job_id",
                     (run_id, destination['kind'], destination['id'])).fetchall()
    return [{"job_id": r["job_id"], "status": r["status"], "error": r["error"],
             "record_ids": r["payload"]["authored_report"]["record_ids"]}
            for r in rows if r["payload"]["destination"] == destination]


def ready_members(deliveries):
    # Pending, failed and ambiguous attempts remain reserved. Retry the same job,
    # never create a new card to bypass its receipts.
    return {sid for delivery in deliveries for sid in delivery["record_ids"]}


def send_ready(service, c, job, package):
    """Freeze an agent-authored card into the existing leased delivery queue."""
    if job["phase"] != "task" or job["definition"].get("preview_pending"):
        raise PermissionError("Only an executing task can send ready cards.")
    if job["definition"].get("delivery") != "automatic":
        raise PermissionError("Review-first runs cannot send early. Keep outputs private for approval.")
    destination = package.destination.model_dump()
    if destination not in requested_destinations(job):
        raise PermissionError("This recipient is not an approved run destination.")
    if package.skip_reason or package.files or (not package.markdown.strip() and not package.personal_bank) or not package.record_ids:
        raise ValueError("Ready delivery requires a nonempty card and saved customer IDs, without files.")
    report = package.model_dump(mode='json', exclude_none=True)
    if package.personal_bank:
        from .card_bank_packages import require_bank_authoring
        require_bank_authoring(service, job['owner_id'], package.personal_bank, destination)
    if package.team_bank:
        from .card_bank_packages import require_bank_authoring
        require_bank_authoring(service, job['owner_id'], package.team_bank, destination)
    from .detail_packages import require_enabled
    require_enabled(service, report.get('detail_panels'))
    if not report.get('detail_panels'):
        report.pop('detail_panels', None)
    if report.get("mentions") and not (report["mentions"]["all"] or report["mentions"]["employee_ids"]):
        report.pop("mentions")
    mention_targets(service, job, report.get("mentions"))
    report["record_ids"] = sorted(set(report["record_ids"]))
    key = "ready:" + hashlib.sha256(json.dumps(report, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    existing = c.execute("SELECT job_id,status,error FROM automation_jobs WHERE run_id=%s AND phase='deliver' AND item_key=%s",
                         (job["run_id"], key)).fetchone()
    if existing:
        return {**existing, "queued": True, "already_queued": True}
    scope = scoped_recipient(service, c, job, destination, record_ids=report["record_ids"])
    overlap = set(report["record_ids"]) & ready_members(ready_deliveries(c, job["run_id"], destination))
    # Also protect a continuation from resending already-frozen final cards.
    for previous in c.execute("SELECT payload FROM automation_jobs WHERE run_id=%s AND phase='deliver' AND item_key LIKE 'task:%%'",
                              (job["run_id"],)).fetchall():
        if previous["payload"].get("destination") == destination:
            overlap.update(set(report["record_ids"]) & set(previous["payload"].get("authored_report", {}).get("record_ids", [])))
    if overlap:
        raise ValueError("Customers already queued or delivered to this recipient: " + ", ".join(sorted(overlap)))
    report.update(workspace_id=job["run_id"], findings_revision=scope["findings_revision"])
    service._job(c, job["run_id"], "deliver", key,
                 {"task": True, "ready_card": True, "destination": destination,
                  "authored_report": report, "scope_frozen": True})
    queued = c.execute("SELECT job_id,status FROM automation_jobs WHERE run_id=%s AND phase='deliver' AND item_key=%s",
                       (job["run_id"], key)).fetchone()
    c.executemany("INSERT IGNORE INTO automation_report_members (job_id,record_id) VALUES (%s,%s)",
                  [(queued["job_id"], sid) for sid in report["record_ids"]])
    return {**queued, "queued": True, "already_queued": False}


def require_packages(service, c, job):
    outdated = [recipient for recipient in report_recipients(service, c, job)["recipients"]
                if not recipient["report_current"]]
    if outdated:
        details = "; ".join(destination_key(r["destination"]) + ": "
                            + (", ".join(r["report_file_errors"]) or r["report_scope_error"] or "missing report or changed findings/scope")
                            for r in outdated)
        raise ValueError("Prepare the missing or outdated recipient reports in this session before finishing; "
                         "use report_recipients and save_recipient_reports. If files were regenerated, "
                         "verify their content and re-save EVERY affected package with its final hashes, "
                         "then check report_recipients again. " + details)


def queue_delivery(service, c, run, destination):
    """Queue only an already-authored package; no model execution during delivery."""
    if "owner_id" not in run or "corp_id" not in run:
        run = {**run, **c.execute("SELECT owner_id,corp_id FROM automations WHERE automation_id=%s",
                                (run["automation_id"],)).fetchone()}
    key = "task:" + destination_key(destination)
    if c.execute("SELECT 1 FROM automation_jobs WHERE run_id=%s AND phase='deliver' AND item_key=%s",
                 (run["run_id"], key)).fetchone():
        return
    package = saved_packages(c, run["run_id"]).get(destination_key(destination))
    payload = {"task": True, "destination": destination}
    if package:
        if not package["files"] and set(package["record_ids"]) & ready_members(ready_deliveries(c, run["run_id"], destination)):
            raise ValueError("Final card duplicates an earlier card batch; save only remaining card content or an explicit empty final package.")
        scope = scoped_recipient(service, c, run, destination, record_ids=package["record_ids"])
        if package["findings_revision"] != scope["findings_revision"]:
            raise ValueError("Recipient evidence or scope changed; refresh its report before delivery.")
        errors = report_file_errors(run, package)
        if errors:
            raise ValueError("Recipient report files changed; correct the saved package before delivery: "
                             + destination_key(destination) + ": " + "; ".join(errors))
        payload.update(authored_report=package, scope_frozen=True)
    else:
        raise ValueError("Recipient report is not prepared; consolidate it before delivery.")
    if package.get("skip_reason"):
        return  # Audited in recipient_reports; never a sent package or receipt.
    service._job(c, run["run_id"], "deliver", key, payload)
    if package:
        target = c.execute("SELECT job_id FROM automation_jobs WHERE run_id=%s AND phase='deliver' AND item_key=%s",
                           (run["run_id"], key)).fetchone()
        c.executemany("INSERT IGNORE INTO automation_report_members (job_id,record_id) VALUES (%s,%s)",
                      [(target["job_id"], sid) for sid in package["record_ids"]])


def received_reports(service, principal, corp_id):
    from .received_deliveries import received_deliveries
    return received_deliveries(service, corp_id, {"kind": "employee", "id": principal},
                               source="automation")["received_reports"]

"""Chat-authored messages using the existing leased delivery worker and receipts."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from typing import Literal
import hashlib
import json
import os
from pathlib import Path
import secrets
import uuid

from pydantic import Field, model_validator

from .automation_models import RecipientPackage
from .models import StrictModel
from .query import _customer_scope


class ChatPackage(RecipientPackage):
    record_ids: list[str]

    @model_validator(mode='after')
    def nonempty_content(self):
        if not self.markdown.strip() and not self.personal_bank:
            raise ValueError("Provide the recipient's Markdown message.")
        return self


class ChatMessages(StrictModel):
    principal_id: str = Field(min_length=1)
    requester_staff_id: str = ""
    audit_turn_id: str | None = None
    background_event: bool = False
    request_key: str | None = Field(default=None, min_length=1, max_length=255)
    reports: list[ChatPackage] = Field(default_factory=list)
    send: bool = False
    action: Literal["received"] | None = None
    delivery_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    as_of: datetime | None = None
    before: datetime | None = None
    before_id: str = Field(default="", max_length=32)


def runtime_root():
    return Path(os.environ.get("CUSTOMER360_AUTOMATION_FILES_ROOT", "/var/lib/customer360-agent/runtime/automations")).parent


def check_scope(service, c, owner_id, corp_id, destination, record_ids):
    """Recheck both the sender and recipient; declared membership covers all content."""
    owner = service.grant(owner_id)
    owner.require("customers.read")
    target = service.destination(corp_id, destination)
    access = replace(service.grant(target["principal_id"]), restrictions=(owner,))
    clause, params = _customer_scope(access, alias="c")
    ids = sorted(set(record_ids))
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        rows = c.execute("SELECT c.record_id FROM customers c WHERE c.record_id IN ("
                         + ",".join(["%s"] * len(chunk)) + ") AND " + clause,
                         (*chunk, *params)).fetchall()
        if {r["record_id"] for r in rows} != set(chunk):
            raise PermissionError("Message contains customers outside sender or recipient access.")
    return target


def control(service, value):
    from .automation_control import verified_chat_actor
    from .automation_followup import report_destinations
    from .automation_routes import read_workspace_file_checked
    from ..dingtalk_agent.dingtalk_files import validate_upload
    from .database import _audit

    actor, corp_id, origin = verified_chat_actor(service, value)
    if value.action == "received":
        if value.send or value.reports or value.request_key:
            raise ValueError("Received messages is read-only; omit send, reports and request_key.")
        from .received_deliveries import received_deliveries
        return received_deliveries(service, corp_id, {k: origin[k] for k in ("kind", "id")},
                                   as_of=value.as_of, before=value.before, before_id=value.before_id,
                                   delivery_id=value.delivery_id)
    if value.delivery_id or value.as_of or value.before or value.before_id:
        raise ValueError("Use action=received to read delivered content.")
    if origin["kind"] != "employee":
        raise PermissionError("Manage outbound message batches in your direct bot chat.")
    if not value.reports:
        if value.send:
            raise ValueError("Provide the authored reports when requesting delivery.")
        if not value.request_key:
            return {"recipients": report_destinations(service, corp_id)}
        with service.db.connection() as c:
            batch = c.execute("SELECT * FROM chat_delivery_batches WHERE owner_id=%s AND request_key=%s",
                              (actor, value.request_key)).fetchone()
            if not batch:
                raise ValueError("Message batch not found for this request_key.")
            return outcome(service, c, batch, actor)
    if not value.request_key:
        raise ValueError("Use a stable request_key for this message batch and its retries.")
    reports = [r.model_dump(mode='json') for r in value.reports]
    from .detail_packages import require_enabled
    for report in reports:
        if report.get('team_bank'):
            from .card_bank_packages import require_bank_authoring
            require_bank_authoring(service, actor, report['team_bank'], report['destination'])
        else:
            report.pop('team_bank', None)
        if report.get('personal_bank'):
            from .card_bank_packages import require_bank_authoring
            require_bank_authoring(service, actor, report['personal_bank'], report['destination'])
        else:
            report.pop('personal_bank', None)
        require_enabled(service, report.get('detail_panels'))
        if not report.get('detail_panels'):
            # Preserve the exact historical digest for ordinary-package retries.
            report.pop('detail_panels', None)
    keys = [(r["destination"]["kind"], r["destination"]["id"]) for r in reports]
    if len(set(keys)) != len(keys):
        raise ValueError("Combine content into one package per recipient.")
    digest = hashlib.sha256(json.dumps(reports, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    source = runtime_root() / "employees" / ("employee_" + hashlib.sha256(actor.encode()).hexdigest())
    with service.db.connection() as c:
        # Serialize duplicate submissions before freezing files or queueing any send.
        c.execute("SELECT principal_id FROM principals WHERE principal_id=%s FOR UPDATE", (actor,)).fetchone()
        old = c.execute("SELECT * FROM chat_delivery_batches WHERE owner_id=%s AND request_key=%s",
                        (actor, value.request_key)).fetchone()
        if old:
            if old["content_hash"] != digest:
                raise ValueError("This request_key already identifies different content. Inspect its receipts before creating another batch.")
            return outcome(service, c, old, actor)
        recipients = []
        for report in reports:
            target = check_scope(service, c, actor, corp_id, report["destination"], report["record_ids"])
            recipients.append({"destination": report["destination"], "display_name": target["display_name"],
                               "customers": len(set(report["record_ids"])), "files": len(report["files"])})
            for file in report["files"]:
                name, content = read_workspace_file_checked(source, file)
                validate_upload(name.name, content)
        if not value.send:
            return {"request_key": value.request_key, "status": "preview", "recipients": recipients}
        batch_id = uuid.uuid4().hex
        batch = {"batch_id": batch_id, "owner_id": actor, "corp_id": corp_id,
                 "origin": origin, "request_key": value.request_key}
        c.execute("INSERT INTO chat_delivery_batches (batch_id,owner_id,corp_id,request_key,content_hash,origin) "
                  "VALUES (%s,%s,%s,%s,%s,%s)", (batch_id, actor, corp_id, value.request_key, digest, origin))
        for report in reports:
            job_id = uuid.uuid4().hex
            frozen = []
            for index, file in enumerate(report["files"]):
                name, content = read_workspace_file_checked(source, file)
                batch_root = runtime_root() / "deliveries" / batch_id
                folder = batch_root / job_id / str(index)
                folder.mkdir(parents=True, mode=0o700)
                path = folder / name.name
                with path.open("xb") as stream:
                    stream.write(content)
                    stream.flush()
                    os.fsync(stream.fileno())
                frozen.append({"path": str(path.relative_to(batch_root)), "sha256": file["sha256"]})
            package = {**report, "files": frozen, "delivery_batch_id": batch_id}
            c.execute("INSERT INTO automation_jobs (job_id,batch_id,phase,item_key,payload) VALUES (%s,%s,'deliver',%s,%s)",
                      (job_id, batch_id, report["destination"]["kind"] + ":" + report["destination"]["id"],
                       {"destination": report["destination"], "authored_report": package}))
            c.executemany("INSERT INTO automation_report_members (job_id,record_id) VALUES (%s,%s)",
                          [(job_id, sid) for sid in sorted(set(report["record_ids"]))])
        _audit(c, actor_principal_id=actor, target_principal_id=actor, event_type="chat_messages_queued",
               details={"batch_id": batch_id, "recipients": [r["destination"] for r in reports]})
        result = outcome(service, c, batch, actor)
    return result


def outcome(service, c, batch, actor):
    if batch["owner_id"] != actor:
        raise PermissionError("Message batch belongs to another chat.")
    service.grant(actor).require("customers.read")
    jobs = c.execute("SELECT job_id,status,error FROM automation_jobs WHERE batch_id=%s ORDER BY created_at,job_id",
                     (batch["batch_id"],)).fetchall()
    recipients = []
    for job in jobs:
        payload = c.execute("SELECT payload FROM automation_jobs WHERE job_id=%s", (job["job_id"],)).fetchone()["payload"]
        receipts = c.execute("SELECT part_key,status,accepted_at FROM automation_deliveries WHERE job_id=%s ORDER BY part_key",
                             (job["job_id"],)).fetchall()
        recipients.append({"destination": payload["destination"], "status": job["status"],
                           "error": job["error"], "receipts": receipts})
    status = "pending" if any(j["status"] in {"pending", "running"} for j in jobs) else (
        "completed" if all(j["status"] == "completed" for j in jobs) else "needs_attention")
    return {"batch_id": batch["batch_id"], "request_key": batch["request_key"], "status": status,
            "recipients": recipients}


def claim(c, worker_id):
    candidate = c.execute("SELECT job_id FROM automation_jobs WHERE batch_id IS NOT NULL "
                          "AND status='pending' AND (retry_at IS NULL OR retry_at<=now()) "
                          "ORDER BY created_at LIMIT 1 FOR UPDATE SKIP LOCKED").fetchone()
    if not candidate:
        return None
    job = c.execute("SELECT j.*,b.owner_id FROM automation_jobs j JOIN chat_delivery_batches b ON b.batch_id=j.batch_id "
                    "WHERE j.job_id=%s", (candidate["job_id"],)).fetchone()
    token = secrets.token_urlsafe(32)
    c.execute("UPDATE automation_jobs SET status='running',claim_token=%s,worker_id=%s,attempt=attempt+1,"
              "started_at=now(),heartbeat_at=now() WHERE job_id=%s", (token, worker_id, job["job_id"]))
    return {**job, "claim_token": token}


def delivery(service, job):
    package = job["payload"]["authored_report"]
    with service.db.connection() as c:
        target = check_scope(service, c, job["owner_id"], job["corp_id"], job["payload"]["destination"], package["record_ids"])
    return {"kind": job["payload"]["destination"]["kind"], "target": target, "report": package}


def settle(service, c):
    batches = c.execute("SELECT b.* FROM chat_delivery_batches b WHERE b.settled_at IS NULL AND NOT EXISTS "
                        "(SELECT 1 FROM automation_jobs j WHERE j.batch_id=b.batch_id AND j.status IN ('pending','running')) "
                        "AND NOT EXISTS (SELECT 1 FROM automation_notifications n WHERE n.batch_id=b.batch_id) "
                        "FOR UPDATE SKIP LOCKED").fetchall()
    for batch in batches:
        destination = service._notification_destination(batch)
        c.execute("INSERT INTO automation_notifications (batch_id,kind,destination,title,message,status,last_error) "
                  "VALUES (%s,'chat_delivery',%s,'Chat delivery',%s,%s,%s)",
                  (batch["batch_id"], destination, json.dumps({"kind": "chat_delivery", "batch_id": batch["batch_id"]}),
                   "pending" if destination else "failed", None if destination else "Owner destination unavailable."))
        c.execute("UPDATE chat_delivery_batches SET settled_at=now() WHERE batch_id=%s", (batch["batch_id"],))


def notification_context(service, c, row):
    batch = c.execute("SELECT * FROM chat_delivery_batches WHERE batch_id=%s", (row["batch_id"],)).fetchone()
    return outcome(service, c, batch, row["destination"]["id"]), batch["origin"]


def received_messages(service, principal, corp_id):
    from .received_deliveries import received_deliveries
    return received_deliveries(service, corp_id, {"kind": "employee", "id": principal},
                               source="chat")["received_reports"]

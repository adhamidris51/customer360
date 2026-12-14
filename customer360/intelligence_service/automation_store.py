"""Durable automation state, access checks and worker claims in the serving MySQL.

The queue stores progress; it never imposes a wall-clock deadline on Codex.
Expired worker leases are marked uncertain rather than automatically replayed.
"""

from __future__ import annotations
from .automation_reporting import task_record

import hashlib
import json
import secrets
import uuid
from dataclasses import replace
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from croniter import croniter

from .automation_models import AutomationDefinition, AutomationReviewRequest, RunStateRequest
from .database import _audit, _require_permission, _token_hash
from .group_access import AUTOMATIONS_MANAGE, AUTOMATIONS_SCHEDULE
from .query import _customer_scope


def now():
    return datetime.now(timezone.utc)


def finding_id_for(run_id, record_id, payload):
    """Content-hash identity: re-saving identical finding content is a no-op."""
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, allow_nan=False)
    digest = hashlib.sha256()
    digest.update(run_id.encode())
    digest.update(b"\x00")
    digest.update(record_id.encode())
    digest.update(b"\x00")
    digest.update(canonical.encode())
    return digest.hexdigest()[:32]


def report_revision(recorded):
    """Identity of the saved delivery package, without a separate revision store."""
    content = {"summary": recorded.get("summary") or "",
               "report_files": recorded.get("report_files") or [],
               "recipient_reports": recorded.get("recipient_reports") or {}}
    return hashlib.sha256(json.dumps(content, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def execution_permission(definition):
    if definition.get("selection") is not None:
        return AUTOMATIONS_MANAGE
    return AUTOMATIONS_SCHEDULE if definition.get("trigger") != "manual" else "customers.read"


def next_schedule(definition, after):
    if definition["trigger"] != "cron":
        return None
    local = after.astimezone(ZoneInfo(definition["timezone"]))
    return (
        croniter(definition["cron"], local).get_next(datetime).astimezone(timezone.utc)
    )


FINDING_PAYLOAD_BYTES = 64 * 1024


class AutomationStore:
    def __init__(self, database):
        self.db = database

    def grant(self, principal):
        return self.db.principal_access(principal)

    def permissions(self, principal):
        return sorted(self.grant(principal).permissions)

    def list(self, actor, corp_id):
        access = self.grant(actor)
        access.require("customers.read")
        shared = bool({AUTOMATIONS_MANAGE, "access.manage"} & access.permissions)
        if corp_id != self.db.settings.dingtalk_corp_id:
            raise PermissionError("Organization is not authorized.")
        with self.db.connection() as c:
            return c.execute(
                "SELECT * FROM automations WHERE corp_id=%s" + ("" if shared else " AND owner_id=%s") + " ORDER BY updated_at DESC",
                (corp_id,) if shared else (corp_id, actor),
            ).fetchall()

    def get(self, actor, automation_id):
        access = self.grant(actor)
        with self.db.connection() as c:
            row = c.execute(
                "SELECT * FROM automations WHERE automation_id=%s", (automation_id,)
            ).fetchone()
        if not row:
            raise KeyError("Automation not found.")
        if row["corp_id"] != self.db.settings.dingtalk_corp_id:
            raise PermissionError("Organization is not authorized.")
        if not ({AUTOMATIONS_MANAGE, "access.manage"} & access.permissions):
            if row["owner_id"] != actor or row["definition"].get("selection") is not None:
                raise PermissionError("Automation permission is required.")
            access.require("customers.read")
        return row

    def save(self, actor, corp_id, value: AutomationDefinition, automation_id=None, *, origin=None, new_id=None):
        self.grant(actor).require(execution_permission(value.model_dump()))
        if value.trigger != "manual":
            # Scheduled tasks fire unattended; creating/editing one is operations work.
            self.grant(actor).require(AUTOMATIONS_SCHEDULE)
        old = self.get(actor, automation_id) if automation_id else None
        if old:
            if old["definition"].get("selection") is not None:
                raise ValueError("Historical workflows are read-only. Create a task in chat.")
            self.grant(actor).require(execution_permission(old["definition"]))
        if corp_id != self.db.settings.dingtalk_corp_id or (old and old["corp_id"] != corp_id):
            raise PermissionError("Organization is not authorized.")
        owner = old["owner_id"] if old else actor
        for destination in value.destinations:
            self.destination(corp_id, destination.model_dump())
        identifier = automation_id or new_id or uuid.uuid4().hex
        definition = value.model_dump(mode="json", exclude={"expected_revision"})
        if old and "data_window" not in value.model_fields_set:
            definition["data_window"] = old["definition"].get("data_window", "since_last_run")
        # Older chat/dashboard clients must not reset an opted-in session policy
        # when saving unrelated fields. Explicit per_run clears the source.
        if old and "session_mode" not in value.model_fields_set:
            definition["session_mode"] = old["definition"].get("session_mode", "per_run")
        if old and "session_source_run_id" not in value.model_fields_set and definition["session_mode"] == "fixed":
            definition["session_source_run_id"] = old["definition"].get("session_source_run_id")
        if definition["session_mode"] != "fixed":
            definition["session_source_run_id"] = None
        if old and "source_automation_ids" not in value.model_fields_set:
            definition["source_automation_ids"] = old["definition"].get("source_automation_ids", [])
        for source_id in definition["source_automation_ids"]:
            if source_id == identifier:
                raise ValueError("Use history for this automation's own outputs.")
            source = self.get(actor, source_id)
            self.get(owner, source_id)
            if source["corp_id"] != corp_id or source["definition"].get("selection") is not None:
                raise PermissionError("Choose an accessible task automation in this organization.")
        if old and value.trigger == "data_update":
            for key in ("after_automation_id", "required_publication_kind"):
                if key not in value.model_fields_set:
                    definition[key] = old["definition"].get(key)
        if old and "delivery_route" not in value.model_fields_set:
            definition["delivery_route"] = old["definition"].get("delivery_route")
        dependency = definition.get("after_automation_id")
        seen = {identifier}
        while dependency:
            if dependency in seen:
                raise ValueError("Automation completion prerequisites cannot form a cycle.")
            seen.add(dependency)
            prerequisite = self.get(actor, dependency)
            self.get(owner, dependency)
            if prerequisite["corp_id"] != corp_id or prerequisite["definition"].get("selection") is not None:
                raise PermissionError("Choose an accessible task prerequisite in this organization.")
            dependency = prerequisite["definition"].get("after_automation_id")
        from .automation_tables import AutomationTables
        definition["table_target_contract"] = AutomationTables(self).task_contract(corp_id, definition)
        # Origin is trusted transport metadata, never accepted from an editor/model.
        if old and old["definition"].get("origin"):
            definition["origin"] = old["definition"]["origin"]
        elif origin:
            definition["origin"] = origin
        if origin and origin.get("audit_turn_id"):
            definition["origin"] = {**definition.get("origin", {}), "audit_turn_id": origin["audit_turn_id"]}
        with self.db.connection() as c:
            _require_permission(c, actor, execution_permission(definition))
            source_run = definition.get("session_source_run_id")
            if source_run and not c.execute(
                "SELECT 1 FROM automation_runs WHERE run_id=%s AND automation_id=%s",
                (source_run, identifier),
            ).fetchone():
                raise ValueError("Choose a source run belonging to this automation.")
            if value.skill_ids:
                for skill in value.skill_ids:
                    if not c.execute(
                        "SELECT 1 FROM runtime_assets WHERE asset_id=%s AND published_revision_id IS NOT NULL AND enabled=TRUE",
                        (skill,),
                    ).fetchone():
                        raise ValueError("Select published skills only.")
            # Enabling a watcher starts from the current publication. It is not
            # a request to replay updates received while manual/disabled.
            arm_data_update = value.enabled and value.trigger == "data_update" and (
                not old or not old["enabled"] or old["definition"]["trigger"] != "data_update"
            )
            if arm_data_update:
                baseline = c.execute(
                    "SELECT ingestion_id FROM ingestion_runs WHERE status='succeeded' "
                    "AND source_kind IN ('customer360_workspace','customer360_generated_workspace','customer360_calls_workspace') "
                    "ORDER BY completed_at DESC LIMIT 1"
                ).fetchone()
            if old:
                result = c.execute(
                    """UPDATE automations SET name=%s,definition=%s,enabled=%s,revision=revision+1,
                    next_run_at=%s,updated_at=now() WHERE automation_id=%s AND revision=%s""",
                    (
                        value.name,
                        definition,
                        value.enabled,
                        next_schedule(definition, now()),
                        identifier,
                        value.expected_revision,
                    ),
                )
                if result.rowcount != 1:
                    raise ValueError("This automation changed. Refresh before saving.")
            else:
                if value.expected_revision:
                    raise ValueError("A new automation starts at revision zero.")
                c.execute(
                    """INSERT INTO automations
                    (automation_id,owner_id,corp_id,name,revision,definition,enabled,next_run_at,watermark_at)
                    VALUES (%s,%s,%s,%s,1,%s,%s,%s,%s)""",
                    (
                        identifier,
                        actor,
                        corp_id,
                        value.name,
                        definition,
                        value.enabled,
                        next_schedule(definition, now()),
                        value.start_at or now(),
                    ),
                )
            if arm_data_update:
                c.execute("UPDATE automations SET last_source_id=%s WHERE automation_id=%s",
                          (baseline["ingestion_id"] if baseline else None, identifier))
            _audit(
                c,
                actor_principal_id=actor,
                target_principal_id=owner,
                event_type="automation_saved",
                details={"automation_id": identifier, "definition": definition,
                         "before": old["definition"] if old else None,
                         "previous_revision": old["revision"] if old else None},
            )
        return self.get(actor, identifier)

    def destination(self, corp_id, destination):
        with self.db.connection() as c:
            if destination["kind"] == "group":
                row = c.execute(
                    """SELECT principal_id,display_name,conversation_id FROM approved_groups
                    WHERE corp_id=%s AND conversation_id=%s""",
                    (corp_id, destination["id"]),
                ).fetchone()
            else:
                row = c.execute(
                    """SELECT principal_id,display_name,staff_id FROM dingtalk_identities
                    WHERE corp_id=%s AND principal_id=%s""",
                    (corp_id, destination["id"]),
                ).fetchone()
        if not row:
            raise PermissionError(
                "Report destination is not approved in this organization."
            )
        self.grant(row["principal_id"]).require("customers.read")
        return dict(row)

    def changes(self, actor, automation_id, before=0):
        automation = self.get(actor, automation_id)
        with self.db.connection() as c:
            rows = c.execute(
                """SELECT e.audit_id,e.created_at,e.actor_principal_id,e.details,
                COALESCE(d.display_name,e.actor_principal_id) actor_name
                FROM access_audit_events e LEFT JOIN dingtalk_identities d
                ON d.principal_id=e.actor_principal_id AND d.corp_id=%s
                WHERE e.event_type='automation_saved'
                AND CAST(JSON_UNQUOTE(JSON_EXTRACT(e.details,'$.automation_id')) AS BINARY)=%s
                AND (%s=0 OR e.audit_id<%s) ORDER BY e.audit_id DESC LIMIT 51""",
                (automation["corp_id"], automation_id, before, before),
            ).fetchall()
        return {"changes": rows[:50], "next_cursor": rows[49]["audit_id"] if len(rows) > 50 else None}

    def execution_access(self, owner_id, definition, corp_id):
        owner = self.grant(owner_id)
        owner.require(execution_permission(definition))
        origin = definition.get("origin") or {}
        if origin.get("kind") == "group":
            group = self.destination(corp_id, {"kind": "group", "id": origin["id"]})
            return replace(owner, restrictions=(*owner.restrictions, self.grant(group["principal_id"])))
        return owner


    def create_run(self, actor, automation_id, request_key, *, origin_audit_turn_id=None, scheduled_revision=None):
        saved = self.get(actor, automation_id)
        self.grant(actor).require(execution_permission(saved["definition"]))
        if saved["definition"].get("selection") is not None:
            raise ValueError("Historical workflows are read-only. Create a task in chat.")
        with self.db.connection() as c:
            a = c.execute(
                "SELECT * FROM automations WHERE automation_id=%s FOR UPDATE",
                (automation_id,),
            ).fetchone()
            if scheduled_revision is not None:
                # The scheduler's earlier read may predate disable/re-enable or
                # another tick. Recheck under the same lock as run creation.
                if not a["enabled"] or a["revision"] != scheduled_revision:
                    raise ValueError("Schedule changed; check the current definition on the next tick.")
                if a["definition"]["trigger"] == "data_update" and request_key == "data:" + str(a["last_source_id"]):
                    raise ValueError("This data publication is already the watcher baseline.")
            previous = c.execute(
                "SELECT run_id FROM automation_runs WHERE automation_id=%s AND request_key=%s",
                (automation_id, request_key),
            ).fetchone()
            if previous:
                return previous["run_id"]
            if c.execute(
                """SELECT 1 FROM automation_runs WHERE automation_id=%s
                AND status IN ('pending','running','awaiting_go') LIMIT 1""",
                (automation_id,),
            ).fetchone():
                # One active run per automation, including a scope preview waiting
                # for its go decision; review of finished work never blocks it.
                raise ValueError(
                    "Finish or cancel the active run before starting another."
                )
            run_id = uuid.uuid4().hex
            definition = dict(a["definition"])
            from .automation_tables import AutomationTables
            definition["table_target_contract"] = AutomationTables(self).task_contract(a["corp_id"], definition)
            if definition.get("table_target_id") and not AutomationTables(self).target(a["corp_id"], definition["table_target_id"])["enabled"]:
                raise ValueError("AI Table publishing access has not been verified; enable the findings target before running.")
            if a["definition"].get("origin"):
                definition["origin"] = a["definition"]["origin"]
            if origin_audit_turn_id:
                definition["origin"] = {**definition.get("origin", {}), "audit_turn_id": origin_audit_turn_id}
            through = now()
            since = a["watermark_at"]
            # Publication-update interval, not a filter on historical evidence.
            # Retrieval transactions establish their own consistent data view.
            source = c.execute(
                "SELECT ingestion_id,completed_at,source_kind,counters FROM ingestion_runs WHERE status='succeeded' AND source_kind IN ('customer360_workspace','customer360_generated_workspace','customer360_calls_workspace') ORDER BY completed_at DESC LIMIT 1"
            ).fetchone()
            if scheduled_revision is not None and definition["trigger"] == "data_update":
                if not source or request_key != "data:" + source["ingestion_id"]:
                    raise ValueError("Publication changed; check the latest update on the next tick.")
            if definition.get("after_automation_id") or definition.get("required_publication_kind"):
                if not source or not self._publication_prerequisites(c, a, source):
                    raise ValueError("Publication prerequisites are not ready; keep the existing watcher pending.")
            transcript_scope = None
            if definition.get("data_window") == "latest_transcript_publication":
                from .publication_scope import transcript_publication_scope
                transcript_scope = transcript_publication_scope(c, source) if source else None
                if not transcript_scope:
                    raise ValueError("Latest transcript publication boundaries are unavailable; historical backlog is not a fallback.")
                source = transcript_scope["source"]
            if source:
                through = source["completed_at"]
                coverage = dict((source.get("counters") or {}).get("coverage") or {})
                coverage.pop("feeds", None)  # Operational file paths stay in ingestion receipts.
                definition["data_update"] = {
                    "publication_id": source["ingestion_id"],
                    "published_at": through.isoformat(), "source_kind": source["source_kind"],
                    "coverage": coverage,
                }
                if source["source_kind"] == "customer360_calls_workspace" or coverage.get("full_day_complete") is False:
                    # JSON strings use utf8mb4_bin; explicitly resolve COALESCE's
                    # collation when the connection uses MySQL 8's 0900 default.
                    full = c.execute("SELECT completed_at FROM ingestion_runs WHERE status='succeeded' "
                                     "AND source_kind='customer360_workspace' "
                                     "AND COALESCE(JSON_UNQUOTE(JSON_EXTRACT(counters,'$.coverage.full_day_complete')),'true') COLLATE utf8mb4_bin='true' "
                                     "ORDER BY completed_at DESC LIMIT 1").fetchone()
                    definition["data_update"]["last_full_publication_at"] = full["completed_at"].isoformat() if full else None
            # A manual run can use a publication older than its durable cursor
            # (notably on first run). Represent no new updates as an empty
            # interval without rewinding that cursor or replaying publications.
            since = min(since, through)
            if transcript_scope:
                since = datetime.fromisoformat(transcript_scope["since_at"])
                through = datetime.fromisoformat(transcript_scope["through_at"])
            definition["revision"] = a["revision"]
            if definition.get("preview_before_run"):
                # The first execution of the current revision scopes only and waits
                # for the originator's go-ahead. A revision that already reached
                # report-ready skips the preview; failed/cancelled previews do not
                # count as executed.
                executed = c.execute(
                    """SELECT 1 FROM automation_runs r WHERE r.automation_id=%s
                    AND r.status IN ('report_ready','completed')
                    AND CAST(JSON_UNQUOTE(JSON_EXTRACT(r.definition,'$.revision')) AS UNSIGNED)=%s
                    LIMIT 1""",
                    (automation_id, a["revision"]),
                ).fetchone()
                definition["preview_pending"] = executed is None
            definition["skills"] = []
            for asset_id in definition["skill_ids"]:
                asset = c.execute(
                    "SELECT a.asset_id,a.display_name,r.content,r.content_hash FROM runtime_assets a JOIN runtime_asset_revisions r ON r.revision_id=a.published_revision_id WHERE a.asset_id=%s AND a.enabled=TRUE",
                    (asset_id,),
                ).fetchone()
                if asset is None:
                    raise ValueError("A selected skill is no longer published.")
                definition["skills"].append(asset)
            if not definition["destinations"]:
                definition["destinations"] = [{"kind": "employee", "id": a["owner_id"]}]
            c.execute(
                """INSERT INTO automation_runs
                (run_id,automation_id,request_key,definition,since_at,through_at)
                VALUES (%s,%s,%s,%s,%s,%s)""",
                (
                    run_id,
                    automation_id,
                    request_key,
                    definition,
                    since,
                    through,
                ),
            )
            authorization = {} if definition.get("preview_pending") else {
                "execution_authorization": {"source": "accepted_run_request",
                    "actor_principal_id": actor, "audit_turn_id": origin_audit_turn_id}}
            self._job(c, run_id, "task", "task", authorization)
            progress_destination = {"kind": "employee", "id": a["owner_id"]}
            c.execute("INSERT INTO automation_progress (run_id,out_track_id,destination) VALUES (%s,%s,%s)",
                      (run_id, "customer360_run_" + run_id, progress_destination))
            if scheduled_revision is not None:
                # Commit the consumed event with its run; an old tick cannot
                # later overwrite a newly armed baseline after releasing the lock.
                c.execute("UPDATE automations SET next_run_at=%s,last_source_id=%s WHERE automation_id=%s",
                          (next_schedule(definition, now()), source["ingestion_id"] if source else None, automation_id))
            _audit(
                c,
                actor_principal_id=actor,
                target_principal_id=a["owner_id"],
                event_type="automation_run_created",
                details={"automation_id": automation_id, "run_id": run_id},
            )
        return run_id

    def runs(self, actor, automation_id, *, task_outcomes=False, run_id=None):
        automation = self.get(actor, automation_id)
        with self.db.connection() as c:
            rows = c.execute(
                "SELECT * FROM automation_runs WHERE automation_id=%s"
                + (" AND run_id=%s" if run_id else "")
                + " ORDER BY created_at DESC LIMIT 100",
                (automation_id, run_id) if run_id else (automation_id,),
            ).fetchall()
            for row in rows:
                if task_outcomes and row["definition"].get("selection") is None:
                    row.update(self.task_outcome(c, {**row, "owner_id": automation["owner_id"],
                                                   "name": automation["name"]}, actor))
                    # The definition is returned once by chat-control, not repeated
                    # with every run's frozen skills in a status response.
                    row.pop("definition")
                row["counts"] = c.execute(
                    "SELECT phase,status,COUNT(*) count FROM automation_jobs WHERE run_id=%s GROUP BY phase,status",
                    (row["run_id"],),
                ).fetchall()
            return rows

    @staticmethod
    def _job(c, run_id, phase, key, payload, record_id=None):
        c.execute(
            """INSERT IGNORE INTO automation_jobs
            (job_id,run_id,phase,item_key,record_id,payload) VALUES (%s,%s,%s,%s,%s,%s)""",
            (uuid.uuid4().hex, run_id, phase, key, record_id, payload),
        )

    def claim(self, worker_id, *, delivery_only=False):
        with self.db.connection() as c:
            # Serialize scheduling decisions per run, not the model execution.
            # report-ready task runs stay claimable for their pending delivery
            # jobs without flipping back to a processing status (v3.3).
            runs = c.execute("""SELECT r.*,a.owner_id FROM automation_runs r JOIN automations a
                ON a.automation_id=r.automation_id WHERE r.paused=FALSE AND
                (r.status IN ('pending','running') OR (r.status='report_ready' AND EXISTS
                    (SELECT 1 FROM automation_jobs d WHERE d.run_id=r.run_id AND d.status='pending')))
                ORDER BY r.created_at LIMIT 100 FOR UPDATE SKIP LOCKED""").fetchall()
            for run in runs:
                if run["definition"].get("selection") is not None:
                    continue
                try:
                    _require_permission(c, run["owner_id"], execution_permission(run["definition"]))
                except PermissionError:
                    c.execute(
                        "UPDATE automation_runs SET paused=TRUE WHERE run_id=%s",
                        (run["run_id"],),
                    )
                    continue
                active = c.execute(
                    "SELECT COUNT(*) n FROM automation_jobs WHERE run_id=%s AND status='running'",
                    (run["run_id"],),
                ).fetchone()["n"]
                manager_active = c.execute("SELECT 1 FROM automation_jobs WHERE run_id=%s AND status IN ('running','uncertain') AND phase IN ('task','consolidate') LIMIT 1",
                                           (run["run_id"],)).fetchone()
                phases = "phase='deliver'" if delivery_only or manager_active else "phase IN ('task','consolidate','deliver')"
                job = c.execute(
                    "SELECT * FROM automation_jobs WHERE run_id=%s AND status='pending' AND (retry_at IS NULL OR retry_at<=now()) AND " + phases + " ORDER BY created_at LIMIT 1 FOR UPDATE",
                    (run["run_id"],),
                ).fetchone()
                if not job:
                    continue
                if job["phase"] == "deliver":
                    delivering = c.execute("SELECT COUNT(*) n FROM automation_jobs WHERE run_id=%s AND status='running' AND phase='deliver'",
                                           (run["run_id"],)).fetchone()["n"]
                    if delivering >= run["definition"]["max_workers"]:
                        continue
                elif active >= run["definition"]["max_workers"]:
                    continue
                if job["phase"] in {"task", "consolidate"}:
                    # Shared workflow writes belong to one run manager at a time.
                    # SKIP LOCKED keeps unrelated workflows and delivery moving.
                    if not c.execute("SELECT automation_id FROM automations WHERE automation_id=%s FOR UPDATE SKIP LOCKED",
                                     (run["automation_id"],)).fetchone():
                        continue
                    if c.execute("""SELECT 1 FROM automation_jobs j JOIN automation_runs r ON r.run_id=j.run_id
                        WHERE r.automation_id=%s AND j.status IN ('running','uncertain')
                        AND j.phase IN ('task','consolidate') LIMIT 1 FOR UPDATE""", (run["automation_id"],)).fetchone():
                        continue
                token = secrets.token_urlsafe(32)
                c.execute(
                    "UPDATE automation_jobs SET status='running',claim_token=%s,worker_id=%s,attempt=attempt+1,started_at=now(),heartbeat_at=now() WHERE job_id=%s",
                    (token, worker_id, job["job_id"]),
                )
                c.execute(
                    "UPDATE automation_runs SET status=IF(status='report_ready','report_ready','running'),started_at=COALESCE(started_at,now()) WHERE run_id=%s",
                    (run["run_id"],),
                )
                return {
                    **job,
                    "claim_token": token,
                    "definition": run["definition"],
                    "owner_id": run["owner_id"],
                    "automation_id": run["automation_id"],
                }
            from .chat_delivery import claim
            return claim(c, worker_id)

    def heartbeat(self, job_id, token):
        with self.db.connection() as c:
            result = c.execute(
                "UPDATE automation_jobs SET heartbeat_at=now() WHERE job_id=%s AND claim_token=%s AND status='running'",
                (job_id, token),
            )
            if (
                result.rowcount != 1
                and not c.execute(
                    "SELECT 1 FROM automation_jobs WHERE job_id=%s AND claim_token=%s AND status='running'",
                    (job_id, token),
                ).fetchone()
            ):
                raise PermissionError("Worker claim is no longer active.")

    def claimed(self, job_id, token):
        with self.db.connection() as c:
            row = c.execute(
                """SELECT j.*,r.definition,r.since_at,r.through_at,a.owner_id,a.corp_id,a.automation_id,a.watermark_at
                FROM automation_jobs j JOIN automation_runs r ON r.run_id=j.run_id
                JOIN automations a ON a.automation_id=r.automation_id
                WHERE j.job_id=%s AND j.claim_token=%s AND j.status='running' """,
                (job_id, token),
            ).fetchone()
            if row is None:
                row = c.execute("SELECT j.*,b.owner_id,b.corp_id FROM automation_jobs j "
                                "JOIN chat_delivery_batches b ON b.batch_id=j.batch_id "
                                "WHERE j.job_id=%s AND j.claim_token=%s AND j.status='running' AND j.phase='deliver'",
                                (job_id, token)).fetchone()
                if row is not None:
                    self.grant(row["owner_id"]).require("customers.read")
                    return row
        if row is None:
            raise PermissionError("Worker claim is no longer active.")
        if row["definition"].get("selection") is not None or row["phase"] not in {"task", "consolidate", "deliver"}:
            raise ValueError("Historical jobs are read-only.")
        self.grant(row["owner_id"]).require(execution_permission(row["definition"]))
        return row

    def restrict_session(self, token_hash, grant):
        with self.db.connection() as c:
            job = c.execute(
                """SELECT j.*,r.definition,a.owner_id,a.corp_id FROM automation_retrieval_sessions s
                JOIN automation_jobs j ON j.job_id=s.job_id JOIN automation_runs r ON r.run_id=j.run_id
                JOIN automations a ON a.automation_id=r.automation_id WHERE s.token_hash=%s""",
                (token_hash,),
            ).fetchone()
        if job is None:
            return grant
        if job["status"] != "running":
            raise PermissionError("Automation job is no longer running.")
        owner = self.execution_access(job["owner_id"], job["definition"], job["corp_id"])
        if job["phase"] not in {"task", "consolidate"}:
            raise PermissionError("Delivery jobs do not start model sessions.")
        return replace(grant, restrictions=(owner,))

    def session(self, job_id, token):
        job = self.claimed(job_id, token)
        if job["phase"] not in {"task", "consolidate"}:
            raise ValueError("Only task/consolidation jobs start the run session.")
        principal = job["owner_id"]
        session = self.db.issue_session(principal, self.db.settings.session_ttl_seconds)
        with self.db.connection() as c:
            c.execute(
                "INSERT INTO automation_retrieval_sessions (token_hash,job_id) VALUES (%s,%s)",
                (_token_hash(session.token), job_id),
            )
        result = {
            "principal_id": principal,
            "token": session.token,
            "expires_at": session.expires_at,
            "workspace_id": job["run_id"],
            "workflow_id": job["automation_id"],
            "role": "automation",
        }
        if job["phase"] == "task":
            # Review artifacts are private to the owner even when the task
            # originated in a reporting group. Business delivery uses its queue.
            origin = {"kind": "employee", "id": job["owner_id"]}
            target = self.destination(job["corp_id"], origin)
            result["file_destination"] = {
                "conversation_type": "2" if origin["kind"] == "group" else "1",
                "conversation_id": target.get("conversation_id") or "",
                "staff_id": target.get("staff_id") or "",
            }
        return result

    def _task_session_job(self, c, token_hash):
        job = c.execute(
            """SELECT j.job_id,j.status,j.phase,j.run_id,j.result,j.payload,r.since_at,r.through_at,
                      r.definition,r.automation_id,a.owner_id,a.corp_id,a.watermark_at
            FROM automation_retrieval_sessions s
            JOIN automation_jobs j ON j.job_id=s.job_id
            JOIN automation_runs r ON r.run_id=j.run_id
            JOIN automations a ON a.automation_id=r.automation_id
            WHERE s.token_hash=%s""",
            (token_hash,),
        ).fetchone()
        if job is None or job["phase"] not in {"task", "consolidate"}:
            raise PermissionError("Run state is available only within an automation task session.")
        if job["status"] != "running":
            raise PermissionError("Automation job is no longer running.")
        return job

    @staticmethod
    def _findings_count(c, run_id):
        return c.execute(
            "SELECT COUNT(*) n FROM automation_findings WHERE run_id=%s", (run_id,)
        ).fetchone()["n"]

    @staticmethod
    def _task_state(job, findings_count):
        definition = job["definition"]
        return {
            "run_id": job["run_id"],
            "automation_id": job["automation_id"],
            "window": {
                "since_at": job["since_at"].isoformat(),
                "through_at": job["through_at"].isoformat(),
            },
            "cursor": {"watermark_at": job["watermark_at"].isoformat()},
            "data_update": definition.get("data_update"),
            "delivery": definition.get("delivery"),
            "destinations": definition.get("destinations"),
            "preview_before_run": bool(definition.get("preview_before_run")),
            "execution_stage": ("consolidation" if job["phase"] == "consolidate" else
                                "preview" if definition.get("preview_pending") else "analysis"),
            "execution_authorization": (job.get("payload") or {}).get("execution_authorization"),
            "findings_count": findings_count,
            "population": (job["result"] or {}).get("population"),
            "progress_counters": (job["result"] or {}).get("progress_counters"),
            "recorded": (job["result"] or {}).get("run_state"),
        }

    def _save_findings(self, c, job, findings):
        rows = []
        from .automation_findings import require_customer
        access = self.execution_access(job["owner_id"], job["definition"], job["corp_id"])
        for item in findings:
            require_customer(c, access, item.record_id)
            if c.execute("SELECT 1 FROM automation_finding_changes WHERE finding_id=%s",
                         (finding_id_for(job["run_id"], item.record_id, item.payload),)).fetchone():
                continue  # A retry must not resurrect an explicitly superseded row.
            encoded = json.dumps(
                item.payload, ensure_ascii=False, sort_keys=True, allow_nan=False
            )
            if len(encoded.encode("utf-8")) > FINDING_PAYLOAD_BYTES:
                raise ValueError("A finding payload exceeds the 64 KiB limit.")
            rows.append(
                (
                    finding_id_for(job["run_id"], item.record_id, item.payload),
                    job["run_id"],
                    job["automation_id"],
                    item.record_id,
                    item.payload,
                )
            )
        # INSERT IGNORE on the content-hash identity: a retried batch never
        # duplicates rows, and identical findings within a batch store once.
        c.executemany(
            "INSERT IGNORE INTO automation_findings (finding_id,run_id,automation_id,record_id,payload) VALUES (%s,%s,%s,%s,%s)",
            rows,
        )
        _audit(
            c,
            actor_principal_id=None,
            target_principal_id=job["owner_id"],
            event_type="automation_findings_saved",
            details={
                "run_id": job["run_id"],
                "job_id": job["job_id"],
                "submitted": len(rows),
            },
        )

    def _put_task_state(self, c, job, value):
        count = self._findings_count(c, job["run_id"])
        preview = bool(job["definition"].get("preview_pending"))
        if value.action == "preview_ready":
            if not preview:
                raise ValueError(
                    "This run is not a scope preview; record a completion status."
                )
            if count:
                raise ValueError("A scope preview saves no findings.")
            record = {
                "status": "preview_ready",
                "summary": value.summary,
                "outputs_saved": False,
                "empty_population": False,
                "error": None,
                "recorded_at": now().isoformat(),
            }
        else:
            if preview and value.status == "completed":
                raise ValueError(
                    "This run scopes only; record the scope summary with preview_ready."
                )
            if value.status == "completed":
                if value.empty_population and count:
                    raise ValueError(
                        "Findings are saved for this run; empty_population cannot be true."
                    )
                if value.deliver and value.outputs_saved and not count and not value.empty_population:
                    raise ValueError(
                        "No findings are saved for this run. Save findings with run_state "
                        "save_findings first, or record empty_population for a confirmed "
                        "zero-population run."
                    )
                from .automation_reporting import require_packages
                if value.deliver:
                    require_packages(self, c, job)
            record = {
                "status": value.status,
                "summary": value.summary,
                "outputs_saved": value.outputs_saved,
                "deliver": value.deliver,
                "empty_population": value.empty_population,
                "error": value.error,
                "recorded_at": now().isoformat(),
                "report_files": [file.model_dump() for file in value.report_files],
            }
            if value.report_files:
                import os
                from pathlib import Path
                from .automation_routes import read_workspace_file_checked
                from ..dingtalk_agent.runtime_workspace import resolve_run_directory
                root = resolve_run_directory(Path(os.environ.get("CUSTOMER360_AUTOMATION_FILES_ROOT",
                    "/var/lib/customer360-agent/runtime/automations")), job["run_id"])
                for file in record["report_files"]:
                    read_workspace_file_checked(root, file)
        locked = c.execute(
            "SELECT result FROM automation_jobs WHERE job_id=%s AND status='running' FOR UPDATE",
            (job["job_id"],),
        ).fetchone()
        if locked is None:
            raise PermissionError("Automation job is no longer running.")
        result = dict(locked["result"] or {})
        if (result.get("run_state") or {}).get("recipient_reports"):
            record["recipient_reports"] = result["run_state"]["recipient_reports"]
        result["run_state"] = record
        c.execute(
            "UPDATE automation_jobs SET result=%s WHERE job_id=%s",
            (result, job["job_id"]),
        )
        _audit(
            c,
            actor_principal_id=None,
            target_principal_id=job["owner_id"],
            event_type="automation_run_state_recorded",
            details={
                "run_id": job["run_id"],
                "job_id": job["job_id"],
                "status": record["status"],
                "outputs_saved": record["outputs_saved"],
                "empty_population": record["empty_population"],
            },
        )
        job["result"] = result

    def run_state_claim(self, job_id, token, value):
        job = self.claimed(job_id, token)
        if job["phase"] not in {"task", "consolidate"}:
            raise PermissionError("Run state requires the run session.")
        with self.db.connection() as c:
            return self._run_state(c, job, value, claim_token=token)

    def run_state(self, token_hash, value: RunStateRequest):
        with self.db.connection() as c:
            return self._run_state(c, self._task_session_job(c, token_hash), value)

    def _run_state(self, c, job, value, *, claim_token=None):
        # Serialize writes with completion and other task tool calls. Lock only
        # the job row, matching completion's lock order.
        current = c.execute("SELECT status,result,claim_token FROM automation_jobs WHERE job_id=%s FOR UPDATE",
                            (job["job_id"],)).fetchone()
        if current["status"] != "running" or (claim_token and current["claim_token"] != claim_token):
            raise PermissionError("Worker claim is no longer active.")
        job["result"] = current["result"]
        access = self.execution_access(job["owner_id"], job["definition"], job["corp_id"])
        from .automation_findings import read_findings, correct_finding
        extra = {}
        if job["phase"] == "consolidate" and value.action not in {"get", "read_findings", "report_recipients", "save_recipient_report", "save_recipient_reports", "history", "source_deliveries"}:
            raise ValueError("This follow-up prepares reports only; the completed analysis and cursor remain unchanged.")
        if value.action == "get":
            from .automation_history import recent_runs
            extra = recent_runs(self, c, job, access)
        elif value.action == "source_deliveries":
            from .automation_sources import read_deliveries
            extra = read_deliveries(self, c, job, access, value)
        elif value.action == "history":
            from .automation_history import read_history
            extra = read_history(self, c, job, access, value)
        elif value.action == "report_recipients":
            from .automation_reporting import report_recipients
            extra = report_recipients(self, c, job)
        elif value.action == "save_recipient_report":
            from .automation_reporting import save_recipient_report
            extra = save_recipient_report(self, c, job, value.recipient_report)
        elif value.action in {"save_recipient_reports", "send_ready"}:
            from .automation_reporting import save_recipient_report, send_ready
            results = []
            for package in value.reports:
                result = {"destination": package.destination.model_dump()}
                try:
                    if value.action == "send_ready":
                        result.update(send_ready(self, c, job, package))
                    else:
                        save_recipient_report(self, c, job, package)
                        result["saved"] = True
                except (ValueError, PermissionError) as error:
                    result.update(saved=False, error=str(error))
                    if value.action == "send_ready":
                        result["queued"] = False
                results.append(result)
            return {"run_id": job["run_id"], "reports": results}
        elif value.action == "read_findings":
            extra = read_findings(c, job, access, value.after)
        elif value.action in {"replace_finding", "retract_finding"}:
            if job["definition"].get("preview_pending"):
                raise ValueError("A scope preview cannot edit findings.")
            extra["correction"] = correct_finding(c, job, access, value)
        elif value.action == "progress":
            progress = {"counters": [item.model_dump(exclude_none=True) for item in value.counters],
                        "updated_at": datetime.now(timezone.utc).isoformat(), "source": "agent"}
            # An identical retry is a no-op, including its timestamp/card hash.
            previous = (job["result"] or {}).get("progress_counters")
            if previous is None or previous.get("counters") != progress["counters"]:
                c.execute("UPDATE automation_jobs SET result=JSON_SET(COALESCE(result,JSON_OBJECT()), "
                          "'$.progress_counters',CAST(%s AS JSON)) WHERE job_id=%s", (progress, job["job_id"]))
                job["result"] = {**(job["result"] or {}), "progress_counters": progress}
        elif value.action == "population":
            population = value.population.model_dump()
            c.execute("UPDATE automation_jobs SET result=JSON_SET(COALESCE(result,JSON_OBJECT()), "
                      "'$.population',CAST(%s AS JSON)) WHERE job_id=%s", (population, job["job_id"]))
            job["result"] = {**(job["result"] or {}), "population": population}
        elif value.action == "save_findings":
            if job["definition"].get("preview_pending"):
                raise ValueError("A scope preview saves no findings.")
            self._save_findings(c, job, value.findings)
        elif value.action in {"put", "preview_ready"}:
            self._put_task_state(c, job, value)
        if job["phase"] == "consolidate":
            from .automation_reporting import task_record
            job["result"] = task_record(c, job["run_id"])["result"]
        return {**self._task_state(job, self._findings_count(c, job["run_id"])), **extra}

    def task_delivery(self, token_hash):
        with self.db.connection() as c:
            job = self._task_session_job(c, token_hash)
            definition = job["definition"]
            deliveries = c.execute(
                "SELECT job_id,payload,status,error FROM automation_jobs WHERE run_id=%s AND phase='deliver' ORDER BY created_at",
                (job["run_id"],),
            ).fetchall()
        if ((job.get("result") or {}).get("run_state") or {}).get("deliver") is False:
            status = "not_requested"
        elif not deliveries:
            status = "pending_platform_delivery"
        elif any(d["status"] == "failed" for d in deliveries):
            status = "delivery_failed"
        elif all(d["status"] == "completed" for d in deliveries):
            status = "delivered"
        else:
            status = "delivering"
        return {
            "status": status,
            "investigation_running": job["status"] == "running",
            "delivery": definition.get("delivery"),
            "destinations": definition.get("destinations"),
            "deliveries": [
                {
                    "job_id": d["job_id"],
                    "early": bool(d["payload"].get("ready_card")),
                    "record_ids": d["payload"].get("authored_report", {}).get("record_ids", []),
                    "destination": d["payload"].get("destination"),
                    "status": d["status"],
                    "error": d["error"],
                }
                for d in deliveries
            ],
            "detail": "Ready cards explicitly submitted in automatic mode can deliver during investigation; "
            "final packages wait for completion and review mode waits for approval. Delivered refers only to submitted packages, not investigation completion. This tool reports status only "
            "and never sends.",
        }

    def _task_run_for_review(self, c, run_id):
        row = c.execute(
            """SELECT r.*,a.owner_id,a.corp_id,a.name FROM automation_runs r
            JOIN automations a ON a.automation_id=r.automation_id WHERE r.run_id=%s""",
            (run_id,),
        ).fetchone()
        if not row:
            raise KeyError("Run not found.")
        if row["corp_id"] != self.db.settings.dingtalk_corp_id:
            raise PermissionError("Organization is not authorized.")
        if row["definition"].get("selection") is not None:
            raise ValueError("Chat review applies to task runs.")
        return row

    @staticmethod
    def _run_originator(row):
        origin = row["definition"].get("origin") or {}
        if origin.get("kind") == "employee" and origin.get("id"):
            return origin["id"]
        return row["owner_id"]

    def _require_review_actor(self, actor, row):
        self.grant(actor)
        if actor == self._run_originator(row):
            return
        self.grant(actor).require(AUTOMATIONS_MANAGE)

    def task_outcome(self, c, row, actor):
        """The same private outcome for task lookup, chat context and review."""
        self._require_task_result_access(c, row, actor)
        return self._review_summary(c, row)

    @staticmethod
    def _recipient_report_status(c, run_id, recorded):
        from .automation_reporting import destination_key
        reports = {key: {"destination": {"kind": key.split(":", 1)[0], "id": key.split(":", 1)[1]},
                         "status": "skipped" if package.get("skip_reason") else "prepared", "report": package}
                   for key, package in (recorded.get("recipient_reports") or {}).items()}
        for job in c.execute("SELECT job_id,payload,status FROM automation_jobs WHERE run_id=%s AND phase='deliver' ORDER BY created_at", (run_id,)).fetchall():
            destination = job["payload"]["destination"]
            key = ("ready:" + job["job_id"]) if job["payload"].get("ready_card") else destination_key(destination)
            reports[key] = {"job_id": job["job_id"], "destination": destination,
                "status": job["status"], "report": job["payload"].get("authored_report")}
        return list(reports.values())

    def _require_task_result_access(self, c, row, actor):
        self._require_review_actor(actor, row)
        clause, params = _customer_scope(self.grant(actor), alias="c")
        if c.execute(
            f"""SELECT 1 FROM automation_findings f LEFT JOIN customers c ON c.record_id=f.record_id
            WHERE f.run_id=%s AND (c.record_id IS NULL OR NOT COALESCE(({clause}),FALSE)) LIMIT 1""",
            (row["run_id"], *params),
        ).fetchone():
            raise PermissionError("Your current data access does not cover this complete report.")

    def _review_summary(self, c, row):
        task = task_record(c, row["run_id"])
        recorded = (((task or {}).get("result") or {}).get("run_state")) or {}
        jobs = c.execute(
            """SELECT phase,status,attempt,retry_count,retry_at,error,started_at,completed_at
            FROM automation_jobs WHERE run_id=%s ORDER BY created_at,job_id""",
            (row["run_id"],),
        ).fetchall()
        notifications = c.execute(
            """SELECT kind,status,last_error,delivered_at FROM automation_notifications
            WHERE run_id=%s ORDER BY notification_id""", (row["run_id"],),
        ).fetchall()
        delivery_parts = c.execute(
            """SELECT d.job_id,d.part_key,d.status,d.accepted_at FROM automation_deliveries d
            JOIN automation_jobs j ON j.job_id=d.job_id WHERE j.run_id=%s
            ORDER BY d.job_id,d.part_key""", (row["run_id"],),
        ).fetchall()
        return {
            "run_id": row["run_id"],
            "automation_id": row["automation_id"],
            "name": row["name"],
            "status": row["status"],
            "delivery": row["definition"].get("delivery"),
            "data_update": row["definition"].get("data_update"),
            "summary": recorded.get("summary") or "",
            "report_revision": report_revision(recorded),
            "progress": ((task or {}).get("result") or {}).get("progress"),
            "progress_counters": ((task or {}).get("result") or {}).get("progress_counters"),
            "findings_count": self._findings_count(c, row["run_id"]),
            "task_runtime": {
                "context": "same task session on resume",
                "finding_repair_tool": "customer360_task.run_state",
                "finding_repair_actions": ["read_findings", "replace_finding", "retract_finding"],
                "availability": "Inside the active task session, not the main chat. Resume the existing failed run "
                    "to let its manager inspect, repair and verify saved work before continuing. "
                    "This describes current capabilities; historical errors may describe older tools.",
            },
            "outputs_saved": bool(recorded.get("outputs_saved")),
            "delivery_requested": recorded.get("deliver", True),
            "accepted_report_files": (recorded.get("report_files") or []) if recorded.get("outputs_saved") else [],
            "draft_report_files": (recorded.get("report_files") or []) if not recorded.get("outputs_saved") else [],
            "jobs": jobs,
            "notifications": notifications,
            "delivery_parts": delivery_parts,
            "recipient_reports": self._recipient_report_status(c, row["run_id"], recorded),
            "evidence_note": "Findings count measures saved rows, not verified analysis coverage. "
                "An empty accepted_report_files list does not prove no file was created. "
                "Registered draft files can be retrieved with review inspect; they are not completed or approved reports. "
                "Summary and error may contain the task agent's claims; they are not a quality audit. "
                "Job and notification receipts describe execution and delivery separately. "
                "Do not infer the failure cause or that no work ran from the window or status alone.",
            "window": {
                "since_at": row["since_at"].isoformat(),
                "through_at": row["through_at"].isoformat(),
            },
            "created_at": row["created_at"].isoformat(),
            "completed_at": row["completed_at"].isoformat() if row["completed_at"] else None,
            "error": (task or {}).get("error") or recorded.get("error"),
        }

    def review_list(self, actor):
        self.grant(actor)
        with self.db.connection() as c:
            rows = c.execute(
                """SELECT r.*,a.owner_id,a.corp_id,a.name FROM automation_runs r
                JOIN automations a ON a.automation_id=r.automation_id
                WHERE a.corp_id=%s AND a.owner_id=%s AND r.status IN ('awaiting_go','report_ready')
                ORDER BY r.created_at DESC""",
                (self.db.settings.dingtalk_corp_id, actor),
            ).fetchall()
            pending = []
            for row in rows:
                definition = row["definition"]
                if definition.get("selection") is not None:
                    continue
                if self._run_originator(row) != actor:
                    continue
                if row["status"] == "report_ready" and (
                    definition.get("delivery") != "review"
                    or c.execute(
                        "SELECT 1 FROM automation_jobs WHERE run_id=%s AND phase='deliver' LIMIT 1",
                        (row["run_id"],),
                    ).fetchone()
                ):
                    continue
                pending.append(self._review_summary(c, row))
            return {"runs": pending}

    def review_action(self, token_hash, actor, value: AutomationReviewRequest):
        # Automation task sessions manage runs through run_state/deliver only;
        # their tokens resolve to the owner, so exclude them explicitly here.
        with self.db.connection() as c:
            if c.execute(
                "SELECT 1 FROM automation_retrieval_sessions WHERE token_hash=%s",
                (token_hash,),
            ).fetchone():
                raise PermissionError("Automation sessions cannot review runs.")
        if value.action == "list":
            return self.review_list(actor)
        if value.action == "inspect":
            with self.db.connection() as c:
                row = self._task_run_for_review(c, value.run_id)
                outcome = self.task_outcome(c, row, actor)
                task = task_record(c, value.run_id)
                recorded = (((task or {}).get("result") or {}).get("run_state")) or {}
                return {**outcome,
                        "report": {"workspace_id": value.run_id, "files": recorded.get("report_files") or [],
                                   "draft": not bool(recorded.get("outputs_saved"))},
                        "findings": c.execute(
                    "SELECT record_id,payload FROM automation_findings WHERE run_id=%s ORDER BY record_id,finding_id",
                    (value.run_id,),
                ).fetchall()}
        if value.action == "approve_go":
            return self.approve_go(actor, value.run_id)
        if value.action == "revise":
            return self.revise_task_report(actor, value.run_id, value.summary, value.expected_revision)
        if value.action == "approve_delivery":
            return self.approve_task_delivery(actor, value.run_id, value.expected_revision)
        return self.reject_run(actor, value.run_id, value.reason.strip())

    def approve_go(self, actor, run_id):
        """Approve a scope preview: the same run executes fully on its pinned window."""
        with self.db.connection() as c:
            row = self._task_run_for_review(c, run_id)
            self._require_review_actor(actor, row)
            locked = c.execute(
                "SELECT status FROM automation_runs WHERE run_id=%s FOR UPDATE",
                (run_id,),
            ).fetchone()
            if locked["status"] != "awaiting_go":
                raise ValueError("This run is not waiting for a preview decision.")
            scope = self._review_summary(c, row)["summary"]
            definition = dict(row["definition"])
            definition["preview_pending"] = False
            c.execute(
                "UPDATE automation_runs SET definition=%s,status='pending',completed_at=NULL WHERE run_id=%s",
                (definition, run_id),
            )
            # A new leased job resumes the same run conversation and workspace;
            # the recorded scope also makes the approval explicit in the turn.
            self._job(
                c, run_id, "task", "task:go:" + secrets.token_hex(4),
                {"approved_scope": scope, "execution_authorization": {
                    "source": "approved_preview", "actor_principal_id": actor}},
            )
            _audit(
                c,
                actor_principal_id=actor,
                target_principal_id=row["owner_id"],
                event_type="automation_run_action",
                details={"run_id": run_id, "action": "approve_go"},
            )
        return {"status": "updated", "run_id": run_id, "run_status": "pending"}

    def _require_pending_task_review(self, c, run):
        # Task runs stay report-ready while deliveries proceed; approval only
        # releases the per-recipient deliveries (v3.3).
        if run["status"] != "report_ready":
            raise ValueError("Reports must be ready for review.")
        if run["definition"].get("delivery") != "review":
            raise ValueError("This run delivers automatically.")
        if c.execute(
            "SELECT 1 FROM automation_jobs WHERE run_id=%s AND phase='deliver' LIMIT 1",
            (run["run_id"],),
        ).fetchone():
            raise ValueError("Delivery is already approved.")

    def _release_task_delivery(self, c, run):
        self._require_pending_task_review(c, run)
        self._queue_task_delivery(c, run)

    def revise_task_report(self, actor, run_id, summary, expected_revision):
        with self.db.connection() as c:
            row = self._task_run_for_review(c, run_id)
            self._require_task_result_access(c, row, actor)
            locked = c.execute("SELECT status FROM automation_runs WHERE run_id=%s FOR UPDATE",
                               (run_id,)).fetchone()
            self._require_pending_task_review(c, {**row, "status": locked["status"]})
            task = task_record(c, run_id, lock=True)
            result = dict(task["result"] or {})
            recorded = dict(result.get("run_state") or {})
            if report_revision(recorded) != expected_revision:
                raise ValueError("Report changed; inspect and review the current version before revising.")
            recorded["summary"] = summary
            for key, package in (recorded.get("recipient_reports") or {}).items():
                if key.startswith("group:") and not package.get("skip_reason"):
                    package["markdown"] = summary
            result["run_state"] = recorded
            c.execute("UPDATE automation_jobs SET result=%s WHERE job_id=%s", (result, task["job_id"]))
            revision = report_revision(recorded)
            _audit(c, actor_principal_id=actor, target_principal_id=row["owner_id"],
                   event_type="automation_report_revised",
                   details={"run_id": run_id, "previous_revision": expected_revision,
                            "report_revision": revision})
        return {"status": "updated", "run_id": run_id, "run_status": "report_ready",
                "summary": summary, "report_revision": revision, "delivery_approved": False}

    def approve_task_delivery(self, actor, run_id, expected_revision=None):
        with self.db.connection() as c:
            row = self._task_run_for_review(c, run_id)
            self._require_review_actor(actor, row)
            locked = c.execute(
                "SELECT status FROM automation_runs WHERE run_id=%s FOR UPDATE",
                (run_id,),
            ).fetchone()
            if expected_revision is not None:
                task = task_record(c, run_id, lock=True)
                recorded = ((task or {}).get("result") or {}).get("run_state") or {}
                if report_revision(recorded) != expected_revision:
                    raise ValueError("Report changed; show the current version and obtain approval before delivery.")
            self._release_task_delivery(c, {**row, "status": locked["status"]})
            _audit(
                c,
                actor_principal_id=actor,
                target_principal_id=row["owner_id"],
                event_type="automation_run_action",
                details={"run_id": run_id, "action": "approve_delivery"},
            )
        return {"status": "updated", "run_id": run_id, "run_status": "report_ready"}

    def reject_run(self, actor, run_id, reason):
        """Reject a waiting preview (cancels the run) or a pending delivery
        (findings stay saved and the run stays report-ready for re-approval)."""
        with self.db.connection() as c:
            row = self._task_run_for_review(c, run_id)
            self._require_review_actor(actor, row)
            locked = c.execute(
                "SELECT status FROM automation_runs WHERE run_id=%s FOR UPDATE",
                (run_id,),
            ).fetchone()
            if locked["status"] == "awaiting_go":
                c.execute(
                    "UPDATE automation_runs SET status='cancelled',completed_at=now() WHERE run_id=%s",
                    (run_id,),
                )
                status = "cancelled"
            elif (
                locked["status"] == "report_ready"
                and row["definition"].get("delivery") == "review"
                and not c.execute(
                    "SELECT 1 FROM automation_jobs WHERE run_id=%s AND phase='deliver' LIMIT 1",
                    (run_id,),
                ).fetchone()
            ):
                status = "report_ready"
            else:
                raise ValueError("This run is not waiting for a review decision.")
            _audit(
                c,
                actor_principal_id=actor,
                target_principal_id=row["owner_id"],
                event_type="automation_run_action",
                details={"run_id": run_id, "action": "reject", "reason": reason},
            )
        return {"status": "updated", "run_id": run_id, "run_status": status}


    def complete(self, job_id, value):
        with self.db.connection() as c:
            job = c.execute(
                "SELECT run_id,batch_id,status,phase,payload,attempt,retry_count,error FROM automation_jobs WHERE job_id=%s AND claim_token=%s FOR UPDATE",
                (job_id, value.claim_token),
            ).fetchone()
            if not job:
                raise PermissionError("Worker claim changed.")
            definition = (c.execute("SELECT definition FROM automation_runs WHERE run_id=%s",
                                   (job["run_id"],)).fetchone()["definition"] if job["run_id"] else {})
            if definition.get("selection") is not None or job["phase"] not in {"task", "consolidate", "deliver"}:
                raise ValueError("Historical jobs are read-only.")
            # The response can be lost after COMMIT. A repeated completion for the
            # same claim must never overwrite its accepted outcome or rerun Codex.
            if job["status"] == value.status and job["status"] in {"completed", "failed", "interrupted"}:
                pass
            elif (job["status"] == "pending" and value.status == "failed"
                  and value.retryable and job["error"] == value.error):
                pass  # Lost completion response: the same claim already queued its retry.
            elif job["status"] not in {"running", "uncertain"}:
                raise PermissionError("Worker claim is no longer active.")
            else:
                job["status"] = self._finish_claim(c, job_id, job, value)["status"]
        if job["run_id"]:
            self.advance(job["run_id"])
        else:
            from .chat_delivery import settle
            with self.db.connection() as c:
                settle(self, c)
        return {"status": job["status"]}

    def _finish_claim(self, c, job_id, job, value):
        if job["status"] == "uncertain" and value.status == "completed":
            raise ValueError("Expired claim cannot publish a completed result.")
        if job["phase"] == "task":
            # Cursor advance is decided here, never by the model: a completed task
            # job counts only when the session confirmed its outputs are saved.
            # A scope-preview run instead settles on its recorded preview_ready.
            current = c.execute(
                "SELECT result FROM automation_jobs WHERE job_id=%s", (job_id,)
            ).fetchone()
            stored = (current or {}).get("result") or {}
            if stored.get("population") is not None:
                value = value.model_copy(update={"result": {**value.result, "population": stored["population"]}})
            if stored.get("progress_counters") is not None:
                value = value.model_copy(update={"result": {**value.result, "progress_counters": stored["progress_counters"]}})
            run_state = stored.get("run_state") or None
            if run_state:
                value = value.model_copy(
                    update={"result": {**value.result, "run_state": run_state}}
                )
            settled = run_state is not None and (
                (
                    run_state.get("status") == "completed"
                    and (run_state.get("outputs_saved") or run_state.get("deliver") is False)
                )
                or run_state.get("status") in {"preview_ready", "waiting_for_data"}
            )
            if value.status == "completed" and not settled:
                value = value.model_copy(update={
                    "status": "failed",
                    "error": (run_state or {}).get("error")
                    or "The task session ended without confirming saved outputs.",
                })
        if job["phase"] == "consolidate" and value.status == "completed":
            from .automation_reporting import require_packages, queue_delivery
            context = c.execute("SELECT r.*,a.owner_id,a.corp_id FROM automation_runs r JOIN automations a "
                                "ON a.automation_id=r.automation_id WHERE r.run_id=%s", (job["run_id"],)).fetchone()
            context.update(phase="consolidate", payload=job["payload"])
            require_packages(self, c, context)
            for destination in job["payload"]["destinations"]:
                queue_delivery(self, c, context, destination)
        if (job["status"] == "running" and value.status == "failed" and value.retryable
                and job["phase"] in {"task", "consolidate"}
                and "selected model is at capacity" in (value.error or "").lower()):
            # Provider capacity is a wait, not a terminal failure. Bound the
            # delay rather than the number of retries; pause/cancel still apply.
            delays = (30, 60, 120, 240, 300)
            delay = delays[min(job["retry_count"], len(delays) - 1)]
            # Same durable job/session; no settled failure notification yet.
            # Keep saved work, but require a fresh terminal outcome next turn.
            result = dict(value.result)
            if result.get("run_state"):
                result["run_state"] = {k: v for k, v in result["run_state"].items() if k != "status"}
            c.execute("UPDATE automation_jobs SET status='pending',result=%s,error=%s,"
                      "retry_count=retry_count+1,retry_at=DATE_ADD(now(),INTERVAL %s SECOND),"
                      "completed_at=NULL WHERE job_id=%s AND claim_token=%s AND status='running'",
                      (result, value.error, delay, job_id, value.claim_token))
            return {"status": "pending"}
        updated = c.execute(
            """UPDATE automation_jobs SET status=%s,result=%s,error=%s,completed_at=now()
            WHERE job_id=%s AND claim_token=%s AND status IN ('running','uncertain') """,
            (value.status, value.result, value.error, job_id, value.claim_token),
        )
        if updated.rowcount != 1:
            raise PermissionError("Worker claim changed.")
        status = value.status
        return {"status": status}

    def advance(self, run_id):
        with self.db.connection() as c:
            run = c.execute(
                "SELECT * FROM automation_runs WHERE run_id=%s FOR UPDATE", (run_id,)
            ).fetchone()
            counts = c.execute(
                "SELECT phase,status,COUNT(*) n FROM automation_jobs WHERE run_id=%s GROUP BY phase,status",
                (run_id,),
            ).fetchall()
            if any(r["status"] in {"pending", "running", "uncertain"} for r in counts):
                self._notify_delivery_settled(c, run)
                return
            phases = {r["phase"] for r in counts}
            if any(r["phase"] == "consolidate" and r["status"] != "completed" for r in counts):
                self._notify_delivery_settled(c, run)
                return
            if "task" in phases:
                # Processing is done when the single task job settles; delivery is
                # decoupled and the cursor advances only at report-ready.
                if any(r["phase"] == "task" and r["status"] != "completed" for r in counts):
                    if run["status"] != "failed":
                        c.execute(
                            "UPDATE automation_runs SET status='failed',completed_at=now() WHERE run_id=%s",
                            (run_id,),
                        )
                        self._notify_run_settled(c, run, "failed")
                    return
                task = task_record(c, run_id)
                recorded = (((task or {}).get("result") or {}).get("run_state")) or {}
                if recorded.get("status") == "waiting_for_data":
                    if run["status"] != "waiting_for_data":
                        c.execute("UPDATE automation_runs SET status='waiting_for_data',completed_at=now() WHERE run_id=%s", (run_id,))
                        self._notify_run_settled(c, run, "waiting_for_data")
                    return
                if recorded.get("status") == "preview_ready" and run["definition"].get("preview_pending"):
                    # A scope preview waits for the originator's go-ahead; the
                    # window cursor does not move and no delivery is queued.
                    if run["status"] != "awaiting_go":
                        c.execute(
                            "UPDATE automation_runs SET status='awaiting_go',completed_at=COALESCE(completed_at,now()) WHERE run_id=%s",
                            (run_id,),
                        )
                        self._notify_run_settled(c, run, "awaiting_go")
                    return
                c.execute(
                    "UPDATE automations SET watermark_at=GREATEST(watermark_at,%s) WHERE automation_id=%s",
                    (run["through_at"], run["automation_id"]),
                )
                if recorded.get("deliver") is False:
                    if run["status"] != "completed":
                        c.execute("UPDATE automation_runs SET status='completed',completed_at=COALESCE(completed_at,now()) WHERE run_id=%s", (run_id,))
                        self._notify_run_settled(c, run, "completed")
                    return
                packages = recorded.get("recipient_reports") or {}
                destinations = run["definition"]["destinations"]
                if destinations and all(packages.get(d["kind"] + ":" + d["id"], {}).get("skip_reason")
                                        for d in destinations):
                    # No final sends exist. Earlier ready-card receipts remain unchanged.
                    # Review consent is irrelevant when no new content is being sent.
                    if any(r["phase"] == "deliver" and r["status"] != "completed" for r in counts):
                        self._notify_delivery_settled(c, run)
                        c.execute("UPDATE automation_runs SET status='report_ready' WHERE run_id=%s", (run_id,))
                        return
                    if run["status"] != "completed":
                        c.execute("UPDATE automation_runs SET status='completed',completed_at=COALESCE(completed_at,now()) WHERE run_id=%s", (run_id,))
                        self._notify_run_settled(c, run, "completed")
                    return
                deliveries = [r for r in counts if r["phase"] == "deliver"]
                final_queued = c.execute("SELECT 1 FROM automation_jobs WHERE run_id=%s AND phase='deliver' AND item_key LIKE 'task:%%' LIMIT 1",
                                         (run_id,)).fetchone()
                if not final_queued:
                    if run["definition"]["delivery"] == "automatic":
                        self._queue_task_delivery(c, run)
                    if run["status"] != "report_ready":
                        c.execute(
                            "UPDATE automation_runs SET status='report_ready',completed_at=COALESCE(completed_at,now()) WHERE run_id=%s",
                            (run_id,),
                        )
                        if run["definition"]["delivery"] == "review":
                            self._notify_run_settled(c, run, "report_ready")
                    return
                self._notify_delivery_settled(c, run)
                if any(r["status"] != "completed" for r in deliveries):
                    # A failed delivery keeps the run report-ready; the error stays
                    # recorded on the delivery job and never rewinds the cursor.
                    if run["status"] != "report_ready":
                        c.execute(
                            "UPDATE automation_runs SET status='report_ready' WHERE run_id=%s",
                            (run_id,),
                        )
                    return
                if run["status"] != "completed":
                    c.execute(
                        "UPDATE automation_runs SET status='completed' WHERE run_id=%s",
                        (run_id,),
                    )

                return

    def _notify_delivery_settled(self, c, run):
        if c.execute("SELECT 1 FROM automation_jobs WHERE run_id=%s AND phase='task' AND status IN ('pending','running','uncertain') LIMIT 1", (run["run_id"],)).fetchone():
            return  # Early cards must not emit a completed-run outcome mid-investigation.
        jobs = c.execute("SELECT job_id,status,attempt FROM automation_jobs WHERE run_id=%s AND phase IN ('deliver','consolidate') ORDER BY job_id", (run["run_id"],)).fetchall()
        if not jobs or any(j["status"] in {"pending", "running"} for j in jobs):
            return
        # One original-chat outcome per settled delivery batch/attempt, not per recipient.
        signature = hashlib.sha256(json.dumps(jobs, sort_keys=True).encode()).hexdigest()[:15]
        self._notify_run_settled(c, run, "delivery_" + signature)

    def _queue_task_delivery(self, c, run):
        from .automation_reporting import queue_delivery
        for destination in run["definition"]["destinations"]:
            queue_delivery(self, c, run, destination)

    def _notification_destination(self, run):
        """Run summaries and review decisions belong in the owner's private chat."""
        target = {"kind": "employee", "id": run["owner_id"]}
        try:
            resolved = self.destination(run["corp_id"], target)
        except PermissionError:
            return None
        return {**target, "conversation_type": "1", "conversation_id": "",
                "staff_id": resolved.get("staff_id") or "",
                "display_name": resolved.get("display_name") or ""}

    def _notify_run_settled(self, c, run, kind):
        """Queue the originator notification for a settled task run.

        Notification formatting/resolution failures are audited separately.
        Database transaction failures retain the existing completion retry path.
        """
        try:
            self._queue_run_notification(c, run, kind)
        except Exception as error:
            # A database failure can invalidate the surrounding transaction.
            # Let the existing checkpointed completion retry rather than claim
            # that the run settled when its transaction was rolled back.
            from mysql.connector import Error as DatabaseError
            if isinstance(error, DatabaseError):
                raise
            _audit(
                c,
                actor_principal_id=None,
                target_principal_id=None,
                event_type="automation_notification_failed",
                details={
                    "run_id": run["run_id"],
                    "kind": kind,
                    "error": f"{type(error).__name__}: {error}"[:900],
                },
            )

    def _queue_run_notification(self, c, run, kind):
        automation = c.execute(
            "SELECT owner_id,corp_id,name FROM automations WHERE automation_id=%s",
            (run["automation_id"],),
        ).fetchone()
        run = {**run, **(automation or {})}
        # The durable result already lives on the run. Queue a reference, not
        # a second copy of an unbounded report or a scripted assistant message.
        title = str(run.get("name") or "")
        message = json.dumps({"kind": kind, "run_id": run["run_id"]})
        c.execute("UPDATE automation_notifications SET status='superseded' WHERE run_id=%s AND kind='progress' AND status='pending'", (run["run_id"],))
        destination = self._notification_destination(run)
        c.execute(
            """INSERT INTO automation_notifications
            (run_id,automation_id,kind,destination,title,message,status,last_error)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
            ON DUPLICATE KEY UPDATE notification_id=notification_id""",
            (
                run["run_id"],
                run["automation_id"],
                kind,
                destination,
                title,
                message,
                "pending" if destination else "failed",
                None if destination else "No origin or owner destination resolved.",
            ),
        )

    def poll_notifications(self, limit=5):
        """Read pending events. A busy chat must not claim or block other chats."""
        if not 1 <= int(limit) <= 50:
            raise ValueError("Notification limit must be between 1 and 50.")
        with self.db.connection() as c:
            rows = c.execute(
                """SELECT notification_id,run_id,automation_id,batch_id,kind,destination,title,message,attempts
                FROM automation_notifications WHERE destination IS NOT NULL AND status='pending' AND kind<>'progress'
                ORDER BY notification_id LIMIT %s""", (int(limit),),
            ).fetchall(json_columns=("destination",))
            ready = []
            for row in rows:
                target = row["destination"]
                try:
                    self.destination(self.db.settings.dingtalk_corp_id, target)
                    if row.get("batch_id"):
                        from .chat_delivery import notification_context
                        row["outcome"], origin = notification_context(self, c, row)
                    else:
                        run = self._task_run_for_review(c, row["run_id"])
                        row["outcome"] = self.task_outcome(c, run, target["id"])
                        origin = run["definition"].get("origin") or {}
                except PermissionError:
                    c.execute("UPDATE automation_notifications SET status='failed',last_error=%s WHERE notification_id=%s AND status='pending'",
                              ("Current owner access does not permit report access.", row["notification_id"]))
                    continue
                turn = None
                if origin.get("audit_turn_id"):
                    turn = c.execute("""SELECT codex_thread_id FROM bot_usage_turns
                        WHERE audit_turn_id=%s AND principal_id=%s AND corp_id=%s
                        AND conversation_type='direct' AND codex_thread_id IS NOT NULL""",
                        (origin["audit_turn_id"], target["id"], self.db.settings.dingtalk_corp_id)).fetchone()
                if not turn:
                    # Group/dashboard tasks report privately to their owner's existing
                    # chat. This is the established review boundary, not a new thread.
                    turn = c.execute("""SELECT codex_thread_id FROM bot_usage_turns
                        WHERE principal_id=%s AND corp_id=%s AND conversation_type='direct'
                        AND codex_thread_id IS NOT NULL ORDER BY received_at DESC LIMIT 1""",
                        (target["id"], self.db.settings.dingtalk_corp_id)).fetchone()
                row["thread_id"] = turn["codex_thread_id"] if turn else None
                ready.append(row)
            return ready

    def task_progress(self, job_id, token, content):
        job = self.claimed(job_id, token)
        if job["phase"] != "task":
            raise ValueError("Only task sessions return chat progress.")
        with self.db.connection() as c:
            run = c.execute("SELECT * FROM automation_runs WHERE run_id=%s FOR UPDATE", (job["run_id"],)).fetchone()
            if run["status"] not in {"pending", "running"}:
                return {"status": "settled"}
            # Keep commentary inspectable without waking the owner's chat agent.
            c.execute("""UPDATE automation_jobs SET result=JSON_SET(COALESCE(result,JSON_OBJECT()),
                '$.progress', CAST(%s AS JSON)) WHERE job_id=%s""",
                (json.dumps({"commentary": content, "recorded_at": datetime.now(timezone.utc).isoformat()}), job_id))
        return {"status": "recorded"}

    def claim_notification(self, notification_id):
        with self.db.connection() as c:
            row = c.execute("SELECT * FROM automation_notifications WHERE notification_id=%s FOR UPDATE",
                            (notification_id,)).fetchone(json_columns=("destination",))
            if not row or row["status"] != "pending" or row["kind"] == "progress":
                return {"claimed": False}
            # Refresh the scoped evidence at the actual claim, not only polling.
            target = row["destination"]
            self.destination(self.db.settings.dingtalk_corp_id, target)
            if row.get("batch_id"):
                from .chat_delivery import notification_context
                outcome, _ = notification_context(self, c, row)
            else:
                run = self._task_run_for_review(c, row["run_id"])
                outcome = self.task_outcome(c, run, target["id"])
            c.execute("""UPDATE automation_notifications
                SET status='uncertain',attempts=attempts+1 WHERE notification_id=%s""", (notification_id,))
            return {"claimed": True, "outcome": outcome, "event_data": json.loads(row["message"])}

    def record_automation_notification(self, notification_id, delivered, error=None):
        with self.db.connection() as c:
            row = c.execute(
                "SELECT status FROM automation_notifications WHERE notification_id=%s FOR UPDATE",
                (notification_id,),
            ).fetchone()
            if not row:
                raise KeyError("Notification not found.")
            if row["status"] == "delivered":
                return {"status": "delivered"}
            if row["status"] != "uncertain":
                raise ValueError("Notification was not claimed for sending.")
            status = "delivered" if delivered else "uncertain"
            c.execute(
                """UPDATE automation_notifications SET status=%s,last_error=%s,
                delivered_at=CASE WHEN %s THEN now() ELSE delivered_at END
                WHERE notification_id=%s""",
                (status, None if delivered else str(error or "Delivery outcome unknown.")[:1000],
                 bool(delivered), notification_id),
            )
        return {"status": status}


    def expire_claims(self):
        # A range UPDATE locks the status index before the primary row, opposite
        # to completion. Discover without locks, then lock/recheck each primary
        # row independently; a busy writer will be revisited on the next tick.
        with self.db.connection() as c:
            stale = c.execute("SELECT job_id FROM automation_jobs WHERE status='running' AND heartbeat_at<now()-INTERVAL 2 MINUTE").fetchall()
        for candidate in stale:
            with self.db.connection() as c:
                row = c.execute("SELECT status,heartbeat_at<now()-INTERVAL 2 MINUTE expired FROM automation_jobs WHERE job_id=%s FOR UPDATE SKIP LOCKED", (candidate["job_id"],)).fetchone()
                if row and row["status"] == "running" and row["expired"]:
                    c.execute("UPDATE automation_jobs SET status='uncertain',error='Worker heartbeat lost; inspect before retrying.' WHERE job_id=%s", (candidate["job_id"],))

    def _relevant_update(self, automation, source):
        if automation["definition"].get("data_update_source", "all") == "all":
            return True
        with self.db.connection() as c:
            if automation["definition"].get("data_window") == "latest_transcript_publication":
                marker = ((source.get("counters") or {}).get("data_changes") or {}).get("call_transcripts")
                if not marker:
                    return False
                through = datetime.fromisoformat(marker)
                if through.tzinfo is None:
                    through = through.replace(tzinfo=timezone.utc)
                # An unrelated import can repeat the same transcript marker.
                return through > automation["watermark_at"] and not c.execute(
                    "SELECT 1 FROM automation_runs WHERE automation_id=%s "
                    "AND request_key LIKE 'data:%%' AND through_at>=%s LIMIT 1",
                    (automation["automation_id"], through),
                ).fetchone()
            # Recover the failed run in its own session; a newer publication must
            # not silently replace unfinished work with another model session.
            if c.execute("SELECT 1 FROM automation_runs WHERE automation_id=%s "
                         "AND status='failed' AND request_key LIKE 'data:%%' "
                         "AND through_at>%s LIMIT 1",
                         (automation["automation_id"], automation["watermark_at"])).fetchone():
                return False
            last = c.execute("SELECT status FROM automation_runs WHERE automation_id=%s "
                             "ORDER BY created_at DESC,run_id DESC LIMIT 1",
                             (automation["automation_id"],)).fetchone()
        # The agent explicitly asked to wait for evidence, potentially profiles
        # or other context. Let a subsequent publication satisfy that request.
        if last and last["status"] == "waiting_for_data":
            return True
        changed = ((source.get("counters") or {}).get("data_changes") or {}).get("call_transcripts")
        if not changed:
            return False
        changed_at = datetime.fromisoformat(changed)
        if changed_at.tzinfo is None:
            changed_at = changed_at.replace(tzinfo=timezone.utc)
        return changed_at > automation["watermark_at"]

    def _publication_prerequisites(self, c, automation, source):
        """Readiness only: no child run, data sharing or new orchestration queue."""
        definition = automation["definition"]
        dependency = definition.get("after_automation_id")
        if dependency:
            # Recheck current access, not only the permission at definition save.
            try:
                parent = self.get(automation["owner_id"], dependency)
            except KeyError:
                return False
            if parent["corp_id"] != automation["corp_id"]:
                return False
            completed = c.execute(
                "SELECT run_id FROM automation_runs WHERE automation_id=%s AND status='completed' "
                "AND JSON_UNQUOTE(JSON_EXTRACT(definition,'$.data_update.publication_id')) COLLATE utf8mb4_bin=%s "
                "ORDER BY completed_at DESC LIMIT 1", (dependency, source["ingestion_id"])).fetchone()
            if not completed:
                return False
        kind = definition.get("required_publication_kind")
        if kind and not c.execute(
            "SELECT ingestion_id FROM ingestion_runs WHERE source_kind=%s AND status='succeeded' "
            "AND JSON_UNQUOTE(JSON_EXTRACT(counters,'$.base_publication_id')) COLLATE utf8mb4_bin=%s "
            "ORDER BY completed_at DESC LIMIT 1", (kind, source["ingestion_id"])).fetchone():
            return False
        return True

    def tick(self):
        self.expire_claims()
        from .chat_delivery import settle
        with self.db.connection() as c:
            settle(self, c)
            # report-ready task runs settle their queued deliveries through
            # advance(); review-mode runs waiting for approval are a no-op there.
            runs = c.execute("""SELECT r.run_id FROM automation_runs r WHERE r.status IN ('pending','running','report_ready')
                AND NOT EXISTS (SELECT 1 FROM automation_jobs j WHERE j.run_id=r.run_id
                    AND j.status IN ('pending','running','uncertain'))""").fetchall()
            candidates = c.execute(
                "SELECT * FROM automations WHERE enabled=TRUE"
            ).fetchall()
            source = c.execute(
                "SELECT ingestion_id,completed_at,counters FROM ingestion_runs WHERE status='succeeded' AND source_kind IN ('customer360_workspace','customer360_generated_workspace','customer360_calls_workspace') ORDER BY completed_at DESC LIMIT 1"
            ).fetchone()
        for run in runs:
            self.advance(run["run_id"])
        for a in candidates:
            definition = a["definition"]
            key = None
            if (
                definition["trigger"] == "cron"
                and a["next_run_at"]
                and a["next_run_at"] <= now()
            ):
                key = "cron:" + a["next_run_at"].isoformat()
            elif (
                definition["trigger"] == "data_update"
                and source
                and source["ingestion_id"] != a["last_source_id"]
                and source["completed_at"] > a["created_at"]
                and self._relevant_update(a, source)
            ):
                key = "data:" + source["ingestion_id"]
            if key:
                try:
                    self.create_run(a["owner_id"], a["automation_id"], key, scheduled_revision=a["revision"])
                except (PermissionError, ValueError):
                    continue

    def worker_status(self, worker_id, metrics):
        with self.db.connection() as c:
            c.execute(
                """INSERT INTO automation_worker_status (worker_id,heartbeat_at,metrics) VALUES (%s,now(),%s)
                ON DUPLICATE KEY UPDATE heartbeat_at=now(),metrics=VALUES(metrics)""",
                (worker_id, metrics),
            )

    def workers(self, actor):
        access = self.grant(actor)
        if not ({AUTOMATIONS_MANAGE, "access.manage"} & access.permissions):
            raise PermissionError("Automation permission is required.")
        with self.db.connection() as c:
            return c.execute(
                "SELECT * FROM automation_worker_status WHERE heartbeat_at>now()-INTERVAL 5 MINUTE"
            ).fetchall()

    def action(self, actor, run_id, action, *, unpause=False):
        with self.db.connection() as c:
            run = c.execute(
                "SELECT * FROM automation_runs WHERE run_id=%s", (run_id,)
            ).fetchone()
        if not run:
            raise KeyError("Run not found.")
        self.get(actor, run["automation_id"])
        if run["definition"].get("selection") is not None:
            raise ValueError("Historical runs are read-only.")
        if action == "approve_go":
            # The portal's entry to the same originator review path used in chat.
            return self.approve_go(actor, run_id)
        with self.db.connection() as c:
            run = c.execute(
                "SELECT * FROM automation_runs WHERE run_id=%s FOR UPDATE", (run_id,)
            ).fetchone()
            if action == "resume":
                _require_permission(c, actor, execution_permission(run["definition"]))
            if action in {"pause", "resume"}:
                c.execute(
                    "UPDATE automation_runs SET paused=%s WHERE run_id=%s",
                    (action == "pause", run_id),
                )
            elif action == "cancel":
                active = c.execute(
                    "SELECT 1 FROM automation_jobs WHERE run_id=%s AND status IN ('running','uncertain') LIMIT 1",
                    (run_id,),
                ).fetchone()
                if active:
                    raise ValueError(
                        "Pause and wait for active work to stop before cancelling."
                    )
                c.execute(
                    "UPDATE automation_jobs SET status='cancelled' WHERE run_id=%s AND status='pending'",
                    (run_id,),
                )
                c.execute(
                    "UPDATE automation_runs SET status='cancelled',completed_at=now() WHERE run_id=%s",
                    (run_id,),
                )
            elif action == "approve_delivery":
                self.grant(actor).require(execution_permission(run["definition"]))
                self._release_task_delivery(c, run)
            elif action == "retry_stopped":
                _require_permission(c, actor, execution_permission(run["definition"]))
                active = c.execute(
                    """SELECT 1 FROM automation_jobs j JOIN automation_worker_status w ON w.worker_id=j.worker_id
                    WHERE j.run_id=%s AND j.status='uncertain' AND w.heartbeat_at>now()-INTERVAL 2 MINUTE LIMIT 1""",
                    (run_id,),
                ).fetchone()
                if active:
                    raise ValueError(
                        "The uncertain worker is still connected. Stop and inspect that worker first."
                    )
                c.execute(
                    "UPDATE automation_jobs SET status='pending',claim_token=NULL,error=NULL WHERE run_id=%s AND status='uncertain'",
                    (run_id,),
                )
                c.execute(
                    "UPDATE automation_runs SET status='pending',completed_at=NULL WHERE run_id=%s",
                    (run_id,),
                )
            elif action == "retry_failed":
                self.grant(actor).require(execution_permission(run["definition"]))
                if unpause and run["status"] == "waiting_for_data":
                    # Waiting is a settled task attempt, not a failed job. An
                    # explicit chat continuation reuses that same job/session.
                    c.execute("SELECT automation_id FROM automations WHERE automation_id=%s FOR UPDATE",
                              (run["automation_id"],)).fetchone()
                    if c.execute("SELECT 1 FROM automation_runs WHERE automation_id=%s AND run_id<>%s "
                                 "AND status IN ('pending','running','awaiting_go') LIMIT 1",
                                 (run["automation_id"], run_id)).fetchone():
                        raise ValueError("Another run is active; finish or pause and resolve it before continuing this waiting run.")
                    if c.execute("SELECT 1 FROM automation_jobs WHERE run_id=%s "
                                 "AND status IN ('pending','running','uncertain') LIMIT 1", (run_id,)).fetchone():
                        raise ValueError("This run still has active or uncertain work; inspect it before continuing.")
                    task = task_record(c, run_id, lock=True)
                    if not task:
                        raise ValueError("Waiting run has no task to continue.")
                    _audit(c, actor_principal_id=actor, target_principal_id=actor,
                           event_type="automation_waiting_resumed",
                           details={"run_id": run_id, "job_id": task["job_id"],
                                    "previous_outcome": (task.get("result") or {}).get("run_state")})
                    # Keep saved packages/counters; require a fresh outcome. The
                    # old waiting status must not settle the resumed attempt.
                    updated = c.execute("UPDATE automation_jobs SET status='pending',claim_token=NULL,error=NULL,"
                                        "completed_at=NULL,retry_at=NULL,"
                                        "result=JSON_REMOVE(result,'$.run_state.status') "
                                        "WHERE job_id=%s AND status='completed'", (task["job_id"],))
                    if updated.rowcount != 1:
                        raise ValueError("Waiting task is not safely completed; inspect its current state.")
                if unpause:
                    # Chat resume must release the pause and retry under the same
                    # run lock/transaction. Dashboard retry alone keeps its pause.
                    c.execute(
                        "UPDATE automation_runs SET paused=FALSE WHERE run_id=%s",
                        (run_id,),
                    )
                c.execute(
                    "UPDATE automation_jobs SET status='pending',claim_token=NULL,error=NULL WHERE run_id=%s AND status IN ('failed','interrupted')",
                    (run_id,),
                )
                if c.execute(
                    "SELECT 1 FROM automation_jobs WHERE run_id=%s AND phase='task' AND status='pending'",
                    (run_id,),
                ).fetchone():
                    c.execute(
                        "UPDATE automation_runs SET status='pending',completed_at=NULL WHERE run_id=%s",
                        (run_id,),
                    )
                # Otherwise only delivery is retried and the run stays
                # report-ready, so later scheduled runs are never blocked.
                _audit(
                    c,
                    actor_principal_id=actor,
                    target_principal_id=actor,
                    event_type="automation_run_action",
                    details={"run_id": run_id, "action": action,
                             **({"unpause": True} if unpause else {})},
                )
                return {"status": "updated"}
            else:
                raise ValueError(
                    "Delivery approval is not available before report verification."
                )
            _audit(
                c,
                actor_principal_id=actor,
                target_principal_id=actor,
                event_type="automation_run_action",
                details={"run_id": run_id, "action": action},
            )
        return {"status": "updated"}

    def report(self, report_id):
        with self.db.connection() as c:
            row = c.execute(
                """SELECT j.*,a.owner_id,a.corp_id,r.automation_id,r.definition FROM automation_jobs j
                JOIN automation_runs r ON r.run_id=j.run_id JOIN automations a ON a.automation_id=r.automation_id
                WHERE j.job_id=%s AND j.phase='report' AND j.status='completed'""",
                (report_id,),
            ).fetchone()
        if not row:
            raise KeyError("Completed report not found.")
        return row

    def validate_report_access(self, report, principal=None):
        recipient = self.destination(
            report["corp_id"], report["payload"]["destination"]
        )
        owner = self.execution_access(report["owner_id"], report.get("definition", {}), report["corp_id"])
        target = self.grant(recipient["principal_id"])
        restrictions = (owner,) if principal is None else (owner, self.grant(principal))
        access = replace(target, restrictions=restrictions)
        clause, params = _customer_scope(access, alias="c")
        with self.db.connection() as c:
            excluded = c.execute(
                f"""SELECT 1 FROM automation_report_members m LEFT JOIN customers c ON c.record_id=m.record_id
                WHERE m.job_id=%s AND (c.record_id IS NULL OR NOT COALESCE(({clause}),FALSE)) LIMIT 1""",
                (report["job_id"], *params),
            ).fetchone()
        if excluded:
            raise PermissionError(
                "Access or ownership changed since this report was generated. Regenerate the report before viewing or sending it."
            )
        return recipient

    def reports(self, actor, run_id):
        with self.db.connection() as c:
            run = c.execute(
                "SELECT automation_id FROM automation_runs WHERE run_id=%s", (run_id,)
            ).fetchone()
            ids = c.execute(
                "SELECT job_id FROM automation_jobs WHERE run_id=%s AND phase='report' AND status='completed'",
                (run_id,),
            ).fetchall()
        if not run:
            raise KeyError("Run not found.")
        self.get(actor, run["automation_id"])
        reports = []
        for row in ids:
            report = self.report(row["job_id"])
            recipient = self.validate_report_access(report, actor)
            reports.append(
                {
                    "job_id": report["job_id"],
                    "destination": {
                        **report["payload"]["destination"],
                        "display_name": recipient["display_name"],
                    },
                    **report["result"],
                }
            )
        return reports

    def delivery(self, job_id, token):
        job = self.claimed(job_id, token)
        if job["phase"] != "deliver":
            raise ValueError("Not a delivery job.")
        if job.get("batch_id"):
            from .chat_delivery import delivery
            data = delivery(self, job)
        else:
            if not job["payload"].get("task"):
                raise ValueError("Historical report deliveries are read-only.")
            data = self._task_delivery(job)
        from .detail_packages import materialize_delivery
        data = materialize_delivery(self, job, data)
        from .card_bank_packages import materialize_bank
        return materialize_bank(self, job, data)

    def delivery_part(self, job_id, token, part, accepted=False, not_sent=False):
        data = self.delivery(job_id, token)
        valid = {"markdown", *(str(i) for i in range(len(data["report"]["files"])))}
        if data.get("table_target"):
            valid.add("table_receipt")
        if part not in valid:
            raise ValueError("Unknown report part.")
        with self.db.connection() as c:
            c.execute(
                "SELECT job_id FROM automation_jobs WHERE job_id=%s FOR UPDATE",
                (job_id,),
            ).fetchone()
            previous = c.execute(
                "SELECT status FROM automation_deliveries WHERE job_id=%s AND part_key=%s",
                (job_id, part),
            ).fetchone()
            if not_sent:
                if accepted or not part.isdigit() or not previous:
                    raise ValueError("Only a claimed file can be reported as not sent.")
                if previous["status"] == "accepted":
                    return {"status": "accepted"}
                c.execute("UPDATE automation_deliveries SET status='not_sent' WHERE job_id=%s AND part_key=%s",
                          (job_id, part))
                return {"status": "not_sent"}
            if accepted:
                if not previous:
                    raise ValueError("Delivery was not claimed.")
                c.execute(
                    "UPDATE automation_deliveries SET status='accepted',accepted_at=now() WHERE job_id=%s AND part_key=%s",
                    (job_id, part),
                )
                return {"status": "accepted"}
            if previous:
                if previous["status"] == "accepted":
                    return {"status": "accepted"}
                if previous["status"] == "not_sent":
                    c.execute("UPDATE automation_deliveries SET status='sending' WHERE job_id=%s AND part_key=%s",
                              (job_id, part))
                    return {"status": "claimed"}
                raise ValueError(
                    "Previous delivery is unconfirmed; automatic resend is blocked."
                )
            c.execute(
                "INSERT INTO automation_deliveries (job_id,part_key) VALUES (%s,%s)",
                (job_id, part),
            )
        return {"status": "claimed"}

    def task_deliverable(self, c, job):
        """Agent-selected finding rows for an approved task recipient.

        The first delivery attempt freezes the authorized customer set into
        automation_report_members; later attempts re-validate that exact set
        against current owner access and reload exactly those findings, so an
        artifact never silently changes content between attempts.
        """
        recipient = self.destination(job["corp_id"], job["payload"]["destination"])
        owner = self.execution_access(job["owner_id"], job["definition"], job["corp_id"])
        clause, params = _customer_scope(owner, alias="c")
        locked = c.execute(
            "SELECT payload FROM automation_jobs WHERE job_id=%s FOR UPDATE",
            (job["job_id"],),
        ).fetchone()
        payload = dict(locked["payload"])
        if not payload.get("scope_frozen"):
            rows = c.execute(
                f"""SELECT f.finding_id,f.record_id,f.payload FROM automation_findings f
                JOIN customers c ON c.record_id=f.record_id
                WHERE f.run_id=%s AND {clause} ORDER BY f.record_id,f.finding_id""",
                (job["run_id"], *params),
            ).fetchall()
            for record_id in {row["record_id"] for row in rows}:
                c.execute(
                    "INSERT IGNORE INTO automation_report_members (job_id,record_id) VALUES (%s,%s)",
                    (job["job_id"], record_id),
                )
            payload["scope_frozen"] = True
            c.execute(
                "UPDATE automation_jobs SET payload=%s WHERE job_id=%s",
                (payload, job["job_id"]),
            )
            return recipient, rows
        members = [
            row["record_id"]
            for row in c.execute(
                "SELECT record_id FROM automation_report_members WHERE job_id=%s",
                (job["job_id"],),
            ).fetchall()
        ]
        excluded = c.execute(
            f"""SELECT 1 FROM automation_report_members m LEFT JOIN customers c ON c.record_id=m.record_id
            WHERE m.job_id=%s AND (c.record_id IS NULL OR NOT COALESCE(({clause}),FALSE)) LIMIT 1""",
            (job["job_id"], *params),
        ).fetchone()
        if excluded:
            raise PermissionError(
                "Access or ownership changed since this delivery was prepared. Inspect the run before retrying it."
            )
        if not members:
            return recipient, []
        rows = c.execute(
            "SELECT f.finding_id,f.record_id,f.payload FROM automation_findings f WHERE f.run_id=%s AND f.record_id IN ("
            + ",".join("%s" for _ in members)
            + ") ORDER BY f.record_id,f.finding_id",
            (job["run_id"], *members),
        ).fetchall()
        return recipient, rows

    def _task_delivery(self, job):
        definition = job["definition"]
        with self.db.connection() as c:
            recipient, rows = self.task_deliverable(c, job)
            task = task_record(c, job["run_id"])
        run_state = (((task or {}).get("result") or {}).get("run_state")) or {}
        with self.db.connection() as c:
            payload = c.execute("SELECT payload FROM automation_jobs WHERE job_id=%s", (job["job_id"],)).fetchone()["payload"]
        report = payload.get("authored_report")
        if report is not None and report.get("record_ids"):
            from .routing import require_delivery_responsibility
            with self.db.connection() as c:
                require_delivery_responsibility(c, job["automation_id"], report.get("record_ids", []))
        if report is None:
            raise ValueError("This delivery has no saved package; prepare it in the run session before queuing delivery.")
        from .automation_reporting import mention_targets
        at_users = mention_targets(self, job, report.get("mentions"))
        if at_users:
            report = {**report, "mention_targets": at_users}
        contract = definition.get("table_target_contract") or {}
        return {
            "task": True,
            "kind": job["payload"]["destination"]["kind"],
            "target": recipient,
            "report": report,
            "rows": [
                {"record_id": row["record_id"], "payload": row["payload"]}
                for row in rows
            ],
            "table_target": not payload.get("ready_card") and bool(definition.get("table_target_id"))
            and contract.get("destination") == job["payload"]["destination"],
        }

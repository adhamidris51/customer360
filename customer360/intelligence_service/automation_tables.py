"""Approved AI Table destinations and direct publication of saved call results."""

import hashlib
import json
import uuid
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from .dingtalk_sso import DingTalkSsoClient
from .dingtalk_tables import DingTalkTables, TableApiError, check_fields, same_values, timestamp, validate_field_definitions


def register_target(service, actor, value):
    """Explicit operator configuration, protected by the existing access and audit."""
    from .database import _audit
    service.grant(actor).require("automations.manage")
    corp = service.db.settings.dingtalk_corp_id
    required = {"target_id", "display_name", "destination", "config", "months", "enabled"}
    if set(value) != required or not isinstance(value["enabled"], bool):
        raise ValueError("Invalid table target configuration.")
    service.destination(corp, value["destination"])
    config = value["config"]
    ZoneInfo(config["timezone"])
    for key in ("operator_staff_id", "workspace_id", "parent_node_id", "title_format"):
        if not isinstance(config.get(key), str) or not config[key].strip():
            raise ValueError("Missing destination configuration: " + key)
    fields = config["fields"]
    validate_field_definitions(fields)
    by_name = {field["name"]: field for field in fields}
    if not fields or len(by_name) != len(fields):
        raise ValueError("Table field names must be unique.")
    for key, kind in (("key_field", "text"), ("record_field", "text"), ("date_field", "date")):
        if by_name.get(config.get(key), {}).get("type") != kind:
            raise ValueError("Invalid identity/date field: " + key)
    if not config.get("routes") or any(not route.get("match") or not route.get("sheet") for route in config["routes"]):
        raise ValueError("Configure explicit metadata routes and table names.")
    with service.db.connection() as c:
        old = c.execute("SELECT * FROM automation_table_targets WHERE target_id=%s FOR UPDATE", (value["target_id"],)).fetchone(json_columns=("config", "months", "destination"))
        if old and old["corp_id"] != corp:
            raise PermissionError("Destination belongs to another organization.")
        # Existing verified month locations are not discarded by a config update.
        months = {**(old["months"] if old else {}), **value["months"]}
        c.execute("""INSERT INTO automation_table_targets
            (target_id,corp_id,display_name,destination,config,months,enabled) VALUES (%s,%s,%s,%s,%s,%s,%s)
            ON DUPLICATE KEY UPDATE display_name=VALUES(display_name),destination=VALUES(destination),
            config=VALUES(config),months=VALUES(months),enabled=VALUES(enabled),updated_at=now()""",
            (value["target_id"], corp, value["display_name"], value["destination"], config, months, value["enabled"]))
        _audit(c, actor_principal_id=actor, target_principal_id=None,
               event_type="automation.table_target_changed", details={"before": old, "after": value})


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()).hexdigest()


def route_for(metadata, routes):
    # A configured advisor prefix is a reporting rule, not repaired source data.
    routing = {**metadata, "agent_prefix": str(metadata.get("agent_name") or "").partition("-")[0]}
    matches = {route["sheet"] for route in routes if all(routing.get(key) == value for key, value in route["match"].items())}
    if len(matches) != 1:
        raise ValueError("Call does not have exactly one approved destination route.")
    return matches.pop()


class AutomationTables:
    def __init__(self, service, client_factory=None):
        self.service, self.db = service, service.db
        self.client_factory = client_factory or self._client

    def _client(self, config):
        settings = self.db.settings
        return DingTalkTables(DingTalkSsoClient(corp_id=settings.dingtalk_corp_id,
            app_key=settings.dingtalk_app_key, app_secret=settings.dingtalk_app_secret), config["operator_staff_id"])

    def choices(self, corp_id):
        with self.db.connection() as c:
            rows = c.execute("SELECT target_id,display_name,destination,enabled FROM automation_table_targets WHERE corp_id=%s ORDER BY display_name", (corp_id,)).fetchall(json_columns=("destination",))
        return rows

    def target(self, corp_id, target_id):
        with self.db.connection() as c:
            row = c.execute("SELECT * FROM automation_table_targets WHERE corp_id=%s AND target_id=%s", (corp_id, target_id)).fetchone(json_columns=("config", "months", "destination"))
        if not row:
            raise ValueError("Select a registered AI Table destination.")
        self.service.destination(corp_id, row["destination"])
        return row


    def task_contract(self, corp_id, definition):
        """Frozen findings-target contract for a task run."""
        if not definition.get("table_target_id"):
            return None
        target = self.target(corp_id, definition["table_target_id"])
        if target["destination"] not in definition.get("destinations", []):
            raise ValueError("Include the AI Table's approved reporting audience in recipients.")
        config = target["config"]
        return {"target_id": target["target_id"], "display_name": target["display_name"],
                "destination": target["destination"], "fields": config["fields"],
                "key_field": config["key_field"], "record_field": config["record_field"],
                "date_field": config["date_field"], "timezone": config["timezone"],
                "routes": config["routes"]}

    def publish_job(self, job_id, token):
        job = self.service.claimed(job_id, token)
        if job["phase"] != "deliver" or not job["payload"].get("task"):
            raise ValueError("Only task deliveries can publish findings.")
        return self.publish_findings(job)

    def publish_findings(self, job):
        """Publish a task run's recipient-scoped findings."""
        from .database import _audit

        definition = job["definition"]
        contract = definition.get("table_target_contract") or {}
        if not definition.get("table_target_id") or not contract:
            raise ValueError("This run has no AI Table findings target.")
        if contract["destination"] != job["payload"]["destination"]:
            raise PermissionError("This delivery is not addressed to the table's approved audience.")
        if self.task_contract(job["corp_id"], definition) != contract:
            raise ValueError("The table contract changed; prepare and approve the updated workflow.")
        target = self.target(job["corp_id"], definition["table_target_id"])
        if not target["enabled"]:
            raise ValueError("AI Table publisher is awaiting verified application access.")
        with self.db.connection() as c:
            # The same frozen recipient scope as the delivered artifact.
            _, rows = self.service.task_deliverable(c, job)
        if not rows:
            with self.db.connection() as c:
                _audit(c, actor_principal_id=None, target_principal_id=None,
                       event_type="automation.table_publish_skipped",
                       details={"run_id": job["run_id"], "target_id": target["target_id"],
                                "reason": "no scoped findings"})
            return {"complete": True, "skipped": True, "counts": [], "links": []}
        lock = "customer360-table-" + digest(target["target_id"])[:40]
        # A connection-scoped advisory lock serializes only this external target;
        # no transaction row locks are held across DingTalk network operations.
        with self.db.connection() as locked:
            if not locked.execute("SELECT GET_LOCK(%s,0) acquired", (lock,)).fetchone()["acquired"]:
                return {"complete": False, "busy": True}
            try:
                self._publish_finding_page(job, target, self.client_factory(target["config"]))
            finally:
                locked.execute("SELECT RELEASE_LOCK(%s)", (lock,))
        remaining = self._finding_rows(job)
        with self.db.connection() as c:
            counts = c.execute("SELECT status,COUNT(*) count FROM automation_table_finding_results WHERE run_id=%s GROUP BY status", (job["run_id"],)).fetchall()
            months = c.execute("SELECT DISTINCT month FROM automation_table_finding_results WHERE run_id=%s ORDER BY month", (job["run_id"],)).fetchall()
        return {"complete": not remaining, "counts": counts,
                "links": [{"month": row["month"], "url": target["months"][row["month"]]["url"]} for row in months]}

    def _record_finding_result(self, job, target, item, status, ids=(), detail=None):
        with self.db.connection() as c:
            c.execute("""INSERT INTO automation_table_finding_results
                (run_id,finding_id,target_id,month,finding_key,status,payload_hash,record_ids,detail)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON DUPLICATE KEY UPDATE status=VALUES(status),record_ids=VALUES(record_ids),detail=VALUES(detail),updated_at=now()""",
                (job["run_id"], item["finding_id"], target["target_id"], item["month"], item["finding_key"], status, digest(item["fields"]), list(ids), detail))

    def _finding_rows(self, job):
        with self.db.connection() as c:
            members = [row["record_id"] for row in c.execute(
                "SELECT record_id FROM automation_report_members WHERE job_id=%s", (job["job_id"],)).fetchall()]
            if not members:
                return []
            return c.execute(
                """SELECT f.finding_id,f.record_id,f.payload FROM automation_findings f
                LEFT JOIN automation_table_finding_results p ON p.finding_id=f.finding_id
                WHERE f.run_id=%s AND f.record_id IN (""" + ",".join("%s" for _ in members) + """)
                AND p.finding_id IS NULL ORDER BY f.finding_id LIMIT 100""",
                (job["run_id"], *members)).fetchall()

    def _finding_item(self, row, target):
        config = target["config"]
        payload = row["payload"]
        if not isinstance(payload, dict):
            raise ValueError("A finding payload must be a JSON object.")
        values = {field["name"]: payload.get(field["name"]) for field in config["fields"]}
        check_fields(values, config["fields"])
        if str(values[config["record_field"]]) != row["record_id"]:
            raise ValueError("Finding table identity differs from its saved customer.")
        key = values[config["key_field"]]
        if not isinstance(key, str) or not key.strip():
            raise ValueError("Finding table key must be a non-empty string.")
        month = datetime.fromtimestamp(timestamp(values[config["date_field"]]) / 1000, timezone.utc).astimezone(ZoneInfo(config["timezone"])).strftime("%Y-%m")
        sheet = route_for({**payload, "record_id": row["record_id"]}, config["routes"])
        return {"finding_id": row["finding_id"], "finding_key": key, "month": month, "sheet": sheet, "fields": values}

    def _publish_finding_page(self, job, target, client):
        with self.db.connection() as c:
            unfinished = c.execute("SELECT * FROM automation_table_batches WHERE report_id=%s AND target_id=%s AND status IN ('prepared','submitted') ORDER BY updated_at LIMIT 1",
                (job["job_id"], target["target_id"])).fetchone()
        if unfinished:
            self._write_finding_batch(job, target, client, unfinished)
            return
        items = [self._finding_item(row, target) for row in self._finding_rows(job)]
        if not items:
            return
        # One native batch uses one month/table. The next request resumes remaining
        # rows from durable receipts, not an offset or an in-memory cursor.
        first = items[0]
        items = [item for item in items if (item["month"], item["sheet"]) == (first["month"], first["sheet"])]
        info = self.month(target, first["month"], client)
        base = info["base_id"]
        sheet = self.sheets(target, base, client)[first["sheet"]]
        fields = target["config"]["fields"]
        actual = {field["name"]: field for field in client.fields(base, sheet)}
        for field in fields:
            found = actual.get(field["name"])
            if not found or found["type"] != field["type"]:
                raise ValueError("Destination field missing or incompatible: " + field["name"])
            if field["type"] in {"singleSelect", "multipleSelect"}:
                required = {choice["name"] for choice in field.get("property", {}).get("choices", [])}
                available = {choice["name"] for choice in found.get("property", {}).get("choices", [])}
                if not required <= available:
                    raise ValueError("Destination choices changed for " + field["name"])
        key = target["config"]["key_field"]
        existing = client.records(base, sheet, key, [item["finding_key"] for item in items])
        pending = []
        for item in items:
            matches = [record for record in existing if record["fields"].get(key) == item["finding_key"]]
            if matches:
                same = len(matches) == 1 and same_values(item["fields"], matches[0]["fields"], fields)
                self._record_finding_result(job, target, item, "verified" if same else "conflict", [r["id"] for r in matches],
                    None if same else "Existing rows preserved; content differs or key is duplicated.")
            else:
                pending.append(item)
        if not pending:
            return
        batch_id = digest({"delivery": job["job_id"], "target": target["target_id"], "items": pending})
        with self.db.connection() as c:
            c.execute("""INSERT IGNORE INTO automation_table_batches
                (batch_id,report_id,target_id,client_token,payload) VALUES (%s,%s,%s,%s,%s)""",
                (batch_id, job["job_id"], target["target_id"], str(uuid.uuid4()), {"base": base, "sheet": sheet, "items": pending}))
            batch = c.execute("SELECT * FROM automation_table_batches WHERE batch_id=%s", (batch_id,)).fetchone()
        self._write_finding_batch(job, target, client, batch)

    def _write_finding_batch(self, job, target, client, batch):
        # Recover the immutable original body/token before creating another batch.
        # Partial readback must not produce a new token for the remaining subset.
        base, sheet = batch["payload"]["base"], batch["payload"]["sheet"]
        pending, batch_id = batch["payload"]["items"], batch["batch_id"]
        key, fields = target["config"]["key_field"], target["config"]["fields"]
        existing = client.records(base, sheet, key, [item["finding_key"] for item in pending])
        conflicts = []
        for item in pending:
            matches = [record for record in existing if record["fields"].get(key) == item["finding_key"]]
            if matches and (len(matches) != 1 or not same_values(item["fields"], matches[0]["fields"], fields)):
                conflicts.append((item, matches))
        if conflicts:
            # Do not replay a body that could insert another row for a concurrently
            # edited key. Retain every unresolved item explicitly for reconciliation.
            for item in pending:
                matches = [record for record in existing if record["fields"].get(key) == item["finding_key"]]
                identical = len(matches) == 1 and same_values(item["fields"], matches[0]["fields"], fields)
                status = "verified" if identical else "conflict" if matches else "unconfirmed"
                self._record_finding_result(job, target, item, status, [r["id"] for r in matches],
                    None if identical else "Concurrent row change: preserved; review original batch before retrying.")
            with self.db.connection() as c:
                c.execute("UPDATE automation_table_batches SET status='needs_review',updated_at=now() WHERE batch_id=%s", (batch_id,))
            return
        all_present = all(any(record["fields"].get(key) == item["finding_key"] for record in existing) for item in pending)
        try:
            ids = [] if all_present else client.insert(base, sheet, [item["fields"] for item in pending], batch["client_token"])
        except TableApiError as error:
            if not error.retryable and error.code != "invalidRequest.duplicateClientToken":
                raise
            ids = []  # Reconcile the durable attempt; never generate a new token.
        with self.db.connection() as c:
            c.execute("UPDATE automation_table_batches SET status='submitted',remote_ids=%s,updated_at=now() WHERE batch_id=%s", (ids, batch_id))
        readback = existing if all_present else client.records(base, sheet, key, [item["finding_key"] for item in pending])
        for item in pending:
            matches = [record for record in readback if record["fields"].get(key) == item["finding_key"]]
            if len(matches) != 1 or not same_values(item["fields"], matches[0]["fields"], fields):
                raise TableApiError("write_readback_unconfirmed", retryable=True)
            self._record_finding_result(job, target, item, "verified", [matches[0]["id"]])
        with self.db.connection() as c:
            c.execute("UPDATE automation_table_batches SET status='verified',updated_at=now() WHERE batch_id=%s", (batch_id,))

    def month(self, target, month, client):
        """Called under the target publication lock; uncertain creates are discovered."""
        known = target["months"].get(month)
        if known and known.get("base_id"):
            return known
        config = target["config"]
        title = config["title_format"].format(year=month[:4], month=month[5:])
        matches = [node for node in client.children(config["parent_node_id"]) if node["name"] == title]
        if len(matches) > 1:
            raise ValueError("Multiple monthly documents have the expected name; select the correct destination.")
        if matches:
            if matches[0].get("extension") != "able":
                raise ValueError("The monthly name belongs to a different document type; select the correct destination.")
            info = {"base_id": matches[0]["nodeId"], "url": matches[0]["url"]}
        else:
            if known and known.get("creating"):
                raise ValueError("Monthly document creation is unconfirmed; reconcile it before another create.")
            target["months"][month] = {"creating": True}
            self._save_months(target)
            value = client.create_month(config["workspace_id"], config["parent_node_id"], title)
            info = {"base_id": value["dentryUuid"], "url": value["url"]}
        target["months"][month] = info
        self._save_months(target)
        return info

    def _save_months(self, target):
        with self.db.connection() as c:
            c.execute("UPDATE automation_table_targets SET months=%s,updated_at=now() WHERE target_id=%s", (target["months"], target["target_id"]))

    def sheets(self, target, base, client):
        by_name = {sheet["name"]: sheet["id"] for sheet in client.sheets(base)}
        for name in dict.fromkeys(route["sheet"] for route in target["config"]["routes"]):
            if name not in by_name:
                # A lost create response is reconciled by name on the next attempt.
                by_name[name] = client.create_sheet(base, name, target["config"]["fields"])["id"]
        return by_name

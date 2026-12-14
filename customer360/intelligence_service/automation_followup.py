"""Shared management context with separately authorized chat report access."""


def chat_destination(service, identity):
    if identity.corp_id != service.db.settings.dingtalk_corp_id:
        raise PermissionError("Organization is not authorized.")
    if identity.conversation_type == "2":
        destination = {"kind": "group", "id": identity.conversation_id}
    else:
        with service.db.connection() as c:
            person = c.execute(
                "SELECT principal_id FROM dingtalk_identities WHERE corp_id=%s AND staff_id=%s",
                (identity.corp_id, identity.staff_id),
            ).fetchone()
        if not person:
            raise PermissionError("Employee access is required.")
        destination = {"kind": "employee", "id": person["principal_id"]}
    service.destination(identity.corp_id, destination)
    return destination


def report_for_chat(service, identity, report_id):
    destination = chat_destination(service, identity)
    report = service.report(report_id)
    origin = report["definition"].get("origin", {})
    if (report["corp_id"] != identity.corp_id
            or origin.get("conversation_id") != identity.conversation_id
            or any(origin.get(key) != value for key, value in destination.items())
            or report["payload"]["destination"] != destination):
        raise PermissionError("Report does not belong to this chat.")
    if destination["kind"] == "group":
        # Completion of all deliverable parts establishes both approval and delivery.
        # A review-ready group report must never enter the shared chat workspace.
        with service.db.connection() as c:
            delivered = c.execute(
                """SELECT 1 FROM automation_jobs WHERE run_id=%s AND phase='deliver'
                AND status='completed' AND CAST(JSON_UNQUOTE(JSON_EXTRACT(payload,'$.report_id')) AS BINARY)=%s LIMIT 1""",
                (report["run_id"], report_id),
            ).fetchone()
        if not delivered:
            raise PermissionError("This group report has not completed approved delivery.")
    elif report["owner_id"] != destination["id"]:
        raise PermissionError("Report belongs to another employee.")
    service.validate_report_access(report)
    return report


def chat_runs(service, identity, after=""):
    destination = chat_destination(service, identity)
    with service.db.connection() as c:
        actor = _requesting_actor(c, identity)
        can_manage = bool(actor and "automations.manage" in service.grant(actor).permissions)
        origin_clause = "" if can_manage else """
            AND CAST(JSON_UNQUOTE(JSON_EXTRACT(r.definition,'$.origin.conversation_id')) AS BINARY)=%s
            AND CAST(JSON_UNQUOTE(JSON_EXTRACT(r.definition,'$.origin.kind')) AS BINARY)=%s
            AND CAST(JSON_UNQUOTE(JSON_EXTRACT(r.definition,'$.origin.id')) AS BINARY)=%s"""
        origin_params = () if can_manage else (identity.conversation_id, destination["kind"], destination["id"])
        if not can_manage and destination["kind"] == "employee":
            # Task ownership links private runs to chat; task origins intentionally
            # need no DingTalk conversation ID. Keep case-engine matching intact.
            origin_clause = """
                AND ((CAST(JSON_UNQUOTE(JSON_EXTRACT(r.definition,'$.origin.conversation_id')) AS BINARY)=%s
                AND CAST(JSON_UNQUOTE(JSON_EXTRACT(r.definition,'$.origin.kind')) AS BINARY)=%s
                AND CAST(JSON_UNQUOTE(JSON_EXTRACT(r.definition,'$.origin.id')) AS BINARY)=%s)
                OR (a.owner_id=%s AND (JSON_EXTRACT(r.definition,'$.selection') IS NULL
                    OR CAST(JSON_TYPE(JSON_EXTRACT(r.definition,'$.selection')) AS BINARY)='NULL')))"""
            origin_params += (actor,)
        rows = c.execute(
            """SELECT r.run_id,r.automation_id,r.status,r.created_at,r.started_at,r.completed_at,
            r.since_at,r.through_at,r.definition,a.owner_id,
            a.revision current_revision,JSON_UNQUOTE(JSON_EXTRACT(a.definition,'$.plan_job_id')) saved_plan_job_id
            FROM automation_runs r JOIN automations a ON a.automation_id=r.automation_id
            WHERE a.corp_id=%s AND r.run_id>%s""" + origin_clause + " ORDER BY r.run_id LIMIT 25",
            (identity.corp_id, after, *origin_params),
        ).fetchall()
        for row in rows:
            if row["definition"].get("selection") is None and destination["kind"] == "employee":
                try:
                    row.update(service.task_outcome(c, {**row, "name": row["definition"]["name"]}, actor))
                except PermissionError:
                    # Shared management metadata does not authorize private results.
                    row["outcome_unavailable"] = "Detailed outcome requires the owner's current report access."
            definition = row.pop("definition")
            saved_plan_id = row.pop("saved_plan_job_id")
            row["definition_revision"] = definition.get("revision")
            row["name"] = definition["name"]
            row.pop("owner_id")
            row["can_revise"] = can_manage and definition.get("selection") is None
            plan = c.execute(
                "SELECT job_id,result FROM automation_jobs WHERE run_id=%s AND phase='plan' AND status='completed' LIMIT 1",
                (row["run_id"],),
            ).fetchone()
            if plan:
                selection = c.execute("SELECT payload FROM automation_jobs WHERE run_id=%s AND phase='preview' LIMIT 1", (row["run_id"],)).fetchone()
                row["review"] = {
                    "plan": plan["result"]["plan"],
                    "instructions": definition["instructions"],
                    "selection_description": definition.get("selection_description"),
                    "output_instructions": definition["output_instructions"],
                    "skill_ids": definition.get("skill_ids", []),
                    "execution_mode": definition.get("execution_mode", "investigation"),
                    "analysis_instructions": definition.get("analysis_instructions", ""),
                    "destinations": definition["destinations"],
                    "trigger": definition["trigger"], "timezone": definition["timezone"],
                    "cron": definition.get("cron"), "ready": row["status"] == "plan_ready",
                    "is_saved_plan": saved_plan_id == plan["job_id"],
                    "selection_window": selection["payload"].get("selection_window") if selection else None,
                    "cohort_count": c.execute(
                        "SELECT COUNT(*) n FROM automation_jobs WHERE run_id=%s AND phase='cohort'",
                        (row["run_id"],),
                    ).fetchone()["n"] if row["status"] == "plan_ready" else None,
                    "approval": "Historical preparation only. This workflow is read-only; create new tasks in chat. Separate run records show its past executions.",
                }
            ids = c.execute(
                "SELECT job_id FROM automation_jobs WHERE run_id=%s AND phase='report' AND status='completed' ORDER BY job_id",
                (row["run_id"],),
            ).fetchall()
            row["report_ids"] = []
            for item in ids:
                try:
                    report_for_chat(service, identity, item["job_id"])
                except PermissionError:
                    continue
                row["report_ids"].append(item["job_id"])
    destinations = []
    automations = []
    if not after and can_manage:
        automations = [{"automation_id": a["automation_id"], "name": a["name"],
                        "current_revision": a["revision"], "can_revise": a["definition"].get("selection") is None,
                        "definition": a["definition"]}
                       for a in service.list(actor, identity.corp_id)]
        destinations = report_destinations(service, identity.corp_id)
    from .automation_tables import AutomationTables
    from .received_deliveries import received_deliveries
    received = (received_deliveries(service, identity.corp_id, destination, as_of=identity.as_of)
                if not after else {})
    return {**received, "runs": rows, "next_cursor": rows[-1]["run_id"] if len(rows) == 25 else None,
            "report_destinations": destinations, "automations": automations,
            "table_targets": AutomationTables(service).choices(identity.corp_id) if not after and can_manage else []}


def _requesting_actor(c, identity):
    row = c.execute("SELECT principal_id FROM dingtalk_identities WHERE corp_id=%s AND staff_id=%s",
                    (identity.corp_id, identity.staff_id)).fetchone()
    return row["principal_id"] if row else None


def report_destinations(service, corp_id):
    with service.db.connection() as c:
        rows = c.execute(
                """SELECT d.kind,d.id,d.display_name,d.staff_id,d.crm_username FROM (
                    SELECT 'group' kind,conversation_id id,display_name,principal_id,
                           NULL staff_id,NULL crm_username
                    FROM approved_groups WHERE corp_id=%s
                    UNION ALL SELECT 'employee' kind,principal_id id,display_name,principal_id,
                                     staff_id,crm_username
                    FROM dingtalk_identities WHERE corp_id=%s
                ) d JOIN principals p ON p.principal_id=d.principal_id
                WHERE p.active=TRUE AND (p.access_expires_at IS NULL OR p.access_expires_at>now())
                AND EXISTS (SELECT 1 FROM principal_permissions permission
                    WHERE permission.principal_id=p.principal_id AND permission.permission='customers.read')
                ORDER BY d.display_name,d.id""",
                (corp_id, corp_id),
            ).fetchall()

    for row in rows:
        target = service.destination(corp_id, row)
        access = service.grant(target["principal_id"])
        row["role"] = access.role
        row["scope"] = {"all_customers": access.all_access,
                        "agents": list(access.agent_names), "teams": list(access.team_names)}
        row["delivery"] = ("Automation reports: agent-selected content for this approved destination. "
                           "Direct-chat message batches still require recipient customer scope.")
    return rows

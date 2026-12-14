"""Chat-owned task authoring and review; transport fixes the actor and origin."""
from __future__ import annotations

from typing import Literal

from pydantic import Field

from .automation_models import AutomationDefinition, AutomationReviewRequest, AutomationDestination
from .models import StrictModel
from .automation_workspace import WorkspaceOperation, workspace_control


TASK_FIELDS = {
    "name", "instructions", "skill_ids", "trigger", "data_update_source", "data_window", "cron", "timezone",
    "destinations", "delivery", "preview_before_run", "enabled",
    "source_automation_ids", "start_at", "expected_revision", "table_target_id", "session_mode", "session_source_run_id",
    "after_automation_id", "required_publication_kind", "delivery_route",
}


class ChatTaskControl(StrictModel):
    principal_id: str = Field(min_length=1)
    requester_staff_id: str = ""
    audit_turn_id: str | None = None
    background_event: bool = False
    action: Literal["schema", "list", "get", "save", "run", "resume", "review", "distribute", "workspace", "report"]
    automation_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    report_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    run_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    operations: list[WorkspaceOperation] = Field(default_factory=list)
    definition: dict | None = None
    request_key: str | None = Field(default=None, min_length=1, max_length=255)
    review: AutomationReviewRequest | None = None
    destinations: list[AutomationDestination] = Field(default_factory=list)
    send: bool = False
    expected_revision: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


def chat_actor(service, principal_id, requester_staff_id):
    access = service.grant(principal_id)
    access.require("customers.read")
    with service.db.connection() as c:
        group = c.execute(
            "SELECT corp_id,conversation_id FROM approved_groups WHERE principal_id=%s",
            (principal_id,),
        ).fetchone()
        if group:
            if not requester_staff_id:
                raise PermissionError("A current requesting employee is required.")
            identity = c.execute(
                "SELECT principal_id FROM dingtalk_identities WHERE corp_id=%s AND staff_id=%s",
                (group["corp_id"], requester_staff_id),
            ).fetchone()
            if not identity:
                raise PermissionError("The requesting employee needs approved access.")
            actor = identity["principal_id"]
            service.grant(actor).require("customers.read")
            return actor, group["corp_id"], {
                "kind": "group", "id": group["conversation_id"],
                "conversation_id": group["conversation_id"],
            }
        identity = c.execute(
            "SELECT corp_id FROM dingtalk_identities WHERE principal_id=%s", (principal_id,),
        ).fetchone()
        if not identity or access.role == "automation":
            raise PermissionError("An active employee chat is required.")
    return principal_id, identity["corp_id"], {"kind": "employee", "id": principal_id}


def verified_chat_actor(service, value):
    actor, corp_id, origin = chat_actor(service, value.principal_id, value.requester_staff_id)
    if corp_id != service.db.settings.dingtalk_corp_id:
        raise PermissionError("Organization is not authorized.")
    if value.audit_turn_id:
        with service.db.connection() as c:
            turn = c.execute("SELECT principal_id,corp_id FROM bot_usage_turns WHERE audit_turn_id=%s",
                             (value.audit_turn_id,)).fetchone()
        if not turn or turn["principal_id"] != value.principal_id or turn["corp_id"] != corp_id:
            raise PermissionError("The originating chat does not match this request.")
        origin["audit_turn_id"] = value.audit_turn_id
    return actor, corp_id, origin


def control(service, value: ChatTaskControl):
    actor, corp_id, origin = verified_chat_actor(service, value)
    # Turn origin is provenance, not a different permission tier. The original
    # chat agent interprets existing consent; all actions retain actor/scope checks.
    if value.action == "report":
        if not value.report_id:
            raise ValueError("Choose report_id from the report index.")
        from types import SimpleNamespace
        import hashlib
        from .automation_followup import report_for_chat
        report = service.report(value.report_id)
        conversation = (report["definition"].get("origin") or {}).get("conversation_id")
        # Reuse the historical chat boundary, not merely management visibility.
        with service.db.connection() as c:
            turn = c.execute("SELECT conversation_id_hash FROM bot_usage_turns WHERE audit_turn_id=%s",
                             (value.audit_turn_id,)).fetchone()
            staff = c.execute("SELECT staff_id FROM dingtalk_identities WHERE corp_id=%s AND principal_id=%s",
                              (corp_id, actor)).fetchone()
        if (not conversation or not turn or not staff
                or turn['conversation_id_hash'] != hashlib.sha256(conversation.encode()).hexdigest()):
            raise PermissionError("Report does not belong to this conversation.")
        identity = SimpleNamespace(corp_id=corp_id, staff_id=staff['staff_id'],
                                   conversation_id=conversation,
                                   conversation_type='2' if origin['kind']=='group' else '1')
        report = report_for_chat(service, identity, value.report_id)
        return {"report_id": value.report_id, "run_id": report["run_id"], "result": report["result"]}
    if value.action == "schema":
        schema = AutomationDefinition.model_json_schema()
        schema["properties"] = {k: v for k, v in schema["properties"].items() if k in TASK_FIELDS}
        if "automations.schedule" not in service.permissions(actor):
            for key in ("cron", "start_at", "data_update_source", "after_automation_id", "required_publication_kind"):
                schema["properties"].pop(key, None)
            schema["properties"]["trigger"] = {"type": "string", "enum": ["manual"], "default": "manual"}
        from .automation_followup import report_destinations
        from .automation_tables import AutomationTables
        with service.db.connection() as c:
            skills = c.execute("SELECT asset_id,display_name FROM runtime_assets WHERE enabled=TRUE AND published_revision_id IS NOT NULL ORDER BY display_name").fetchall()
        return {"definition_schema": schema, "permissions": service.permissions(actor),
                "default_destination": {k: origin[k] for k in ("kind", "id")},
                "report_destinations": report_destinations(service, corp_id),
                "skills": skills, "table_targets": AutomationTables(service).choices(corp_id)}
    if value.action == "distribute":
        if origin["kind"] != "employee":
            raise PermissionError("Report distribution is managed in the owner's private chat.")
        if not value.run_id or not value.destinations:
            raise ValueError("Choose the completed run and its intended recipients.")
        from .automation_distribution import distribute
        return distribute(service, actor, value.run_id, value.destinations,
                          send=value.send, expected_revision=value.expected_revision)
    if value.action == "review":
        if origin["kind"] != "employee":
            raise PermissionError("Review results and approval are in the task owner's private chat.")
        if value.review is None:
            raise ValueError("Provide the review action.")
        # Identity came from the trusted interactive transport, never a task token.
        return service.review_action("", actor, value.review)
    if value.action == "resume":
        if not value.run_id:
            raise ValueError("Choose the existing run_id from get; do not create a new run.")
        result = service.action(actor, value.run_id, "retry_failed", unpause=True)
        with service.db.connection() as c:
            state = c.execute("SELECT status,paused FROM automation_runs WHERE run_id=%s",
                              (value.run_id,)).fetchone()
        return {**result, "run_id": value.run_id, "run_status": state["status"],
                "paused": bool(state["paused"])}
    if value.action == "list":
        return {"automations": service.list(actor, corp_id)}
    if value.action == "save":
        if value.definition is None:
            raise ValueError("Provide the complete agreed task definition.")
        if set(value.definition) - TASK_FIELDS:
            raise ValueError("Use the task definition fields returned by schema.")
        definition = dict(value.definition)
        if value.automation_id:
            old = service.get(actor, value.automation_id)
            if old["definition"].get("selection") is not None:
                raise ValueError("This is an existing case workflow; create a task separately before retiring it.")
            definition.setdefault("destinations", old["definition"].get("destinations", []))
            if definition.get("trigger") == "data_update":
                definition.setdefault("data_update_source", old["definition"].get("data_update_source", "all"))
        else:
            definition.setdefault("destinations", [{k: origin[k] for k in ("kind", "id")}])
        parsed = AutomationDefinition.model_validate(definition)
        return service.save(actor, corp_id, parsed, value.automation_id, origin=origin)
    if not value.automation_id:
        raise ValueError("Choose an automation_id from the saved task.")
    task = service.get(actor, value.automation_id)
    if value.action == "workspace":
        return workspace_control(service, actor, origin, task, value.operations)
    if value.action == "get":
        options = {"task_outcomes": origin["kind"] == "employee"}
        if value.run_id:
            options["run_id"] = value.run_id
        runs = service.runs(actor, value.automation_id, **options)
        return {"automation": task, "runs": runs}
    if task["definition"].get("selection") is not None:
        raise ValueError("This control starts task sessions only.")
    if not value.request_key:
        raise ValueError("Provide a stable request_key; reuse it when checking an uncertain submission.")
    return {"run_id": service.create_run(actor, value.automation_id, value.request_key,
                                         origin_audit_turn_id=value.audit_turn_id)}

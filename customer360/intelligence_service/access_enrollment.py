"""Admin enrollment from DingTalk's native employee selector."""
from typing import Literal

from fastapi import HTTPException, Request
from pydantic import Field

from .access import default_permissions
from .dingtalk_sso import DingTalkSsoError
from .models import DirectAccessGrant, DirectAccessSubject, StrictModel


class DingTalkPickerConfig(StrictModel):
    url: str = Field(min_length=1, max_length=2048)


class EmployeeSelection(StrictModel):
    staff_id: str = Field(min_length=1, max_length=255)


class EmployeeChatUpdate(StrictModel):
    chat_enabled: bool


class EmployeeGuidanceUpdate(StrictModel):
    enabled: bool


class EmployeeEnrollment(EmployeeSelection):
    role: Literal["same_as_me", "agent", "team_leader", "sales_manager", "operations", "other", "admin"]
    scope_kind: Literal["agent", "team", "all"] | None = None
    crm_username: str | None = Field(default=None, max_length=255)
    team_names: list[str] = Field(default_factory=list, max_length=50)
    recurring_schedules: bool = False
    chat_enabled: bool = True
    guidance_management: bool | None = None


def enrollment_subject(value, employee, actor_access, available_teams):
    if value.role == "same_as_me":
        if actor_access.role == "agent":
            raise ValueError("Select Agent and the employee's own CRM handler.")
        scopes = ([{"kind": "all", "value": ""}] if actor_access.all_access else
                  [{"kind": "team", "value": name} for name in actor_access.team_names] +
                  [{"kind": "agent", "value": name} for name in actor_access.agent_names])
        role, permissions = actor_access.role, actor_access.permissions
    else:
        role = value.role
        if role == "team_leader" and not value.crm_username:
            raise ValueError("Team leader access requires the employee's CRM handler.")
        permissions = set(default_permissions(role))
        if value.recurring_schedules:
            permissions.update({"automations.manage", "automations.schedule"})
        if role == "admin":
            scopes = [{"kind": "all", "value": ""}]
        elif role == "agent":
            if value.scope_kind != "agent" or not value.crm_username:
                raise ValueError("Agent access requires their CRM handler and own-portfolio scope.")
            scopes = []  # The grant resolves the canonical handler before deriving ownership.
        elif value.scope_kind == "team":
            names = list(dict.fromkeys(value.team_names))
            if not names or any(name not in available_teams for name in names):
                raise ValueError("Select valid teams for this employee.")
            scopes = [{"kind": "team", "value": name} for name in names]
        elif value.scope_kind == "all" and role != "team_leader":
            scopes = [{"kind": "all", "value": ""}]
        else:
            raise ValueError("Select the employee's customer scope.")
    permissions = set(permissions)
    if value.guidance_management is not None:
        if value.guidance_management:
            permissions.add("strategies.manage")
        else:
            permissions.discard("strategies.manage")
    return DirectAccessSubject(
        **employee.model_dump(), role=role, permissions=sorted(permissions), scopes=scopes,
        chat_enabled=value.chat_enabled,
        crm_username=value.crm_username if value.role in {"agent", "team_leader"} else None,
    )


def register_enrollment(app, store, browser_identity, resolve, sso_client):
    def actor(request):
        identity = browser_identity(request)
        resolved = resolve(identity)
        if resolved.get("status") != "active":
            raise HTTPException(403, "Active administrator access is required.")
        try:
            access = store.principal_access(resolved["principal_id"])
            access.require("access.manage")
        except PermissionError as error:
            raise HTTPException(403, str(error)) from error
        if sso_client is None or identity.corp_id != sso_client.corp_id:
            raise HTTPException(503, "DingTalk employee selection is unavailable for this organization.")
        return access

    def employee(staff_id):
        try:
            return sso_client.employee(staff_id)
        except DingTalkSsoError as error:
            raise HTTPException(502, str(error)) from error

    @app.post("/access/api/employees/resolve", include_in_schema=False)
    def selected_employee(request: Request, value: EmployeeSelection):
        actor(request)
        verified = employee(value.staff_id)
        return {"staff_id": verified.staff_id, "display_name": verified.display_name}

    @app.post("/access/api/employees/grant", include_in_schema=False)
    def grant_employee(request: Request, value: EmployeeEnrollment):
        access = actor(request)
        verified = employee(value.staff_id)
        try:
            options = store.access_options(actor_principal_id=access.principal_id)
            subject = enrollment_subject(value, verified, access, options["teams"])
            result = store.grant_direct_access(DirectAccessGrant(
                actor_principal_id=access.principal_id, subjects=[subject], notify=True,
            ), create_only=True)
        except PermissionError as error:
            raise HTTPException(403, str(error)) from error
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
        return {"employee": verified.display_name, "grants": result, "welcome": "queued"}

    @app.get("/access/api/employees", include_in_schema=False)
    def employees(request: Request):
        access = actor(request)
        rows = store.list_principals(actor_principal_id=access.principal_id, limit=2000)
        return {"employees": [row for row in rows if row.get("corp_id") == sso_client.corp_id]}

    @app.put("/access/api/employees/{principal_id}/chat", include_in_schema=False)
    def employee_chat(principal_id: str, value: EmployeeChatUpdate, request: Request):
        access = actor(request)
        try:
            return store.update_employee_chat(
                actor_principal_id=access.principal_id, corp_id=sso_client.corp_id,
                principal_id=principal_id, chat_enabled=value.chat_enabled)
        except PermissionError as error:
            raise HTTPException(403, str(error)) from error
        except KeyError as error:
            raise HTTPException(404, "Employee not found in this organization.") from error

    @app.put("/access/api/employees/{principal_id}/guidance", include_in_schema=False)
    def employee_guidance(principal_id: str, value: EmployeeGuidanceUpdate, request: Request):
        access = actor(request)
        try:
            return store.update_employee_guidance(
                actor_principal_id=access.principal_id, corp_id=sso_client.corp_id,
                principal_id=principal_id, enabled=value.enabled)
        except PermissionError as error:
            raise HTTPException(403, str(error)) from error
        except KeyError as error:
            raise HTTPException(404, "Employee not found in this organization.") from error
